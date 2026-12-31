import gzip
import signal
import subprocess
import sys
import zlib
from compression import zstd
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import brotli
import pytest
from django.test import SimpleTestCase

from utils.http_limits import RequestBudget, ResponseLimitError, ResponseSizeLimitError
from utils.proxy_list import ProxyList
from utils.requester import CachedResponse, FailOnGetResponse, Proxer, curl_response, requester

URL = "https://judge.example/standings"


def response(body, **headers):
    result = CachedResponse(body, URL)
    result.headers = headers
    return result


class RequestLimitsTest(SimpleTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.req = requester(proxy=False, cookie_filename=f"{directory}/cookies.txt", caching=True)
        self.req.cookie_filename = None
        self.req.dir_cache = f"{directory}/cache/"
        self.req.time_sleep = 0
        self.req.max_body_bytes = 32

    def test_supported_compression_and_decoded_limit(self):
        raw_deflate = partial(zlib.compress, wbits=-zlib.MAX_WBITS)
        for encoding, compress in (
            ("gzip", gzip.compress),
            ("x-gzip", gzip.compress),
            ("gzip, br", lambda data: brotli.compress(gzip.compress(data))),
            ("deflate", zlib.compress),
            ("deflate", raw_deflate),
            ("br", brotli.compress),
            ("zstd", zstd.compress),
        ):
            with self.subTest(encoding=encoding):
                ok = response(compress(b"x" * 32), **{"Content-Encoding": encoding})
                overflow = response(compress(b"x" * 33), **{"Content-Encoding": encoding})
                self.req.opener.open = Mock(side_effect=[ok, overflow])
                assert self.req.get(URL, caching=False) == "x" * 32
                with pytest.raises(ResponseSizeLimitError, match="decoded size limit"):
                    self.req.get(URL, n_attempts=2)
                assert ok.closed
                assert overflow.closed
                assert self.req.opener.open.call_count == 2
                assert not list(Path(self.req.dir_cache).iterdir())

    def test_deflate_stops_decoding_at_eof_and_counts_remaining_transfer_bytes(self):
        decoder = Mock(eof=False)

        def decode(data, max_length):
            assert not decoder.eof
            decoder.eof = True
            decoder.unconsumed_tail = b"tail"
            return b"ok"

        decoder.decompress.side_effect = decode
        body = response(b"input123", **{"Content-Encoding": "deflate", "Content-Length": "8"})
        self.req.opener.open = Mock(return_value=body)
        with (
            patch("utils.http_limits.zlib.decompressobj", return_value=decoder),
            patch("utils.http_limits.CHUNK_SIZE", 4),
        ):
            assert self.req.get(URL, caching=False) == "ok"
        decoder.decompress.assert_called_once()
        assert body.closed

    def test_stacked_encoding_caps_intermediate_output(self):
        self.req.max_body_bytes = 16
        body = response(brotli.compress(gzip.compress(b"ok")), **{"Content-Encoding": "gzip, br"})
        self.req.opener.open = Mock(return_value=body)
        with pytest.raises(ResponseLimitError, match="decoded size limit"):
            self.req.get(URL)
        assert body.closed
        assert not list(Path(self.req.dir_cache).iterdir())

    def test_http_error_wires_are_bounded_without_retry_or_cache(self):
        self.req.cache_errors = True
        self.req.max_wire_bytes = 4
        body = response(b"12345")
        error = HTTPError(URL, 503, "Unavailable", body.headers, body)
        self.req.opener.open = Mock(side_effect=error)
        with pytest.raises(ResponseSizeLimitError, match="transfer limit"):
            self.req.get(URL, ignore_codes={503}, n_attempts=2)
        assert body.closed
        self.req.opener.open.assert_called_once()
        assert not list(Path(self.req.dir_cache).iterdir())

    def test_truncated_http_error_can_retry_by_status(self):
        body = response(b"busy", **{"Content-Length": "8"})
        error = HTTPError(URL, 429, "Too Many Requests", body.headers, body)
        self.req.opener.open = Mock(side_effect=[error, response(b"ok")])
        assert self.req.get(URL, ignore_codes={429}, additional_attempts={429: {"count": 1}}, n_attempts=1) == "ok"
        assert body.closed
        assert self.req.opener.open.call_count == 2

    def test_http_failure_message_omits_credentials_query_and_body(self):
        url = "https://user:password@judge.example/standings?token=private&page=2#fragment"
        for with_curl in (False, True):
            body = CachedResponse(b"forbidden", url, code=403)
            self.req.opener.open = Mock(side_effect=HTTPError(url, 403, "Forbidden", {}, body))
            with (
                self.subTest(with_curl=with_curl),
                patch("utils.requester.curl_response", return_value=body),
                pytest.raises(FailOnGetResponse) as error,
            ):
                self.req.get(url, with_curl=with_curl, n_attempts=1)
            assert str(error.value) == f"FailOnGetResponse: HTTP 403 for {URL}"
            assert error.value.url == url
            assert error.value.response == "forbidden"

    def test_curl_transfer_failure_can_retry_by_http_status(self):
        self.req.max_wire_bytes = 6
        for exit_code, protocol, status in ((56, "1.1", 429), (92, "2", 429), (22, "2", 404), (18, "1.1", 200)):
            replies = [
                (b"busy", f"HTTP/{protocol} {status} \r\nContent-Length: 6\r\n\r\n".encode(), b"200 "),
                (b"ok", b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n", b"000 "),
            ]
            with (
                self.subTest(exit_code=exit_code, status=status),
                patch("utils.requester._capture_curl", side_effect=replies),
                patch("utils.requester.subprocess.Popen") as popen,
            ):
                process = popen.return_value.__enter__.return_value
                process.wait.side_effect = [exit_code, 0]
                process.poll.return_value = 0
                page = self.req.get(
                    URL,
                    with_curl=True,
                    caching=False,
                    ignore_codes={status},
                    additional_attempts={status: {"count": 1}},
                    n_attempts=1,
                )
                assert page == "ok"
                assert popen.call_count == 2

    def test_curl_reports_connect_rejection_but_not_tunnel_success(self):
        for connect_status, expected in ((407, 407), (200, None)):
            with (
                self.subTest(connect_status=connect_status),
                patch("utils.requester._capture_curl", return_value=(b"", b"", f"{connect_status} ".encode())),
                patch("utils.requester.subprocess.Popen") as popen,
            ):
                process = popen.return_value.__enter__.return_value
                process.wait.return_value = process.poll.return_value = 7
                with pytest.raises(FailOnGetResponse) as error:
                    self.req.get(URL, with_curl=True, raise_codes={407}, n_attempts=1)
                assert error.value.code == expected
                assert error.value.response is None

    def test_curl_redirects_keep_transport_options_and_scope_credentials(self):
        targets = ["https://JUDGE.example:443/auth", "https://other.example/final"]
        replies = [
            (b"", f"HTTP/1.1 302 Found\r\nLocation: {target}\r\n\r\n".encode(), 0, 0, target) for target in targets
        ]
        replies.append((b"ok", b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n", 0, 0, ""))
        with patch("utils.requester._curl_transfer", side_effect=replies) as transfer:
            page = self.req.get(
                URL,
                with_curl=True,
                headers={"Authorization": "Basic test"},
                curl_args=(
                    '--header "Cookie: session=test" --ipv4 --tls-max 1.3 --tlsv1.3 --user-agent parser '
                    "--proxy http://proxy.example:8080 --proxy-user proxy:test"
                ),
                n_attempts=1,
            )
        assert page == "ok"
        first, same_origin, other_origin = (call.args[0] for call in transfer.call_args_list)
        for command in (first, same_origin, other_origin):
            assert "--ipv4" in command
            assert "--tlsv1.3" in command
            assert command[command.index("--tls-max") + 1] == "1.3"
            assert command[command.index("--user-agent") + 1] == "parser"
            assert command[command.index("--proxy") + 1] == "http://proxy.example:8080"
            assert command[command.index("--proxy-user") + 1] == "proxy:test"
        assert "Authorization: Basic test" in same_origin
        assert "Cookie: session=test" in same_origin
        assert "Authorization: Basic test" not in other_origin
        assert "Cookie: session=test" not in other_origin

    def test_curl_redirects_share_the_transfer_budget(self):
        self.req.max_wire_bytes = 5
        redirect = b"HTTP/1.1 302 Found\r\nLocation: data//results\r\nContent-Length: 3\r\n\r\n"
        replies = [(b"old", redirect, b"000 https://judge.example/data//results"), (b"", b"", b"000 ")]
        with (
            patch("utils.requester._capture_curl", side_effect=replies) as capture,
            patch("utils.requester.subprocess.Popen") as popen,
        ):
            process = popen.return_value.__enter__.return_value
            process.wait.side_effect = [0, 63]
            process.poll.return_value = 0
            with pytest.raises(ResponseLimitError, match="transfer limit"):
                self.req.get(URL, with_curl=True, n_attempts=2)

        first, second = (call.args[0] for call in popen.call_args_list)
        assert "--no-location" in first
        assert first[first.index("--max-filesize") + 1] == "5"
        assert second[second.index("--max-filesize") + 1] == "2"
        assert second[-1] == "https://judge.example/data//results"
        assert capture.call_args_list[1].args[-1] == capture.call_args_list[0].args[-1] - len(redirect)
        assert not list(Path(self.req.dir_cache).iterdir())

    def test_not_modified_preserves_status_without_reading_a_body(self):
        headers = {"Content-Length": "1024", "Content-Encoding": "br"}
        body = response(b"", **headers)
        self.req.max_wire_bytes = 4
        self.req.opener.open = Mock(side_effect=HTTPError(URL, 304, "Not Modified", headers, body))
        options = {"ignore_codes": {304}, "return_code": True, "caching": False}
        assert self.req.get(URL, **options) == [b"", 304]
        assert body.closed

        raw_headers = b"HTTP/1.1 304 Not Modified\r\nContent-Length: 1024\r\nContent-Encoding: br\r\n\r\n"
        with (
            patch("utils.requester._capture_curl", return_value=(b"", raw_headers, b"000 ")),
            patch("utils.requester.subprocess.Popen") as popen,
        ):
            process = popen.return_value.__enter__.return_value
            process.wait.return_value = process.poll.return_value = 0
            assert self.req.get(URL, with_curl=True, **options) == [b"", 304]

    def test_proxy_lock_uses_request_deadline_before_caching_or_retrying(self):
        proxer = Proxer(str(Path(self.req.dir_cache).parent / "proxies"))
        self.enterContext(patch.object(self.req, "proxer", proxer))
        proxer.add("192.0.2.1:8080")
        self.req.proxy = proxer.get()
        self.req.request_timeout = 2
        self.req.cache_errors = True
        for code in (200, 404, 503):
            with self.subTest(code=code), patch("utils.http_limits.monotonic", return_value=1):
                lock = proxer.lock = Mock()
                lock.acquire.return_value = False
                body = response(b"ok")
                error = HTTPError(URL, code, "Test response", body.headers, body) if code != 200 else None
                self.req.opener.open = Mock(return_value=body, side_effect=error)
                with pytest.raises(ResponseLimitError, match="waiting for a lock"):
                    self.req.get(URL, raise_codes={404}, n_attempts=2)
                lock.acquire.assert_called_once_with(timeout=2)
                self.req.opener.open.assert_called_once()
                assert body.closed
                assert not list(Path(self.req.dir_cache).iterdir())

    def test_curl_drains_normal_headers_and_reaps_on_limit_or_deadline(self):
        launch = subprocess.Popen
        children = []

        def start_child(script, args, **kwargs):
            fd = kwargs["pass_fds"][0]
            child = launch([sys.executable, "-c", script, str(fd)], **kwargs)
            children.append(child)
            return child

        normal_headers = (
            b"HTTP/1.1 103 Early Hints\r\n\r\n"
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
            + b"".join(f"X-Test-{index}: ok\r\n".encode() for index in range(101))
            + b"\r\n"
        )
        normal = (
            "import os, sys; "
            "os.write(2, b'diagnostic'); "
            f"os.write(int(sys.argv[1]), {normal_headers!r}); "
            "os.write(1, b'ok')"
        )
        with (
            patch("utils.requester.subprocess.Popen", side_effect=partial(start_child, normal)),
            curl_response(URL, budget=RequestBudget(wire_bytes=2)) as result,
        ):
            assert result.read() == b"ok"
            assert result.code == 200
            assert result.info()["Content-Type"] == "text/plain"
            assert result.info()["X-Test-100"] == "ok"
        assert children[-1].returncode == 0

        for script, reason, timeout in (
            ("import os, time; os.write(1, b'ok!'); time.sleep(10)", "transfer limit", 3),
            ("import time; time.sleep(10)", "timed out", 0.1),
        ):
            with (
                self.subTest(reason=reason),
                patch("utils.requester.subprocess.Popen", side_effect=partial(start_child, script)),
                pytest.raises(ResponseLimitError, match=reason),
            ):
                curl_response(URL, budget=RequestBudget(timeout=timeout, wire_bytes=2))
            assert children[-1].returncode == -signal.SIGKILL

    def test_proxy_source_overflow_falls_back_with_a_finite_entry_count(self):
        oversized = response(b"", **{"Content-Length": "65"})
        valid = response(b"192.0.2.1:8080\n192.0.2.2:8080\n")
        with (
            patch("utils.proxy_list.build_bounded_opener") as opener,
            patch("utils.proxy_list._MAX_SOURCE_BYTES", 64),
            patch.object(ProxyList, "MAX_SOURCE_ENTRIES", 1),
        ):
            opener.return_value.open.side_effect = [oversized, valid]
            proxies = list(ProxyList._get_proxy_from_text())
        assert [proxy.addr for proxy in proxies] == ["192.0.2.1"]
        assert oversized.closed
        assert valid.closed
