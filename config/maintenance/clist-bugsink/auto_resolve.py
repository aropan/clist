"""Resolve inactive CLIST issues through Bugsink's API."""

import argparse
import calendar
import datetime as dt
import http.client
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

UTC = dt.UTC
ISSUES_PATH = "/api/canonical/0/issues/"
LOGGER = logging.getLogger("bugsink.auto_resolve")
API_ERRORS = (OSError, http.client.HTTPException, ValueError)


class ApiError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ApiClient:
    def __init__(self, api_url, public_url, token):
        self.api_url = api_url.rstrip("/")
        public = urllib.parse.urlsplit(public_url)
        if public.scheme not in {"http", "https"} or not public.netloc:
            raise ValueError("BASE_URL must be an HTTP(S) URL")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Host": public.netloc,
            "X-Forwarded-Proto": public.scheme,
        }
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, path, method="GET"):
        request = urllib.request.Request(self.api_url + path, headers=self.headers, method=method)
        try:
            with self.opener.open(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise ApiError(f"{method} {path}: HTTP {error.code}") from None
        except API_ERRORS:
            raise ApiError(f"{method} {path}: API unavailable or invalid JSON") from None

    def get_project(self, project_id):
        return self.request(f"/api/canonical/0/projects/{project_id}/")

    def iter_issues(self, project_id):
        path = ISSUES_PATH + "?" + urllib.parse.urlencode({"project": project_id, "sort": "last_seen", "order": "asc"})
        visited = set()
        while path:
            if path in visited:
                raise ApiError("Repeated pagination cursor")
            visited.add(path)
            page = self.request(path)
            yield from page["results"]
            next_url = page.get("next")
            if not next_url:
                break
            parsed = urllib.parse.urlsplit(next_url)
            if parsed.path != ISSUES_PATH:
                raise ApiError("Unexpected pagination path")
            # Bugsink builds absolute next URLs using its public Host header.
            # Keep all authenticated requests on the configured internal endpoint.
            path = parsed.path + ("?" + parsed.query if parsed.query else "")

    def resolve_if_stale(self, issue_id, project_id, cutoff):
        query = urllib.parse.urlencode({"project": project_id, "cutoff": cutoff.isoformat()})
        return self.request(f"/clist/issues/{issue_id}/resolve-if-stale/?{query}", "POST")


def parse_timestamp(value):
    timestamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if timestamp.utcoffset() is None:
        raise ApiError("Issue last_seen has no timezone")
    return timestamp


def months_ago(now, months):
    year, month = divmod(now.year * 12 + now.month - 1 - months, 12)
    month += 1
    return now.replace(year=year, month=month, day=min(now.day, calendar.monthrange(year, month)[1]))


def is_stale(issue, project_id, cutoff):
    return (
        issue["project"] == project_id
        and not issue["is_resolved"]
        and not issue["is_muted"]
        and parse_timestamp(issue["last_seen"]) < cutoff
    )


def resolve_stale(client, project_id, months, *, dry_run=False, now=None):
    cutoff = months_ago(now or dt.datetime.now(UTC), months)
    if client.get_project(project_id)["slug"] != "clist":
        raise ApiError("Refusing to resolve issues outside the CLIST project")
    candidates = []
    for issue in client.iter_issues(project_id):
        if parse_timestamp(issue["last_seen"]) >= cutoff:
            break
        if is_stale(issue, project_id, cutoff):
            candidates.append(issue["id"])

    summary = {
        "project": project_id,
        "cutoff": cutoff.isoformat(),
        "dry_run": dry_run,
        "candidates": len(candidates),
        "resolved": 0,
        "skipped": 0,
    }
    if dry_run:
        return summary
    for issue_id in candidates:
        result = client.resolve_if_stale(issue_id, project_id, cutoff)
        if result.get("skipped") is True:
            summary["skipped"] += 1
            continue
        if not result["is_resolved"] or not result["is_resolved_unconditionally"]:
            raise ApiError("Resolve did not enable regression tracking")
        summary["resolved"] += 1
    return summary


def next_run(now, at):
    scheduled = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    return scheduled if scheduled > now else scheduled + dt.timedelta(days=1)


def read_token(filename):
    for line in Path(filename).read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == "BUGSINK_API_TOKEN":
            token = value.strip().strip("\"'")
            if token:
                return token
    raise ValueError("BUGSINK_API_TOKEN is missing from the token file")


def utc_time(value):
    try:
        return dt.datetime.strptime(value, "%H:%M").time()
    except ValueError:
        raise argparse.ArgumentTypeError("expected HH:MM in UTC") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", type=int, default=1)
    parser.add_argument("--months", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true", help="preview without changing issue statuses")
    parser.add_argument("--daily", action="store_true")
    parser.add_argument(
        "--at", type=utc_time, default=dt.time(3, 15), help="daily execution time in UTC (default: 03:15)"
    )
    parser.add_argument(
        "--token-file",
        default="/run/secrets/bugsink_api",
        help="file containing BUGSINK_API_TOKEN (Docker secret by default)",
    )
    parser.add_argument("--api-url", default=f"http://127.0.0.1:{os.environ.get('PORT', '8000')}")
    args = parser.parse_args()
    if args.months < 1 or args.project_id < 1:
        parser.error("--months and --project-id must be positive")
    logging.Formatter.converter = time.gmtime
    logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(name)s %(levelname)s %(message)s")
    while True:
        if args.daily:
            now = dt.datetime.now(UTC)
            scheduled = next_run(now, args.at)
            LOGGER.info("Next run: %s", scheduled.isoformat())
            time.sleep((scheduled - now).total_seconds())
        try:
            client = ApiClient(
                args.api_url, os.environ.get("BASE_URL", "http://localhost:8000"), read_token(args.token_file)
            )
            summary = resolve_stale(client, args.project_id, args.months, dry_run=args.dry_run)
            LOGGER.info("Completed: %s", json.dumps(summary, sort_keys=True))
        except Exception as error:
            # Keep the daily scheduler alive after API or configuration errors.
            message = str(error) if isinstance(error, (ApiError, OSError, ValueError)) else type(error).__name__
            LOGGER.error("Run failed: %s", message)
            if not args.daily:
                return 1
        if not args.daily:
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
