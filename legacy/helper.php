<?php

require_once __DIR__ . '/libs/SqlFormatter.php';

if (!function_exists('http_parse_headers')) {
    function http_parse_headers($raw_headers)
    {
        $headers = [];

        foreach (explode("\n", $raw_headers) as $i => $h) {
            if (strpos($h, ': ') === false) {
                continue;
            }
            list($key, $value) = explode(': ', $h, 2);

            $value = trim($value);
            if (isset($headers[$key])) {
                if (!is_array($headers[$key])) {
                    $headers[$key] = [$headers[$key]];
                }
                array_push($headers[$key], $value);
            } else {
                $headers[$key] = $value;
            }
        }
        return $headers;
    }
}

function microtime_float()
{
    list($usec, $sec) = explode(' ', microtime());
    return ((float) $usec + (float) $sec);
}

function hex2str($hex)
{
    $r = '';
    for ($i = 0; $i < strlen($hex) - 1; $i += 2) {
        $r .= chr(hexdec($hex[$i] . $hex[$i + 1]));
    }
    echo $r . "<p>\n";
    return $r;
}

function unicode_decode($str)
{
    return preg_replace('#(?:\\%|\\\\)u([0-9A-Fa-f]{4})#ie', "iconv('utf-16', 'utf-8//TRANSLIT', hex2str('$1'))", $str);
}

$PREV_TIME = microtime_float();
$NLOGMSG = 0;

function crop_logmsg()
{
    $all_lines = file(LOGFILE);
    $lines = array_slice($all_lines, -COUNTLINEINLOGFILE);
    file_put_contents(LOGFILE, implode('', $lines));
}

function logmsg($msg = '')
{
    global $PREV_TIME;
    global $NLOGMSG;

    $curr_time = microtime_float();
    $msg = date('Y.m.d H:i:s ', intval($curr_time)) . sprintf('%6.2f - ', $curr_time - $PREV_TIME) . $msg . "\n";

    $fp = fopen(LOGFILE, 'a');
    fwrite($fp, $msg);
    fclose($fp);

    if ($NLOGMSG == 0) {
        register_shutdown_function('crop_logmsg');
    } elseif ($NLOGMSG >= COUNTLINEINLOGFILE) {
        crop_logmsg();
        $NLOGMSG = 0;
    }

    $PREV_TIME = $curr_time;
    $NLOGMSG += 1;
}

$cookiefile = dirname(__FILE__) . '/cookie.file';
if (file_exists($cookiefile) && filesize($cookiefile) > 4 * 1024 * 1024) {
    @unlink($cookiefile);
}

function filter_cookies($cookiefile)
{
    $cookies = file_get_contents($cookiefile);
    $cookies = explode("\n", $cookies);
    $cookies = array_reverse($cookies);
    $filtered = [];
    $counters = [];
    foreach ($cookies as $cookie) {
        if (empty($cookie)) {
            continue;
        }
        if (substr_count($cookie, "\t") == 6) {
            $tokens = explode("\t", $cookie);
            $domain = $tokens[0];
            if (!isset($counters[$domain])) {
                $counters[$domain] = 0;
            }
            if (++$counters[$domain] > 50) {
                continue;
            }
        }
        $filtered[] = $cookie;
    }
    $filtered = array_reverse($filtered);
    $cookies = implode("\n", $filtered) . "\n";
    file_put_contents($cookiefile, $cookies);
}

if (ISCLI) {
    filter_cookies($cookiefile);
}

$USER_AGENT = 'Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:43.0) Gecko/20100101 Firefox/43.0';

function schedule_curl_handle(): CurlHandle
{
    global $USER_AGENT;
    global $SCHEDULE_PROXY;
    $handle = curl_init();
    curl_setopt_array($handle, [
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_PROTOCOLS_STR => 'http,https',
        CURLOPT_SSL_VERIFYPEER => true,
        CURLOPT_SSL_VERIFYHOST => 2,
        CURLOPT_USERAGENT => $USER_AGENT,
        CURLOPT_ENCODING => 'gzip',
    ]);
    if (isset($SCHEDULE_PROXY)) {
        curl_setopt($handle, CURLOPT_PROXY, $SCHEDULE_PROXY);
    }
    return $handle;
}

$CID = schedule_curl_handle();
curl_setopt($CID, CURLOPT_COOKIEJAR, $cookiefile);
curl_setopt($CID, CURLOPT_COOKIEFILE, $cookiefile);

function set_schedule_proxy(?string $proxy): void
{
    global $CID;
    global $SCHEDULE_PROXY;
    $SCHEDULE_PROXY = $proxy ?? '';
    curl_setopt($CID, CURLOPT_PROXY, $SCHEDULE_PROXY);
}

$COOKIE = [];

