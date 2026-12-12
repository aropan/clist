<?php

require_once dirname(__FILE__) . '/../../config.php';

global $URL, $RID, $HOST, $TIMEZONE, $contests;

$first_year = season_year();
foreach ([$first_year, $first_year + 1] as $season) {
    $schedule_url = str_replace(date('Y'), $season, $URL);
    $page = curlexec($schedule_url);
    if (
        !$page || response_code() !== 200
        || !preg_match('#<h2\b[^>]*>\s*Schedule Timeline\s*</h2>\s*<ul\b[^>]*>(.*?)</ul>#is', $page, $timeline)
    ) {
        continue;
    }

    preg_match_all('#<li\b[^>]*>(.*?)</li>#is', $timeline[1], $items);
    foreach ($items[1] as $item) {
        if (!preg_match('#<p\b[^>]*>([^<]+)</p>#i', $item, $label)) {
            continue;
        }
        $title = trim(html_decode($label[1]));
        if (!preg_match(
            '#>\s*(?<start>[A-Z][a-z]+ \d{1,2})(?:\s*[-–—]\s*(?<end>[A-Z][a-z]+ \d{1,2}))?,\s+(?<year>20\d{2})\s*<#u',
            $item,
            $date,
        )) {
            continue;
        }
        $day = DateTimeImmutable::createFromFormat('!F j, Y', $date['start'] . ', ' . $date['year']);
        if (!$day || DateTimeImmutable::getLastErrors()) {
            continue;
        }

        // https://www.usiot.net/rules gives the contest durations separately from the event dates.
        $contest = [
            'url' => $schedule_url,
            'host' => $HOST,
            'rid' => $RID,
        ];
        if (preg_match('#^Preliminary Round (\d+)$#i', $title, $round)) {
            $contest += [
                'start_time' => $day->setTime(7, 30)->format('Y-m-d H:i:s'),
                'end_time' => $day->modify('+1 day')->setTime(23, 0)->format('Y-m-d H:i:s'),
                'duration_in_secs' => 3 * 60 * 60,
                'title' => 'USIOT ' . $title,
                'key' => $season . '-round-' . $round[1],
                'timezone' => $TIMEZONE,
            ];
        } elseif ($title === 'National Finals') {
            $contest += [
                'start_time' => $day->format('Y-m-d H:i:s'),
                'duration' => '00:00',
                'title' => 'USIOT National Finals',
                'key' => $season . '-national-finals',
                'timezone' => 'America/Los_Angeles',
            ];
        } elseif ($title === 'IIOT International Finals' && $date['end']) {
            $end = DateTimeImmutable::createFromFormat('!F j, Y', $date['end'] . ', ' . $date['year']);
            if (!$end || DateTimeImmutable::getLastErrors() || $end < $day) {
                continue;
            }
            $contest += [
                'start_time' => $day->format('Y-m-d H:i:s'),
                'end_time' => $end->setTime(23, 59, 59)->format('Y-m-d H:i:s'),
                'duration_in_secs' => 4 * 60 * 60,
                'title' => "IIOT $season International Finals",
                'key' => $season . '-iiot-international-finals',
                'timezone' => 'Europe/Sofia',
            ];
        } else {
            continue;
        }
        $contests[] = $contest;
    }
}
