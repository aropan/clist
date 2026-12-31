import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import SimpleTestCase

from ranking.management.modules import hackerrank
from ranking.management.modules.excepts import ExceptionParseStandings


class HackerRankOrchestrateTest(SimpleTestCase):
    def setUp(self):
        self.url = "https://www.hackerrank.com/contests/custom-event"
        self.stat = hackerrank.Statistic(
            url=self.url,
            key="399009",
            info={"parse": {"kind": "orchestrate"}},
            resource=SimpleNamespace(info={"statistics": {"pages_limit": 2}}),
        )
        challenges_url = self.url.replace("/contests/", "/rest/contests/") + "/challenges?offset=0&limit=50"
        leaderboard_url = (
            "https://www.hackerrank.com/community/hackathon/leaderboard?contest_id=399009&challenge_id=609189"
        )
        self.challenges = [{"id": 609189, "slug": "ghost-data"}]
        responses = {challenges_url: {"models": self.challenges}}
        self.pages = {}
        for page, username in enumerate(("Alice", "Bob"), 1):
            data = self.pages[page] = {
                "show_leaderboard": True,
                "evaluation": {
                    "stages": [
                        {"key": "chat_transcript", "label": "Chat", "max_score": 10, "released": True},
                        {"key": "interview", "label": "Interview", "max_score": 30, "released": False},
                    ]
                },
                "pagination": {"page": page, "total_pages": 2, "total_items": 2},
                "entries": [
                    {
                        "username": username,
                        "hacker_id": page,
                        "rank": page,
                        "score": 8.5,
                        "medal": "gold",
                        "rank_improved": False,
                        "breakdown": {"chat_transcript": 8.5 if page == 1 else 0},
                    }
                ],
            }
            responses[f"{leaderboard_url}&page={page}"] = {"data": data}
        self.enterContext(
            mock.patch.object(hackerrank.Statistic, "get", side_effect=lambda url: json.dumps(responses[url]))
        )
        self.enterContext(mock.patch.object(hackerrank, "RateLimiter", return_value=lambda f: f))

    def test_challenge_standings_and_pagination(self):
        self.stat.resource.info["statistics"]["pages_limit"] = 1
        first = self.stat.get_standings()
        assert first["url"] == f"{self.url}/challenges/ghost-data/leaderboard"
        assert set(first["hidden_fields"]) == {"hacker_id", "rank_improved"}
        assert set(first["result"]) == {"Alice"}
        assert first["result"]["Alice"]["medal"] == "gold"
        assert first["result"]["Alice"]["rank_improved"] is False
        assert first["keep_results"]
        assert first["require_statistics_update"]

        self.stat.info["_pages_offset"] = first["_pages_offset"]
        resumed = self.stat.get_standings()
        assert "Bob" in resumed["result"]
        assert resumed["keep_results"]
        assert "require_statistics_update" not in resumed
        assert resumed["_pages_offset"] == 1

    def test_inconsistent_pages_preserve_reparse(self):
        second = self.pages[2]
        stage = second["evaluation"]["stages"][1]
        for target, changes, reason in (
            (second["entries"][0], {"hacker_id": 1}, "hacker_id"),
            (second["pagination"], {"total_pages": 3}, "pagination"),
            (second["pagination"], {"total_items": 3}, "pagination"),
            (stage, {"key": "output_csv"}, "stages"),
            (stage, {"released": True}, "stages"),
        ):
            with self.subTest(changes=changes), mock.patch.dict(target, changes):
                with pytest.raises(ExceptionParseStandings, match=reason) as error:
                    self.stat.get_standings()
                assert error.value.preserve_reparse

    def test_missing_username_uses_known_hacker_id_or_keeps_results(self):
        self.pages[1]["entries"][0]["username"] = None
        known = self.stat.get_standings(statistics={"Alice": {"hacker_id": 1}})
        assert known["result"]["Alice"]["hacker_id"] == 1
        assert not known["keep_results"]

        unknown = self.stat.get_standings()
        assert set(unknown["result"]) == {"Bob"}
        assert unknown["keep_results"]

    def test_full_scan_checks_unique_participant_count(self):
        for page in self.pages.values():
            page["pagination"]["total_items"] = 3
        self.pages[1]["entries"].append(self.pages[1]["entries"][0].copy())
        with pytest.raises(ExceptionParseStandings, match="participants") as error:
            self.stat.get_standings()
        assert error.value.preserve_reparse

    def test_missing_breakdown_preserves_released_scores_and_explicit_zero_replaces_them(self):
        for page in self.pages.values():
            page["evaluation"]["stages"].append({
                "key": "output_csv",
                "label": "Output",
                "max_score": 30,
                "released": True,
            })
        del self.pages[1]["entries"][0]["breakdown"]
        statistics = {
            handle: {
                "problems": {"chat_transcript": {"result": 7}, "interview": {"result": 20}, "output_csv": {"result": 6}}
            }
            for handle in ("Alice", "Bob")
        }

        result = self.stat.get_standings(statistics=statistics)["result"]
        for handle, score in (("Alice", 7), ("Bob", 0)):
            assert result[handle]["problems"] == {
                "chat_transcript": {"result": score, "partial": True},
                "output_csv": {"result": 6, "partial": True},
            }

    def test_missing_evaluation_preserves_saved_stages(self):
        self.stat.info["problems"] = [{"short": "chat_transcript"}]
        for page in self.pages.values():
            del page["evaluation"]

        with pytest.raises(ExceptionParseStandings) as error:
            self.stat.get_standings()
        assert error.value.preserve_reparse

    def test_single_page_without_pagination_must_cover_participants(self):
        data = self.pages[1]
        del data["pagination"]
        data["total_participants"] = 1
        assert not self.stat.get_standings()["keep_results"]

        data["total_participants"] = 2
        with pytest.raises(ExceptionParseStandings) as error:
            self.stat.get_standings()
        assert error.value.preserve_reparse

    def test_unpublished_challenge_preserves_reparse(self):
        self.stat.info.clear()
        self.stat.contest = SimpleNamespace(kind="orchestrate")
        self.challenges.clear()
        with pytest.raises(ExceptionParseStandings) as error:
            self.stat.get_standings()
        assert error.value.preserve_reparse


