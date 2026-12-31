#!/usr/bin/env python3
# Callers import requester and its helpers from this package path directly.
# Keep the implementation here to preserve that public module API.
# ruff: file-ignore[non-empty-init-module]

import atexit
import base64
import copy
import gzip
import html
import http
import json
import logging
import mimetypes
import os
import random
import re
import selectors
import shlex
import ssl
import string
import subprocess
import sys
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from contextlib import ExitStack, suppress
from datetime import datetime, timedelta
from email.message import Message
from email.parser import HeaderParser
from hashlib import md5
from http.cookiejar import Cookie, MozillaCookieJar
from io import BytesIO
from json import dumps, load, loads
from os import environ, listdir, makedirs, path, remove, stat
from os.path import getctime, isdir
from random import choice, gauss
from string import ascii_letters, digits
from tempfile import TemporaryDirectory
from time import sleep

import chardet
import urllib3
from distutils.util import strtobool
from filelock import FileLock
from lazy_object_proxy import Proxy

from utils.http_limits import (
    CHUNK_SIZE,
    DEFAULT_BODY_BYTES,
    DEFAULT_TIMEOUT,
    DEFAULT_WIRE_BYTES,
    RequestBudget,
    ResponseLimitError,
    build_bounded_opener,
    deadline_lock,
    open_response,
    read_body,
)
from utils.proxy_list import ProxyList

from .safe import ExternalRequestError, UnsafeURL, _session_for

logging.getLogger("chardet.charsetprober").setLevel(logging.INFO)
logger = logging.getLogger("utils.requester")


def redact_url(url, *, include_query=True):
    if not url:
        return url
    try:
        parsed = urllib.parse.urlsplit(str(url))
        parsed = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1], fragment="")
        if not include_query:
            return parsed._replace(query="").geturl()
        query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        query = [
            (
                key,
                "<redacted>"
                if re.search(r"(?:api.?key|api.?sig|authorization|cookie|password|secret|session|token)", key, re.I)
                else value,
            )
            for key, value in query
        ]
        return parsed._replace(query=urllib.parse.urlencode(query)).geturl()
    except ValueError:
        return "<redacted>"


def redact_headers(headers):
    sensitive_header = re.compile(r"(?:authorization|cookie|password|secret|session|token)", re.I)
    items = headers.items() if hasattr(headers, "items") else headers or []
    return [(key, "<redacted>" if sensitive_header.search(key) else value) for key, value in items]


def redact_proxy(proxy):
    if not proxy:
        return None
    return re.sub(r"(?<=//)[^/@]+@", "<redacted>@", str(proxy))


class BaseException(Exception):
    def __init__(self, *args):
        super().__init__(*args)

    def __str__(self):
        return f"{self.__class__.__name__}: {super().__str__()}"


class FileWithProxiesNotFound(BaseException):
    pass


class NotFoundProxy(BaseException):
    pass


class ProxyLimitReached(BaseException):
    pass


class FailOnGetResponse(BaseException):
    def __str__(self):
        if not self.args or self.code is None:
            return super().__str__()
        message = f"{type(self).__name__}: HTTP {self.code}"
        if self.url:
            message += f" for {redact_url(self.url, include_query=False)}"
        return message

    @property
    def code(self):
        return getattr(self.args[0], "code", None)

    @property
    def url(self):
        return getattr(self.args[0], "url", None)

    @property
    def response(self):
        if not hasattr(self, "response_"):
            err = self.args[0]
            try:
                body = err.bounded_body
            except AttributeError:
                body = None
                if getattr(err, "fp", None) is not None:
                    with err:
                        body = _read_error_body(err, RequestBudget())
            self.response_ = body.decode(errors="replace") if body is not None else None
        return self.response_

    def has_message(self, message):
        response = self.response
        return response is not None and message in self.response


class CurlFailedResponse(FailOnGetResponse):
    def __getattr__(self, name):
        return getattr(self.args[0], name, None)


class CachedResponse(BytesIO):
    def __init__(self, content, url, code=200, reason=None, content_type=None):
        super().__init__(content)
        self.code = code
        self.status = code
        self.reason = reason
        self.url = url
        self.headers = {"Content-Type": content_type}

    def getheaders(self):
        return list(self.headers.items())

    def geturl(self):
        return self.url

    def info(self):
        return self.headers


def _read_error_body(error, budget):
    try:
        return read_body(error, budget) if error.fp is not None else b""
    except http.client.HTTPException:
        return None


def raise_fail(err, exc):
    if exc.code or exc.url:
        msg = f"code = {exc.code}, url = `{redact_url(exc.url)}`"
        if exc.response:
            response = exc.response.strip().replace("\n", "\\n")
            if len(response) > 200:
                response = response[:200] + "..."
            msg += f", response = `{response}`"
        logger.warning(msg)
    raise exc from err


class NoVerifyWord(Exception):
    pass


