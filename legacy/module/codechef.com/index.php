<?php

require_once dirname(__FILE__) . '/../../config.php';

function parse_from_calendar()
{
    global $HOST, $RID, $contests;

    $authorization = get_calendar_authorization();
    if (!$authorization) {
        return;
    }

    $calendar = 'codechef.com_3ilksfmv45aqr3at9ckm95td5g@group.calendar.google.com';
    $url = 'https://www.googleapis.com/calendar/v3/calendars/' . urlencode($calendar) . '/events?timeMin=' . urlencode(date('c', time() - 24 * 60 * 60));
    $data = curlexec($url, null, ['http_header' => ["Authorization: $authorization"], 'json_output' => 1]);

    if (!isset($data['items'])) {
        print_r($data);
        return;
    }

    $regex = '#^https?://(?:[a-z0-9-]+\.)*codechef\.com/(?<key>[A-Za-z0-9_ ]+)/?$#i';
    foreach ($data['items'] as $item) {
        if ($item['status'] != 'confirmed') {
            continue;
        }

        if (!isset($item['location'])) {
            continue;
        }
        $url = $item['location'];

        $url = (!empty($url) && parse_url($url, PHP_URL_SCHEME) == '') ? "http://$url" : $url;

        if (empty($url) || $url == "http://$HOST") {
            continue;
        }

        if (!preg_match($regex, $url, $match)) {
            $url = redirect_url($url);
            $url = preg_replace('#\?.*$#', '', $url);
        }

        if (!preg_match($regex, $url, $match)) {
            continue;
        }
        $key = $match['key'];
        $url = url_merge($url, "/$key");

        $date_key = isset($item['start']['dateTime']) ? 'dateTime' : 'date';

        $contests[] = [
            'start_time' => $item['start'][$date_key],
            'end_time' => $item['end'][$date_key],
            'title' => $item['summary'],
            'url' => $url,
            'host' => $HOST,
            'rid' => $RID,
            'timezone' => 'UTC',
            'key' => $key,
        ];
    }
}

function parse_from_json()
{
    global $URL, $HOST, $RID, $contests;

    $url = parse_schema_host($URL);
    curlexec($url);
    $base_url = parse_schema_host($url);

    $times = ['present', 'future', 'past'];

    foreach ($times as $time) {
        $offset = 0;
        $limit = 20;
        do {
            $url = url_merge($base_url, "/api/list/contests/$time?sort_by=START&sorting_order=desc&offset=$offset&mode=all");
            $data = curlexec($url, null, ['json_output' => 1]);

            if (!isset($data['contests'])) {
                var_dump($data);
                trigger_error('Unusual response data', E_USER_WARNING);
                break;
            }

            foreach ($data['contests'] as $c) {
                $contests[] = [
                    'start_time' => $c['contest_start_date_iso'],
                    'end_time' => $c['contest_end_date_iso'],
                    'title' => $c['contest_name'],
                    'url' => url_merge($base_url, $c['contest_code']),
                    'host' => $HOST,
                    'rid' => $RID,
                    'timezone' => 'UTC',
                    'key' => $c['contest_code'],
                ];
            }
            $offset += $limit;
        } while (count($data['contests']) == $limit && ($time != 'past' || isset($_GET['parse_full_list'])));
    }
}

parse_from_calendar();
parse_from_json();

if ($RID === -1) {
    print_r($contests);
}