class HackerRankUsersInfoTest(SimpleTestCase):
    def test_missing_history_keeps_profile_and_continues_with_next_user(self):
        resource = SimpleNamespace(url="https://www.hackerrank.com/")

        def get(url):
            if url.endswith("/profile"):
                username = url.split("/")[-2].capitalize()
                return json.dumps({"model": {"username": username, "name": "Player"}})
            if url.endswith("/Alice/rating_histories_elo"):
                raise hackerrank.FailOnGetResponse(SimpleNamespace(code=404))
            assert url.endswith("/Bob/rating_histories_elo")
            events = [{"contest_name": "Round", "rating": 1500}]
            return json.dumps({"models": [{"category": "Algorithms", "events": events}]})

        with mock.patch.object(hackerrank.Statistic, "get", side_effect=get):
            alice, bob = hackerrank.Statistic.get_users_infos(["alice", "Bob"], resource, [])

        assert alice["canonical_key"] == alice["rename"] == "Alice"
        assert alice["info"]["name"] == "Player"
        assert alice["info"]["delta"] == timedelta(days=1)
        assert "rating" not in alice["info"]
        assert "contest_addition_update_params" not in alice
        assert bob["info"]["rating"] == 1500
        assert bob["contest_addition_update_params"]["update"]["Round"]["new_rating"] == 1500

    def test_api_username_restores_canonical_case(self):
        resource = SimpleNamespace(url="https://www.hackerrank.com/")

        def get(url):
            if url.endswith("/profile"):
                return json.dumps({"model": {"username": "Canonical"}})
            if url.endswith("/rating_histories_elo"):
                return json.dumps({"models": []})
            raise AssertionError(url)

        for user in ("canonical", "Canonical"):
            with self.subTest(user=user), mock.patch.object(hackerrank.Statistic, "get", side_effect=get):
                (info,) = hackerrank.Statistic.get_users_infos([user], resource, [])
                assert info["canonical_key"] == "Canonical"
                assert "delta" not in info["info"]

                if user == "Canonical":
                    assert "rename" not in info
                else:
                    assert info["rename"] == "Canonical"
