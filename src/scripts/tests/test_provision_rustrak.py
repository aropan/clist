import io
import json
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from scripts import provision_rustrak

TOKEN = "fake-rustrak-api-token"
BOT_TOKEN = "123456:fake-telegram-bot-token"
CHAT_ID = "-100123456789"
PROJECTS = "/api/projects"
MONITORS = "/api/projects/1/monitors"
RETENTION = "/api/storage/retention"
INTEGRATIONS = "/api/integrations"
RULES = "/api/projects/1/alert-rules"


class FakeRustrak:
    def __init__(self):
        self.projects = []
        self.monitors = {}
        self.integrations = {}
        self.rules = {}
        self.retention = {}
        self.writes = []

    def open(self, request, timeout):
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        assert timeout > 0
        url = urlsplit(request.full_url)
        method = request.get_method()
        path = url.path
        if method == "GET":
            return self.get(path, parse_qs(url.query))

        payload = json.loads(request.data)
        self.writes.append((method, path))
        if path == PROJECTS:
            assert method == "POST"
            project = {"id": len(self.projects) + 1, **payload}
            self.projects.append(project)
            return self.response(project)
        if path == RETENTION:
            assert method == "PUT"
            self.retention = payload
            return self.response({"settings": self.retention})
        if method == "POST":
            items = self.collection(path)
            identifier = payload["slug"] if path == MONITORS else str(len(items) + 1)
            items[identifier] = {"id": identifier, "is_enabled": True, **payload}
            return self.response(items[identifier])
        assert method == "PUT"
        collection, identifier = path.rsplit("/", 1)
        item = self.collection(collection)[identifier]
        item.update(payload)
        return self.response(item)

    def get(self, path, query):
        if path == PROJECTS:
            page = int(query["page"][0])
            return self.response({"items": self.projects[page - 1 : page], "total_pages": len(self.projects)})
        if path == RETENTION:
            return self.response({"settings": self.retention})
        return self.response(list(self.collection(path).values()))

    def collection(self, path):
        return {MONITORS: self.monitors, INTEGRATIONS: self.integrations, RULES: self.rules}[path]

    @staticmethod
    def response(value):
        return io.BytesIO(json.dumps(value).encode())


@pytest.fixture
def server(monkeypatch):
    for name in provision_rustrak.ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RUSTRAK_API_TOKEN", TOKEN)
    server = FakeRustrak()
    monkeypatch.setattr(provision_rustrak, "urlopen", server.open)
    return server


def set_telegram_env(monkeypatch):
    monkeypatch.setenv("RUSTRAK_TELEGRAM_BOT_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("RUSTRAK_TELEGRAM_CHAT_ID", CHAT_ID)


def test_provisions_project_monitors_retention_and_telegram(server, monkeypatch, capsys):
    monkeypatch.delenv("RUSTRAK_API_TOKEN")
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            f"RUSTRAK_API_TOKEN='{TOKEN}' # from the dashboard\n"
            f"RUSTRAK_TELEGRAM_BOT_TOKEN={BOT_TOKEN}\n"
            f'RUSTRAK_TELEGRAM_CHAT_ID="{CHAT_ID}"\n'
            "UNRELATED_PASSWORD='value ignored by the provisioner'\n"
        ),
    )

    assert provision_rustrak.main(["--env-file", "-", "--api-url", "https://rustrak.example.test"]) == 0

    assert server.projects == [{"id": 1, "slug": "clist", "name": "CLIST", "platform": "python-django"}]
    assert len(server.monitors) == 13
    assert all(monitor["name"] != slug for slug, monitor in server.monitors.items())
    assert all(monitor["config"]["timezone"] == "UTC" for monitor in server.monitors.values())
    assert server.monitors["set-account-rank"]["config"] == {
        "schedule": {"type": "crontab", "value": "*/15 * * * *"},
        "timezone": "UTC",
        "checkin_margin": 100,
        "max_runtime": 100,
        "failure_issue_threshold": 1,
        "recovery_threshold": 1,
    }
    assert server.retention == {
        "defaults": {"events_days": 90, "logs_days": 30, "transactions_days": 30},
        "overrides": [],
        "frequency": "daily",
        "hour": 3,
        "weekday": 0,
    }
    assert len(server.integrations) == 1
    integration = server.integrations["1"]
    assert integration["name"] == "Telegram"
    assert integration["provider_type"] == "custom_webhook"
    assert integration["credentials"]["url"] == f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    message = json.loads(integration["credentials"]["template"])
    assert message["chat_id"] == CHAT_ID
    assert "{{ issue_url }}" in message["text"]
    assert {rule["name"]: rule["alert_type"] for rule in server.rules.values()} == {
        "Cron failure": "new_issue",
        "Cron regression": "regression",
    }
    for rule in server.rules.values():
        assert rule["conditions"] == {"environments": ["cron"]}
        assert rule["cooldown_minutes"] == 0
        assert rule["channels"] == [{"integration_id": 1, "routing_override": {}}]
    captured = capsys.readouterr()
    assert TOKEN not in captured.out + captured.err
    assert BOT_TOKEN not in captured.out + captured.err


