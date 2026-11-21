<?php

function recordCalendarAuthorization(string $query, string $directory): int
{
    // PHP's $_GET drops duplicate scalar parameters.
    $params = [];
    foreach (explode('&', $query) as $pair) {
        [$key, $value] = array_pad(explode('=', $pair, 2), 2, '');
        $key = urldecode($key);
        if ($key === 'error' || preg_match('/\A(?:state|code|error)\[/', $key)) {
            return 400;
        }
        if ($key !== 'state' && $key !== 'code') {
            continue;
        }
        if (isset($params[$key]) || preg_match('/%(?![\da-f]{2})/i', $value)) {
            return 400;
        }
        $params[$key] = urldecode($value);
    }

    $state = $params['state'] ?? '';
    $code = $params['code'] ?? '';
    if (!preg_match('/\A[A-Za-z0-9_-]{1,128}\z/', $state) || !preg_match('/\A[!-~]{1,4096}\z/', $code)) {
        return 400;
    }

    $lock = @fopen($directory, 'r');
    if ($lock === false) {
        return 400;
    }
    try {
        if (!flock($lock, LOCK_EX)) {
            return 503;
        }
        $path = $directory . '/attempt.json';
        $contents = @file_get_contents($path);
        $attempt = $contents === false ? null : json_decode($contents, true);
        if (!is_string($attempt['state'] ?? null)
            || !is_int($attempt['expires_at'] ?? null)
            || time() >= $attempt['expires_at']
            || isset($attempt['code'])
            || !hash_equals($attempt['state'], $state)
        ) {
            return 400;
        }

        $attempt['code'] = $code;
        $contents = json_encode($attempt);
        $temporary = @tempnam($directory, '.attempt-');
        if ($temporary === false) {
            return 503;
        }
        try {
            // tempnam can fall back to the system temp directory.
            if (dirname($temporary) !== realpath($directory)) {
                return 503;
            }
            if (file_put_contents($temporary, $contents) !== strlen($contents)) {
                return 503;
            }
            if (time() >= $attempt['expires_at']) {
                return 400;
            }
            return rename($temporary, $path) ? 200 : 503;
        } finally {
            if (is_file($temporary)) {
                unlink($temporary);
            }
        }
    } finally {
        fclose($lock);
    }
}

$directory = getenv('GOOGLE_CALENDAR_ENROLLMENT_DIR', true) ?: '/sharedfiles/google-calendar-enrollment';
$status = ($_SERVER['REQUEST_METHOD'] ?? '') === 'GET'
    ? recordCalendarAuthorization($_SERVER['QUERY_STRING'] ?? '', $directory)
    : 400;
http_response_code($status);
header('Content-Type: text/plain; charset=UTF-8');
header('Cache-Control: no-store');
header('Referrer-Policy: no-referrer');
echo $status === 200 ? "Authorization received. Return to the terminal.\n" : "Authorization could not be accepted.\n";
