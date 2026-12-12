<?php

require_once __DIR__ . '/harness.php';

function output_assert($condition, $message): void
{
    if (!$condition) {
        throw new RuntimeException($message);
    }
}

$legacy = dirname(__DIR__);
$title = 'Historic "Final" & <Division> &#60;Two&#62;';
if ($argc === 1) {
    $dir = sys_get_temp_dir() . '/clist-schedule-output-' . bin2hex(random_bytes(8));
    mkdir($dir);
    try {
        foreach (['json', 'libs', 'compile', 'cache'] as $name) {
            mkdir("$dir/$name");
        }
        foreach (['helper.php', 'libs/SqlFormatter.php', 'db.class.php', 'index.php', 'json/index.php', 'resource_filter.php'] as $file) {
            copy("$legacy/$file", "$dir/$file");
        }
        file_put_contents("$dir/config.php", '<?php');
        foreach (['filtered-rss', 'rss', 'list', 'json', 'replay'] as $mode) {
            $code = fixture_exec_child([PHP_BINARY, __FILE__, $dir, $mode], $out, $err);
            output_assert($code === 0, "Failed $mode: $err");
            if ($mode === 'replay') {
                continue;
            }
            output_assert(!str_contains($out, 'HiddenFixture'), "Invisible contest in $mode");
            if (str_ends_with($mode, 'rss')) {
                $feed = simplexml_load_string($out);
                output_assert($feed !== false, "Invalid RSS: $err");
                $titles = array_map('strval', iterator_to_array($feed->xpath('//item/title')));
                sort($titles);
                output_assert($titles === ($mode === 'rss' ? ['Another', $title] : [$title]), "Unexpected contests in $mode");
            } elseif ($mode === 'list') {
                preg_match('/<meta name="description" content="([^"]*)">/', $out, $match);
                output_assert(isset($match[1]) && str_contains(html_entity_decode($match[1]), $title), 'Historical title did not round-trip in meta description');
                output_assert(!str_contains($match[1], '<Division>'), 'Unescaped description');
            } else {
                output_assert(str_contains($out, 'Another') && str_contains($out, 'Historic'), 'Missing visible JSON contest');
            }
        }
        echo "Schedule visibility, metadata, RSS and HTTP replay passed\n";
    } finally {
        fixture_rmdir_recursive($dir);
    }
    exit;
}

[, $dir, $mode] = $argv;
chdir($dir);
define('ISCLI', false);
if ($mode === 'replay') {
    define('CURLEXEC_CACHE_MODE', 'replay');
    define('CURLEXEC_CACHE_DIR', $dir);
    define('CACHEDIR', $dir);
    define('DEBUG', false);
    require 'helper.php';
    $body = "{\r\n\r\n\"name\":\"sample\"}";
    foreach ([true, false] as $bare) {
        $url = 'https://schedule.example/' . ($bare ? 'body' : 'headers');
        $file = "$dir/schedule.example-" . md5("GET\n$url\n");
        file_put_contents("$file.html", $bare ? $body : "HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n$body");
        file_put_contents("$file.meta.json", json_encode(['effective_url' => $url, 'response_code' => 200]));
        $params = ['json_output' => true, 'no_logmsg' => true];
        if ($bare) {
            $params['no_header'] = true;
        }
        output_assert(curlexec($url, null, $params) === ['name' => 'sample'], 'JSON replay failed');
    }
    exit;
}

require 'db.class.php';
$db->query('SET search_path TO pg_temp');
$db->query('CREATE TEMP TABLE clist_resource (id integer PRIMARY KEY, host text, uid text)');
$db->query("INSERT INTO clist_resource VALUES (1,'one.example','one'),(3,'two.example','two')");
$db->query("CREATE TEMP TABLE clist_contest (id serial, key text DEFAULT 'key', title text, invisible boolean,
    resource_id integer, host text DEFAULT 'one.example', url text DEFAULT 'https://one.example/',
    start_time timestamp DEFAULT now() + interval '1 day', end_time timestamp DEFAULT now() + interval '2 days',
    created timestamp DEFAULT now(), n_statistics integer DEFAULT 0)");
$db->query("INSERT INTO clist_contest (title, invisible, resource_id) VALUES ($1,false,1),('Another',false,3),('HiddenFixture',true,1)", false, [$title]);
if ($mode === 'json') {
    require 'json/index.php';
    exit;
}
require_once "$legacy/libs/smarty/libs/Smarty.class.php";
$smarty = new Smarty();
$smarty->setTemplateDir("$legacy/smarty/templates");
$smarty->setCompileDir("$dir/compile");
$smarty->setCacheDir("$dir/cache");
$smarty->caching = 1500;
$_SERVER['DOCUMENT_ROOT'] = $legacy;
$_SERVER['HTTP_HOST'] = $_SERVER['SERVER_NAME'] = 'schedule.example';
$_SERVER['REQUEST_URI'] = '/';
$_GET = ['view' => $mode === 'list' ? 'list' : 'rss'];
if ($mode === 'filtered-rss') {
    $_GET['arid'] = ['3'];
}
require 'index.php';
