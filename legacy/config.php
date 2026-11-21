<?php

ini_set('display_errors', '0');
ini_set('log_errors', '1');
error_reporting(E_ALL);

define('ISCLI', PHP_SAPI === 'cli');
define('DEBUG', ISCLI && isset($_GET['debug']));
define('CACHE', DEBUG);
define('CACHEDIR', dirname(__FILE__) . '/cache');
define('CURLEXEC_CACHE_MODE', getenv('CURLEXEC_CACHE_MODE') ?: '');  // "" | "record" | "replay"
define('CURLEXEC_CACHE_DIR', getenv('CURLEXEC_CACHE_DIR') ?: '');
define('IGNOREVALUE', '__IGNORE__');

require_once 'db.class.php';
require_once 'libs/smarty/libs/Smarty.class.php';
date_default_timezone_set('UTC');

$smarty = new Smarty();

$smarty->template_dir = 'smarty/templates/';
$smarty->compile_dir = 'smarty/compile/';
$smarty->cache_dir = 'smarty/cache/';
$smarty->caching = 1500;

$files = glob(CACHEDIR . '/*');
$now = time();
foreach ($files as $file) {
    if (is_file($file)) {
        if ($now - filemtime($file) >= 60 * 60 * 24 * 14) { // 14 days
            unlink($file);
        }
    }
}

define('LOGFILE', dirname(__FILE__) . '/logs/general.log');
define('COUNTLINEINLOGFILE', 10000);
define('LOGREMOVEDDIR', dirname(__FILE__) . '/logs/removed/');

foreach ([CACHEDIR, dirname(LOGFILE), LOGREMOVEDDIR] as $dir) {
    if (!file_exists($dir)) {
        mkdir($dir);
        chmod($dir, 0777);
    }
}

define('CALENDARCREDENTIALSFILE', dirname(__FILE__) . '/api/google_calendar/credentials');

require_once 'helper.php';
