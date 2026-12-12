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
        file_put_contents($sandbox . '/schedule.php', '<?php $contests = array_merge($contests, $fixture_contests_by_resource[$RID]);');
        $code = fixture_exec_child([PHP_BINARY, __FILE__, $sandbox], $stdout, $stderr);
        rename_assert($code === 0, "$stderr $stdout");
        rename_assert(str_contains($stderr, 'Contest rename conflict (manual review)'), 'missing conflict diagnostic');
        rename_assert(str_contains($stderr, '"old_id":"201"') && str_contains($stderr, '"new_id":"202"'), 'missing conflict IDs');
        rename_assert(str_contains($stderr, 'Contest rename failed (retry required)'), 'missing retry diagnostic');
        rename_assert(str_contains($stderr, 'Keeping FK-referenced stale contest id=400'), 'missing dependency diagnostic');
        rename_assert(str_contains($stderr, 'Keeping FK-referenced stale contest id=405'), 'missing cascade diagnostic');
        rename_assert(str_contains($stderr, 'Keeping FK-referenced contest on resource 1: explicit-deletion'), 'missing explicit deletion diagnostic');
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
    (1, true, 'example.invalid', 'https://example.invalid', '', 'schedule.php', 'UTC', '{}', '', '', false),
    (2, true, 'failed.invalid', 'https://failed.invalid', '', 'schedule.php', 'UTC', '{}', '', '', false)");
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
    102 => 'update-only',
    201 => "conflict'old",
    202 => "conflict'new",
    301 => 'retry-old',
    400 => 'referenced',
    401 => 'obsolete',
    402 => 'blocked-placeholder',
    403 => 'failed-write',
    404 => 'retained',
    405 => 'cascade-referenced',
    406 => 'explicit-deletion',
];
foreach ($seed as $id => $key) {
    $db->query(
        "INSERT INTO clist_contest (id, resource_id, key, title, start_time, end_time, is_auto_added, auto_updated)
        VALUES ($1, $3, $2, 'Original', now() + interval '1 day', now() + interval '2 days', true, now() - interval '5 hours')",
        false,
        [$id, $key, $id === 404 ? 2 : 1],
    );
    if (!in_array($id, [401, 402, 405], true)) {
        foreach ($linked_tables as $table) {
            $db->query("INSERT INTO $table VALUES ($id)");
        }
    }
}

$db->query('CREATE TEMP TABLE saved_result (contest_id integer REFERENCES clist_contest DEFERRABLE INITIALLY DEFERRED)');
$db->query('INSERT INTO saved_result VALUES (402)');
$db->query('CREATE TEMP TABLE true_coders_filter (contest_id integer REFERENCES clist_contest ON DELETE CASCADE)');
$db->query('INSERT INTO true_coders_filter VALUES (405)');

$fixture = [
    'rid' => 1, 'host' => 'example.invalid', 'title' => 'Updated', 'url' => 'https://example.invalid/contest',
    'start_time' => time() + 86400, 'end_time' => time() + 172800, 'timezone' => 'UTC',
];
$fixture_contests = [
    $fixture + ['old_key' => 'ok-old', 'key' => 'ok-new'],
    $fixture + ['old_key' => "conflict'old", 'key' => "conflict'new"],
    $fixture + ['old_key' => 'retry-old', 'key' => 'retry-new'],
    $fixture + ['delete_key' => 'blocked-placeholder', 'key' => 'blocked-replacement'],
];
$fixture_contests[] = array_replace($fixture, [
    'key' => 'update-only', 'start_time' => time() - 60, 'ignore_times_after_start' => true,
    'title' => 'Round &amp; &quot;Final&quot; &#60;b&#62;One&#60;/b&#62; &amp;#60;Two&amp;#62;',
]);
$started = array_replace($fixture, ['start_time' => time() - 60, 'ignore_times_after_start' => true]);
$fixture_contests[] = $started + ['key' => 'missing-update'];
$fixture_contests[] = $started + ['key' => 'bad-update', 'unknown_fixture_field' => 'invalid'];
$fixture_contests[] = $fixture + ['key' => 'failed-write', 'unknown_fixture_field' => 'invalid'];
$fixture_contests[] = array_replace($fixture, [
    'key' => 'explicit-deletion', 'delete_after_end' => true, 'start_time' => time() - 3600, 'end_time' => time() - 60,
]);
$fixture_contests[] = $fixture + ['key' => 'inserted'];
$fixture_contests_by_resource = [
    1 => $fixture_contests,
    2 => [array_replace($fixture, ['rid' => 2, 'host' => 'failed.invalid', 'key' => 'failed-insert', 'unknown_fixture_field' => 'invalid'])],
];
require 'update.php';

$inserted = $db->getRow("SELECT id FROM clist_contest WHERE key = 'inserted'");
rename_assert($inserted !== false, 'successful insert missing');
$stats = json_decode(file_get_contents(dirname(LOGFILE) . '/update_stats.json'), true, 512, JSON_THROW_ON_ERROR);
$resources = array_column($stats['resources'], null, 'rid');
rename_assert(isset($stats['finished_at']) && $resources[1]['n_contests_upserted'] === 3, 'expected a successful upsert, update and insert');
rename_assert($resources[2]['n_contests_parsed'] === 1 && $resources[2]['n_contests_upserted'] === 0, 'failed-only resource should publish a zero write count');
$deleted_logs = glob(LOGREMOVEDDIR . '*-deleted.txt');
rename_assert(count($deleted_logs) === 1, 'cleanup should log deleted rows');
$deleted_log = file_get_contents($deleted_logs[0]);
rename_assert(str_contains($deleted_log, 'obsolete') && !str_contains($deleted_log, 'referenced'), 'cleanup log includes uncommitted deletes');

$expected = $seed;
$expected[(int) $inserted['id']] = 'inserted';
ksort($expected);
$expected[101] = 'ok-new';
unset($expected[401]);
$rows = $db->getArray('SELECT id, key, title FROM clist_contest ORDER BY id');
rename_assert(array_column($rows, 'key', 'id') === $expected, 'rename or cleanup changed contest identities');
$titles = array_fill_keys(array_keys($expected), 'Original');
$titles[101] = 'Updated';
$titles[102] = 'Round & "Final" One &#60;Two&#62;';
$titles[$inserted['id']] = 'Updated';
rename_assert(array_column($rows, 'title', 'id') === $titles, 'failed or skipped renames changed contest data');
unset($expected[$inserted['id']]);
unset($expected[402], $expected[405]);
foreach ($linked_tables as $table) {
    $ids = array_column($db->getArray("SELECT contest_id FROM $table ORDER BY contest_id"), 'contest_id');
    rename_assert(array_map('intval', $ids) === array_keys($expected), "history changed in $table");
}
rename_assert((int) $db->getValue('SELECT contest_id FROM true_coders_filter') === 405, 'cascade dependency was removed');
rename_assert((int) $db->getValue('SELECT contest_id FROM saved_result') === 402, 'deferred dependency was removed');
