import importlib.util
import json
import os
import shutil
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from requests import ReadTimeout
from requests_oauthlib import OAuth2Session

AUTH_PATH = next(
    parent / "legacy" / "api" / "google_calendar" / "auth.py"
    for parent in Path(__file__).parents
    if (parent / "legacy" / "api" / "google_calendar" / "auth.py").is_file()
)
SPEC = importlib.util.spec_from_file_location("google_calendar_auth", AUTH_PATH)
assert SPEC
assert SPEC.loader
auth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(auth)


def test_load_credentials_converts_oauth2client_format(tmp_path):
    filename = tmp_path / "credentials"
    filename.write_text(
        json.dumps({
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "token_expiry": "2999-01-01T00:00:00Z",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "scopes": auth.SCOPES,
            "token_response": {"access_token": "access-token", "token_type": "Bearer"},
        }),
        encoding="utf-8",
    )
    filename.chmod(0o640)

    credentials = auth.load_credentials(filename)

    assert credentials.valid
    assert credentials.token == "access-token"
    assert credentials.refresh_token == "refresh-token"
    saved = json.loads(filename.read_text(encoding="utf-8"))
    assert saved["token"] == "access-token"
    assert "access_token" not in saved
    assert stat.S_IMODE(filename.stat().st_mode) == 0o640


def test_create_flow_uses_calendar_scope_and_redirect_uri():
    flow = auth.create_flow("client-id", "client-secret")

    assert flow.redirect_uri == "https://legacy.clist.by/api/google_calendar/exchange-code.php"
    assert flow.oauth2session.scope == auth.SCOPES


def test_pending_enrollment_keeps_its_state_until_restarted(tmp_path):
    directory = tmp_path / "enrollment"
    with ThreadPoolExecutor(max_workers=2) as pool:
        enrollments = [pool.submit(auth.enroll, "client-id", "client-secret", directory=directory) for _ in range(2)]
        url, repeat = (enrollment.result(timeout=5) for enrollment in enrollments)

    assert url == repeat
    path = directory / "attempt.json"
    attempt = json.loads(path.read_text())
    assert parse_qs(urlsplit(url).query)["state"] == [attempt["state"]]
    assert attempt["code_verifier"]
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o640

    restarted = auth.enroll("client-id", "client-secret", directory=directory, restart=True)
    assert parse_qs(urlsplit(restarted).query)["state"] != [attempt["state"]]
    assert json.loads(path.read_text())["code_verifier"] != attempt["code_verifier"]


def test_enroll_cleans_abandoned_files_and_replaces_expired_attempt(tmp_path, monkeypatch):
    directory = tmp_path / "enrollment"
    path = directory / "attempt.json"

    def enroll():
        return auth.enroll("client-id", "client-secret", directory=directory)

    url = enroll()
    attempt = json.loads(path.read_text())

    abandoned = [directory / ".attempt.json.python", directory / ".attempt-php"]
    for temporary in abandoned:
        temporary.write_text("partial attempt")

    monkeypatch.setattr(auth.time, "time", lambda: attempt["expires_at"] - 1)
    assert enroll() == url
    assert json.loads(path.read_text()) == attempt
    assert all(not temporary.exists() for temporary in abandoned)

    path.write_text(json.dumps({**attempt, "code": "expired-code"}))
    exchange = Mock(side_effect=AssertionError("expired code must not be exchanged"))
    monkeypatch.setattr(auth.Flow, "fetch_token", exchange)
    monkeypatch.setattr(auth.time, "time", lambda: attempt["expires_at"])
    assert enroll() != url
    exchange.assert_not_called()
    assert "code" not in json.loads(path.read_text())

    path.unlink()
    for temporary in abandoned:
        temporary.write_text("partial attempt")
    assert enroll()
    assert {entry.name for entry in directory.iterdir()} == {".operator.lock", "attempt.json"}


