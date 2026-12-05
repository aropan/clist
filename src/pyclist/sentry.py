import sys
from random import random
from urllib.error import HTTPError
from urllib.parse import urlsplit

from django.conf import settings
from requests.exceptions import HTTPError as RequestsHTTPError
from sentry_sdk import logger as sentry_logger
from sentry_sdk.integrations.django.transactions import LEGACY_RESOLVER
from sentry_sdk.utils import iter_event_frames

from utils.logger import credential_log_path

PARSER_COMMANDS = ("parse_statistic", "parse_accounts_infos")


def log_operation(message, *, status, **fields):
    # Rustrak searches the message body. Keep the same fields typed in the detail view.
    attributes = {key: value for key, value in fields.items() if value is not None}
    attributes["status"] = status
    body = " ".join(f"{key}={value}" for key, value in attributes.items())
    write = {"failed": sentry_logger.error, "warning": sentry_logger.warning}.get(status, sentry_logger.info)
    write(f"{message} {body}", attributes=attributes)


def sample_http_trace(context, *, rate):
    is_http = "wsgi_environ" in context or context.get("asgi_scope", {}).get("type") == "http"
    # Sample locally so incoming trace headers cannot raise the configured rate.
    return is_http and random() < rate


def prepare_transaction(event, hint):
    if event.get("transaction_info", {}).get("source") != "route":
        return None

    # Keep route templates and timings. The SDK also collects request and user data for errors.
    fields = (
        "event_id",
        "type",
        "transaction",
        "transaction_info",
        "environment",
        "platform",
        "release",
        "start_timestamp",
        "timestamp",
    )
    timing_fields = {"trace_id", "span_id", "parent_span_id", "op", "origin", "status"}
    trace = event.get("contexts", {}).get("trace", {})
    span_fields = timing_fields | {"start_timestamp", "timestamp"}
    transaction = {key: event[key] for key in fields if key in event}
    transaction["contexts"] = {"trace": {key: value for key, value in trace.items() if key in timing_fields}}
    transaction["spans"] = [
        {key: value for key, value in span.items() if key in span_fields} for span in event.get("spans", [])
    ]
    if method := event.get("request", {}).get("method"):
        transaction["request"] = {"method": method}
    return transaction


def prepare_event(event, hint):
    if request := event.get("request"):
        url = urlsplit(request.get("url", ""))
        if path := credential_log_path(url.path):
            event["request"] = {
                "method": request.get("method"),
                "url": url._replace(path=path, query="", fragment="").geturl(),
            }
            for frame in iter_event_frames(event):
                frame.pop("vars", None)
            for error in event.get("exception", {}).get("values", []):
                error.pop("value", None)
            if "logentry" in event:
                event["logentry"] = {"message": f"Request failed on {path}"}
            if "transaction" in event:
                event["transaction"] = path
            event.pop("extra", None)
            event.pop("breadcrumbs", None)
        else:
            headers = request.get("headers", {})
            for header in list(headers):
                if header.lower() == "referer":
                    del headers[header]
            if event.get("transaction_info", {}).get("source") == "url":
                path = event.get("transaction") or ""
                if settings.APPEND_SLASH and path.startswith("/") and not path.endswith("/"):
                    # The SDK falls back to the raw path before Django's slash redirect.
                    route = LEGACY_RESOLVER.resolve(path) or LEGACY_RESOLVER.resolve(f"{path}/")
                    if route:
                        event["transaction"] = route
                        event["transaction_info"]["source"] = "route"
    return tag_parser_event(event, hint)


def tag_parser_event(event, hint):
    tags = event.get("tags", {})
    if tags.get("command") not in PARSER_COMMANDS:
        # RQ also reports uncaught errors after the command scope has exited.
        job = event.get("extra", {}).get("rq-job")
        if not isinstance(job, dict) or job.get("func") != "django.core.management.call_command":
            return event
        args = job.get("args")
        if not isinstance(args, (list, tuple)) or not args or args[0] not in PARSER_COMMANDS:
            return event
        tags = event.setdefault("tags", {})
        tags["command"] = args[0]
        kwargs = job.get("kwargs")
        resources = kwargs.get("resources") if isinstance(kwargs, dict) else None
        if isinstance(resources, (list, tuple)) and len(resources) == 1:
            tags.setdefault("resource", resources[0])

    # logger.error() inside an except block sends a log record without exc_info.
    exc_info = hint.get("exc_info")
    error = exc_info[1] if exc_info else sys.exception()
    if error is None:
        return event

    if status := parser_http_status(error):
        tags["http_status"] = str(status)
    return event


def parser_http_status(error):
    # The requester reads its defaults after Django loads the environment.
    from utils.requester import FailOnGetResponse

    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, RequestsHTTPError) and error.response is not None:
            status = error.response.status_code
        elif isinstance(error, HTTPError) or (isinstance(error, FailOnGetResponse) and error.args):
            status = error.code
        else:
            status = None
        if isinstance(status, int) and 100 <= status <= 599:
            return status
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return None