const SCHEDULE_REDIRECT_CODES = [301, 302, 303, 307, 308];

function schedule_http_origin($url): ?array
{
    $parts = parse_url($url);
    $scheme = strtolower($parts['scheme'] ?? '');
    if (!in_array($scheme, ['http', 'https'], true) || empty($parts['host'])) {
        return null;
    }
    return [$scheme, strtolower($parts['host']), $parts['port'] ?? ($scheme === 'https' ? 443 : 80)];
}

function schedule_curl_cli($url, $postfields, $headers, $params, int $timeout_ms): array
{
    $command = 'curl -q -s --globoff';
    $command .= isset($params['no_header']) ? '' : ' -i';
    if (isset($params['no_body'])) {
        $command .= ' --head';
    }
    foreach ($headers as $header) {
        $command .= ' -H ' . escapeshellarg($header);
    }
    if ($postfields !== null) {
        $command .= ' --data ' . escapeshellarg(is_array($postfields) ? http_build_query($postfields) : $postfields);
    }
    if (isset($params['cookie_file'])) {
        $cookie_path = escapeshellarg($params['cookie_file']);
        $command .= " -b $cookie_path -c $cookie_path";
    }
    if (isset($params['curl_args_file']) && is_file($params['curl_args_file'])) {
        $command .= ' ' . trim(file_get_contents($params['curl_args_file']));
    }
    $command .= sprintf(' --max-time %.3F', $timeout_ms / 1000);
    $command .= ' --no-location --no-insecure --proto =http,https --url ' . escapeshellarg($url);
    $command .= ' --write-out ' . escapeshellarg("\n%{exitcode} %{http_code} %{redirect_url}");
    $output = shell_exec($command) ?? '';
    $offset = strrpos($output, "\n");
    if ($offset === false || !preg_match('/^(\d+) (\d{3}) (.*)$/D', substr($output, $offset + 1), $meta)) {
        logmsg('Could not read the cURL CLI transfer status');
        return [false, 0, ''];
    }
    [, $error, $status, $redirect] = $meta;
    if ((int) $error !== 0) {
        logmsg("cURL CLI transfer failed with exit code $error");
        return [false, (int) $status, ''];
    }
    return [substr($output, 0, $offset), (int) $status, $redirect];
}

function schedule_http_fetch($url, $postfields, $params): array
{
    global $CID;
    $initial_origin = schedule_http_origin($url);
    $pinned = isset($params['credential_origin']);
    $credential_origin = $pinned ? schedule_http_origin($params['credential_origin']) : null;
    $https_only = $pinned || !empty($params['https_only']);
    $deadline = hrtime(true) + ($params['timeout'] ?? 15) * 1_000_000_000;
    $target = $url;
    for ($hop = 0; $hop <= 30; $hop++) {
        $timeout_ms = (int) (($deadline - hrtime(true)) / 1_000_000);
        if ($timeout_ms <= 0) {
            logmsg('Schedule request timed out');
            return [false, 0, $target];
        }
        $origin = schedule_http_origin($target);
        $same_origin = $origin === $initial_origin;
        if (!$origin || ($https_only && $origin[0] !== 'https') || ($pinned && $origin !== $credential_origin)
            || (!$same_origin && $postfields !== null)) {
            logmsg('Schedule request or redirect origin rejected');
            return [false, 0, $url];
        }
        $https_only = $origin[0] === 'https';
        $headers = ['Accept-Language: en;q=0.8, ru;q=0.2'];
        if ($same_origin) {
            $headers = array_merge($headers, $params['http_header'] ?? []);
        }
        if (!empty($params['with_curl'])) {
            $cli_params = $same_origin ? $params : array_intersect_key($params, ['no_body' => true, 'no_header' => true]);
            [$page, $status, $redirect] = schedule_curl_cli($target, $postfields, $headers, $cli_params, $timeout_ms);
        } else {
            // The shared handle carries the cookie jar. Use a fresh handle when leaving the origin.
            $handle = $same_origin ? $CID : schedule_curl_handle();
            curl_setopt_array($handle, [
                CURLOPT_URL => $target,
                CURLOPT_TIMEOUT_MS => $timeout_ms,
                CURLOPT_HTTPHEADER => $headers,
                CURLOPT_HEADER => !isset($params['no_header']),
                CURLOPT_POST => $postfields !== null,
                CURLOPT_NOBODY => isset($params['no_body']),
            ]);
            if ($postfields !== null) {
                curl_setopt($handle, CURLOPT_POSTFIELDS, $postfields);
            }
            $page = curl_exec($handle);
            $status = curl_getinfo($handle, CURLINFO_RESPONSE_CODE);
            $redirect = curl_getinfo($handle, CURLINFO_REDIRECT_URL);
            if ($page === false) {
                logmsg('cURL transfer failed: ' . curl_strerror(curl_errno($handle)));
            }
        }
        if ($page === false || !$redirect || !in_array($status, SCHEDULE_REDIRECT_CODES, true)) {
            return [$page, $status, $target];
        }
        if ($status <= 303) {
            $postfields = null;
        }
        $target = $redirect;
    }
    logmsg('Schedule redirect limit reached');
    return [false, 0, $url];
}