@pytest.mark.skipif(shutil.which("php") is None, reason="PHP CLI is needed for the enrollment callback")
def test_calendar_enrollment_callback_and_exchange(tmp_path, monkeypatch):
    directory = tmp_path / "enrollment"
    path = directory / "attempt.json"
    filename = tmp_path / "credentials"
    credentials = auth.credentials_from_info({
        "token": "previous-token",
        "refresh_token": "previous-refresh-token",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "expiry": "2999-01-01T00:00:00Z",
    })
    auth.save_credentials(credentials, filename)
    previous = filename.read_bytes()

    def enroll():
        return auth.enroll("client-id", "client-secret", directory=directory, filename=filename)

    def callback(query):
        result = subprocess.run(
            [
                "php",
                "-r",
                '$_SERVER["REQUEST_METHOD"] = "GET"; $_SERVER["QUERY_STRING"] = $argv[1]; '
                "require $argv[2]; echo http_response_code();",
                query,
                str(AUTH_PATH.with_name("exchange-code.php")),
            ],
            env={**os.environ, "GOOGLE_CALENDAR_ENROLLMENT_DIR": str(directory)},
            capture_output=True,
            check=True,
            text=True,
            timeout=5,
        )
        assert not result.stderr
        return result.stdout

    rejected = "Authorization could not be accepted.\n400"
    accepted = "Authorization received. Return to the terminal.\n200"
    assert callback("state=missing&code=unused") == rejected
    enroll()
    attempt = json.loads(path.read_text())
    attempt["expires_at"] = int(time.time())
    path.write_text(json.dumps(attempt))

    def authorization(state, code="calendar/test-code"):
        return urlencode({"state": state, "code": code})

    assert callback(authorization(attempt["state"])) == rejected
    assert json.loads(path.read_text()) == attempt
    enroll()
    attempt = json.loads(path.read_text())
    query = authorization(attempt["state"])
    assert callback(authorization("stale-state")) == rejected
    assert callback(f"{query}&error=cancelled") == rejected
    assert callback(f"{query}&code=second-code") == rejected
    assert callback(f"{query}&state%5B%5D=extra-state") == rejected
    assert json.loads(path.read_text()) == attempt

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(callback, [query, query]))
    assert sorted(responses) == sorted([accepted, rejected])
    assert callback(authorization(attempt["state"], "different-code")) == rejected
    assert json.loads(path.read_text())["code"] == "calendar/test-code"

    request = Mock(side_effect=ReadTimeout("provider details"))
    monkeypatch.setattr(OAuth2Session, "request", request)
    with pytest.raises(RuntimeError, match=r"^Google Calendar token exchange failed\."):
        enroll()
    assert not path.exists()
    assert filename.read_bytes() == previous
    assert auth.load_credentials(filename).token == credentials.token
    assert callback(query) == rejected

    url = enroll()
    attempt = json.loads(path.read_text())
    assert parse_qs(urlsplit(url).query)["code_challenge_method"] == ["S256"]
    query = authorization(attempt["state"])
    assert callback(query) == accepted
    request.reset_mock()
    request.return_value.text = (
        '{"access_token":"new-token","refresh_token":"refresh-token","token_type":"Bearer","expires_in":3600}'
    )
    exchange_started = Event()
    finish_exchange = Event()

    def exchange(**kwargs):
        exchange_started.set()
        assert finish_exchange.wait(timeout=10)
        return request.return_value

    request.side_effect = exchange

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(enroll)
        try:
            assert exchange_started.wait(timeout=5)
            second = pool.submit(enroll)
            assert callback(query) == rejected
        finally:
            finish_exchange.set()
        assert first.result(timeout=5) is None
        assert second.result(timeout=5)
    request.assert_called_once()
    assert request.call_args.kwargs["method"] == "POST"
    assert request.call_args.kwargs["url"] == auth.TOKEN_URI
    data = request.call_args.kwargs["data"]
    assert data["code"] == "calendar/test-code"
    assert data["code_verifier"] == attempt["code_verifier"]
    assert data["redirect_uri"] == auth.REDIRECT_URI
    assert auth.load_credentials(filename).token == "new-token"


def test_save_credentials_does_not_close_transferred_descriptor_twice(tmp_path, monkeypatch):
    credentials = Mock()
    credentials.to_json.return_value = '{"token": "test"}'
    close = Mock(wraps=os.close)
    monkeypatch.setattr(auth.os, "close", close)
    monkeypatch.setattr(auth.os, "replace", Mock(side_effect=OSError("replace failed")))

    with pytest.raises(OSError, match="replace failed"):
        auth.save_credentials(credentials, tmp_path / "credentials")

    close.assert_not_called()
    assert list(tmp_path.iterdir()) == []
