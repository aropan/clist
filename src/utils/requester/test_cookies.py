from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

import pytest
from django.test import SimpleTestCase

from utils.requester import requester


class RequesterCookieTest(SimpleTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.req = requester(proxy=False, cookie_filename=Path(directory) / "cookies.txt")
        self.addCleanup(setattr, self.req, "cookie_filename", None)
        self.req.dir_cache = directory
        self.req.add_cookie("test", "old", domain="example.org")

    def test_concurrent_save_cannot_publish_an_older_snapshot_last(self):
        req = self.req
        save = req.cookiejar.save
        saved = Event()
        release = Event()

        def pause_first_save(*args, **kwargs):
            save(*args, **kwargs)
            if not saved.is_set():
                saved.set()
                assert release.wait(timeout=5)

        with patch.object(req.cookiejar, "save", side_effect=pause_first_save), ThreadPoolExecutor(2) as pool:
            first = pool.submit(req.save_cookie)
            try:
                assert saved.wait(timeout=5)
                req.add_cookie("test", "new", domain="example.org")
                second = pool.submit(req.save_cookie)
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.2)
            finally:
                release.set()
            first.result(timeout=5)
            second.result(timeout=5)
        assert req.duplicate().get_cookie("test") == "new"

    def test_readers_see_only_complete_cookie_files_even_if_save_fails(self):
        req = self.req
        req.save_cookie()
        files = set(Path(req.dir_cache).iterdir())
        req.add_cookie("test", "new", domain="example.org")

        def interrupted_save(target, **kwargs):
            Path(target).write_text("")
            assert req.duplicate().get_cookie("test") == "old"
            raise OSError("interrupted")

        with (
            patch.object(req.cookiejar, "save", side_effect=interrupted_save),
            pytest.raises(OSError, match="interrupted"),
        ):
            req.save_cookie()
        assert req.duplicate().get_cookie("test") == "old"
        assert set(Path(req.dir_cache).iterdir()) == files
        req.save_cookie()
        assert req.duplicate().get_cookie("test") == "new"