function redirect_url($url)
{
    curlexec($url, null, ['no_body' => true]);
    return $url;
}

function schedule_cached_status(string $page, ?int &$body_offset = null): int
{
    $status = 0;
    $offset = 0;
    while (preg_match('/\GHTTP\/[\d.]+ (\d{3})\b([^\r\n]*)\r\n/', $page, $line, 0, $offset)) {
        $end = strpos($page, "\r\n\r\n", $offset);
        if ($end === false) {
            break;
        }
        $body_offset = $offset = $end + 4;
        $code = (int) $line[1];
        if ($code < 200 || ($code === 200 && strcasecmp(trim($line[2]), 'Connection established') === 0)) {
            continue;
        }
        $status = $code;
        if (!in_array($status, SCHEDULE_REDIRECT_CODES, true)) {
            break;
        }
    }
    return $status;
}

function curlexec(&$url, $postfields = null, $params = [])
{
    global $COOKIE;
    global $CURLEXEC_RESPONSE_CODE;
    global $CURLEXEC_EFFECTIVE_URL;
    if (!parse_url($url, PHP_URL_HOST) && $CURLEXEC_EFFECTIVE_URL) {
        $url = url_merge($CURLEXEC_EFFECTIVE_URL, $url);
    }

    $CURLEXEC_RESPONSE_CODE = 0;
    $curlexec_cache_file = false;
    if (CURLEXEC_CACHE_MODE) {
        $curlexec_requested_url = $url;
        $curlexec_method = isset($params['no_body']) ? 'HEAD' : ($postfields === null ? 'GET' : 'POST');
        $curlexec_postfields = $postfields === null ? '' : (is_array($postfields) ? http_build_query($postfields) : $postfields);
        $curlexec_cache_name = CURLEXEC_CACHE_DIR . '/' . parse_url($url, PHP_URL_HOST) . '-' . md5($curlexec_method . "\n" . $url . "\n" . $curlexec_postfields);
        $curlexec_cache_file = $curlexec_cache_name . '.html';
        $curlexec_meta_file = $curlexec_cache_name . '.meta.json';
    }

    if (DEBUG) {
        echo "url = $url\n";
    }

    $cachefile = CACHEDIR . '/' . parse_url($url, PHP_URL_HOST) . '-' . md5(preg_replace('#/?timeMin=[^&]*#', '', $url)) . '.html';
    $effective_url = $url;

    if (CURLEXEC_CACHE_MODE === 'replay') {
        $curlexec_replay_cache_file = file_exists($curlexec_cache_file) ? $curlexec_cache_file : $curlexec_cache_file . '.gz';
        if (!file_exists($curlexec_replay_cache_file) || !file_exists($curlexec_meta_file)) {
            fwrite(STDERR, "curlexec replay miss: `$url` ($curlexec_cache_file)\n");
            exit(1);
        }
        $page = file_get_contents($curlexec_replay_cache_file);
        if (substr($curlexec_replay_cache_file, -3) === '.gz') {
            $page = gzdecode($page);
        }
        $curlexec_meta = json_decode(file_get_contents($curlexec_meta_file), true);
        if ($page === false || !is_array($curlexec_meta)) {
            fwrite(STDERR, "curlexec replay corrupted cache: `$url` ($curlexec_cache_file)\n");
            exit(1);
        }
        $CURLEXEC_RESPONSE_CODE = $curlexec_meta['response_code'];
        $effective_url = $curlexec_meta['effective_url'];
    } elseif (CACHE && $postfields === null && file_exists($cachefile)) {
        $page = file_get_contents($cachefile);
        if ($page === false) {
            return false;
        }
        if (!isset($params['no_header'])) {
            $CURLEXEC_RESPONSE_CODE = schedule_cached_status($page);
        }
    } else {
        [$page, $CURLEXEC_RESPONSE_CODE, $effective_url] = schedule_http_fetch($url, $postfields, $params);
        if ($page === false) {
            return false;
        }
        if (preg_match('#charset=["\']?([-a-z0-9]+)#i', $page, $match) && !isset($params['no_convert_charset'])) {
            $charset = $match[1];
            if (!preg_match('#^utf.*8$#i', $charset)) {
                if (mb_check_encoding($page, $charset)) {
                    $converted = iconv($charset, 'utf8//TRANSLIT', $page);
                    if ($converted != false) {
                        $page = $converted;
                    }
                }
            }
        }
        if (CACHE) {
            file_put_contents($cachefile, $page);
            if (substr(sprintf('%o', fileperms($cachefile)), -4) != '0766') {
                chmod($cachefile, 0766);
            }
        }
    }
    $curlexec_raw_page = $page;

    if (!isset($params['no_logmsg'])) {
        logmsg('URL: ' . (CURLEXEC_CACHE_MODE === 'replay' ? '[replay] ' : (CACHE ? '[cached] ' : '')) . "`$url`");
    }
    $body_offset = 0;
    if (!isset($params['no_header'])) {
        schedule_cached_status($page, $body_offset);
    }
    $header = $body_offset ? http_parse_headers(substr($page, 0, $body_offset)) : [];

    $header_ = [];
    foreach ($header as $k => $v) {
        $header_[strtolower($k)] = $v;
    }
    $header = $header_;

    if (isset($params['json_output'])) {
        $json_decode_page = json_decode(substr($page, $body_offset), true);
        if ($json_decode_page !== null) {
            $page = $json_decode_page;
        }
    }

    if (isset($header['set-cookie'])) {
        $a = $header['set-cookie'];
        $a = is_array($a) ? $a : [$a];
        foreach ($a as $c) {
            $kv = explode(';', $c, 2)[0];
            list($k, $v) = explode('=', $kv, 2);
            $COOKIE[$k] = $v;
        }
    }
    $url = $CURLEXEC_EFFECTIVE_URL = $effective_url;
    if (CURLEXEC_CACHE_MODE === 'record') {
        // Preserve cookie names for parsers that need them, but never record values.
        $curlexec_raw_page = preg_replace_callback(
            '/^(set-cookie:\s*[^=;\r\n]+=)[^;\r\n]*/mi',
            function ($match) {
                return $match[1] . '<redacted>';
            },
            $curlexec_raw_page,
        );
        $curlexec_raw_page = preg_replace(
            '#\b([a-z][a-z0-9+.-]*)://[^/\s:@]+:[^/\s@]+@#i',
            '$1://<redacted>@',
            $curlexec_raw_page,
        );
        file_put_contents($curlexec_cache_file, $curlexec_raw_page);
        file_put_contents($curlexec_meta_file, json_encode([
            'method' => $curlexec_method,
            'url' => $curlexec_requested_url,
            'effective_url' => $url,
            'response_code' => response_code(),
        ], JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES) . "\n");
    }
    return $page;
}

