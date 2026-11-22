import io
import socket
import ssl
from contextlib import suppress
from email.message import Message
from http.client import RemoteDisconnected
from http.cookiejar import CookieJar
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
from unittest import mock

import pytest
import urllib3
from django.test import SimpleTestCase

from utils.requester import REQ, ExternalRequestError, UnsafeURL, requester
from utils.requester.safe import _SafeAdapter


def dns_answer(address, port=443):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))


def http_response(content=b"ok", status=200, headers=None):
    body = io.BytesIO(content)
    message = Message()
    for name, value in (headers or {}).items():
        message[name] = value
    return urllib3.HTTPResponse(
        body=body,
        status=status,
        headers=headers,
        preload_content=False,
        original_response=SimpleNamespace(msg=message, isclosed=lambda: body.closed, close=body.close),
    )


class SafeHttpTest(SimpleTestCase):
    def setUp(self):
        self.dns = self.enterContext(mock.patch("socket.getaddrinfo", return_value=[dns_answer("93.184.216.34")]))
        self.socket = self.enterContext(mock.patch("socket.socket"))
        self.tls = self.enterContext(mock.patch.object(ssl.SSLContext, "wrap_socket", autospec=True))
        self.conn = self.enterContext(mock.patch("urllib3.connection.HTTPConnection")).return_value
        self.conn.getresponse.return_value = http_response()

    def test_public_download_pins_ip_and_retains_tls_hostname(self):
        response = REQ.get_safe("https://judge.example/source", allowed_origins=["https://judge.example"])

        assert b"".join(response.iter_content()) == b"ok"
        self.socket.return_value.connect.assert_called_once_with(("93.184.216.34", 443))
        context = self.tls.call_args.args[0]
        assert context.check_hostname
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert self.tls.call_args.kwargs["server_hostname"] == "judge.example"
        assert self.conn.request.call_args.kwargs["headers"]["Host"] == "judge.example"

    def test_any_non_public_dns_answer_blocks_connection(self):
        for address in ("127.0.0.1", "::1", "fec0::1"):
            with self.subTest(address=address):
                self.dns.return_value = [dns_answer("93.184.216.34"), dns_answer(address)]
                with pytest.raises(UnsafeURL):
                    REQ.get_safe("https://judge.example/", allowed_origins=None)
        self.socket.assert_not_called()

    def test_proxy_tries_next_validated_ip_with_original_tls_hostname(self):
        client = requester.__new__(requester)
        client.proxy = "proxy.example:8080"
        addresses = ["93.184.216.34", "93.184.216.35"]
        self.dns.side_effect = [[dns_answer(ip) for ip in addresses], [dns_answer("127.0.0.1", 8080)]]
        self.conn._tunnel.side_effect = [OSError("First IP unreachable"), None]

        response = client.get_safe(
            "https://judge.example/source", allowed_origins=["https://judge.example"], with_proxy=True
        )

        assert response.content == b"ok"
        assert self.socket.return_value.connect.call_args_list == [mock.call(("127.0.0.1", 8080))] * 2
        assert self.conn.set_tunnel.call_args_list == [mock.call(ip, 443, headers={}) for ip in addresses]
        self.tls.assert_called_once()
        assert self.tls.call_args.kwargs["server_hostname"] == "judge.example"
        assert self.conn.request.call_args.kwargs["headers"]["Host"] == "judge.example"

    def test_connect_timeout_switches_proxy_with_remaining_deadline(self):
        client = requester.__new__(requester)
        client.proxy = "proxy.example:8080"
        addresses = [dns_answer("93.184.216.34"), dns_answer("93.184.216.35")]
        self.dns.side_effect = [addresses, [dns_answer("127.0.0.1", 8080)], [dns_answer("127.0.0.1", 8081)]]
        now = 100

        def wait_for_connect():
            nonlocal now
            if client.proxy == "proxy.example:8080":
                now += self.conn.sock.settimeout.call_args.args[0]
                raise TimeoutError("Proxy did not answer CONNECT")

        def rotate(*args, **kwargs):
            client.proxy = "proxy.example:8081"

        self.conn._tunnel.side_effect = wait_for_connect
        with (
            mock.patch("utils.http_limits.monotonic", side_effect=lambda: now),
            mock.patch("utils.requester.safe.monotonic", side_effect=lambda: now),
            mock.patch.object(client, "proxy_fail", side_effect=rotate) as proxy_fail,
        ):
            response = client.get_safe(
                "https://judge.example/source", allowed_origins=["https://judge.example"], with_proxy=True, timeout=8
            )

        assert response.content == b"ok"
        proxy_fail.assert_called_once_with("proxy.example:8080", force=True)
        assert self.socket.return_value.connect.call_args_list == [
            mock.call(("127.0.0.1", port)) for port in (8080, 8081)
        ]
        self.socket.return_value.settimeout.assert_called_with(3)

    def test_proxy_failover_after_tls_reset(self):
        client = requester.__new__(requester)
        client.proxy = "proxy.example:8080"
        addresses = [dns_answer("93.184.216.34"), dns_answer("93.184.216.35")]
        self.dns.side_effect = [addresses, [dns_answer("127.0.0.1", 8080)], [dns_answer("127.0.0.1", 8081)]]
        self.tls.side_effect = [ConnectionResetError(), self.tls.return_value]

        def rotate(*args, **kwargs):
            client.proxy = "proxy.example:8081"

        with mock.patch.object(client, "proxy_fail", side_effect=rotate) as proxy_fail:
            response = client.get_safe(
                "https://judge.example/source", allowed_origins=["https://judge.example"], with_proxy=True
            )

        assert response.content == b"ok"
        proxy_fail.assert_called_once_with("proxy.example:8080", force=True)
        assert self.socket.return_value.connect.call_args_list == [
            mock.call(("127.0.0.1", port)) for port in (8080, 8081)
        ]
        self.conn.request.assert_called_once()

    def test_proxy_does_not_retry_an_invalid_certificate(self):
        client = requester.__new__(requester)
        client.proxy = "proxy.example:8080"
        addresses = [dns_answer("93.184.216.34"), dns_answer("93.184.216.35")]
        self.dns.side_effect = [addresses, [dns_answer("127.0.0.1", 8080)]]
        error = ssl.SSLCertVerificationError("Invalid certificate")
        self.tls.side_effect = error

        with mock.patch.object(client, "proxy_fail") as proxy_fail, pytest.raises(ExternalRequestError) as caught:
            client.get_safe("https://judge.example/source", allowed_origins=["https://judge.example"], with_proxy=True)

        assert caught.value.__cause__ is error
        proxy_fail.assert_not_called()
        self.conn._tunnel.assert_called_once_with()
        self.conn.request.assert_not_called()

    def test_proxy_disconnect_before_headers_retries_only_safe_methods(self):
        client = requester.__new__(requester)
        for method in ("GET", "HEAD", "POST"):
            client.proxy = "proxy.example:8080"
            self.conn.request.reset_mock()
            self.conn.getresponse.side_effect = [RemoteDisconnected(), http_response()]

            def rotate(*args, **kwargs):
                client.proxy = "proxy.example:8081"

            with self.subTest(method=method), mock.patch.object(client, "proxy_fail", side_effect=rotate) as proxy_fail:
                options = {"method": method, "allowed_origins": ["https://judge.example"], "with_proxy": True}
                if method == "POST":
                    with pytest.raises(ExternalRequestError):
                        client.get_safe("https://judge.example/login", post={"field": "value"}, **options)
                    proxy_fail.assert_not_called()
                    self.conn.request.assert_called_once()
                else:
                    response = client.get_safe("https://judge.example/source", **options)
                    assert response.status_code == 200
                    assert [call.args for call in self.conn.request.call_args_list] == [(method, "/source")] * 2
                    proxy_fail.assert_called_once_with("proxy.example:8080", force=True)

    def test_proxy_failover_retries_redirect_without_repeating_login_post(self):
        client = requester.__new__(requester)
        client.proxy = "proxy.example:8080"
        client.cookiejar = CookieJar()
        client.last_url = "https://judge.example/"
        public = [dns_answer("93.184.216.34")]
        first = [dns_answer("127.0.0.1", 8080)]
        second = [dns_answer("127.0.0.1", 8081)]
        self.dns.side_effect = [public, first, public, first, second]
        self.conn._tunnel.side_effect = [None, OSError("Proxy CONNECT failed"), None]
        self.conn.getresponse.side_effect = [
            http_response(status=302, headers={"Location": "/source"}),
            http_response(),
        ]

        def rotate(*args, **kwargs):
            client.proxy = "proxy.example:8081"

        with mock.patch.object(client, "proxy_fail", side_effect=rotate) as proxy_fail:
            response = client.get_safe(
                "/login",
                post={"field": "value"},
                allowed_origins=["https://judge.example"],
                with_cookies=True,
                with_proxy=True,
            )

        assert response.content == b"ok"
        proxy_fail.assert_called_once_with("proxy.example:8080", force=True)
        assert self.socket.return_value.connect.call_args_list == [
            mock.call(("127.0.0.1", port)) for port in (8080, 8080, 8081)
        ]
        assert [call.args for call in self.conn.request.call_args_list] == [("POST", "/login"), ("GET", "/source")]

    def test_unsupported_scheme_and_unapproved_origin_are_rejected_before_dns(self):
        for url in ("file:///etc/passwd", "https://judge.example.evil/"):
            with self.subTest(url=url), pytest.raises(UnsafeURL):
                REQ.get_safe(url, allowed_origins=["https://judge.example"])
        self.dns.assert_not_called()
        self.socket.assert_not_called()

    def test_redirect_rechecks_origin_and_dns(self):
        public = [dns_answer("93.184.216.34")]
        for location, answers in (
            ("https://other.example/", [public]),
            ("/next", [public, [dns_answer("127.0.0.1")]]),
            ("http://judge.example/next", [public]),
        ):
            with self.subTest(location=location):
                self.socket.reset_mock()
                self.dns.side_effect = answers
                self.conn.getresponse.return_value = http_response(status=302, headers={"Location": location})

                with pytest.raises(UnsafeURL):
                    REQ.get_safe(
                        "https://judge.example/", allowed_origins=["https://judge.example", "http://judge.example"]
                    )

                assert self.socket.call_count == 1

    def test_streamed_response_cannot_exceed_size_limit(self):
        self.conn.getresponse.return_value = http_response(b"123456789")
        with pytest.raises(ExternalRequestError, match="too large"):
            REQ.get_safe("https://judge.example/", allowed_origins=None, max_bytes=4)

    def test_charset_uses_headers_and_html_metadata_without_source_code_override(self):
        client = requester.__new__(requester)
        client.cookiejar = CookieJar()
        client.last_url = "https://judge.example/"
        for encoding, content_type, metadata in (
            ("utf-8", "text/html", '<meta charset="utf-8">'),
            ("cp1251", "text/html", '<meta http-equiv="Content-Type" content="text/html; charset=windows-1251">'),
            ("cp1251", "text/html; charset=windows-1251", '<meta charset="utf-8">'),
        ):
            with self.subTest(encoding=encoding, content_type=content_type):
                page = (
                    '<html><head><!-- <meta charset="latin1"> -->'
                    f"{metadata}</head><body><pre>Привет # charset =latin1</pre></body></html>"
                )
                self.conn.getresponse.return_value = http_response(
                    page.encode(encoding), headers={"Content-Type": content_type}
                )

                response = client.get_safe(
                    "https://judge.example/source", allowed_origins=["https://judge.example"], with_cookies=True
                )

                assert response.text == client.last_page == page

    def test_redirect_does_not_forward_cookies_to_another_origin(self):
        client = requester.__new__(requester)
        client.cookiejar = CookieJar()
        client.last_url = "https://judge.example/"
        redirect = http_response(
            status=302, headers={"Set-Cookie": "session=example; Path=/; Secure", "Location": "/source"}
        )
        self.conn.getresponse.side_effect = [
            redirect,
            http_response(status=302, headers={"Location": "https://cdn.example/source"}),
            http_response(
                '<meta charset="windows-1251">Привет'.encode("cp1251"), headers={"Content-Type": "text/html"}
            ),
            http_response(b"public"),
        ]
        with mock.patch.object(redirect, "read") as read_redirect_body:
            response = client.get_safe(
                "/login",
                post={"field": "value"},
                with_cookies=True,
                allowed_origins=["https://judge.example", "https://cdn.example"],
            )
        read_redirect_body.assert_not_called()
        assert response.text == client.last_page == '<meta charset="windows-1251">Привет'
        assert client.last_url == "https://cdn.example/source"
        calls = self.conn.request.call_args_list
        assert calls[0].args[0] == "POST"
        assert calls[1].args[0] == "GET"
        assert calls[1].kwargs["headers"]["Cookie"] == "session=example"
        assert "Cookie" not in calls[2].kwargs["headers"]

        public = client.get_safe("https://judge.example/avatar", allowed_origins=None)
        assert public.content == b"public"
        assert "Cookie" not in self.conn.request.call_args.kwargs["headers"]
        assert client.last_url == response.url