class Proxer:
    DIVIDER = 3
    LIMIT_TIME = float(environ.get("PROXY_LIMIT_TIME", 3))

    def load_data(self):
        try:
            with open(self.file_name) as fo:
                self._data = load(fo)
        except OSError, ValueError:
            self._data = {}
        self._data.setdefault("proxies", {})
        self._data.setdefault("sources", {})
        self._data.setdefault("deferred", {})

        env_proxy = environ.get("REQUESTER_PROXY")
        if env_proxy and re.match(r"^[0-9]+\.+[0-9]+\.+[0-9]+\.+[0-9]+:[0-9]+$", env_proxy):
            self._data["proxies"] = {}
            self.add(env_proxy)

        if environ.get("REQUESTER_PROXY_CLEAR"):
            self._data["proxies"] = {}

        for proxy in self.proxies.values():
            self.init_proxy(proxy)

    def clear_data(self):
        created_threshold = self.get_timestamp() - 60 * 60
        removed = []
        for k, v in self.proxies.items():
            if v["_total_success"] == 0 and v.get("_created", -1) < created_threshold:
                removed.append(k)
        for k in removed:
            del self.proxies[k]
        self.print(f"remove {len(removed)} proxies")

    @property
    def proxies(self):
        return self._data["proxies"]

    @property
    def sources(self):
        return self._data["sources"]

    def defer_proxy(self):
        success = self.proxy.pop("_success")
        if success:
            self.proxy["_n_deferred"] = self.n_deferred
        else:
            self.proxy["_n_deferred"] -= 1
        self._data["deferred"][self.proxy_key] = self.proxy

    def check_proxy(self):
        with self.lock:
            if (self.proxy and self.proxy["_fail"] > 0 and self.proxy["_state"] == 0) or self.is_slow_proxy():
                if (self.proxy["_success"] or self.proxy["_total_success"]) and self.proxy["_n_deferred"]:
                    message = "defer"
                    self.defer_proxy()
                else:
                    message = "remove"
                self.print(f"{message} {self.proxy_key}, info = {self.proxy}")
                del self.proxies[self.proxy_key]
                self.proxy = None
                self.proxy_key = None
                self.save_data()
                if not self.without_new_proxy and self.callback_new_proxy:
                    proxy = self.get()
                    self.callback_new_proxy(proxy)

    def dump_proxy(self):
        if self.dump_proxy_filepath and self.proxy:
            with open(self.dump_proxy_filepath, "w") as fo:
                json.dump(self.proxy, fo, indent=2)

    def save_data(self):
        with self.lock:
            self.check_proxy()
            j = dumps(
                self._data,
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            os.makedirs(path.dirname(self.file_name), exist_ok=True)
            with open(self.file_name, "w") as fo:
                fo.write(j)

            self.dump_proxy()

    def is_slow_proxy(self):
        if self.proxy and self.proxy.get("_total_count", 0) > 9:
            time = self.time_response()
            return time > self.time_limit
        return None

    @staticmethod
    def get_timestamp():
        return int(datetime.utcnow().strftime("%s"))

    @staticmethod
    def get_score(proxy):
        return (proxy["_state"], -proxy["_timestamp"])

    def init_proxy(self, proxy):
        proxy.setdefault("_state", 0)
        proxy["_success"] = 0
        proxy["_fail"] = 0
        proxy.setdefault("_total_success", 0)
        proxy.setdefault("_total_fail", 0)
        proxy.setdefault("_created", self.get_timestamp())
        proxy.setdefault("_timestamp", self.get_timestamp())
        proxy.setdefault("_n_deferred", self.n_deferred)

    def add(self, proxy):
        if isinstance(proxy, str):
            addr, port = proxy.split(":")
            proxy = {"addr": addr, "port": port}
        key = f"{proxy['addr']}:{proxy['port']}"
        value = self.proxies.setdefault(key, {})
        value.update(proxy)
        self.init_proxy(value)

    def add_free_proxies(self):
        for proxy in ProxyList().get():
            self.add(proxy)

    def add_deferred_proxies(self):
        deferred_proxies = self._data.pop("deferred", {})
        self._data["deferred"] = {}

        for proxy in deferred_proxies.values():
            self.init_proxy(proxy)

        self.proxies.update(deferred_proxies)

    def add_proxies(self):
        self.add_free_proxies()
        self.add_deferred_proxies()

    def is_alive(self):
        return self.n_limit is None or self.n_limit > 0

    @property
    def proxy_address(self):
        try:
            return "{addr}:{port}".format(**self.proxy)
        except Exception:
            return None

    def get(self):
        if self.n_limit is not None:
            if self.n_limit <= 0:
                raise ProxyLimitReached()
            self.n_limit -= 1

        if not self.proxies:
            self.add_proxies()

        self.proxy = None
        for k, v in self.proxies.items():
            if self.proxy is None or self.get_score(v) > self.get_score(self.proxy):
                self.proxy = v
                self.proxy_key = k
        if not self.proxy:
            raise NotFoundProxy()
        self.proxy["_timestamp"] = self.get_timestamp()
        ret = self.proxy_address
        self.print(f"get = {ret} of {len(self)} (limit = {self.n_limit}), time = {self.time_response()}")
        return ret

    def update_value(self, key, value):
        self.proxy.setdefault(key, 0)
        self.proxy[key] += value
        if "source" in self.proxy:
            source = self.sources.setdefault(self.proxy["source"], {})
            source.setdefault(key, 0)
            source[key] += value
            if source.get("_total_count") and source.get("_total_time"):
                source["_avg_time"] = round(source["_total_time"] / source["_total_count"], 3)

    def ok(self, proxy, time_response=None):
        with deadline_lock(self.lock):
            if not self.proxy or proxy != self.proxy_address:
                return
            self.proxy["_state"] += 1
            self.proxy["_total_success"] += 1
            self.update_value("_success", 1)
            if self.proxy["_success"] == 1:
                self.dump_proxy()
            if time_response:
                delta_time = time_response.total_seconds() + time_response.microseconds / 1000000.0
                self.update_value("_total_count", 1)
                self.update_value("_total_time", delta_time)
                self.proxy["_avg_time"] = self.time_response()
            self.print(f"ok, {time_response} with average {self.time_response()}")
            self.check_proxy()

    def fail(self, proxy, force=False) -> bool:
        with deadline_lock(self.lock):
            if not self.proxy or proxy != self.proxy_address:
                return False
            if force:
                self.proxy["_state"] = 0
            else:
                self.proxy["_state"] //= self.DIVIDER
            self.proxy["_total_fail"] += 1
            self.update_value("_fail", 1)
            self.check_proxy()
            return True

    def time_response(self):
        if self.proxy and self.proxy.get("_total_count", 0):
            return round(self.proxy["_total_time"] / self.proxy["_total_count"], 3)
        return None

    def print(self, *args):
        if self.logger:
            self.logger("[proxy]", *args)

    def get_connect_ret(self):
        return self.connect_ret

    def set_connect_func(self, func):
        self.connect_func = func
        self.connect_ret = None

    def connect(self, req, set_proxy):
        if self.connect_func:
            self.without_new_proxy = True
            try:
                while True:
                    try:
                        self.connect_ret = self.connect_func(req)
                    except FailOnGetResponse:
                        with self.lock:
                            set_proxy(self.get())
                        continue
                    break
            finally:
                self.without_new_proxy = False
        return self.connect_ret

    def __init__(
        self,
        file_name,
        callback_new_proxy=None,
        logger=None,
        connect=None,
        time_limit=LIMIT_TIME,
        n_limit=None,
        n_deferred=3,
        dump_proxy_filepath=None,
    ):
        self.logger = logger
        self.file_name = file_name + ".json"
        self.time_limit = time_limit
        self.n_limit = n_limit
        self.n_deferred = n_deferred
        self.dump_proxy_filepath = dump_proxy_filepath
        self.callback_new_proxy = callback_new_proxy
        self.without_new_proxy = False
        self.connect_func = connect
        self.connect_ret = None
        self.load_data()
        self.clear_data()
        if path.exists(file_name):
            with open(file_name) as fo:
                for line in fo:
                    line = line.strip()
                    if not line:
                        continue
                    self.add(line)
            open(file_name, "w").close()
        self.proxy = None
        self.lock = threading.RLock()

    def __len__(self):
        return len(self.proxies)

    def __exit__(self, *err):
        self.close()


def encode_multipart(fields=None, files=None, boundary=None):
    """Encode multipart form data to upload files via POST.
    http://code.activestate.com/recipes/578668-encode-multipart-form-data-for-uploading-files-via/"""

    r"""Encode dict of form fields and dict of files as multipart/form-data.
    Return tuple of (body_string, headers_dict). Each value in files is a dict
    with required keys 'filename' and 'content', and optional 'mimetype' (if
    not specified, tries to guess mime type or uses 'application/octet-stream').

    >>> body, headers = encode_multipart({'FIELD': 'VALUE'},
    ...                                  {'FILE': {'filename': 'F.TXT', 'content': 'CONTENT'}},
    ...                                  boundary='BOUNDARY')
    >>> print('\n'.join(repr(l) for l in body.split('\r\n')))
    '--BOUNDARY'
    'Content-Disposition: form-data; name="FIELD"'
    ''
    'VALUE'
    '--BOUNDARY'
    'Content-Disposition: form-data; name="FILE"; filename="F.TXT"'
    'Content-Type: text/plain'
    ''
    'CONTENT'
    '--BOUNDARY--'
    ''
    >>> print(sorted(headers.items()))
    [('Content-Length', '193'), ('Content-Type', 'multipart/form-data; boundary=BOUNDARY')]
    >>> len(body)
    193
    """

    def escape_quote(s):
        return s.replace('"', '\\"')

    if boundary is None:
        boundary = "".join(random.choice(string.digits + string.ascii_letters) for i in range(30))
    lines = []

    fields = fields or {}
    for name, value in fields.items():
        lines.extend((
            f"--{boundary}",
            f'Content-Disposition: form-data; name="{escape_quote(name)}"',
            "",
            str(value),
        ))

    files = files or {}
    for name, value in files.items():
        filename = value["filename"]
        if "mimetype" in value:
            mimetype = value["mimetype"]
        else:
            mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        lines.extend((
            f"--{boundary}",
            f'Content-Disposition: form-data; name="{escape_quote(name)}"; filename="{escape_quote(filename)}"',
            f"Content-Type: {mimetype}",
            "",
            value["content"],
        ))

    lines.extend((f"--{boundary}--", ""))
    body = "\r\n".join(lines)
    body = body.encode("utf8")

    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": len(body),
    }

    return body, headers


