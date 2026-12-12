import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import SimpleTestCase

from ranking.management.modules import luogu, solved, toph
from ranking.management.modules.excepts import ExceptionParseAccounts, FailOnGetResponse


class AccountProfileTest(SimpleTestCase):
    def test_toph_finds_ratings_between_unrelated_tables(self):
        other = "<table><tr><th colspan='2'>General</th></tr><tr><td>?</td><td>Help</td></tr></table>"
        ratings = """
            <table>
                <tr><th>Contest</th><th>Rating</th></tr>
                <tr><td><a href="/c/round-1">Round 1</a></td><td>1757</td></tr>
            </table>
        """
        with patch.object(toph, "REQ", new_callable=Mock) as req:
            req.get.return_value = other + ratings + other
            (profile,) = toph.Statistic.get_users_infos(["user"], None, [SimpleNamespace(info={})])
        assert profile["info"]["rating"] == 1757
        assert profile["contest_addition_update_params"]["update"] == {"round-1": {"new_rating": 1757}}

    def test_toph_does_not_replace_a_profile_from_an_unrelated_table(self):
        with patch.object(toph, "REQ", new_callable=Mock) as req:
            req.get.return_value = "<table><tr><th>General</th></tr></table>"
            with pytest.raises(ExceptionParseAccounts, match="ratings table"):
                next(toph.Statistic.get_users_infos(["user"], None, [SimpleNamespace(info={})]))

    def test_luogu_defers_missing_profile_and_continues_in_order(self):
        resource = SimpleNamespace(url="https://www.luogu.com.cn/")
        data = {"data": {"user": {"uid": 42, "name": "Player"}}}

        def get(url):
            if "/user/42?" in url:
                return f"<script id='lentille-context'>{json.dumps(data)}</script>"
            return "<html>Unavailable</html>"

        with patch.object(luogu.Statistic, "_get", side_effect=get):
            missing, profile = luogu.Statistic.get_users_infos(["41", "42"], resource, [])
        assert missing == {"skip": True, "delta": timedelta(days=1)}
        assert profile["canonical_key"] == "42"
        assert profile["info"]["name"] == "Player"

    def test_luogu_keeps_the_existing_http_failure_delay(self):
        resource = SimpleNamespace(url="https://www.luogu.com.cn/")
        with patch.object(luogu.Statistic, "_get", side_effect=FailOnGetResponse("unavailable")):
            (profile,) = luogu.Statistic.get_users_infos(["42"], resource, [])
        assert profile == {"skip": True}

    def test_solved_unavailable_arena_stops_with_a_parser_warning(self):
        resource = SimpleNamespace(profile_url="https://solved.ac/en/profile/{account}/arena")
        for page in (
            "<html>Coming soon</html>",
            '<script id="__NEXT_DATA__">{</script>',
            '<script id="__NEXT_DATA__">{"props":{"pageProps":{"user":{"profileImageUrl":null}}}}</script>',
        ):
            with self.subTest(page=page), patch.object(solved, "REQ", new_callable=Mock) as req:
                req.get.return_value = page
                with pytest.raises(ExceptionParseAccounts, match="profile"):
                    next(solved.Statistic.get_users_infos(["user"], resource, []))

    def test_solved_reads_profile_and_rating_history(self):
        resource = SimpleNamespace(profile_url="https://solved.ac/en/profile/{account}/arena")
        contest = {"arena": {"endTime": 10}, "arenaId": 3, "ratingAfter": 1500, "performance": 1600}
        profile = {"user": {"profileImageUrl": None, "arenaRating": 1500}, "contests": {"items": [contest]}}
        data = {"props": {"pageProps": profile}}
        with patch.object(solved, "REQ", new_callable=Mock) as req:
            req.get.return_value = f'<script id="__NEXT_DATA__">{json.dumps(data)}</script>'
            (result,) = solved.Statistic.get_users_infos(["user"], resource, [])
        assert result["info"]["rating"] == 1500
        assert result["contest_addition_update_params"]["update"]["3"]["performance"] == 1600
