import contextlib
import logging
import re
import time
from copy import copy
from traceback import format_tb

from pyclist.paths import (
    API_ROUTE_PREFIX,
    LOGIN_PATH,
    NOTIFICATION_UNSUBSCRIBE_PATH,
    PARTY_MEMBERSHIP_ACTION_PATTERN,
    PARTY_ROUTE_PREFIX,
    TELEGRAM_INCOMING_PATH,
    TELEGRAM_ROUTE_PREFIX,
)

CREDENTIAL_LOG_PATH_PREFIXES = (f"/{API_ROUTE_PREFIX}", f"/{TELEGRAM_ROUTE_PREFIX}")
CREDENTIAL_LOG_PATHS = (LOGIN_PATH, NOTIFICATION_UNSUBSCRIBE_PATH)
PARTY_INVITATION_PATTERN = re.compile(rf"^/{PARTY_ROUTE_PREFIX}[^/]+/{PARTY_MEMBERSHIP_ACTION_PATTERN}(?:/|$)")


def credential_log_path(path):
    if party_action := PARTY_INVITATION_PATTERN.match(path):
        return f"/{PARTY_ROUTE_PREFIX}[key]/{party_action[1]}/"
    if path.startswith(TELEGRAM_INCOMING_PATH):
        return TELEGRAM_INCOMING_PATH
    if path.startswith(CREDENTIAL_LOG_PATH_PREFIXES) or f"{path.rstrip('/')}/" in CREDENTIAL_LOG_PATHS:
        return path
    return None


class CredentialRequestFormatter(logging.Formatter):
    def format(self, record):
        if (
            record.name != "django.request"
            or (request := getattr(record, "request", None)) is None
            or (path := credential_log_path(request.path)) is None
        ):
            return super().format(record)

        record = copy(record)
        status = getattr(record, "status_code", "an error")
        escaped_path = path.encode("unicode_escape").decode("ascii")
        record.msg = f"{request.method} {escaped_path} returned {status}"
        record.args = ()
        record.exc_text = None
        if record.exc_info and record.exc_info[0]:
            error_type, _, tb = record.exc_info
            record.msg += f" ({error_type.__name__})"
            record.exc_text = "".join(format_tb(tb)).rstrip()
        record.exc_info = None
        return super().format(record)


@contextlib.contextmanager
def suppress_db_logging_context():
    logger = logging.getLogger("django.db.backends")
    level = logger.getEffectiveLevel()
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(level)


@contextlib.contextmanager
def measure_time(name, logger=logging):
    start = time.time()
    try:
        logger.info("%s started", name)
        yield
    finally:
        logger.info("%s finished in %.3f seconds", name, time.time() - start)


class NullLogger:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    @staticmethod
    def nothing(*args, **kwargs):
        pass

    def __getattr__(self, name):
        return self.nothing