_CURL_HEADER_BYTES = 512 * 1024


def _capture_curl(process, header_stream, metadata_stream, budget, header_bytes):
    body = bytearray()
    headers = bytearray()
    metadata = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ, (body, budget.wire_bytes, "transfer"))
        selector.register(header_stream, selectors.EVENT_READ, (headers, header_bytes, "headers"))
        selector.register(metadata_stream, selectors.EVENT_READ, (metadata, _CURL_HEADER_BYTES, "metadata"))
        while selector.get_map():
            for key, _ in selector.select(budget.remaining()):
                buffer, limit, name = key.data
                chunk = os.read(key.fd, min(CHUNK_SIZE, limit - len(buffer) + 1))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                if len(buffer) + len(chunk) > limit:
                    raise ResponseLimitError(f"curl exceeds the {name} limit")
                buffer.extend(chunk)
    return bytes(body), bytes(headers), bytes(metadata)


def _curl_redirect_args(args):
    flags = {
        "-4",
        "-6",
        "--ipv4",
        "--ipv6",
        "--http1.1",
        "--http2",
        "--http2-prior-knowledge",
        "--proxy-basic",
        "--tlsv1.2",
        "--tlsv1.3",
    }
    proxy_values = {"-x", "--proxy"}
    transport_values = {"-A", "--user-agent", "--tls-max", "--noproxy"} | proxy_values
    origin_values = {"-H", "--header", "-b", "--cookie", "-c", "--cookie-jar", "-u", "--user", "--oauth2-bearer"}
    proxy_auth_values = {"-U", "--proxy-user"}
    value_options = transport_values | origin_values | proxy_auth_values
    result = []
    proxy_auth = []
    proxy = ""
    args = iter(args)
    for arg in args:
        option = arg[:2] if arg[:2] in value_options else arg.partition("=")[0]
        if option in flags:
            result.append(arg)
        elif option in value_options:
            value = arg[len(option) :]
            option_args = [arg]
            if not value:
                value = next(args, None)
                if value is None:
                    break
                option_args.append(value)
            elif option.startswith("--"):
                value = value[1:]
            if option in proxy_auth_values:
                proxy_auth.extend(option_args)
            elif option in transport_values:
                result.extend(option_args)
                if option in proxy_values:
                    proxy = value
        elif option not in {"-L", "--location", "--compressed", "-s", "--silent"}:
            # An unknown option can change how curl interprets the remaining arguments.
            break
    else:
        # Keep credentials with an explicit proxy, independent of the target origin.
        if proxy:
            result.extend(proxy_auth)
    return result


def _curl_origin(parts):
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname, port


def _curl_transfer(args, url, budget, header_bytes):
    with ExitStack() as stack:
        header_read, header_write = os.pipe()
        header_stream = stack.enter_context(os.fdopen(header_read, "rb"))
        header_writer = stack.enter_context(os.fdopen(header_write, "wb"))
        metadata_read, metadata_write = os.pipe()
        metadata_stream = stack.enter_context(os.fdopen(metadata_read, "rb"))
        metadata_writer = stack.enter_context(os.fdopen(metadata_write, "wb"))
        args.extend([
            "--no-location",
            "--globoff",
            "--max-time",
            f"{max(0.001, budget.remaining()):.3f}",
            "--max-filesize",
            str(max(1, budget.wire_bytes)),
            "--suppress-connect-headers",
            "--dump-header",
            f"/dev/fd/{header_write}",
            "--write-out",
            f"%output{{/dev/fd/{metadata_write}}}%{{http_connect}} %{{redirect_url}}",
            "--url",
            url,
        ])
        with subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(header_write, metadata_write),
        ) as process:
            header_writer.close()
            metadata_writer.close()
            try:
                wire, headers_raw, metadata = _capture_curl(
                    process, header_stream, metadata_stream, budget, header_bytes
                )
                code = process.wait(timeout=budget.remaining())
            except subprocess.TimeoutExpired as error:
                raise ResponseLimitError("curl timed out") from error
            finally:
                if process.poll() is None:
                    process.kill()
    connect_status, _, redirect_url = metadata.partition(b" ")
    if len(connect_status) != 3 or not connect_status.isdigit():
        return wire, headers_raw, code, 0, ""
    return wire, headers_raw, code, int(connect_status), os.fsdecode(redirect_url)


