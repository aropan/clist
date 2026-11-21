<?php

require_once dirname(__FILE__) . '/../../config.php';

$url = 'https://usaco.org/?page=training';
$curl_params = ['with_curl' => true, 'https_only' => true, 'curl_args_file' => '/sharedfiles/resource/usaco/curl.args'];
$page = curlexec($url, null, $curl_params);
if ($page === false || response_code() !== 200) {
    return;
}

$results = [];
preg_match_all('#<a[^>]*href="(?<url>[^"]*result[^"]*)"[^>]*>[^<]*(?<name>[0-9]{4}[^<]*Results)</a>#', $page, $matches, PREG_SET_ORDER);
foreach ($matches as $match) {
    $k = implode(' ', array_slice(explode(' ', $match['name']), 0, 3));
    $results[strtolower($k)] = url_merge($url, $match['url']);
}
preg_match_all('#<p>[^<]*(?<name>[0-9]{4}[^<]*)<a[^>]*href="(?<url>[^"]*result[^"]*)"[^>]*>here</a>#', $page, $matches, PREG_SET_ORDER);
foreach ($matches as $match) {
    $k = implode(' ', array_slice(explode(' ', $match['name']), 0, 3));
    $results[strtolower($k)] = url_merge($url, $match['url']);
}

$schedule_url = preg_replace('#^https?://(?:www\.)?usaco\.org(?=[/?]|$)#i', 'https://usaco.org', $URL);
$page = curlexec($schedule_url, null, $curl_params);

if ($page === false || response_code() !== 200 || !preg_match('#>\s*(\d{4})-(\d{4})[^<]*Schedule#', $page, $match)) {
    return;
}
list(, $start_year, $end_year) = $match;

preg_match_all("#(?<start_time>[^\s]+\s\d+)-(?<end_time>(?:[^\s]+\s)?\d+):(?<title>[^<]*)#", $page, $matches, PREG_SET_ORDER);

foreach ($matches as $match) {
    $title = trim($match['title']);
    if (preg_match('#\bioi\b|\btraining\b.*\bcamp\b#i', $title)) {
        continue;
    }

    $date = strtotime("{$match['start_time']}, $start_year");
    $month = date('n', $date);
    $year = $month >= 9 ? $start_year : $end_year;

    if (strpos($match['end_time'], ' ') === false) {
        list($month, ) = explode(' ', $match['start_time']);
        $match['end_time'] = $month . ' ' . $match['end_time'];
    }

    $start_time = "{$match['start_time']}, $year";
    $end_time = date('M j, Y', strtotime("{$match['end_time']}, $year") + 24 * 60 * 60);
    $key = slugify($title . ' ' . $year);

    $c = [
        'start_time' => $start_time,
        'end_time' => $end_time,
        'duration_in_secs' => 4 * 60 * 60,
        'title' => $title,
        'host' => $HOST,
        'url' => $schedule_url,
        'timezone' => $TIMEZONE,
        'key' => $key,
        'rid' => $RID,
    ];

    $keys = [
        date('Y F', strtotime($start_time)) . ' Contest',
        date('Y', strtotime($start_time)) . ' ' . $title,
    ];
    foreach ($keys as $k) {
        $k = strtolower($k);
        if (isset($results[$k])) {
            $c['standings_url'] = $results[$k];
            unset($results[$k]);
            break;
        }
    }

    $contests[] = $c;
}

if ($RID == -1) {
    print_r($contests);
}
