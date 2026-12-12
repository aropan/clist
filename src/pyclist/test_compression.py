import gzip
import zlib

import brotli
import zstandard
from django.conf import settings
from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings
from django.urls import path

BODY = b"sample content " * 128


def sample(request):
    status = int(request.GET.get("status", 200))
    body = b"" if status in {204, 304} else b"ok" if "small" in request.GET else BODY
    return HttpResponse(
        body, status=status, content_type=request.GET.get("type", "text/plain"), headers={"Vary": "Cookie"}
    )


urlpatterns = [path("sample/", sample)]


@override_settings(
    ROOT_URLCONF=__name__,
    MIDDLEWARE=[
        m
        for m in settings.MIDDLEWARE
        if m == "django.middleware.common.CommonMiddleware"
        or any(word in m.lower() for word in ("gzip", "brotli", "compression"))
    ],
)
class ResponseCompressionTest(SimpleTestCase):
    def test_negotiates_one_encoding_and_updates_cache_headers(self):
        for coding, decoder in (
            ("br", brotli.decompress),
            ("gzip", gzip.decompress),
            ("deflate", zlib.decompress),
            ("zstd", zstandard.ZstdDecompressor().decompress),
        ):
            with self.subTest(coding=coding):
                response = self.client.get("/sample/", HTTP_ACCEPT_ENCODING=f"{coding}, *;q=0")
                assert response["Content-Encoding"] == coding
                assert decoder(response.content) == BODY
                assert int(response["Content-Length"]) == len(response.content)
                assert set(response["Vary"].split(", ")) == {"Cookie", "Accept-Encoding"}

        identity = self.client.get("/sample/", HTTP_ACCEPT_ENCODING="identity, deflate;q=0.1")
        assert "Content-Encoding" not in identity
        assert "Accept-Encoding" in identity["Vary"]

    def test_skips_head_and_binary_responses(self):
        get = self.client.get("/sample/", HTTP_ACCEPT_ENCODING="zstd")
        head = self.client.head("/sample/", HTTP_ACCEPT_ENCODING="zstd")
        assert get["Content-Encoding"] == "zstd"
        assert head["Vary"] == get["Vary"]
        assert "Content-Encoding" not in head
        assert "Content-Length" not in head

        binary = self.client.get("/sample/", {"type": "image/png"}, HTTP_ACCEPT_ENCODING="zstd")
        assert "Content-Encoding" not in binary
        for status in (204, 304):
            response = self.client.get("/sample/", {"status": status}, HTTP_ACCEPT_ENCODING="zstd")
            assert response.status_code == status
            assert not response.content
            assert "Content-Encoding" not in response

    def test_identity_exclusion_overrides_size_savings(self):
        response = self.client.get("/sample/?small", HTTP_ACCEPT_ENCODING="zstd, identity;q=0")
        assert response["Content-Encoding"] == "zstd"
        assert zstandard.ZstdDecompressor().decompress(response.content) == b"ok"

        refused = self.client.get("/sample/", HTTP_ACCEPT_ENCODING="*;q=0")
        assert (refused.status_code, refused.content) == (406, b"")
        assert "Accept-Encoding" in refused["Vary"]