def curl_response(url, headers=None, cookie_file=None, curl_args=None, post=None, *, budget=None):
    budget = budget or RequestBudget()
    header_bytes = _CURL_HEADER_BYTES
    base_args = ["curl", "--disable"]
    if cookie_file:
        base_args.extend(["--cookie", cookie_file, "--cookie-jar", cookie_file])
    extra_args = shlex.split(curl_args or "")
    redirect_args = _curl_redirect_args(extra_args)
    headers = dict(headers or {})
    if not any(key.lower() == "accept-encoding" for key in headers):
        headers["Accept-Encoding"] = "gzip, deflate, br, zstd"

    origin = _curl_origin(urllib.parse.urlsplit(url))
    same_origin = True
    target_url = url
    # A separate transfer lets curl enforce the remaining budget on every body.
    for _ in range(51):
        args = base_args.copy()
        options = extra_args if same_origin else redirect_args
        if options:
            args.extend(options)
            args.extend(["--no-compressed", "--output", "-", "--silent"])
        for key, value in headers.items():
            if same_origin or key.strip().lower() not in {"authorization", "cookie", "host", "proxy-authorization"}:
                args.extend(["--header", f"{key}: {value}"])
        if post:
            args.extend(["--data-raw", post])

        wire, headers_raw, code, connect_code, redirect_url = _curl_transfer(args, target_url, budget, header_bytes)
        header_bytes -= len(headers_raw)
        remaining_wire_bytes = budget.wire_bytes - len(wire)
        try:
            if code in {28, 63}:
                raise ResponseLimitError(f"curl reached a transfer limit (exit {code})")
            final_headers = next(
                (block for block in reversed(headers_raw.split(b"\r\n\r\n")) if block.startswith(b"HTTP/")),
                b"",
            )
            status_line, _, header_data = final_headers.partition(b"\r\n")
            match = re.fullmatch(rb"HTTP/\S+ (101|[2-9][0-9]{2})(?: (.*))?", status_line)
            if match is not None:
                status = int(match[1])
                reason = (match[2] or b"").decode("iso-8859-1")
            elif code and connect_code >= 300:
                status = connect_code
                reason = ""
            else:
                raise urllib.error.URLError(f"curl returned no final HTTP status (exit {code})")

            response_headers = HeaderParser(_class=http.client.HTTPMessage).parsestr(header_data.decode("iso-8859-1"))
            with CachedResponse(wire, url, code=status, reason=reason) as encoded:
                encoded.headers = response_headers
                try:
                    if code:
                        raise http.client.HTTPException(f"Incomplete curl response (exit {code})")
                    if 300 <= encoded.code < 400 and redirect_url:
                        target = urllib.parse.urlsplit(redirect_url)
                        if target.scheme not in {"http", "https"} or not target.hostname:
                            raise http.client.HTTPException("Unsupported HTTP redirect target")
                        same_origin = _curl_origin(target) == origin
                        target_url = redirect_url
                        if encoded.code in {301, 302, 303}:
                            post = None
                        continue
                    body = read_body(encoded, budget)
                except (http.client.HTTPException, ValueError) as error:
                    encoded.bounded_body = None
                    raise CurlFailedResponse(encoded) from error
                del encoded.headers["Content-Encoding"]
                response = CachedResponse(body, url, code=encoded.code, reason=encoded.reason)
                response.headers = encoded.headers
                return response
        finally:
            # The entire transfer counts even when its status or encoding is invalid.
            budget.wire_bytes = remaining_wire_bytes
    raise ResponseLimitError("curl exceeds the redirect limit")


_DEFAULT_PROXY = environ.get("REQUESTER_PROXY")
_DEFAULT_COOKIE_FILENAME = environ.get("REQUESTER_COOKIE_FILENAME")
_DEFAULT_INSECURE = strtobool(environ.get("REQUESTER_INSECURE", "0"))


