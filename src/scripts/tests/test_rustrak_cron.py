import os
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

HELPER = Path(__file__).resolve().parents[1] / "rustrak-cron.bash"
KEY = "test-sentry-key"
DSN = f"http://{KEY}@rustrak:8080/12"
MONITOR = "test-job"


def run_cron(tmp_path, *, dsn=DSN, monitor=MONITOR, job_rc=0, curl_rc=0):
    curl = tmp_path / "curl"
    curl.write_text(
        """#!/usr/bin/env bash
request=$(cat)
printf '%s\\n%s\\n\\n' "$*" "$request" >> "$REQUEST_LOG"
if (( CURL_RC != 0 )); then
  printf 'curl failed: %s\\n' "$request"
  printf 'curl failed: %s\\n' "$request" >&2
fi
exit "$CURL_RC"
""",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    config = tmp_path / "monitoring.env"
    if dsn is not None:
        config.write_text(f"SENTRY_DSN={dsn}\n", encoding="utf-8")
    requests = tmp_path / "requests"
    logfile = tmp_path / "job.log"
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "MONITORING_CONF_FILE": str(config),
        "REQUEST_LOG": str(requests),
        "CURL_RC": str(curl_rc),
        "JOB_RC": str(job_rc),
    }
    env.pop("SENTRY_DSN", None)
    result = subprocess.run(
        [
            "bash",
            "-exc",
            """
source "$1"
rustrak_load_monitoring_conf
rc=0
rustrak_run "$2" "$3" bash -c 'echo "job output"; exit "$JOB_RC"' || rc=$?
exit "$rc"
""",
            "bash",
            str(HELPER),
            monitor,
            str(logfile),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    checkins = requests.read_text(encoding="utf-8").rstrip().split("\n\n") if requests.exists() else []
    return result, logfile.read_text(encoding="utf-8"), checkins


@pytest.mark.parametrize(("job_rc", "final_status"), [(0, "ok"), (42, "error")])
def test_monitored_run(tmp_path, job_rc, final_status):
    result, log, checkins = run_cron(tmp_path, job_rc=job_rc)

    assert result.returncode == job_rc
    assert "job output" in log
    assert (f"FAILED rc={job_rc}:" in log) == (job_rc != 0)
    assert len(checkins) == 2
    parameters = []
    for checkin in checkins:
        arguments, url_line, header = checkin.splitlines()
        assert KEY not in arguments
        assert url_line.startswith('url = "')
        assert url_line.endswith('"')
        assert KEY not in url_line
        assert header == f'header = "X-Sentry-Auth: Sentry sentry_version=7, sentry_key={KEY}"'
        url = urlsplit(url_line.removeprefix('url = "').removesuffix('"'))
        assert (url.scheme, url.netloc, url.path) == ("http", "rustrak:8080", f"/api/12/cron/{MONITOR}/")
        parameters.append(parse_qs(url.query))

    check_in_id = parameters[0]["check_in_id"]
    assert len(check_in_id) == 1
    assert UUID(check_in_id[0]).version == 4
    assert parameters == [
        {"check_in_id": check_in_id, "environment": ["cron"], "status": [status]}
        for status in ("in_progress", final_status)
    ]


@pytest.mark.parametrize(("dsn", "monitor"), [("", MONITOR), (None, MONITOR), (DSN, "")])
def test_unconfigured_or_unmonitored_job(tmp_path, dsn, monitor):
    result, log, checkins = run_cron(tmp_path, dsn=dsn, monitor=monitor)

    assert result.returncode == 0
    assert "job output" in log
    assert checkins == []


@pytest.mark.parametrize("job_rc", [0, 17])
def test_curl_failure_is_silent_and_preserves_exit_code(tmp_path, job_rc):
    result, log, checkins = run_cron(tmp_path, job_rc=job_rc, curl_rc=22)

    assert result.returncode == job_rc
    assert len(checkins) == 2
    for output in (result.stdout, result.stderr, log):
        assert "curl failed" not in output
        assert KEY not in output
        assert DSN not in output
