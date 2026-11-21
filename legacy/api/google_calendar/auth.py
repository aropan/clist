import json
import os
import tempfile
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from fcntl import LOCK_EX, flock
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from oauthlib.oauth2 import OAuth2Error
from requests import RequestException

DIR_NAME = Path(__file__).resolve().parent
CREDENTIALS_FILE = DIR_NAME / "credentials"
ENROLLMENT_DIR = Path("/sharedfiles/google-calendar-enrollment")
ENROLLMENT_TTL = 15 * 60
REDIRECT_URI = "https://legacy.clist.by/api/google_calendar/exchange-code.php"
SCOPES = ["https://www.googleapis.com/auth/calendar"]
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"


def _parse_expiry(value):
    if not value:
        return None
    expiry = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if expiry.tzinfo is not None:
        expiry = expiry.astimezone(UTC).replace(tzinfo=None)
    return expiry


def _normalize_scopes(scopes):
    if not scopes:
        return SCOPES
    if isinstance(scopes, str):
        return scopes.split()
    return scopes


def credentials_from_info(info):
    if "access_token" not in info:
        return Credentials.from_authorized_user_info(info, scopes=SCOPES)

    token_response = info.get("token_response") or {}
    return Credentials(
        token=info.get("access_token") or token_response.get("access_token"),
        refresh_token=info.get("refresh_token"),
        token_uri=info.get("token_uri") or TOKEN_URI,
        client_id=info.get("client_id"),
        client_secret=info.get("client_secret"),
        scopes=_normalize_scopes(info.get("scopes") or token_response.get("scope")),
        expiry=_parse_expiry(info.get("token_expiry")),
    )


def _write_file(filename, contents, mode):
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix=f".{filename.name}.",
        dir=filename.parent,
        delete_on_close=False,
    ) as output:
        os.fchmod(output.fileno(), mode)
        output.write(contents)
        output.write("\n")
        output.close()
        os.replace(output.name, filename)


def save_credentials(credentials, filename=CREDENTIALS_FILE):
    filename = Path(filename)
    mode = filename.stat().st_mode & 0o777 if filename.exists() else 0o600
    _write_file(filename, credentials.to_json(), mode)


def load_credentials(filename=CREDENTIALS_FILE):
    filename = Path(filename)
    info = json.loads(filename.read_text(encoding="utf-8"))
    old_format = "access_token" in info
    credentials = credentials_from_info(info)

    if credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
        save_credentials(credentials, filename)
    elif not credentials.valid:
        raise RuntimeError("Google Calendar credentials are invalid; run create-token.py")
    elif old_format:
        save_credentials(credentials, filename)

    return credentials


def create_flow(client_id, client_secret, redirect_uri=REDIRECT_URI, *, state=None, code_verifier=None):
    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": AUTH_URI,
            "token_uri": TOKEN_URI,
            "redirect_uris": [redirect_uri],
        },
    }
    return Flow.from_client_config(
        client_config, scopes=SCOPES, redirect_uri=redirect_uri, state=state, code_verifier=code_verifier
    )


@contextmanager
def _lock_enrollment(directory, group=None):
    # Lock the directory inode so PHP can atomically replace the attempt file under the same lock.
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        flock(descriptor, LOCK_EX)
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or info.st_mode & 0o007:
            raise RuntimeError("Google Calendar enrollment storage must be private and owned by the operator")
        if group is not None and (info.st_gid != group or info.st_mode & 0o7777 != 0o2770):
            os.fchown(descriptor, -1, group)
            os.fchmod(descriptor, 0o2770)
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _lock_operator(directory, group):
    directory.mkdir(mode=0o700, exist_ok=True)
    with _lock_enrollment(directory, group):
        operator_lock = os.open(directory / ".operator.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    # Serialize CLI exchanges without making callbacks wait for Google.
    try:
        flock(operator_lock, LOCK_EX)
        yield
    finally:
        os.close(operator_lock)


def enroll(client_id, client_secret, *, directory=ENROLLMENT_DIR, filename=CREDENTIALS_FILE, group=None, restart=False):
    with _lock_operator(directory, group):
        with _lock_enrollment(directory):
            # Both writers hold this lock until replacement, so any temporary files left here are abandoned.
            for entry in directory.iterdir():
                if entry.name.startswith((".attempt.json.", ".attempt-")) and entry.is_file():
                    entry.unlink(missing_ok=True)

            path = directory / "attempt.json"
            attempt = None
            if not restart:
                with suppress(FileNotFoundError):
                    attempt = json.loads(path.read_text(encoding="utf-8"))

            now = int(time.time())
            if attempt is None or now >= attempt["expires_at"]:
                flow = create_flow(client_id, client_secret)
                url, state = flow.authorization_url(access_type="offline", prompt="consent")
                attempt = {"state": state, "code_verifier": flow.code_verifier, "expires_at": now + ENROLLMENT_TTL}
                _write_file(path, json.dumps(attempt), 0o640)
                return url

            flow = create_flow(client_id, client_secret, state=attempt["state"], code_verifier=attempt["code_verifier"])
            if "code" not in attempt:
                return flow.authorization_url(access_type="offline", prompt="consent")[0]

            path.unlink()

        try:
            flow.fetch_token(code=attempt["code"], timeout=10)
            credentials = flow.credentials
        except (
            OAuth2Error,
            RequestException,
            ValueError,
            Warning,
        ):
            raise RuntimeError("Google Calendar token exchange failed. Start enrollment again.") from None
        if not credentials.valid or not credentials.refresh_token:
            raise RuntimeError("Google Calendar did not return usable offline credentials. Start enrollment again.")
        save_credentials(credentials, filename)
        return None