function response_code()
{
    global $CURLEXEC_RESPONSE_CODE;
    return $CURLEXEC_RESPONSE_CODE ?? 0;
}

function HSVtoRGB(array $hsv)
{
    list($H, $S, $V) = $hsv;
    //1
    $H *= 6;
    //2
    $I = floor($H);
    $F = $H - $I;
    //3
    $M = $V * (1 - $S);
    $N = $V * (1 - $S * $F);
    $K = $V * (1 - $S * (1 - $F));
    //4
    switch ($I) {
        case 0:
            list($R, $G, $B) = [$V, $K, $M];
            break;
        case 1:
            list($R, $G, $B) = [$N, $V, $M];
            break;
        case 2:
            list($R, $G, $B) = [$M, $V, $K];
            break;
        case 3:
            list($R, $G, $B) = [$M, $N, $V];
            break;
        case 4:
            list($R, $G, $B) = [$K, $M, $V];
            break;
        case 5:
        case 6: //for when $H=1 is given
            list($R, $G, $B) = [$V, $M, $N];
            break;
    }
    return [(int) ($R * 255), (int) ($G * 255), (int) ($B * 255)];
}

$atimezone = [
    'Pacific/Honolulu' => 'Гавайи',
    'America/Anchorage' => 'Аляска',
    'America/Los_Angeles' => 'Североамериканское тихоокеанское время',
    'America/Denver' => 'Горное время, Мексика',
    'America/Chicago' => 'Центральное время, Центральноамериканское время, Мексика',
    'America/New_York' => 'Североамериканское восточное время, Южноамериканское тихоокеанское время',
    'America/Caracas' => 'Каракас',
    'America/Halifax' => 'Атлантическое время',
    'America/St_Johns' => 'Ньюфаундленд',
    'America/Argentina/Buenos_Aires' => 'Южноамериканское восточное время, Гренландия',
    'America/Sao_Paulo' => 'Среднеатлантическое время',
    'Atlantic/Azores' => 'Азорские острова, Кабо-Верде',
    'Etc/GMT' => 'Западноевропейское время',
    'Europe/Belgrade' => 'Центральноевропейское время  Западное центральноафриканское время',
    'Africa/Cairo' => 'Восточноевропейское время, Египет, Израиль, Ливан, Ливия, Турция, ЮАР',
    'Europe/Kaliningrad' => 'Калининградское время, Восточноафриканское время',
    'Asia/Tehran' => 'Тегеранское время',
    'Europe/Moscow' => 'Московское время',
    'Asia/Kabul' => 'Афганистан',
    'Asia/Tashkent' => 'Западный Казахстан, Пакистан, Таджикистан, Туркменистан, Узбекистан',
    'Asia/Calcutta' => 'Индия, Шри-Ланка',
    'Asia/Katmandu' => 'Непал',
    'Asia/Yekaterinburg' => 'Екатеринбургское время, центральная и восточная части Казахстана',
    'Indian/Cocos' => 'Мьянма',
    'Asia/Omsk' => 'Омское время, Новосибирск, Кемерово, Юго-Восточная Азия',
    'Asia/Shanghai' => 'Красноярское время, Западноавстралийское время',
    'Asia/Irkutsk' => 'Иркутское время, Корея, Япония',
    'Australia/Darwin' => 'Центральноавстралийское время',
    'Asia/Yakutsk' => 'Якутское время, Восточноавстралийское время, Западно-тихоокеанское время',
    'Asia/Vladivostok' => 'Владивостокское время, Центрально-тихоокеанское время',
    'Asia/Magadan' => 'Магаданское время, Маршалловы Острова, Фиджи, Новая Зеландия',
    'Pacific/Tongatapu' => 'Самоа, Тонга',
    'Pacific/Kiritimati' => 'Острова Лайн',
];