class SafeHttpConnectionTest(SimpleTestCase):
    def test_failover_connects_only_to_addresses_from_the_original_lookup(self):
        with (
            mock.patch(
                "socket.getaddrinfo", side_effect=[[dns_answer("93.184.216.34", 80), dns_answer("93.184.216.35", 80)]]
            ) as lookup,
            mock.patch("socket.socket") as create_socket,
            mock.patch.dict("os.environ", {"HTTP_PROXY": "http://127.0.0.1:8080"}),
        ):
            first, second = mock.MagicMock(), mock.MagicMock()
            create_socket.side_effect = [first, second]
            first.connect.side_effect = ConnectionRefusedError()
            second.__enter__.return_value = second
            second.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

            assert REQ.get_safe("http://judge.example/", allowed_origins=None).content == b"ok"

        lookup.assert_called_once_with("judge.example", 80, type=socket.SOCK_STREAM)
        first.connect.assert_called_once_with(("93.184.216.34", 80))
        second.connect.assert_called_once_with(("93.184.216.35", 80))

    def test_deadline_interrupts_slow_headers(self):
        done = Event()
        client, server = socket.socketpair()
        with (
            client,
            server,
            mock.patch.object(_SafeAdapter, "public_addresses", return_value=[dns_answer("93.184.216.34", 80)]),
            mock.patch.object(_SafeAdapter, "connect", return_value=client),
        ):

            def send_headers():
                with suppress(OSError):
                    server.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
                    for _ in range(100):
                        if done.wait(0.02):
                            return
                        server.sendall(b"x")
                    server.sendall(b"\r\n\r\n")

            writer = Thread(target=send_headers)
            writer.start()
            start = monotonic()
            try:
                with pytest.raises(ExternalRequestError, match="timed out"):
                    REQ.get_safe("http://judge.example/", method="HEAD", allowed_origins=None, timeout=0.15)
                assert monotonic() - start < 1
            finally:
                done.set()
                writer.join()
