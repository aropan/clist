<?php

require_once dirname(__FILE__) . '/../../config.php';
require_once dirname(__FILE__) . '/secret.php';

$reply_params = ['credential_origin' => 'https://challenges.reply.com'];
$reply_json_params = $reply_params + ['json_output' => true];
$session_url = 'https://challenges.reply.com/tamtamy/api/user-in-session.json';
$url = $session_url;
$session = curlexec($url, null, $reply_json_params);
if ($session === false) {
    return;
}
if (is_string($session) && str_ends_with(rtrim($session), 'null')) {
    $url = 'https://challenges.reply.com/tamtamy/user/signIn.action';
    $data = [
        'username' => $CHALLENGE_REPLY_EMAIL,
        'password' => $CHALLENGE_REPLY_PASSWORD,
        'remember' => 'on',
        'pageSourceType' => 'MODAL',
    ];
    $data = curlexec($url, $data, $reply_json_params);
    if (!is_string($data['message'] ?? null) || stripos($data['message'], 'success') === false) {
        trigger_error('Reply sign-in failed', E_USER_WARNING);
        return;
    }
    $url = $session_url;
    $session = curlexec($url, null, $reply_json_params);
    if ($session === false) {
        return;
    }
}
unset($CHALLENGE_REPLY_EMAIL);
unset($CHALLENGE_REPLY_PASSWORD);

$keys = [];
if (isset($session['roles'])) {
    foreach ($session['roles'] as $role) {
        $category = slugify($role['challengeCategory']);
        $category = rtrim($category, '-standard');
        $keys[$category] = $role['challengeId'];
    }
}

$page = curlexec($URL, null, $reply_params);
if ($page === false) {
    return;
}
preg_match_all('#<a[^>]*href="(?P<url>[^"]*/challenges/[^"]*/home/?)"[^>]*>#', $page, $matches);
$challenges_urls = array_unique($matches['url']);
$reply_contests = [];
foreach ($challenges_urls as $url) {
    $url = url_merge($URL, $url);
    $page = curlexec($url, null, $reply_params);
    if ($page === false) {
        return;
    }

    if (!preg_match('#/challenges/(?P<category>[^/]*)/#', $url, $match)) {
        continue;
    }
    $category = $match['category'];
    $category = slugify($category);
    $category = rtrim($category, '-standard');

    if (!preg_match('#<[^>]*class="[^"]*infobox[^"]*"[^>]*>Info(?:\s*<[^>]*>)*(?P<date>[^<]*)(?:\s*<[^>]*>)*(?P<time>[^<]*)#', $page, $match)) {
        continue;
    }

    $date = $match['date'];
    $time = $match['time'];

    if (!preg_match('#(?P<year>[0-9]{4})#', $date, $match)) {
        continue;
    }
    $year = $match['year'];

    if (!preg_match_all('#[0-9]+:[0-9]+#', $time)) {
        continue;
    }

    $times = preg_split('#[^0-9]*[–-][^0-9]*#', $time);
    if (count($times) == 1) {
        $start_time = $date . ' ' . $time;
        $end_time = $date . ' ' . $time;
    } else {
        list($start_time, $end_time) = $times;
        $start_time = explode(' ', trim($start_time));
        $end_time = explode(' ', trim($end_time));
        if (count($start_time) < count($end_time)) {
            $start_time = array_merge($start_time, array_slice($end_time, count($start_time)));
        }
        $start_time = $date . ' ' . implode(' ', $start_time);
        $end_time = $date . ' ' . implode(' ', $end_time);
    }

    preg_match('#<title[^>]*>(?P<title>[^\|<]*)#', $page, $match);
    $title = trim($match['title']);

    $old_key = null;
    $key = $title . ' ' . $year;
    if (isset($keys[$category])) {
        $old_key = $key;
        $key = $keys[$category];
    }

    $reply_contests[] = [
        'start_time' => $start_time,
        'end_time' => $end_time,
        'title' => $title,
        'url' => $url,
        'old_key' => $old_key,
        'key' => $key,
        'host' => $HOST,
        'rid' => $RID,
        'timezone' => $TIMEZONE,
    ];
}
array_push($contests, ...$reply_contests);
