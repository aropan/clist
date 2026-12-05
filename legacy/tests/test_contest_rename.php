<?php

// Run the importer once against session-local PostgreSQL tables.
require_once __DIR__ . '/harness.php';

function rename_assert($condition, $message)
{
    if (!$condition) {
        throw new RuntimeException($message);
    }
}

if ($argc === 1) {
    $sandbox = sys_get_temp_dir() . '/clist-contest-rename-' . bin2hex(random_bytes(8));
    mkdir($sandbox . '/libs', 0777, true);
    try {
        foreach (['update.php', 'timezones.list', 'db.class.php', 'helper.php', 'libs/SqlFormatter.php'] as $file) {
            copy(dirname(__DIR__) . '/' . $file, $sandbox . '/' . $file);
        }
        file_put_contents($sandbox . '/config.php', '<?php');
        file_put_contents($sandbox . '/schedule.php', '<?php $contests = $fixture_contests;');
        $code = fixture_exec_child([PHP_BINARY, __FILE__, $sandbox], $stdout, $stderr);
        rename_assert($code === 0, "$stderr $stdout");
        rename_assert(str_contains($stderr, 'Contest rename conflict (manual review)'), 'missing conflict diagnostic');
        rename_assert(str_contains($stderr, '"old_id":"201"') && str_contains($stderr, '"new_id":"202"'), 'missing conflict IDs');
        rename_assert(str_contains($stderr, 'Contest rename failed (retry required)'), 'missing retry diagnostic');
        echo "Contest rename regression passed\n";
    } finally {
        fixture_rmdir_recursive($sandbox);
    }
    exit(0);
}

chdir($argv[1]);
define('ISCLI', false);
define('DEBUG', false);
define('IGNOREVALUE', '__IGNORE__');
define('LOGFILE', $argv[1] . '/general.log');
define('LOGREMOVEDDIR', $argv[1] . '/');
define('COUNTLINEINLOGFILE', 100);
date_default_timezone_set('UTC');
$atimezone = [];
require_once 'db.class.php';

// No permanent table can resolve in this session.
$db->query('SET search_path TO pg_temp');
$db->query('CREATE TEMP TABLE clist_resource (
    id integer PRIMARY KEY, enable boolean, host text, url text, parse_url text,
    path text, timezone text, info text, api_url text, regexp text, auto_remove_started boolean
)');
$db->query("INSERT INTO clist_resource VALUES
    (1, true, 'example.invalid', 'https://example.invalid', '', 'schedule.php', 'UTC', '{}', '', '', false)");
$db->query('CREATE TEMP TABLE clist_contest (
    id serial PRIMARY KEY, resource_id integer, key text, title text, slug text, title_path text,
    host text, url text, start_time timestamp, end_time timestamp, duration_in_secs integer,
    is_auto_added boolean, auto_updated timestamp, UNIQUE(resource_id, key)
)');
$linked_tables = ['ranking_statistics', 'clist_problem', 'clist_problem_contests', 'ranking_stagecontest'];
foreach ($linked_tables as $table) {
    $db->query("CREATE TEMP TABLE $table (contest_id integer REFERENCES clist_contest)");
}
$db->query(<<<'SQL'
    CREATE FUNCTION pg_temp.fail_rename() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION 'Test rename failure' USING ERRCODE = '40001';
    END;
    $$
    SQL);
$db->query("CREATE TRIGGER fail_rename BEFORE UPDATE OF key ON clist_contest
    FOR EACH ROW WHEN (OLD.key = 'retry-old') EXECUTE FUNCTION pg_temp.fail_rename()");

$seed = [
    101 => 'ok-old',
    201 => "conflict'old",
    202 => "conflict'new",
    301 => 'retry-old',
    401 => 'obsolete',
];
foreach ($seed as $id => $key) {
    $db->query(
        "INSERT INTO clist_contest (id, resource_id, key, title, start_time, end_time, is_auto_added, auto_updated)
        VALUES ($1, 1, $2, 'Original', now() + interval '1 day', now() + interval '2 days', true, now() - interval '5 hours')",
        false,
        [$id, $key],
    );
    foreach ($linked_tables as $table) {
        $db->query("INSERT INTO $table VALUES ($id)");
    }
}

$fixture = [
    'rid' => 1, 'host' => 'example.invalid', 'title' => 'Updated', 'url' => 'https://example.invalid/contest',
    'start_time' => time() + 86400, 'end_time' => time() + 172800, 'timezone' => 'UTC',
];
$fixture_contests = [
    $fixture + ['old_key' => 'ok-old', 'key' => 'ok-new'],
    $fixture + ['old_key' => "conflict'old", 'key' => "conflict'new"],
    $fixture + ['old_key' => 'retry-old', 'key' => 'retry-new'],
];
require 'update.php';

$expected = $seed;
$expected[101] = 'ok-new';
unset($expected[401]);
$rows = $db->getArray('SELECT id, key, title FROM clist_contest ORDER BY id');
rename_assert(array_column($rows, 'key', 'id') === $expected, 'rename or cleanup changed contest identities');
$titles = array_fill_keys(array_keys($expected), 'Original');
$titles[101] = 'Updated';
rename_assert(array_column($rows, 'title', 'id') === $titles, 'failed or skipped renames changed contest data');
foreach ($linked_tables as $table) {
    $ids = array_column($db->getArray("SELECT contest_id FROM $table ORDER BY contest_id"), 'contest_id');
    rename_assert(array_map('intval', $ids) === array_keys($expected), "history changed in $table");
}