foreach ($atimezone as $timezone => $value) {
    $dtimezone =
        timezone_offset_get(
            new DateTimeZone($timezone),
            new DateTime('now', new DateTimeZone('GMT')),
        );

    $dtime = ($dtimezone >= 0 ? '+' : '-') . sprintf('%02d:%02d', abs((int) $dtimezone) / 3600, abs((int) $dtimezone) % 3600 / 60);
    $atimezone[$timezone] = [
        'text' => "($dtime) $value",
        'value' => $dtimezone,
    ];
}
foreach (DateTimeZone::listIdentifiers() as $timezone) {
    $dtimezone =
        timezone_offset_get(
            new DateTimeZone($timezone),
            new DateTime('now', new DateTimeZone('GMT')),
        );
    $dtime = ($dtimezone >= 0 ? '+' : '-') . sprintf('%02d:%02d', abs((int) $dtimezone) / 3600, abs((int) $dtimezone) % 3600 / 60);
    $was = false;
    foreach ($atimezone as $t) {
        if ($t['value'] == $dtimezone) {
            $was = true;
            break;
        }
    }
    if (!$was) {
        $atimezone[$timezone] = [
            'text' => "($dtime) $timezone",
            'value' => $dtimezone,
        ];
    }
}

$adurationlimit = [
    '3 hours' => 3 * 60 * 60,
    '6 hours' => 6 * 60 * 60,
    '12 hours' => 12 * 60 * 60,
    '1 day' => 24 * 60 * 60,
    '3 days' => 3 * 24 * 60 * 60,
    '8 days' => 8 * 24 * 60 * 60,
    '21 days' => 21 * 24 * 60 * 60,
    'no limit' => 3000 * 365 * 24 * 60 * 60,
];

function cmp_timezone($a, $b)
{
    if ($a['value'] == $b['value']) {
        return 0;
    }
    return (int) $a['value'] < (int) $b['value'] ? -1 : 1;
}
uasort($atimezone, 'cmp_timezone');

function replace_russian_moths_to_number($page)
{
    $page = preg_replace(
        ['#\sянваря\s#', '#\sфевраля\s#', '#\sмарта\s#', '#\sапреля\s#', '#\sмая\s#', '#\sиюня\s#', '#\sиюля\s#', '#\sавгуста\s#', '#\sсентября\s#', '#\sоктября\s#', '#\sноября\s#', '#\sдекабря\s#'],
        ['.01.', '.02.', '.03.', '.04.', '.05.', '.06.', '.07.', '.08.', '.09.', '.10.', '.11.', '.12.'],
        $page,
    );
    $page = preg_replace(
        ['#\sянваря#', '#\sфевраля#', '#\sмарта#', '#\sапреля#', '#\sмая#', '#\sиюня#', '#\sиюля#', '#\sавгуста#', '#\sсентября#', '#\sоктября#', '#\sноября#', '#\sдекабря#'],
        ['.01', '.02', '.03', '.04', '.05', '.06', '.07', '.08', '.09', '.10', '.11', '.12'],
        $page,
    );
    $page = preg_replace(
        ['#\sянв\b#', '#\sфев\b#', '#\sмар\b#', '#\sапр\b#', '#\sмай\b#', '#\sмая\b#', '#\sиюн\b#', '#\sиюл\b#', '#\sавг\b#', '#\sсен\b#', '#\sокт\b#', '#\sноя\b#', '#\sдек\b#'],
        ['.01', '.02', '.03', '.04', '.05', '.05', '.06', '.07', '.08', '.09', '.10', '.11', '.12'],
        $page,
    );
    return $page;
}