def test_matching_configuration_is_left_alone(server, monkeypatch):
    set_telegram_env(monkeypatch)
    assert provision_rustrak.main([]) == 0
    # Rustrak may return the project on a later page.
    server.projects.insert(0, {"id": 2, "slug": "other"})
    server.writes.clear()

    assert provision_rustrak.main([]) == 0

    assert server.writes == []


def test_legacy_telegram_names_are_renamed_in_place(server, monkeypatch):
    set_telegram_env(monkeypatch)
    assert provision_rustrak.main([]) == 0
    integration = server.integrations["1"]
    integration["name"] = "Telegram (CLIST Crons)"
    credentials = integration["credentials"]
    credentials["headers"] = {"X-Environment": "cron"}
    credentials["template"] = json.dumps(json.loads(credentials["template"]), indent=2)
    for rule in server.rules.values():
        rule["name"] += " (Telegram)"
    channels = {rule_id: rule["channels"] for rule_id, rule in server.rules.items()}
    server.writes.clear()

    assert provision_rustrak.main([]) == 0

    assert server.writes == [
        ("PUT", f"{INTEGRATIONS}/1"),
        ("PUT", f"{RULES}/1"),
        ("PUT", f"{RULES}/2"),
    ]
    assert integration["name"] == "Telegram"
    assert integration["credentials"] is credentials
    assert {rule["name"] for rule in server.rules.values()} == {"Cron failure", "Cron regression"}
    assert all(server.rules[rule_id]["channels"] is links for rule_id, links in channels.items())


def test_conflicting_telegram_names_require_disambiguation(server, monkeypatch, capsys):
    set_telegram_env(monkeypatch)
    assert provision_rustrak.main([]) == 0
    server.integrations["2"] = {**server.integrations["1"], "id": "2", "name": "Telegram (CLIST Crons)"}
    server.writes.clear()

    assert provision_rustrak.main([]) == 1

    assert server.writes == []
    assert "Multiple Rustrak entries match 'Telegram'" in capsys.readouterr().err


def test_drift_is_updated_in_place(server, monkeypatch):
    set_telegram_env(monkeypatch)
    assert provision_rustrak.main([]) == 0
    monitor = server.monitors["list-update"]
    monitor["name"] = "list-update"
    config = monitor["config"]
    monitor["environments"] = [{"environment": "cron", "status": "ok"}]
    server.monitors["parsing-statistics"]["config"]["max_runtime"] = 1
    server.retention["defaults"]["events_days"] = 7
    credentials = server.integrations["1"]["credentials"]
    credentials["url"] = "https://example.test/old"
    credentials["headers"] = {"X-Environment": "cron"}
    server.rules["1"]["conditions"] = {"environments": ["production"]}
    server.rules["2"]["is_enabled"] = False
    server.writes.clear()

    assert provision_rustrak.main([]) == 0

    assert server.writes == [
        ("PUT", f"{MONITORS}/parsing-statistics"),
        ("PUT", f"{MONITORS}/list-update"),
        ("PUT", RETENTION),
        ("PUT", f"{INTEGRATIONS}/1"),
        ("PUT", f"{RULES}/1"),
        ("PUT", f"{RULES}/2"),
    ]
    assert monitor["name"] == "Update legacy contest schedule"
    assert monitor["config"] is config
    assert server.monitors["parsing-statistics"]["config"]["max_runtime"] == 15
    assert monitor["environments"] == [{"environment": "cron", "status": "ok"}]
    assert server.integrations["1"]["credentials"]["headers"] == {"X-Environment": "cron"}
    assert server.rules["1"]["conditions"] == {"environments": ["cron"]}
    assert server.rules["2"]["is_enabled"] is True


@pytest.mark.parametrize("missing", ["RUSTRAK_TELEGRAM_BOT_TOKEN", "RUSTRAK_TELEGRAM_CHAT_ID"])
def test_skips_telegram_when_credentials_are_incomplete(server, monkeypatch, missing):
    set_telegram_env(monkeypatch)
    monkeypatch.delenv(missing)
    monkeypatch.setenv("RUSTRAK_RETENTION_EVENTS_DAYS", "60")

    assert provision_rustrak.main([]) == 0

    assert len(server.monitors) == 13
    assert server.retention["defaults"]["events_days"] == 60
    assert server.integrations == {}
    assert server.rules == {}


def test_api_error_never_prints_credentials(server, monkeypatch, capsys):
    set_telegram_env(monkeypatch)
    error_body = f"{TOKEN} https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    def reject_integration(request, timeout):
        if request.get_method() == "POST" and urlsplit(request.full_url).path == INTEGRATIONS:
            raise HTTPError(request.full_url, 400, error_body, {}, io.BytesIO(error_body.encode()))
        return server.open(request, timeout)

    monkeypatch.setattr(provision_rustrak, "urlopen", reject_integration)
    assert provision_rustrak.main([]) == 1

    captured = capsys.readouterr()
    assert "POST /api/integrations failed (HTTP 400)" in captured.err
    assert TOKEN not in captured.out + captured.err
    assert BOT_TOKEN not in captured.out + captured.err


def test_requires_api_token(server, monkeypatch, capsys):
    monkeypatch.delenv("RUSTRAK_API_TOKEN")

    assert provision_rustrak.main([]) == 1

    assert "Set RUSTRAK_API_TOKEN" in capsys.readouterr().err
    assert server.writes == []
