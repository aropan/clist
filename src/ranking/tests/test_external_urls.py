import io
import tempfile
from pathlib import Path
from struct import pack
from types import SimpleNamespace
from unittest import mock
from zlib import crc32

import pytest
from django import forms
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image, PngImagePlugin

from clist.models import Resource
from ranking.models import AVATAR_RELPATH_FIELD, Account, download_avatar_url
from utils.images import encode_image
from utils.requester import ExternalRequestError


class ExternalUrlsTest(SimpleTestCase):
    def test_resource_origins_require_explicit_configuration_and_use_trusted_context(self):
        resource = Resource(
            url="https://judge.example/",
            info={"outbound_origins": {"standings": ["{resource.url}", "{contest.standings_url}"]}},
        )
        contest = SimpleNamespace(standings_url="https://standings.example/2026/")
        assert resource.get_outbound_origins("standings", contest=contest) == [
            "https://judge.example/",
            "https://standings.example/2026/",
        ]
        with pytest.raises(KeyError):
            resource.get_outbound_origins("solutions")

    def test_avatar_publishes_only_decoded_pixels(self):
        resource = Resource(host="judge.example", info={"outbound_origins": {"avatars": None}})
        account = Account(resource=resource, key="member")
        source = io.BytesIO()
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("comment", "private metadata")
        Image.new("RGB", (4, 4), "red").save(source, "PNG", pnginfo=metadata)
        png = source.getvalue()
        response = SimpleNamespace(status_code=200)
        url = "https://judge.example/avatar"
        with (
            tempfile.TemporaryDirectory() as media_root,
            self.settings(MEDIA_ROOT=media_root),
            mock.patch("ranking.avatars.REQ", SimpleNamespace(get_safe=mock.Mock(return_value=response))),
        ):
            # Valid PNG chunk and checksum, invalid compressed pixels: Image.verify() alone accepts it.
            offset = png.index(b"IDAT")
            size = int.from_bytes(png[offset - 4 : offset], "big")
            invalid = b"IDAT" + b"x" * size
            response.content = png[:offset] + invalid + crc32(invalid).to_bytes(4, "big") + png[offset + size + 8 :]
            account.info["download_avatar_url_"] = url
            with self.assertLogs("utils.images", level="WARNING"):
                download_avatar_url(account)
            assert AVATAR_RELPATH_FIELD not in account.info
            assert not list(Path(media_root).iterdir())

            response.content = png + b"private trailer"
            account.info["download_avatar_url_"] = url
            download_avatar_url(account)
            saved = Path(media_root) / account.info[AVATAR_RELPATH_FIELD]
            with Image.open(saved) as image:
                assert image.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
                assert "comment" not in image.info
            assert b"private trailer" not in saved.read_bytes()

    def test_oversized_image_is_skipped_before_decoding(self):
        source = io.BytesIO()
        Image.new("RGB", (1, 1), "red").save(source, "PNG")
        png = source.getvalue()
        header = b"IHDR" + pack(">II", 5000, 4000) + png[24:29]
        png = png[:12] + header + pack(">I", crc32(header)) + png[33:]
        payloads = {"PNG": png}
        dib = pack("<IiiHH6I", 40, 5000, 8000, 1, 32, 0, 0, 0, 0, 0, 0)
        for name, frame in (("PNG", png), ("DIB", dib)):
            payloads[f"ICO/{name}"] = pack("<HHHBBBBHHII", 0, 1, 1, 0, 0, 0, 0, 1, 32, len(frame), 22) + frame
        payloads["GIF"] = (
            b"GIF89a"
            + pack("<HHBBB", 1, 1, 0, 0, 0)
            + b"!\xf9\x04\x08\0\0\0\0,"
            + pack("<HHHHB", 0, 0, 5000, 4000, 0)
            + b"\x02\x02D\x01\0;"
        )
        payloads["GIF/invalid extension"] = (
            payloads["GIF"][:13]
            + b"!\xff\x0bNETSCAPE2.0\0,"
            + pack("<HHHHB", 0, 0, 1, 1, 0)
            + b"\0" * 36
            + payloads["GIF"][13:]
        )
        Image.init()  # Initialize plugins before guarding pixel allocations.
        for name, content in payloads.items():
            with self.subTest(format=name):
                with (
                    mock.patch.object(
                        PngImagePlugin.PngImageFile, "load", side_effect=AssertionError("Unexpected decode")
                    ) as load,
                    mock.patch.object(
                        Image, "frombuffer", side_effect=AssertionError("Unexpected mask allocation")
                    ) as mask,
                    mock.patch.object(
                        Image.core, "fill", side_effect=AssertionError("Unexpected disposal allocation")
                    ) as fill,
                    self.assertLogs("utils.images", level="WARNING"),
                ):
                    assert encode_image(content) is None
                load.assert_not_called()
                mask.assert_not_called()
                fill.assert_not_called()

    def test_external_image_limit_does_not_affect_form_uploads(self):
        source = io.BytesIO()
        Image.new("1", (5000, 4000)).save(source, "PNG")
        content = source.getvalue()

        with self.assertLogs("utils.images", level="WARNING"):
            assert encode_image(content) is None

        upload = SimpleUploadedFile("background.png", content, content_type="image/png")
        assert forms.ImageField().clean(upload).image.size == (5000, 4000)

    def test_avatar_converts_first_gif_frame_to_static_png(self):
        first = Image.new("P", (4, 4))
        first.putpalette([255, 255, 255] + [0] * 765)
        second = first.copy()
        first.putpixel((0, 0), 1)
        source = io.BytesIO()
        first.save(
            source,
            "GIF",
            save_all=True,
            append_images=[second],
            transparency=0,
            disposal=2,
            optimize=False,
            duration=[100, 200],
            loop=0,
        )

        content, ext = encode_image(source.getvalue())

        assert ext == "png"
        with Image.open(io.BytesIO(content)) as image:
            assert image.n_frames == 1
            frame = image.convert("RGBA")
            assert frame.getpixel((0, 0)) == (0, 0, 0, 255)
            assert frame.getpixel((3, 3))[3] == 0
            assert "duration" not in image.info

    def test_ico_encoding_preserves_pixels(self):
        for bitmap_format in ("png", "bmp"):
            with self.subTest(bitmap_format=bitmap_format):
                source = io.BytesIO()
                Image.new("RGBA", (32, 32), (255, 0, 0, 128)).save(source, "ICO", bitmap_format=bitmap_format)

                content, ext = encode_image(source.getvalue())

                assert ext == "png"
                with Image.open(io.BytesIO(content)) as image:
                    assert image.size == (32, 32)
                    assert image.getpixel((0, 0)) == (255, 0, 0, 128)

    def test_avatar_saves_first_mpo_frame_as_jpeg(self):
        source = io.BytesIO()
        Image.new("RGB", (4, 4), "red").save(
            source, "MPO", save_all=True, append_images=[Image.new("RGB", (4, 4), "blue")]
        )
        url = "https://judge.example/avatar"
        resource = Resource(host="judge.example", info={"outbound_origins": {"avatars": None}})
        account = Account(resource=resource, info={"download_avatar_url_": url})
        response = SimpleNamespace(status_code=200, content=source.getvalue())
        with (
            tempfile.TemporaryDirectory() as media_root,
            self.settings(MEDIA_ROOT=media_root),
            mock.patch("ranking.avatars.REQ", SimpleNamespace(get_safe=mock.Mock(return_value=response))),
        ):
            download_avatar_url(account)
            path = Path(media_root) / account.info[AVATAR_RELPATH_FIELD]
            assert path.suffix == ".jpg"
            with Image.open(path) as image:
                assert image.format == "JPEG"
                red, _, blue = image.getpixel((0, 0))
                assert red > 200
                assert blue < 20

    def test_avatar_download_continues_after_head_failure(self):
        url = "https://judge.example/avatar"
        origins = ["https://judge.example"]
        resource = Resource(
            host="judge.example",
            info={
                "outbound_origins": {"avatars": origins},
                "standings": {"download_avatar_checksum_field": "Last-Modified"},
            },
        )
        account = Account(resource=resource, info={"download_avatar_url_": url, "Last-Modified_": "old"})
        source = io.BytesIO()
        Image.new("RGB", (1, 1), "red").save(source, "PNG")
        response = SimpleNamespace(status_code=200, content=source.getvalue(), headers={"Last-Modified": "new"})
        req = SimpleNamespace(get_safe=mock.Mock(side_effect=[ExternalRequestError("HEAD returned 405"), response]))
        with (
            tempfile.TemporaryDirectory() as media_root,
            self.settings(MEDIA_ROOT=media_root),
            mock.patch("ranking.avatars.REQ", req),
        ):
            download_avatar_url(account)
            with Image.open(Path(media_root) / account.info[AVATAR_RELPATH_FIELD]) as image:
                assert image.convert("RGB").getpixel((0, 0)) == (255, 0, 0)
            assert account.info["Last-Modified_"] == "new"
        assert req.get_safe.call_args_list == [
            mock.call(url, method="HEAD", allowed_origins=origins),
            mock.call(url, allowed_origins=origins),
        ]