function get_calendar_authorization()
{
    if (!file_exists(CALENDARCREDENTIALSFILE)) {
        return false;
    }
    $credentials = json_decode(file_get_contents(CALENDARCREDENTIALSFILE), true);
    if (isset($credentials['token'])) {
        return "Bearer {$credentials['token']}";
    }
    $token = $credentials['token_response'] ?? null;
    if (!$token || empty($token['access_token'])) {
        return false;
    }
    return ($token['token_type'] ?? 'Bearer') . " {$token['access_token']}";
}

function get_xpath_from_string($page)
{
    $dom = new DomDocument();
    $error_reporting = ini_get('error_reporting');
    ini_set('error_reporting', E_ERROR);
    $dom->loadHTML($page);
    ini_set('error_reporting', $error_reporting);
    $xpath = new DomXPath($dom);
    return $xpath;
}

function normalize_url_path($path)
{
    $stack = [];
    $has_trailing_slash = str_ends_with($path, '/');
    foreach (explode('/', $path) as $segment) {
        if (empty($segment) || $segment === '.') {
            continue;
        }
        if ($segment === '..') {
            if (!empty($stack)) {
                array_pop($stack);
            }
        } else {
            $stack[] = $segment;
        }
    }
    $path = '/' . implode('/', $stack);
    if ($has_trailing_slash && !str_ends_with($path, '/')) {
        $path .= '/';
    }
    return $path;
}

function unparse_url($parsed_url)
{
    $scheme = isset($parsed_url['scheme']) ? $parsed_url['scheme'] . '://' : '';
    $host = isset($parsed_url['host']) ? $parsed_url['host'] : '';
    $port = isset($parsed_url['port']) ? ':' . $parsed_url['port'] : '';
    $user = isset($parsed_url['user']) ? $parsed_url['user'] : '';
    $pass = isset($parsed_url['pass']) ? ':' . $parsed_url['pass'] : '';
    $pass = ($user || $pass) ? "$pass@" : '';
    $path = isset($parsed_url['path']) ? $parsed_url['path'] : '';
    $path = normalize_url_path($path);
    $query = isset($parsed_url['query']) ? '?' . $parsed_url['query'] : '';
    $fragment = isset($parsed_url['fragment']) ? '#' . $parsed_url['fragment'] : '';
    return "$scheme$user$pass$host$port$path$query$fragment";
}

function parse_schema_host($url)
{
    return parse_url($url, PHP_URL_SCHEME) . '://' . parse_url($url, PHP_URL_HOST);
}

function url_merge($original, $new, $merge_query = false)
{
    if (is_string($original)) {
        $original = parse_url($original);
    }
    if (is_string($new)) {
        $new = parse_url($new);
    }
    if (!empty($original['query']) && is_string($original['query'])) {
        parse_str($original['query'], $original['query']);
    }
    if (!empty($new['query']) && is_string($new['query'])) {
        parse_str($new['query'], $new['query']);
    }
    $qs = null;
    if ($merge_query) {
        if (isset($original['query']) || isset($new['query'])) {
            if (!isset($original['query'])) {
                $qs = $new['query'];
            } elseif (!isset($new['query'])) {
                $qs = $original['query'];
            } else {
                $qs = array_merge($original['query'], $new['query']);
            }
        }
    } elseif (isset($new['query'])) {
        $qs = $new['query'];
    }
    if (isset($original['path']) && isset($new['path']) && $new['path'][0] != '/') {
        $path = preg_replace('#[^/]+$#', '', $original['path']);
        $new['path'] = $path . $new['path'];
    }
    $result = array_merge($original, $new);
    $result['query'] = $qs;
    foreach ($result as $k => $v) {
        if ($v === null) {
            unset($result[$k]);
        }
    }
    if (!empty($result['query'])) {
        $result['query'] = http_build_query($result['query']);
    }
    if ($result['path'][0] != '/') {
        $result['path'] = "/{$result['path']}";
    }
    return unparse_url($result);
}

function romanic_number($integer, $upcase = true)
{
    $table = [
        'M' => 1000,
        'CM' => 900,
        'D' => 500,
        'CD' => 400,
        'C' => 100,
        'XC' => 90,
        'L' => 50,
        'XL' => 40,
        'X' => 10,
        'IX' => 9,
        'V' => 5,
        'IV' => 4,
        'I' => 1,
    ];
    $return = '';
    while ($integer > 0) {
        foreach ($table as $rom => $arb) {
            if ($integer >= $arb) {
                $integer -= $arb;
                $return .= $rom;
                break;
            }
        }
    }
    return $return;
}