class requester:
    cache_timeout = 10940
    caching = True
    cache_errors = False
    assert_on_fail = True
    time_out = 4
    request_timeout = DEFAULT_TIMEOUT
    max_wire_bytes = DEFAULT_WIRE_BYTES
    max_body_bytes = DEFAULT_BODY_BYTES
    debug_output = True
    dir_cache = path.dirname(path.abspath(__file__)) + "/cache/"
    cookie_filename = path.join(path.dirname(path.abspath(__file__)), ".cookie")
    default_filepath_proxies = path.join(path.dirname(__file__), "proxy")
    last_page = None
    last_url = None
    ref_url = None
    time_sleep = 1e-1
    limit_file_cache = 200
    counter_file_cache = 0
    verify_word = None
    n_attempts = int(environ.get("REQUESTER_N_ATTEMPTS", 1))
    attempt_delay = int(environ.get("REQUESTER_ATTEMPT_DELAY", 2))
    additional_lock = threading.Lock()

    def print(self, *objs, force=False):
        if self.debug_output or force:
            print(datetime.utcnow(), *objs, file=sys.stderr)

    def __init__(
        self,
        proxy=_DEFAULT_PROXY,
        cookie_filename=_DEFAULT_COOKIE_FILENAME,
        caching=None,
        user_agent=None,
        headers=None,
        proxy_filepath=default_filepath_proxies,
        insecure=_DEFAULT_INSECURE,
    ):
        if cookie_filename:
            self.cookie_filename = cookie_filename
        if caching is not None:
            self.caching = caching
        if headers:
            self.headers = headers
        else:
            self.headers = [
                ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
                ("Accept-Encoding", "gzip, deflate, br"),
                ("Accept-Language", "ru-ru,ru;q=0.8,en-us;q=0.5,en;q=0.3"),
                ("Connection", "keep-alive"),
                (
                    "User-Agent",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36"  # ruff: ignore[line-too-long]
                    if user_agent is None
                    else user_agent,
                ),
            ]
        self.insecure = insecure
        self._init_opener_headers = self.headers
        self.init_opener()
        self.set_proxy(proxy, proxy_filepath)
        atexit.register(self.cleanup)

    def init_opener(self):
        if self.cookie_filename:
            makedirs(path.dirname(self.cookie_filename), exist_ok=True)
            self.cookiejar = MozillaCookieJar(self.cookie_filename)
            if path.exists(self.cookie_filename):
                self.cookiejar.load(ignore_discard=True, ignore_expires=True)
        else:
            self.cookiejar = MozillaCookieJar()

        context = ssl.create_default_context()
        context.set_ciphers("DEFAULT")
        if self.insecure:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        self.opener = build_bounded_opener(self.cookiejar, context=context)
        self.proxer = None
        self.proxy = None

    def set_proxy(self, proxy, filepath_proxies=default_filepath_proxies, **kwargs):
        if proxy is True or proxy == "true":
            self.proxer = Proxer(filepath_proxies, callback_new_proxy=self.set_proxy, logger=self.print, **kwargs)
            proxy = self.proxer.get()

        if proxy:

            def set_proxy(proxy):
                self.opener.add_handler(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
                self.proxy = proxy

            set_proxy(proxy)

            if self.proxer:
                self.proxer.connect(req=self, set_proxy=set_proxy)

    def proxy_fail(self, proxy=None, force=False) -> bool:
        if self.proxer:
            return self.proxer.fail(proxy=proxy or self.proxy, force=force) and not self.proxer.without_new_proxy
        return False

    def _replace_safe_proxy(self, proxy):
        with suppress(NotFoundProxy, ProxyLimitReached):
            self.proxy_fail(proxy, force=True)
        return self.proxy

    def _declared_charset(self, data, content_type):
        headers = Message()
        headers["Content-Type"] = content_type or ""
        charset = headers.get_content_charset()
        if charset or (content_type and "html" not in headers.get_content_type()):
            return charset
        for tag in re.finditer(
            rb"<!--.*?(?:-->|$)|(<meta\b[^>]*(?:>|$))|</head\s*>|<(?:body|pre|script|style)\b",
            data,
            re.I | re.S,
        ):
            if tag[1]:
                match = re.search(rb"""\bcharset\s*=\s*["']?([a-z0-9._:+-]+)""", tag[1], re.I)
                if match:
                    return match[1].decode("ascii").lower()
            elif not tag[0].startswith(b"<!--"):
                break
        return None

    def get_safe(
        self,
        url,
        *,
        allowed_origins,
        with_cookies=False,
        with_proxy=False,
        post=None,
        method=None,
        max_bytes=4 * 1024 * 1024,
        timeout=15,
    ):
        """Return a bounded Response. Opt in to the requester's session or configured proxy."""
        if method is None:
            method = "POST" if post is not None else "GET"
        if method not in ("GET", "HEAD", "POST") or (post is not None and method != "POST"):
            raise ValueError("Invalid external request method")
        if (with_cookies or with_proxy or post is not None) and allowed_origins is None:
            raise UnsafeURL("Cookies, proxies and form data require an explicit origin allowlist")
        try:
            if with_cookies:
                url = urllib.parse.urljoin(self.last_url, url)
            proxy = self.proxy if with_proxy else None
            replace_proxy = self._replace_safe_proxy if proxy else None
            budget = RequestBudget(timeout)
            with (
                budget.activate(),
                _session_for(
                    url, allowed_origins, max_bytes, budget.deadline, proxy=proxy, replace_proxy=replace_proxy
                ) as session,
            ):
                if with_cookies:
                    session.cookies = self.cookiejar
                response = session.request(method, url, data=post, stream=True)
            if with_cookies:
                content_type = response.headers.get("Content-Type")
                response.encoding = self._declared_charset(response.content, content_type) or "utf-8"
                self.last_url = response.url
                self.last_page = response.text
            return response
        except ResponseLimitError as error:
            raise ExternalRequestError("External download timed out") from error
        except (OSError, ValueError, http.client.HTTPException, urllib3.exceptions.HTTPError) as error:
            raise ExternalRequestError("Unable to download external content") from error

    def get(
        self,
        url,
        post=None,
        caching=None,
        is_ref_url=True,
        md5_file_cache=None,
        time_out=None,
        headers=None,
        detect_charsets=False,
        content_type=None,
        files=None,
        return_url=False,
        return_last_url=False,
        return_json=False,
        return_code=False,
        force_json=False,
        ignore_codes=None,
        raise_codes=None,
        n_attempts=None,
        additional_attempts=None,
        additional_delay=0,
        last_info=True,
        params=None,
        with_curl=False,
        curl_args=None,
        with_referer=True,
        curl_cookie_file=None,
        verbose=False,
        refresh_cache=False,
        on_retry=None,
        send_limiter=None,
    ):
        if with_curl and send_limiter is not None:
            raise ValueError("send_limiter requires the urllib transport")
        prefix = "local-file:"
        if url.startswith(prefix):
            with open(url[len(prefix) :]) as fo:
                page = fo.read().decode("utf8")
                self.last_page = page
            return page

        if not url.startswith("http") and self.last_url:
            url = urllib.parse.urljoin(self.last_url, url)
        if caching is None:
            caching = self.caching
        url = url.replace("&amp;", "&")
        url = url.replace(" ", "%20")

        makedirs(self.dir_cache, mode=0o777, exist_ok=True)

        files = files or (isinstance(post, dict) and post.pop("files__", None))

        if post and isinstance(post, dict):
            post_urlencoded = urllib.parse.urlencode(post).encode("utf-8")
        elif isinstance(post, str):
            post_urlencoded = post.encode("utf8")
        else:
            post_urlencoded = post

        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"

        try:
            file_cache = "".join((
                self.dir_cache,
                md5((md5_file_cache or url + (post_urlencoded or "")).encode()).hexdigest(),
                ("/" + url[url.find("//") + 2 :].split("?", 2)[0]).replace("/", "_"),
                ".html",
            ))
        except Exception:
            file_cache = None
        file_cache_metadata = f"{file_cache}.meta.json" if file_cache else None

        def cache_file_path():
            if not file_cache:
                return None
            if path.isfile(file_cache):
                return file_cache
            gzip_file_cache = f"{file_cache}.gz"
            return gzip_file_cache if path.isfile(gzip_file_cache) else file_cache

        def encode_cache_page(cache_page, response_content_type):
            if response_content_type and response_content_type.startswith("application/json"):
                try:
                    return dumps(loads(cache_page), indent=4), "text"
                except TypeError, UnicodeDecodeError, ValueError:
                    pass

            if isinstance(cache_page, bytes):
                try:
                    return cache_page.decode("utf8"), "text"
                except UnicodeDecodeError:
                    return base64.b64encode(cache_page).decode("ascii"), "base64"

            return cache_page, "text"

        def decode_response_page(page, response_content_type):
            if not page or (response_content_type and response_content_type.startswith("image/")):
                return page
            if not isinstance(page, bytes):
                return page

            charset = self._declared_charset(page, response_content_type) if detect_charsets is not None else None
            charset = charset or "utf-8"

            if detect_charsets:
                try:
                    charset_detect = chardet.detect(page)
                    if charset_detect and charset_detect["confidence"] > 0.98:
                        charset = charset_detect["encoding"]
                except Exception as e:
                    self.print("exception on charset detect:", str(e))

            if charset in ("utf-8", "utf8"):
                page = page.decode("utf-8", "replace")
            elif charset in ("windows-1251", "cp1251"):
                page = page.decode("cp1251", "replace")
            else:
                with suppress(LookupError):
                    page = page.decode(charset, "replace")

            return page

        def write_cache(cache_page, cache_response, response_content_type, failed=False):
            try:
                if not file_cache or not caching:
                    return
                cache_page, cache_encoding = encode_cache_page(cache_page, response_content_type)
                with open(file_cache, "w") as f:
                    f.write(cache_page)
                with open(file_cache_metadata, "w") as f:
                    json.dump(
                        {
                            "code": getattr(cache_response, "code", None),
                            "content_type": response_content_type,
                            "encoding": cache_encoding,
                            "failed": failed,
                            "reason": getattr(cache_response, "reason", None),
                        },
                        f,
                        indent=2,
                        sort_keys=True,
                    )
            except Exception:
                traceback.print_exc()
                self.print("[cache] ERROR: write to", file_cache)

        caching = file_cache and caching and self.cache_timeout > 0

        from_cache = caching
        metadata = {}
        if caching:
            existing_file_cache = cache_file_path()
            if not path.isfile(existing_file_cache):
                from_cache = False
            else:
                diff_time = datetime.now() - datetime.fromtimestamp(path.getctime(existing_file_cache))
                from_cache = diff_time.seconds < self.cache_timeout
        if refresh_cache:
            from_cache = False
        if from_cache and path.isfile(file_cache_metadata):
            try:
                with open(file_cache_metadata) as f:
                    metadata = load(f)
            except OSError, ValueError:
                pass
        cached_code = metadata.get("code") or 200
        cached_failure = metadata.get("failed", cached_code >= 400)
        if from_cache and cached_failure and not self.cache_errors:
            from_cache = False
        self.print(("[cache] " if from_cache else "") + redact_url(url), force=from_cache)
        page, self.error, response, last_url, proxy = None, None, None, None, None
        if from_cache:
            existing_file_cache = cache_file_path()
            opener = gzip.open if existing_file_cache.endswith(".gz") else open
            with opener(existing_file_cache, "rt") as f:
                page = f.read()
            page = base64.b64decode(page) if metadata.get("encoding") == "base64" else page.encode()
            response = CachedResponse(
                page,
                url,
                code=cached_code,
                reason=metadata.get("reason"),
                content_type=metadata.get("content_type"),
            )
            last_url = url
            response_content_type = metadata.get("content_type")
            if verbose:
                self.print(
                    "[request]",
                    f"method={'POST' if post else 'GET'}",
                    "transport=cache",
                    f"url={redact_url(url)}",
                    force=True,
                )
                self.print(
                    "[response]",
                    f"code={response.code}",
                    f"url={redact_url(last_url)}",
                    f"headers={redact_headers(response.info())}",
                    f"size={len(page)}",
                    force=True,
                )
            if response.code >= 400:
                force_json = False
                if not (ignore_codes and response.code in ignore_codes):
                    error = urllib.error.HTTPError(
                        url,
                        response.code,
                        response.reason or "cached response",
                        response.headers,
                        BytesIO(page),
                    )
                    if (raise_codes and response.code in raise_codes) or self.assert_on_fail:
                        raise_fail(error, FailOnGetResponse(error))
                    self.error = error
                    return None
            if return_last_url:
                return last_url
            page = decode_response_page(page, response_content_type)
        else:
            budget = RequestBudget(self.request_timeout, self.max_wire_bytes, self.max_body_bytes, limiter=send_limiter)
            if self.proxer and not self.proxer.is_alive():
                raise ProxyLimitReached()
            if self.time_sleep:
                v_time_sleep = min(1, abs(gauss(0, 1)) * self.time_sleep)
                budget.wait(v_time_sleep)
            if not headers:
                headers = {}
            if self.last_url:
                prev = urllib.parse.urlparse(self.last_url)
                curr = urllib.parse.urlparse(url)
                if with_referer and "Referer" not in headers and prev.netloc == curr.netloc:
                    headers.update({"Referer": self.last_url})
                if prev.netloc != curr.netloc or prev.path != curr.path:
                    self.opener.addheaders = self._init_opener_headers
            else:
                self.opener.addheaders = self._init_opener_headers
            if headers:
                h = dict(self.opener.addheaders)
                h.update(headers)
                self.opener.addheaders = list(h.items())

            if (content_type == "multipart/form-data" and post) or files:
                post_urlencoded, multipart_headers = encode_multipart(fields=post, files=files)
                headers.update(multipart_headers)
            elif content_type:
                headers.update({"Content-Type": content_type})

            n_attempts = n_attempts or self.n_attempts
            if verbose:
                effective_headers = {} if with_curl else dict(self.opener.addheaders)
                effective_headers.update(headers)
                cookie_names = sorted(f"{cookie.domain}:{cookie.name}" for cookie in self.cookiejar)
                cookies = "<curl-cookie-file>" if curl_cookie_file else []
                if not with_curl:
                    cookies = cookie_names
                self.print(
                    "[request]",
                    f"method={'POST' if post else 'GET'}",
                    f"transport={'curl' if with_curl else 'urllib'}",
                    f"url={redact_url(url)}",
                    f"headers={redact_headers(effective_headers)}",
                    f"cookies={cookies}",
                    f"proxy={redact_proxy(self.proxy)}",
                    f"attempts={n_attempts}",
                    force=True,
                )
            attempt = 0
            while attempt < n_attempts:
                page, self.error, response, last_url, proxy = None, None, None, None, None
                attempt_delay = self.attempt_delay * attempt / n_attempts
                try:
                    request = urllib.request.Request(url, headers=headers) if headers else url

                    time_start = datetime.utcnow()

                    time_out = time_out or self.time_out
                    if self.proxer:
                        time_out = min(time_out, self.proxer.time_limit)
                    proxy = self.proxy

                    if with_curl:
                        response = curl_response(
                            url,
                            headers=headers,
                            cookie_file=curl_cookie_file,
                            curl_args=curl_args,
                            post=post_urlencoded if post else None,
                            budget=budget,
                        )
                        with response:
                            page = response.read()
                            if response.code != 200:
                                response.bounded_body = page
                                raise CurlFailedResponse(response)
                        last_url = url
                    else:
                        with open_response(
                            self.opener,
                            request,
                            budget,
                            data=post_urlencoded if post else None,
                            timeout=time_out,
                        ) as response:
                            if isinstance(response, urllib.error.HTTPError):
                                response.bounded_body = _read_error_body(response, budget)
                                raise response
                            last_url = response.geturl()
                            if not return_last_url:
                                page = read_body(response, budget)

                    if return_last_url:
                        return last_url
                except AssertionError, ResponseLimitError:
                    raise
                except Exception as err:
                    with_error_code = isinstance(err, (urllib.error.HTTPError, CurlFailedResponse))
                    error_code = err.code if with_error_code else None
                    if ignore_codes and error_code in ignore_codes and err.bounded_body is not None:
                        force_json = False
                        response = err
                        page = err.bounded_body
                    elif raise_codes and error_code in raise_codes:
                        error_exception = FailOnGetResponse(err)
                        if self.proxer:
                            with budget.activate():
                                self.proxer.ok(proxy=str(proxy), time_response=datetime.utcnow() - time_start)
                        if self.cache_errors and error_exception.response is not None:
                            response_content_type = err.info().get("Content-Type") if hasattr(err, "info") else None
                            write_cache(error_exception.response, err, response_content_type, failed=True)
                        raise_fail(err, error_exception)
                    else:
                        self.print(f"[error] code = {error_code}, response = {str(err)[:200]}")
                        self.error = err
                        with budget.activate():
                            proxy_failed = self.proxy_fail(proxy)

                        error_exception = FailOnGetResponse(err)

                        if additional_attempts and error_code in additional_attempts:
                            additional_attempt = additional_attempts[error_code]
                            if additional_attempt["count"] > 0 and (
                                "func" not in additional_attempt or additional_attempt["func"](error_exception)
                            ):
                                additional_attempt["count"] -= 1
                                attempt -= 1
                                with budget.lock(self.additional_lock):
                                    budget.wait(additional_delay)
                        elif proxy_failed:
                            attempt -= 1

                        attempt += 1
                        if attempt < n_attempts:
                            if on_retry is not None:
                                on_retry(error_exception)
                            budget.wait(attempt_delay)
                            continue
                        if (fp := os.environ.get("REQUESTER_PAGE_ON_FAIL")) and error_exception.response:
                            with open(fp, "w") as fo:
                                fo.write(error_exception.response)
                        if self.cache_errors and error_exception.response is not None:
                            response_content_type = err.info().get("Content-Type") if hasattr(err, "info") else None
                            write_cache(error_exception.response, err, response_content_type, failed=True)
                        if self.assert_on_fail:
                            raise_fail(err, error_exception)
                        else:
                            traceback.print_exc()
                        return None
                break

            self.time_response = datetime.utcnow() - time_start
            if page and self.verify_word and self.verify_word not in page:
                raise NoVerifyWord(f"No verify word '{self.verify_word}', size page = {len(page):d}")

            response_content_type = response.info().get("Content-Type")
            if verbose:
                self.print(
                    "[response]",
                    f"code={response.code}",
                    f"url={redact_url(last_url)}",
                    f"headers={redact_headers(response.info())}",
                    f"size={len(page) if page is not None else 0}",
                    f"elapsed={self.time_response.total_seconds():.3f}s",
                    force=True,
                )
            if self.proxer and not self.error:
                with budget.activate():
                    self.proxer.ok(proxy=str(proxy), time_response=self.time_response)

            write_cache(page, response, response_content_type)
            page = decode_response_page(page, response_content_type)

        self.file_cache_clear()

        if last_info:
            self.last_page = page
            if is_ref_url:
                self.ref_url = self.last_url
            self.response = response
            self.last_url = last_url

        if page and return_json:
            if (response_content_type and response_content_type.startswith("application/json")) or force_json:
                page = json.loads(page)
            else:
                page = {"page": page, "__no_json": True}

        if not return_url and not return_code:
            return page
        ret = [page]
        if return_url:
            ret += [last_url]
        if return_code:
            ret += [response.code]
        return ret

    @property
    def current_url(self):
        return self.last_url

    def head(self, url):
        budget = RequestBudget(self.request_timeout, self.max_wire_bytes, self.max_body_bytes)
        with open_response(self.opener, url, budget) as response:
            if isinstance(response, urllib.error.HTTPError):
                response.bounded_body = _read_error_body(response, budget)
                raise FailOnGetResponse(response) from response
            response.getheaders()

    def geturl(self, url, time_out=None):
        try:
            budget = RequestBudget(self.request_timeout, self.max_wire_bytes, self.max_body_bytes)
            with open_response(self.opener, url, budget, timeout=time_out) as response:
                if not isinstance(response, urllib.error.HTTPError):
                    return response.geturl()
        except urllib.error.URLError, http.client.RemoteDisconnected:
            return None

    def get_link_by_text(self, text, page=None):
        if page is None:
            page = self.last_page
        match = re.search(
            r"""
            <a[^>]*href="(?P<href>[^"]*)"[^>]*>\s*
                (?:</?[^a][^>]*>\s*)*
                {}
            """.format(text.replace(" ", r"\s")),
            page,
            re.VERBOSE,
        )
        if not match:
            return None
        return match.group("href")

    def get_link_by_text_and_go_if_exist(self, text):
        url = self.get_link_by_text(text)
        if url:
            self.get(url)
        return self.last_page

    def form(self, page=None, name=None, action="", limit=1, fid=None, selectors=(), enctype=False):
        if page is None:
            page = self.last_page
        selectors = list(selectors)
        selectors += ['''method=["'](?P<method>post|get)"''']
        if action is not None:
            selectors += [f"""action=["'](?P<url>[^"']*{action}[^"']*)["']"""]
            limit += 1
        if fid is not None:
            selectors.append(f'id="{fid}"')
            limit += 1
        if enctype:
            selectors.append('enctype="(?P<enctype>[^"]*)"')
            limit += 1
        if name is not None:
            selectors.append('name="(?P<name>[^"]*)"')
            limit += 1

        selector = "|[^>]*".join(selectors)
        regex = f"""
            <form([^>]*{selector}){{{limit}}}[^>]*>
            .*?
            </form>
        """
        match = re.search(regex, page, re.DOTALL | re.VERBOSE | re.IGNORECASE)
        if not match:
            return None
        page = match.group()
        result = match.groupdict()
        post = {}
        fields = re.finditer(
            r"""
            (?:
                type=["'](?P<type>[^"']*)["']\s*|
                value=["'](?P<value>[^"']*)["']\s*|
                name=["'](?P<name>[^"']*)["']\s*|
                [-a-z]+=["'][^"']*["']\s*|
                (?P<checked>checked)\s*
            ){2,}""",
            page,
            re.VERBOSE | re.IGNORECASE,
        )

        unchecked = []
        for field in fields:
            field = field.groupdict()
            if field["name"] is None or field["value"] is None:
                continue
            if field["type"] == "checkbox" and field["checked"] is None:
                unchecked.append(field)
            else:
                post[field["name"]] = html.unescape(field["value"])

        fields = re.finditer(r"""<select[^>]*name="(?P<name>[^"]*)"[^>]*>""", page, re.VERBOSE)
        for field in fields:
            post[field.group("name")] = ""

        result["post"] = post
        if unchecked:
            result["unchecked"] = unchecked
        return result

    def submit_form(self, data, *args, url=None, form=None, **kwargs):
        form = form or self.form(*args, **kwargs)
        form["post"].update(data)
        data_urlencoded = urllib.parse.urlencode(form["post"]).encode("utf-8")
        url = url or form.get("url") or self.current_url
        content_type = form.get("enctype")
        ret = {
            "get": lambda: self.get(urllib.parse.urljoin(url, f"?{data_urlencoded}"), content_type=content_type),
            "post": lambda: self.get(url, form["post"], content_type=content_type),
        }[form["method"].lower()]()
        return ret

    def file_cache_clear(self):
        if self.limit_file_cache and self.counter_file_cache % self.limit_file_cache == 0:
            file_list = []
            for file_cache in listdir(self.dir_cache):
                if file_cache.endswith(".meta.json"):
                    continue
                stat_file = stat(self.dir_cache + file_cache)
                file_list.append((stat_file.st_atime, file_cache))
            file_list.sort(reverse=True)
            for _atime, file_cache in file_list[self.limit_file_cache :]:
                remove(self.dir_cache + file_cache)
                metadata_file_cache = self.dir_cache + file_cache + ".meta.json"
                if path.isfile(metadata_file_cache):
                    remove(metadata_file_cache)
        self.counter_file_cache += 1

    def get_raw_cookies(self):
        yield from self.cookiejar

    def get_cookies(self, domain_regex=None):
        return {i.name: i.value for i in self.cookiejar if domain_regex is None or re.search(domain_regex, i.domain)}

    def get_cookie(self, name, *args, **kwargs):
        return self.get_cookies(*args, **kwargs).get(name, None)

    def set_cookie(self, name, value):
        for c in self.cookiejar:
            if c.name == name:
                c.value = value
                self.cookiejar.set_cookie(c)
                self.print("[setcookie]", name)
                break

    def update_cookie(self, c):
        self.cookiejar.set_cookie(c)

    def add_cookie(self, name, value, domain=None, path="/", expires=None):
        if expires is None:
            expires = (datetime.now() + timedelta(days=365)).timestamp()

        c = Cookie(
            version=0,
            name=name,
            value=value,
            port=None,
            port_specified=False,
            domain=domain or urllib.parse.urlparse(self.last_url).netloc,
            domain_specified=False,
            domain_initial_dot=False,
            path=path,
            path_specified=True,
            secure=False,
            expires=expires,
            discard=False,
            comment=None,
            comment_url=None,
            rest={"HttpOnly": None},
            rfc2109=False,
        )
        self.cookiejar.set_cookie(c)

    @staticmethod
    def rand_string(length):
        a = ascii_letters + digits
        return "".join([choice(a) for i in range(length)])

    def save_cookie(self):
        if self.cookie_filename and hasattr(self, "cookiejar"):
            # Serialize writers on a stable lock file while readers see only complete jars.
            with (
                FileLock(f"{self.cookie_filename}.lock", timeout=60),
                TemporaryDirectory(dir=path.dirname(self.cookie_filename)) as directory,
            ):
                temporary = path.join(directory, "cookies.txt")
                self.cookiejar.save(temporary, ignore_discard=True, ignore_expires=True)
                os.replace(temporary, self.cookie_filename)

    def save(self):
        if self.proxer:
            self.proxer.save_data()
        self.save_cookie()

    def duplicate(self, **kwargs):
        ret = copy.copy(self)
        for k, v in kwargs.items():
            setattr(ret, k, v)
        ret.init_opener()
        return ret

    def set_attributes(self, **kwargs):
        orig_attributes = {}
        for field, value in kwargs.items():
            orig_attributes[field] = getattr(self, field, None)
            setattr(self, field, value)
        self.orig_attributes = orig_attributes

    def restore_attributes(self):
        orig_attributes = getattr(self, "orig_attributes", None)
        if orig_attributes:
            for field, value in orig_attributes.items():
                setattr(self, field, value)

    def with_proxy(self, inplace=True, attributes=None, **kwargs):
        return self(
            inplace=inplace,
            proxy=kwargs,
            **(attributes or {}),
        )

    def __call__(self, inplace=True, proxy=None, **kwargs):
        self.save()
        ret = self if inplace else copy.copy(self)
        ret.set_attributes(**kwargs)
        ret.init_opener()
        if proxy is not None:
            ret.set_proxy(True, **proxy)
        return ret

    def __enter__(self):
        return self

    def __exit__(self, *err):
        self.save()
        self.restore_attributes()
        self.init_opener()

    def cleanup(self):
        self.save()

        if not isdir(self.dir_cache):
            return

        for file_cache in listdir(self.dir_cache):
            if file_cache.endswith(".meta.json"):
                continue
            diff_time = datetime.now() - datetime.fromtimestamp(getctime(self.dir_cache + file_cache))
            if diff_time.seconds >= self.cache_timeout:
                remove(self.dir_cache + file_cache)
                metadata_file_cache = self.dir_cache + file_cache + ".meta.json"
                if path.isfile(metadata_file_cache):
                    remove(metadata_file_cache)


def create_requester():
    req = requester(
        cookie_filename=os.environ.get("REQUESTER_COOKIE_FILENAME", "sharedfiles/cookies.txt"),
        proxy_filepath="sharedfiles/proxy",
    )
    req.caching = "REQUESTER_CACHING" in os.environ
    req.time_out = 45
    req.debug_output = "REQUESTER_DEBUG" in os.environ
    return req


class _SharedRequester(Proxy):
    """Anonymous downloads can run before the parser's cookies and proxies are initialized."""

    get_safe = requester.get_safe


REQ = _SharedRequester(create_requester)
