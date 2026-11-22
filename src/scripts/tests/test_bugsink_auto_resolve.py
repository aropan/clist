import importlib.util
import io
from datetime import UTC, datetime
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "config/maintenance/clist-bugsink/auto_resolve.py"
SPEC = importlib.util.spec_from_file_location("bugsink_auto_resolve", SCRIPT)
assert SPEC
assert SPEC.loader
auto_resolve = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(auto_resolve)


NOW = datetime(2026, 11, 17, tzinfo=UTC)


@pytest.fixture
def api():
    issue = {
        "id": "sample",
        "project": 1,
        "is_resolved": False,
        "is_resolved_unconditionally": False,
        "is_muted": False,
        "last_seen": "2026-08-01T00:00:00Z",
    }
    client = Mock(spec=auto_resolve.ApiClient)
    client.get_project.return_value = {"slug": "clist"}
    client.iter_issues.side_effect = lambda project: iter([issue.copy()])
    client.resolve_if_stale.return_value = {**issue, "is_resolved": True, "is_resolved_unconditionally": True}
    return client, issue


@pytest.mark.parametrize("dry_run", [False, True])
def test_resolve_inactive_issue(api, dry_run):
    client, _ = api
    summary = auto_resolve.resolve_stale(client, 1, 2, dry_run=dry_run, now=NOW)
    assert summary["candidates"] == 1
    assert summary["resolved"] == int(not dry_run)
    if dry_run:
        client.resolve_if_stale.assert_not_called()
    else:
        client.resolve_if_stale.assert_called_once_with("sample", 1, datetime(2026, 9, 17, tzinfo=UTC))


def test_issue_that_recurred_before_resolve_is_skipped(api):
    client, _ = api
    client.resolve_if_stale.return_value = {"skipped": True}
    summary = auto_resolve.resolve_stale(client, 1, 2, now=NOW)
    assert summary["skipped"] == 1
    assert summary["resolved"] == 0


@pytest.mark.parametrize(
    "failure",
    [b"{", b'"\xd0', IncompleteRead(b"{", 10), ConnectionResetError("connection reset")],
    ids=["truncated-json", "truncated-unicode", "incomplete-read", "connection-reset"],
)
def test_interrupted_response_fails_run_without_compensating_actions(api, failure):
    client, issue = api
    transport = auto_resolve.ApiClient("http://bugsink:8000", "https://bugsink.clist.by", "test-token")

    def committed_response(request, timeout):
        assert request.method == "POST"
        url = urlsplit(request.full_url)
        assert url.path == "/clist/issues/sample/resolve-if-stale/"
        assert parse_qs(url.query) == {"project": ["1"], "cutoff": ["2026-09-17T00:00:00+00:00"]}
        issue.update(last_seen=NOW.isoformat(), is_resolved=True, is_resolved_unconditionally=True)
        if isinstance(failure, bytes):
            return io.BytesIO(failure)
        response = MagicMock()
        response.__enter__.return_value.read.side_effect = failure
        return response

    transport.opener.open = Mock(side_effect=committed_response)
    client.resolve_if_stale.side_effect = transport.resolve_if_stale
    with pytest.raises(auto_resolve.ApiError, match="API unavailable or invalid JSON"):
        auto_resolve.resolve_stale(client, 1, 2, now=NOW)
    transport.opener.open.assert_called_once()
    assert issue["is_resolved"]
    assert auto_resolve.resolve_stale(client, 1, 2, now=NOW)["candidates"] == 0


def test_read_token_from_secret_file(tmp_path):
    secret = tmp_path / "bugsink_api"
    secret.write_text('BUGSINK_API_TOKEN="test-token"\n')
    assert auto_resolve.read_token(secret) == "test-token"