function ending_ordinal($integer)
{
    switch ($integer % 10) {
        case 1:
            return 'st';
        case 2:
            return 'nd';
        case 3:
            return 'rd';
        default:
            return 'th';
    }
}

// https://gist.github.com/erickpatrick/3039081#file-seconds-human-redable-text-php-L9
function human_readable_seconds($secs)
{
    $units = [
        'week' => 7 * 24 * 3600,
        'day' => 24 * 3600,
        'hour' => 3600,
        'minute' => 60,
        'second' => 1,
    ];
    // specifically handle zero
    if ($secs < 1) {
        return number_format($secs, 3) . ' seconds';
    }
    $s = '';
    foreach ($units as $name => $divisor) {
        if ($quot = intval($secs / $divisor)) {
            $s .= "$quot $name";
            $s .= (abs($quot) > 1 ? 's' : '') . ', ';
            $secs -= $quot * $divisor;
        }
    }
    return substr($s, 0, -2);
}

// https://stackoverflow.com/questions/2955251/php-function-to-make-slug-url-string/2955878#2955878
function slugify($text)
{
    // cyrillic characters into latin letters
    $text = transliterator_transliterate('Russian-Latin/BGN', $text);

    // replace non letter or digits by -
    $text = preg_replace('~[^\pL\d]+~u', '-', $text);

    // transliterate
    $text = iconv('utf-8', 'us-ascii//TRANSLIT', $text);

    // remove unwanted characters
    $text = preg_replace('~[^-\w]+~', '', $text);

    // trim
    $text = trim($text, '-');

    // remove duplicate -
    $text = preg_replace('~-+~', '-', $text);

    // lowercase
    $text = strtolower($text);

    return $text;
}

function short_message($data)
{
    if (is_array($data)) {
        $data = json_encode($data);
    }
    $lines = preg_split("/[\n\r]+/", $data);
    $line = trim($lines[0]);
    $line = mb_strimwidth($line, 0, 75, '...');
    return $line;
}

function ordinal($number)
{
    $ends = ['th', 'st', 'nd', 'rd', 'th', 'th', 'th', 'th', 'th', 'th'];
    if ((($number % 100) >= 11) && (($number % 100) <= 13)) {
        return $number . 'th';
    } else {
        return $number . $ends[$number % 10];
    }
}

function debug_content($content)
{
    $escaped_content = htmlspecialchars($content);
    return '<pre style="font-family: monospace;">' . $escaped_content . '</pre>';
}

function html_decode($content)
{
    $content = html_entity_decode($content);
    $content = preg_replace('/\s+/u', ' ', $content);
    return $content;
}

function array_pop_assoc(&$array, $key, $default = null)
{
    if (array_key_exists($key, $array)) {
        $value = $array[$key];
        unset($array[$key]);
        return $value;
    }
    return $default;
}

function get_item($array, $path, $default = null)
{
    if (is_string($path)) {
        $path = explode('.', $path);
    }
    $result = $array;
    foreach ($path as $key) {
        if (!isset($result[$key])) {
            return null;
        }
        $result = $result[$key];
    }
    return $result;
}

function pop_item(&$array, $path, $default = null)
{
    if (is_string($path)) {
        $path = explode('.', $path);
    }
    $result = &$array;
    foreach ($path as $key) {
        if (!array_key_exists($key, $result)) {
            return null;
        }
        $last_result = &$result;
        $result = &$result[$key];
    }
    unset($last_result[$key]);
    return $result;
}

function parsed_table($table_html)
{
    $dom = new DOMDocument();
    $dom->loadHTML($table_html);

    $cols = $dom->getElementsByTagName('th');
    $header = [];
    foreach ($cols as $col) {
        $header[] = slugify($col->nodeValue);
    }

    $rows = $dom->getElementsByTagName('tr');
    $data = [];
    foreach ($rows as $row) {
        $cols = $row->getElementsByTagName('td');
        if ($cols->length == 0) {
            continue;
        }
        if ($header) {
            if ($cols->length != count($header)) {
                continue;
            }
            $row = array_combine($header, iterator_to_array($cols));
        } else {
            $row = iterator_to_array($cols);
        }
        $row_data = [];
        foreach ($row as $field => $col) {
            $row_data[$field] = trim($col->nodeValue);
            $a = $col->getElementsByTagName('a');
            if ($a->length > 0) {
                $row_data[$field . ':url'] = $a[0]->getAttribute('href');
            }
        }
        $data[] = $row_data;
    }
    return $data;
}

function pretty_print_sql($sql)
{
    return SqlFormatter::format($sql, false);
}

