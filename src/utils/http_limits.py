"""Size and deadline limits for ordinary HTTP clients."""

import http.client
import socket
import zlib
from compression import zstd
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, suppress
from contextvars import ContextVar
from functools import lru_cache
from gzip import GzipFile
from io import BytesIO
from os import getpid
from threading import BoundedSemaphore, Timer
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPCookieProcessor, HTTPHandler, HTTPRedirectHandler, HTTPSHandler, build_opener

import brotli

CHUNK_SIZE = 64 * 1024
DEFAULT_WIRE_BYTES = 64 * 1024 * 1024
DEFAULT_BODY_BYTES = 128 * 1024 * 1024
DEFAULT_TIMEOUT = 15 * 60

_deadline = ContextVar("http_deadline", default=float("inf"))
_connection_scope = ContextVar("http_connection_scope")


class ResponseLimitError(Exception):
    pass


class ResponseSizeLimitError(ResponseLimitError):
    pass


class RequestBudget:
    def __init__(
        self, timeout=DEFAULT_TIMEOUT, wire_bytes=DEFAULT_WIRE_BYTES, body_bytes=DEFAULT_BODY_BYTES, *, limiter=None
    ):
        self.deadline = min(monotonic() + timeout, _deadline.get())
        self.wire_bytes = wire_bytes
        self.body_bytes = body_bytes
        self.limiter = limiter

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ResponseLimitError("HTTP operation timed out")
        return remaining

    def wait(self, seconds):
        sleep(min(seconds, self.remaining()))
        self.remaining()

    @contextmanager
    def lock(self, lock):
        with self.activate(), deadline_lock(lock):
            self.remaining()
            yield

    @contextmanager
    def activate(self):
        self.remaining()
        token = _deadline.set(self.deadline)
        try:
            yield
        finally:
            _deadline.reset(token)
            self.remaining()


@contextmanager
def deadline_lock(lock):
    remaining = _deadline.get() - monotonic()
    if remaining <= 0 or not lock.acquire(timeout=-1 if remaining == float("inf") else remaining):
        raise ResponseLimitError("HTTP operation timed out waiting for a lock")
    try:
        yield
    finally:
        lock.release()


@lru_cache(maxsize=1)
def _dns_pool(pid):
    # DNS can outlive a request. Keep both the threads and outstanding lookups bounded.
    return ThreadPoolExecutor(max_workers=8, thread_name_prefix="http-dns"), BoundedSemaphore(8)


def _shutdown(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _connect(address, timeout, source_address=None):
    budget, stack = _connection_scope.get()
    pool, slots = _dns_pool(getpid())
    if not slots.acquire(timeout=min(timeout, budget.remaining())):
        raise TimeoutError("HTTP DNS lookup timed out")
    try:
        lookup = pool.submit(socket.getaddrinfo, *address, type=socket.SOCK_STREAM)
    except BaseException:
        slots.release()
        raise
    lookup.add_done_callback(lambda _: slots.release())
    answers = lookup.result(timeout=min(timeout, budget.remaining()))

    error = OSError("No address for HTTP connection")
    for family, kind, protocol, _, sockaddr in answers:
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(min(timeout, budget.remaining()))
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            # Keep the deadline effective through proxy CONNECT, TLS and buffered reads.
            guard = stack.enter_context(sock.dup())
            timer = Timer(budget.remaining(), _shutdown, args=(guard,))
            timer.start()
            stack.callback(timer.join)
            stack.callback(timer.cancel)
            return sock
        except OSError as exc:
            error = exc
            sock.close()
        except BaseException:
            sock.close()
            raise
    raise error


class _BoundedHTTPResponse(http.client.HTTPResponse):
    redirecting = False

    def read(self, amt=None):
        if amt is None and self.redirecting:
            return b""
        return super().read(amt)


class _BoundedHTTPConnection(http.client.HTTPConnection):
    response_class = _BoundedHTTPResponse

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _connect

    def endheaders(self, *args, **kwargs):
        budget, _ = _connection_scope.get()
        if budget.limiter is None:
            return super().endheaders(*args, **kwargs)
        # http.client normally connects on the first write. Finish TCP/TLS before pacing it.
        if self.sock is None:
            self.connect()
        with budget.limiter.limit_send(budget):
            return super().endheaders(*args, **kwargs)


class _BoundedHTTPSConnection(http.client.HTTPSConnection, _BoundedHTTPConnection):
    pass


class _BoundedHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_BoundedHTTPConnection, req)


class _BoundedHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_BoundedHTTPSConnection, req, context=self._context)


class _BoundedRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in {"http", "https"}:
            raise HTTPError(req.full_url, code, "Unsupported HTTP redirect scheme", headers, fp)
        redirect = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirect is not None:
            # urllib otherwise drains the redirect body before following Location.
            fp.redirecting = True
        return redirect


def build_bounded_opener(cookiejar=None, *, context=None):
    return build_opener(
        HTTPCookieProcessor(cookiejar),
        _BoundedHTTPHandler(),
        _BoundedHTTPSHandler(context=context),
        _BoundedRedirectHandler(),
    )


