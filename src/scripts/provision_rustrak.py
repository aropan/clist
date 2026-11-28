"""Provision the CLIST project, cron monitors, and retention in Rustrak."""

import argparse
import json
import os
import shlex
import sys
from contextlib import suppress
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

PROJECT = {"slug": "clist", "name": "CLIST", "platform": "python-django"}
TELEGRAM_INTEGRATION = "Telegram"
TELEGRAM_RULES = {
    "Cron failure": "new_issue",
    "Cron regression": "regression",
}
ENV_NAMES = (
    "RUSTRAK_API_TOKEN",
    "RUSTRAK_RETENTION_EVENTS_DAYS",
    "RUSTRAK_TELEGRAM_BOT_TOKEN",
    "RUSTRAK_TELEGRAM_CHAT_ID",
)

# MONITOR_NAME -> (display name, UTC crontab schedule, grace in minutes).
# Grace covers normal overruns and runs skipped by flock.
MONITORS = {
    "parsing-statistics": ("Parse contest standings", "* * * * *", 15),
    "creating-notifications": ("Queue due notifications", "* * * * *", 10),
    "sending-notifications": ("Send queued notifications", "* * * * *", 10),
    "parsing-accounts": ("Refresh account profiles", "*/3 * * * *", 20),
    "check-schedule-parsing": ("Check schedule parsers", "*/15 * * * *", 20),
    "set-account-rank": ("Recalculate account ranks", "*/15 * * * *", 100),
    "set-country-fields": ("Backfill account countries", "*/20 * * * *", 25),
    "calendar-update": ("Sync Google Calendar events", "20,35,55 * * * *", 35),
    "calendar-public-access": ("Ensure public calendar access", "10 4 * * *", 120),
    "resource-activity": ("Update resource activity scores", "30 3 * * *", 120),
    "parse-archive-problems": ("Import archive problems", "30 * * * *", 40),
    "update-auto-rating": ("Update automatic ratings", "15 * * * *", 40),
    "list-update": ("Update legacy contest schedule", "7,25,42 * * * *", 30),
}


class ProvisionError(Exception):
    """An error whose message is safe to show to the operator."""


class RustrakAPI:
    def __init__(self, base_url, token):
        url = urlsplit(base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
        ):
            raise ProvisionError("--api-url must be an HTTP(S) base URL without credentials, a query, or a fragment.")
        self.base_url = base_url.rstrip("/")
        self.token = token

    def __call__(self, method, path, payload=None):
        request = Request(
            self.base_url + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method=method,
        )
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with urlopen(request, timeout=10) as response:
                return json.load(response)
        except HTTPError as error:
            # The response body can contain a DSN or webhook credentials.
            error.close()
            raise ProvisionError(f"{method} {path} failed (HTTP {error.code}).") from None
        except URLError, OSError, HTTPException, ValueError:
            raise ProvisionError(f"{method} {path} failed to return a JSON response.") from None


def read_env(lines):
    values = {}
    for line in lines:
        name, separator, raw_value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if not separator or name not in ENV_NAMES:
            continue
        try:
            words = shlex.split(raw_value, comments=True)
        except ValueError:
            raise ProvisionError(f"Invalid {name} in --env-file.") from None
        if len(words) > 1:
            raise ProvisionError(f"Invalid {name} in --env-file.")
        values[name] = words[0] if words else ""
    return values


def load_settings(env_file):
    try:
        if env_file == "-":
            values = read_env(sys.stdin)
        elif env_file:
            with Path(env_file).open(encoding="utf-8") as stream:
                values = read_env(stream)
        else:
            values = {}
    except OSError, UnicodeError:
        raise ProvisionError("Could not read --env-file.") from None
    return {name: os.environ.get(name, values.get(name, "")).strip() for name in ENV_NAMES}


def ensure_project(api):
    page = 1
    while True:
        projects = api("GET", f"/api/projects?page={page}")
        for project in projects["items"]:
            if project["slug"] == PROJECT["slug"]:
                return int(project["id"])
        if page >= projects["total_pages"]:
            break
        page += 1
    return int(api("POST", "/api/projects", PROJECT)["id"])


def changed_fields(current, desired):
    return {key: value for key, value in desired.items() if current.get(key) != value}


def find_named(records, name, previous_name):
    matches = [record for record in records if record["name"] in {name, previous_name}]
    if len(matches) > 1:
        raise ProvisionError(f"Multiple Rustrak entries match {name!r}.")
    return matches[0] if matches else None