function season_year($timestamp = null)
{
    $year = date('Y', $timestamp);
    $month = date('n', $timestamp);
    if ($month <= 8) {
        return $year - 1;
    }
    return $year;
}

function progress_bar($done, $total, $bar_length = 50)
{
    static $start_time = null;
    static $prev_done = 0;

    if ($start_time === null || $done <= $prev_done) {
        $start_time = microtime(true);
    }
    $prev_done = $done;

    $progress_ratio = $total > 0 ? $done / $total : 0;
    $progress_percent = round($progress_ratio * 100);
    $filled_length = (int) round($progress_ratio * $bar_length);
    $bar = str_repeat('=', $filled_length) . '>' . str_repeat(' ', max(0, $bar_length - $filled_length - 1));

    $elapsed = microtime(true) - $start_time;
    $estimated_total = $done > 0 ? ($elapsed / $done) * $total : 0;
    $remaining = max(0, $estimated_total - $elapsed);

    $elapsed_minutes = (int) ($elapsed / 60);
    $elapsed_seconds = (int) $elapsed % 60;
    $remaining_minutes = (int) ($remaining / 60);
    $remaining_seconds = (int) $remaining % 60;

    printf(
        "\r[%s] %3d%% (%d/%d) | Elapsed: %02d:%02d | Remaining: %02d:%02d",
        $bar,
        $progress_percent,
        $done,
        $total,
        $elapsed_minutes,
        $elapsed_seconds,
        $remaining_minutes,
        $remaining_seconds,
    );

    if ($done >= $total) {
        echo PHP_EOL;
    }
}

function parse_duration($duration)
{
    if (empty($duration)) {
        return $duration;
    }
    if (preg_match('#^(?:(?<d>\d+)d)?(?:\s*(?<hr>\d+(\.\d+)?)(?:hr|h|\s*hours?))?(?:\s*(?<min>\d+)(?:min|m))?#', $duration, $match) && $match[0]) {
        foreach (['d', 'hr', 'min'] as $arg) {
            if (!isset($match[$arg]) || empty($match[$arg])) {
                $match[$arg] = 0;
            }
        }
        $duration = (($match['d'] * 24 + $match['hr']) * 60 + $match['min']) * 60;
    } elseif (preg_match('#^(\d+)\.(\d+):(\d+):(\d+)$#', $duration, $match)) {
        $duration = (((int) $match[1] * 24 + (int) $match[2]) * 60 + (int) $match[3]) * 60 + (int) $match[4];
    } elseif (preg_match('#^(\d+):(\d+):(\d+)$#', $duration, $match)) {
        $duration = ((int) $match[1] * 60 + (int) $match[2]) * 60 + (int) $match[3];
    } elseif (preg_match('#^(\d+):(\d+)$#', $duration, $match)) {
        $duration = ((int) $match[1] * 60 + (int) $match[2]) * 60;
    } elseif (preg_match('#^(\d+)$#', $duration, $match)) {
        $duration = (int) $match[1] * 60;
    } else {
        $duration = preg_replace('/^([0-9]+)d /', '\1 days ', $duration);
        $duration = strtotime('01.01.1970 ' . $duration . ' +0000');
    }
    return $duration;
}

function hydrate_datetime($times, $alignment = 'right')
{
    $tz = null;
    foreach ($times as &$time) {
        $time = preg_replace('/[^-:a-z0-9]*$/i', '', $time);
        $time = preg_replace('/^[^-:a-z0-9]*/i', '', $time);
        if (preg_match('/([a-z]+|[+-]\d{2}:?\d{2})$/i', $time, $match) && !preg_match('/(am|pm)$/i', $match[1])) {
            $tz = $match[1];
            $time = trim(substr($time, 0, -strlen($tz)));
        }
    }
    if ($tz) {
        $tz = trim(strtoupper($tz));
        $timezone_map = [
            'ET' => 'America/New_York',    // Eastern Time
            'CT' => 'America/Chicago',     // Central Time
            'MT' => 'America/Denver',      // Mountain Time
            'PT' => 'America/Los_Angeles', // Pacific Time
        ];
        if (isset($timezone_map[$tz])) {
            $tz = $timezone_map[$tz];
        }
        foreach ($times as &$time) {
            $time .= " $tz";
        }
    }

    $base_parts = [];
    foreach ($times as &$time) {
        $parts = explode(' ', $time);
        if (count($parts) > count($base_parts)) {
            $base_parts = $parts;
        }
    }

    foreach ($times as &$time) {
        $parts = explode(' ', $time);
        if ($alignment == 'left') {
            $parts = array_merge($parts, array_slice($base_parts, count($parts)));
        } elseif ($alignment == 'right') {
            $parts = array_merge(array_slice($base_parts, 0, count($base_parts) - count($parts)), $parts);
        }
        $time = implode(' ', $parts);
    }
    return $times;
}
