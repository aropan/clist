"""Bounded HTTP downloads of URLs received from external services."""

import ipaddress
import re
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, suppress
from functools import cache, lru_cache
from http.client import HTTPException
from os import getpid
from threading import Timer
from time import monotonic
from urllib.parse import urlsplit

import requests
import urllib3
from requests.adapters import HTTPAdapter
from requests.utils import DEFAULT_PORTS, prepend_scheme_if_needed


class ExternalRequestError(Exception):
    pass


class UnsafeURL(ExternalRequestError):
    pass


class _ProxyConnectionError(ExternalRequestError):
    pass


class _ProxyTunnelError(_ProxyConnectionError):
    pass


def _origin(url):
    if not isinstance(url, str) or re.search(r"[\x00-\x20\x7f\\]", url):
        raise UnsafeURL("Invalid external URL")
    try:
        parsed = urlsplit(url)
        port = DEFAULT_PORTS[parsed.scheme]
        host = (parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
        if not host or "%" in host or "@" in parsed.netloc or parsed.port not in (None, port):
            raise UnsafeURL("Invalid external URL origin")
    except (KeyError, ValueError) as error:
        raise UnsafeURL("Invalid external URL") from error
    return parsed.scheme, host


def _allowed(scheme, host, origins):
    return origins is None or any(
        scheme == allowed_scheme and (host.endswith(pattern[1:]) if pattern.startswith("*.") else host == pattern)
        for allowed_scheme, pattern in origins
    )


@lru_cache(maxsize=1)
def _resolver(pid):
    # A forked worker cannot use the parent process's resolver threads.
    return ThreadPoolExecutor(max_workers=8, thread_name_prefix="outbound-dns")


@cache
def _tls_context():
    context = ssl.create_default_context(cafile=requests.certs.where())
    context.hostname_checks_common_name = False
    return context


def _shutdown(sock):
    with suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


class _SafeAdapter(HTTPAdapter):
    def __init__(self, origins, max_bytes, deadline, *, proxy=None, replace_proxy=None):
        super().__init__()
        self.origins = None if origins is None else [_origin(url) for url in origins]
        self.max_bytes = max_bytes
        self.deadline = deadline
        self.https_seen = False
        self.replace_proxy = replace_proxy
        self._set_proxy(proxy)

    def _set_proxy(self, proxy):
        self.proxy = proxy
        if proxy:
            proxy_url = prepend_scheme_if_needed(proxy, "http")
            self.proxy_url = urlsplit(proxy_url)
            if self.proxy_url.scheme != "http" or not self.proxy_url.hostname:
                raise ValueError("Expected an HTTP proxy for external downloads")
            self.tunnel_headers = self.proxy_headers(proxy_url)

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ExternalRequestError("External download timed out")
        return remaining

    def resolve(self, host, port):
        # getaddrinfo has no timeout. Only DNS may outlive the caller, in a bounded pool.
        lookup = _resolver(getpid()).submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        try:
            return lookup.result(timeout=self.remaining())
        except TimeoutError as error:
            raise ExternalRequestError("External download timed out") from error
        finally:
            lookup.cancel()

    def public_addresses(self, host, port):
        answers = self.resolve(host, port)
        for *_, address in answers:
            ip = ipaddress.ip_address(address[0])
            if (
                not ip.is_global
                or ip.is_multicast
                or ip.is_reserved
                or (ip.version == 6 and (ip.is_site_local or ip.ipv4_mapped))
            ):
                raise UnsafeURL("External URL resolves to a non-public address")
        if not answers:
            raise ExternalRequestError("No reachable public address")
        return answers

    def connect(self, answers):
        last_error = None
        for family, kind, proto, _, address in answers:
            timeout = min(5, self.remaining())
            try:
                sock = socket.socket(family, kind, proto)
                try:
                    sock.settimeout(timeout)
                    sock.connect(address)
                    return sock
                except BaseException:
                    sock.close()
                    raise
            except OSError as error:
                last_error = error
        if self.proxy:
            raise _ProxyConnectionError("Unable to connect to external proxy") from last_error
        raise ExternalRequestError("No reachable public address") from last_error

    def send(self, request, **kwargs):
        scheme, host = _origin(request.url)
        if not _allowed(scheme, host, self.origins):
            raise UnsafeURL("External URL origin is not allowed")
        if self.https_seen and scheme != "https":
            raise UnsafeURL("External redirect downgrades HTTPS")
        if self.proxy and scheme != "https":
            raise UnsafeURL("Proxied external downloads require HTTPS")
        self.https_seen = scheme == "https"
        port = DEFAULT_PORTS[scheme]
        addresses = self.public_addresses(host, port)
        if not self.proxy:
            return self._send(request, host, port, self.connect(addresses))
        try:
            return self._send_proxied(request, host, port, addresses)
        except _ProxyConnectionError:
            if self.replace_proxy is None:
                raise
            proxy = self.replace_proxy(self.proxy)
            if not proxy or proxy == self.proxy:
                raise
            self.replace_proxy = None
            self._set_proxy(proxy)
            return self._send_proxied(request, host, port, addresses)

    def _send_proxied(self, request, host, port, addresses):
        try:
            proxy_addresses = self.resolve(self.proxy_url.hostname, self.proxy_url.port or 80)
        except OSError as error:
            raise _ProxyConnectionError("Unable to resolve external proxy") from error

        last_error = None
        # Send a validated IP in CONNECT so the proxy cannot resolve the origin again.
        for tunnel_host in dict.fromkeys(address[0] for *_, address in addresses):
            try:
                return self._send(request, host, port, self.connect(proxy_addresses), tunnel_host)
            except _ProxyTunnelError as error:
                last_error = error
        raise _ProxyConnectionError("Unable to reach external host through proxy") from last_error

    def _send(self, request, host, port, sock, tunnel_host=None):
        with sock, ExitStack() as stack:
            # Keep the deadline through CONNECT, TLS and response reads.
            guard = stack.enter_context(sock.dup())
            timer = Timer(self.remaining(), _shutdown, args=(guard,))
            timer.start()
            try:
                conn = stack.enter_context(
                    closing(urllib3.connection.HTTPConnection(host, port, timeout=min(5, self.remaining())))
                )
                conn.auto_open = False  # Only the validated socket may carry this request.
                if tunnel_host is not None:
                    conn.set_tunnel(tunnel_host, port, headers=self.tunnel_headers)
                    conn.sock = sock
                    try:
                        conn._tunnel()
                    except TimeoutError as error:
                        raise _ProxyConnectionError("External proxy timed out during CONNECT") from error
                    except (OSError, HTTPException) as error:
                        raise _ProxyTunnelError("Unable to open external proxy tunnel") from error
                if self.https_seen:
                    context = _tls_context()
                    sock.settimeout(min(5, self.remaining()))
                    try:
                        sock = stack.enter_context(context.wrap_socket(sock, server_hostname=host))
                    except (ConnectionError, TimeoutError, ssl.SSLEOFError) as error:
                        if tunnel_host is None:
                            raise
                        raise _ProxyConnectionError("External proxy tunnel interrupted during TLS") from error
                conn.sock = sock
                try:
                    conn.request(
                        request.method,
                        request.path_url,
                        body=request.body,
                        headers={**request.headers, "Host": f"[{host}]" if ":" in host else host},
                        preload_content=False,
                        decode_content=False,
                    )
                    raw = conn.getresponse()
                except (ConnectionError, TimeoutError, ssl.SSLEOFError) as error:
                    if tunnel_host is None or request.method not in {"GET", "HEAD"}:
                        raise
                    raise _ProxyConnectionError("External proxy tunnel interrupted before response") from error
                with self.build_response(request, raw) as response:
                    response.raise_for_status()
                    response._content = self.read_body(response)
                response._content_consumed = True
                return response
            finally:
                timer.cancel()
                timer.join()
                self.remaining()

    def read_body(self, response):
        if response.request.method == "HEAD" or response.is_redirect:
            return b""
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ExternalRequestError("Unexpected compressed external response")
        length = response.headers.get("Content-Length")
        if length is not None and (not length.isdecimal() or int(length) > self.max_bytes):
            raise ExternalRequestError("External response is too large")
        content = bytearray()
        while len(content) <= self.max_bytes:
            chunk = response.raw.read1(min(65536, self.max_bytes + 1 - len(content)), decode_content=False)
            if not chunk:
                return bytes(content)
            content.extend(chunk)
        raise ExternalRequestError("External response is too large")


def _session_for(url, allowed_origins, max_bytes, deadline, *, proxy=None, replace_proxy=None):
    _origin(url)  # Reject ambiguous input before requests normalizes it.
    adapter = _SafeAdapter(allowed_origins, max_bytes, deadline, proxy=proxy, replace_proxy=replace_proxy)
    session = requests.Session()
    session.trust_env = False
    session.max_redirects = 5
    session.headers["Accept-Encoding"] = "identity"
    for scheme in DEFAULT_PORTS:
        session.mount(f"{scheme}://", adapter)
    return session