def reconcile_monitors(api, project_path):
    path = f"{project_path}/monitors"
    existing = {monitor["slug"]: monitor for monitor in api("GET", path)}
    for slug, (name, schedule, grace) in MONITORS.items():
        desired = {
            "name": name,
            "config": {
                "schedule": {"type": "crontab", "value": schedule},
                "timezone": "UTC",
                "checkin_margin": grace,
                "max_runtime": grace,
                "failure_issue_threshold": 1,
                "recovery_threshold": 1,
            },
        }
        monitor = existing.get(slug)
        if monitor is None:
            api("POST", path, {**desired, "slug": slug})
            continue
        changes = changed_fields(monitor, desired)
        if changes:
            api("PUT", f"{path}/{slug}", changes)


def reconcile_retention(api, events_days):
    path = "/api/storage/retention"
    desired = {
        "defaults": {"events_days": events_days, "transactions_days": 30, "logs_days": 30},
        "overrides": [],
        "frequency": "daily",
        "hour": 3,
        "weekday": 0,
    }
    if api("GET", path)["settings"] != desired:
        api("PUT", path, desired)


def reconcile_telegram_integration(api, bot_token, chat_id):
    path = "/api/integrations"
    desired = {
        "name": TELEGRAM_INTEGRATION,
        "is_enabled": True,
        "credentials": {
            "url": f"https://api.telegram.org/bot{quote(bot_token, safe=':')}/sendMessage",
            "template": json.dumps({
                "chat_id": chat_id,
                "text": (
                    "[{{ project.slug }}] {{ alert_type }}: {{ issue.title }} ({{ issue.short_id }})\n{{ issue_url }}"
                ),
            }),
        },
    }
    integration = find_named(api("GET", path), TELEGRAM_INTEGRATION, "Telegram (CLIST Crons)")
    if integration is None:
        return int(api("POST", path, {**desired, "provider_type": "custom_webhook"})["id"])
    if integration["provider_type"] != "custom_webhook":
        raise ProvisionError("The Telegram integration name is already used by a different provider.")
    integration_id = int(integration["id"])
    current_credentials = integration["credentials"]
    current_template = current_credentials.get("template")
    if isinstance(current_template, str):
        with suppress(json.JSONDecodeError):
            if json.loads(current_template) == json.loads(desired["credentials"]["template"]):
                desired["credentials"]["template"] = current_template
    desired["credentials"] = current_credentials | desired["credentials"]
    changes = changed_fields(integration, desired)
    if changes:
        api("PUT", f"{path}/{integration_id}", changes)
    return integration_id


def reconcile_telegram_rules(api, project_path, integration_id):
    path = f"{project_path}/alert-rules"
    existing = api("GET", path)
    for name, alert_type in TELEGRAM_RULES.items():
        desired = {
            "name": name,
            "alert_type": alert_type,
            "conditions": {"environments": ["cron"]},
            "cooldown_minutes": 0,
            "channels": [{"integration_id": integration_id, "routing_override": {}}],
        }
        rule = find_named(existing, name, f"{name} (Telegram)")
        if rule is None:
            api("POST", path, desired)
            continue
        desired["is_enabled"] = True
        changes = changed_fields(rule, desired)
        if changes:
            rule_id = int(rule["id"])
            api("PUT", f"{path}/{rule_id}", changes)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", help="Read provisioning settings from a file, or use - for stdin.")
    parser.add_argument("--api-url", default="http://rustrak:8080", help="Rustrak base URL (default: %(default)s).")
    args = parser.parse_args(argv)

    try:
        settings = load_settings(args.env_file)
        token = settings["RUSTRAK_API_TOKEN"]
        if not token:
            raise ProvisionError("Set RUSTRAK_API_TOKEN to an API token created in Rustrak.")
        try:
            events_days = int(settings["RUSTRAK_RETENTION_EVENTS_DAYS"] or "90")
        except ValueError:
            events_days = 0
        if not 1 <= events_days <= 36_500:
            raise ProvisionError("RUSTRAK_RETENTION_EVENTS_DAYS must be an integer between 1 and 36500.")

        api = RustrakAPI(args.api_url, token)
        project_path = f"/api/projects/{ensure_project(api)}"
        reconcile_monitors(api, project_path)
        reconcile_retention(api, events_days)
        bot_token = settings["RUSTRAK_TELEGRAM_BOT_TOKEN"]
        chat_id = settings["RUSTRAK_TELEGRAM_CHAT_ID"]
        if bot_token and chat_id:
            integration_id = reconcile_telegram_integration(api, bot_token, chat_id)
            reconcile_telegram_rules(api, project_path, integration_id)
        else:
            print("Telegram credentials are incomplete. Skipping Telegram alert setup.")
    except ProvisionError as error:
        print(error, file=sys.stderr)
        return 1
    except KeyError, TypeError, ValueError, AttributeError:
        print("Invalid API URL or unexpected response from Rustrak.", file=sys.stderr)
        return 1

    print(f"Project clist has {len(MONITORS)} cron monitors and {events_days}-day event retention.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
