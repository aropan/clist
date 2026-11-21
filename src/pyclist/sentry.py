import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit

from requests.exceptions import HTTPError as RequestsHTTPError
from sentry_sdk.utils import iter_event_frames

from utils.logger import credential_log_path

PARSER_COMMANDS = ("parse_statistic", "parse_accounts_infos")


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
            tags["http_status"] = str(status)
            break
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return event