@contextmanager
def open_response(opener, url, budget, *, data=None, timeout=None):
    if urlsplit(url if isinstance(url, str) else url.full_url).scheme not in {"http", "https"}:
        raise ValueError("Expected an HTTP URL")
    with ExitStack() as stack:
        token = _connection_scope.set((budget, stack))
        stack.callback(_connection_scope.reset, token)
        try:
            remaining = budget.remaining()
            try:
                response = opener.open(url, data, timeout=remaining if timeout is None else min(timeout, remaining))
            except HTTPError as error:
                response = error
            with closing(response):
                yield response
        finally:
            budget.remaining()


class _BodyReader:
    def __init__(self, response, budget, *, count_wire=True):
        self.read_chunk = getattr(response, "read1", response.read)
        self.budget = budget
        self.count_wire = count_wire

    def read(self, size):
        size = min(size, CHUNK_SIZE)
        if not self.count_wire:
            self.budget.remaining()
            return self.read_chunk(size)
        data = bytearray()
        while len(data) < size:
            self.budget.remaining()
            chunk = self.read_chunk(min(size - len(data), self.budget.wire_bytes + 1))
            if not chunk:
                break
            if len(chunk) > self.budget.wire_bytes:
                raise ResponseSizeLimitError("HTTP response exceeds the transfer limit")
            self.budget.wire_bytes -= len(chunk)
            data.extend(chunk)
        return bytes(data)


def _decode_body(reader, encoding, budget, limit):
    body = BytesIO()

    def chunk_size():
        return min(CHUNK_SIZE, limit - body.tell() + 1)

    def append(data):
        budget.remaining()
        remaining = limit - body.tell() - len(data)
        if remaining < 0:
            raise ResponseSizeLimitError("HTTP response exceeds the decoded size limit")
        # Each layer gets the same cap. The largest output counts against retries.
        budget.body_bytes = min(budget.body_bytes, remaining)
        body.write(data)

    if encoding in {"gzip", "x-gzip", "zstd"}:
        if encoding != "zstd":
            stream = GzipFile(fileobj=reader)
        else:
            stream = zstd.ZstdFile(reader, options={zstd.DecompressionParameter.window_log_max: 27})
        with stream as decoded:
            while chunk := decoded.read1(chunk_size()):
                append(chunk)
    elif encoding == "deflate":
        first = reader.read(CHUNK_SIZE)
        # Both zlib-wrapped and raw deflate occur in HTTP responses.
        wrapped = len(first) >= 2 and first[0] & 15 == 8 and int.from_bytes(first[:2]) % 31 == 0
        decoder = zlib.decompressobj(zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)
        chunk = first
        while chunk:
            append(decoder.decompress(chunk, chunk_size()))
            if decoder.eof:
                break
            chunk = decoder.unconsumed_tail or reader.read(CHUNK_SIZE)
        while not decoder.eof and (chunk := decoder.decompress(b"", chunk_size())):
            append(chunk)
        if not decoder.eof:
            raise ValueError("Incomplete deflate response")
        # Finish counting transfer bytes after the decoder has reached EOF.
        while reader.read(CHUNK_SIZE):
            pass
    elif encoding == "br":
        decoder = brotli.Decompressor()
        while chunk := reader.read(CHUNK_SIZE):
            while decoded := decoder.process(chunk, chunk_size()):
                append(decoded)
                chunk = b""
        if not decoder.is_finished():
            raise ValueError("Incomplete Brotli response")
    elif encoding in {"", "identity"}:
        while chunk := reader.read(chunk_size()):
            append(chunk)
    else:
        raise http.client.HTTPException("Unsupported HTTP content encoding")
    body.seek(0)
    return body


def read_body(response, budget):
    """Read and decode in chunks. The caller owns and closes the response."""
    if response.code < 200 or response.code in {204, 205, 304}:
        budget.remaining()
        return b""

    headers = response.info()
    start_wire_bytes = budget.wire_bytes
    try:
        length = headers.get("Content-Length", "")
        length = int(length) if length.isdecimal() and not headers.get("Transfer-Encoding") else None
        if length is not None and length > start_wire_bytes:
            raise ResponseSizeLimitError("HTTP response exceeds the transfer limit")
        if isinstance(headers, http.client.HTTPMessage):
            encoding = ",".join(headers.get_all("Content-Encoding", []))
        else:
            encoding = headers.get("Content-Encoding", "")
        encodings = encoding.lower().split(",")
        if len(encodings) > 5:
            raise ResponseLimitError("HTTP response has too many content encodings")
        limit = budget.body_bytes
        reader = _BodyReader(response, budget)
        for encoding in reversed(encodings):
            body = _decode_body(reader, encoding.strip(), budget, limit)
            reader = _BodyReader(body, budget, count_wire=False)
    except OSError, EOFError, ValueError, brotli.error, zlib.error, zstd.ZstdError:
        raise http.client.HTTPException("Invalid or incomplete HTTP response body") from None
    if length is not None and start_wire_bytes - budget.wire_bytes != length:
        raise http.client.HTTPException("Incomplete HTTP response")
    budget.remaining()
    return body.getvalue()
