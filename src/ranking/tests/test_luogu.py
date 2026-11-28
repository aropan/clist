import json
from io import BytesIO
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

import pytest
from django.test import SimpleTestCase

from ranking.management.modules import luogu
from ranking.management.modules.excepts import ExceptionParseStandings, FailOnGetResponse
from utils.requester import CachedResponse, requester

CONTEST_URL = "https://www.luogu.com.cn/contest/375265"
DENIED = {"errorMessage": "您无权查看该比赛"}


class LuoguStandingsTest(SimpleTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.req = requester(proxy=False, caching=False, cookie_filename=f"{directory}/cookies")
        self.req.cookie_filename = None
        self.req.dir_cache = directory
        self.req.time_sleep = self.req.attempt_delay = 0
        self.enterContext(mock.patch.object(luogu, "REQ", self.req))
        self.parser = luogu.Statistic(url=CONTEST_URL, key="375265")
        self.parser.contest = SimpleNamespace(standings_kind="ioi")

    def parse(self, attempts):
        responses = [CachedResponse(b"{}", CONTEST_URL, content_type="application/json")]
        for status, body in attempts:
            content = body if isinstance(body, bytes) else json.dumps(body).encode()
            if status == 200:
                responses.append(CachedResponse(content, CONTEST_URL, content_type="application/json"))
            else:
                responses.append(HTTPError(CONTEST_URL, status, "error", {}, BytesIO(content)))
        with mock.patch.object(self.req.opener, "open", side_effect=responses) as open_url:
            try:
                return self.parser.get_standings()
            finally:
                assert open_url.call_count == len(responses)

    def test_repeated_contest_denial_is_a_parser_warning(self):
        with pytest.raises(ExceptionParseStandings, match="Permission denied"):
            self.parse([(403, DENIED)] * 3)

    def test_mixed_errors_remain_request_failures(self):
        for other in ((503, DENIED), (403, {"data": DENIED["errorMessage"]}), (403, b"not JSON")):
            for attempts in ([other, (403, DENIED), (403, DENIED)], [(403, DENIED), (403, DENIED), other]):
                with self.subTest(attempts=attempts), pytest.raises(FailOnGetResponse):
                    self.parse(attempts)

    def test_scoreboard_can_recover_on_retry(self):
        scoreboard = {"scoreboard": {"result": [], "count": 0, "perPage": 10}}
        standings = self.parse([(403, DENIED), (200, scoreboard)])
        assert standings["result"] == {}

    def test_scoreboard_retries_after_json_recursion_error(self):
        scoreboard = {"scoreboard": {"result": [], "count": 0, "perPage": 10}}
        with mock.patch.object(luogu.json, "loads", side_effect=[{}, RecursionError(), scoreboard]):
            standings = self.parse([(403, b"{}"), (200, scoreboard)])
        assert standings["result"] == {}
