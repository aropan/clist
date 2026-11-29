import os
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import SimpleTestCase, TestCase
from django.utils.timezone import now

from clist.models import Contest, Resource
from ranking.management.modules import codeforces
from ranking.management.modules.codeforces import REQ, Statistic
from ranking.management.modules.excepts import ExceptionParseStandings
from ranking.models import Account, Statistics


class CodeforcesAccountSubmissionsTest(TestCase):
    def test_interleaved_contests_keep_account_totals(self):
        with mock.patch.object(Resource, "update_icon"):
            resource = Resource.objects.create(host="codeforces.com", url="https://codeforces.com/", enable=True)
        account = Account.objects.create(resource=resource, key="coder")
        for contest_id in (16, 17):
            Contest.objects.create(
                resource=resource,
                key=str(contest_id),
                title=f"Round {contest_id}",
                url=f"https://codeforces.com/contest/{contest_id}",
                start_time=now() - timedelta(days=2),
                end_time=now() - timedelta(days=1),
            )
        submissions = [
            {
                "id": submission_id,
                "contestId": contest_id,
                "verdict": verdict,
                "author": {"participantType": "PRACTICE", "members": [{"handle": account.key}]},
                "problem": {"index": "A"},
            }
            for submission_id, contest_id, verdict in (
                (153, 16, "WRONG_ANSWER"),
                (152, 17, "OK"),
                (151, 16, "OK"),
            )
        ]

        with mock.patch.object(codeforces, "api_query", return_value={"result": submissions}):
            Statistic.update_submissions(account, resource, with_submissions=False, pagination_size=None)

        statistics = Statistics.objects.filter(account=account)
        assert statistics.count() == 2
        assert all(stat.addition["problems"]["A"]["upsolving"]["binary"] is True for stat in statistics)
        account.refresh_from_db()
        assert account.n_upsolved == 2
        assert account.total_solving == 2


class CodeforcesApiQueryTest(SimpleTestCase):
    def test_default_rate_limit_history_is_shared_between_calls(self):
        api_key = ("test", "secret")
        with (
            mock.patch.dict(codeforces._API_QUERY_TIMES, {}, clear=True),
            mock.patch.object(REQ, "get", return_value={"status": "OK"}),
        ):
            codeforces.api_query("user.info", {"handles": "alice"}, api_key=api_key)
            codeforces.api_query("user.info", {"handles": "bob"}, api_key=api_key)
            assert len(codeforces._API_QUERY_TIMES[api_key]) == 2

            custom_history = {}
            codeforces.api_query("user.info", {"handles": "carol"}, api_key=api_key, prev_time_queries=custom_history)
            assert len(custom_history[api_key]) == 1
            assert len(codeforces._API_QUERY_TIMES[api_key]) == 2


class CodeforcesStandingsTest(SimpleTestCase):
    def setUp(self):
        current_time = now()
        self.contest = SimpleNamespace(
            pk=1,
            title="Codeforces test",
            url="https://codeforces.com/contests/1234",
            key="1234",
            standings_url=None,
            start_time=current_time - timedelta(days=2),
            end_time=current_time - timedelta(days=1),
            info={},
            resource=SimpleNamespace(),
            invisible=False,
            elimination_tournament_info=None,
        )

    def test_selected_user_ratings_are_assigned_to_matching_handles(self):
        rows = [
            {
                "party": {"participantType": "CONTESTANT", "members": [{"handle": handle}]},
                "rank": rank,
                "points": 0,
                "successfulHackCount": 0,
                "unsuccessfulHackCount": 0,
                "problemResults": [],
            }
            for rank, handle in enumerate(("alice", "bob", "unselected"), start=1)
        ]

        def api_query(method, **kwargs):
            if method == "contest.standings":
                return {
                    "status": "OK",
                    "result": {
                        "contest": {"phase": "FINISHED", "type": "CF", "durationSeconds": 7200},
                        "problems": [],
                        "rows": rows,
                    },
                }
            if method == "contest.status":
                return {"status": "OK", "result": []}
            raise AssertionError(f"unexpected API method: {method}")

        statistics = {
            "alice": {"old_rating": 100, "new_rating": 150},
            "bob": {"old_rating": 200, "new_rating": 250},
        }
        with mock.patch("ranking.management.modules.codeforces.api_query", side_effect=api_query):
            standings = Statistic(contest=self.contest).get_standings(
                users=["alice", "bob"],
                statistics=statistics,
            )

        assert standings["result"]["alice"]["old_rating"] == 100
        assert standings["result"]["alice"]["new_rating"] == 150
        assert standings["result"]["bob"]["old_rating"] == 200
        assert standings["result"]["bob"]["new_rating"] == 250
        assert set(standings["result"]) == {"alice", "bob"}

    def test_selected_missing_handles_share_one_rating_changes_request(self):
        ratings = [
            {
                "contestId": 1234,
                "handle": handle,
                "rank": rank,
                "oldRating": 800,
                "newRating": 900,
                "ratingUpdateTimeSeconds": 123,
            }
            for rank, handle in enumerate(("alice", "bob", "unselected"), start=1)
        ]
        rating_changes = mock.Mock(return_value={"status": "OK", "result": ratings})

        def api_query(method, params, **kwargs):
            if method == "contest.standings":
                return {"status": "OK", "result": {"contest": {"type": "ICPC"}, "problems": [], "rows": []}}
            if method == "contest.status":
                return {"status": "OK", "result": []}
            if method == "contest.ratingChanges":
                return rating_changes(params)
            raise AssertionError(method)

        users = ["alice", "bob", "cached"]
        statistics = {"cached": {"rating_rank": 5, "new_rating": 950}}
        with mock.patch.object(codeforces, "api_query", side_effect=api_query):
            parser = Statistic(contest=self.contest)
            rows = parser.get_standings(users=users, statistics=statistics)["result"]
            assert set(rows) == set(users)
            assert [rows[handle]["rating_rank"] for handle in users] == [1, 2, 5]
            assert "place" not in rows["alice"]
            parser.get_standings(users=users, statistics=rows)
        rating_changes.assert_called_once_with({"contestId": "1234"})

    def test_failed_submission_request_aborts_reparse_of_rated_participant(self):
        responses = {
            "contest.standings": {"status": "OK", "result": {"contest": {"type": "ICPC"}, "problems": [], "rows": []}},
            "contest.status": {"status": "FAILED", "comment": "temporarily unavailable"},
            "contest.ratingChanges": {"status": "OK", "result": []},
        }
        statistics = {"bob": {"new_rating": 833, "rating_rank": 4020, "problems": {"A": {"binary": True, "result": 1}}}}
        with (
            mock.patch.object(codeforces, "api_query", side_effect=lambda method, **kwargs: responses[method]),
            pytest.raises(ExceptionParseStandings, match=r"contest\.status") as error,
        ):
            Statistic(contest=self.contest).get_standings(users=["bob"], statistics=statistics)
        assert error.value.preserve_reparse

    def test_rating_changes_include_unranked_participants_and_their_submissions(self):
        standings_data = {
            "contest": {"phase": "FINISHED", "type": "ICPC", "durationSeconds": 7200},
            "problems": [{"index": "A", "name": "Easy"}],
            "rows": [
                {
                    "party": {"participantType": "CONTESTANT", "members": [{"handle": "alice"}]},
                    "rank": 1,
                    "points": 0,
                    "penalty": 0,
                    "successfulHackCount": 0,
                    "unsuccessfulHackCount": 0,
                    "problemResults": [],
                }
            ],
        }
        ratings = [
            {
                "contestId": 1234,
                "handle": handle,
                "oldRating": 612,
                "newRating": 833,
                "rank": rank,
                "ratingUpdateTimeSeconds": 1795345500,
            }
            for handle, rank in (("alice", 2), ("bob", 4020), ("carol", 4021))
        ]
        submission = {
            "id": 101,
            "author": {"participantType": "CONTESTANT", "members": [{"handle": "bob"}]},
            "problem": {"index": "A"},
            "verdict": "OK",
            "relativeTimeSeconds": 3725,
        }
        responses = {
            "contest.standings": standings_data,
            "contest.ratingChanges": ratings,
            "contest.status": [
                {**submission, "id": 105, "relativeTimeSeconds": 8000},
                {**submission, "id": 98, "verdict": "COMPILATION_ERROR"},
                {**submission, "id": 103, "verdict": "WRONG_ANSWER"},
                submission,
                {**submission, "id": 97, "verdict": "WRONG_ANSWER", "testset": "PRETESTS", "passedTestCount": 0},
                {**submission, "id": 99, "verdict": "WRONG_ANSWER", "testset": "TESTS", "passedTestCount": 0},
                {**submission, "id": 96, "author": {"participantType": "CONTESTANT", "members": [{"handle": "alice"}]}},
                {**submission, "id": 102, "relativeTimeSeconds": 3800},
                submission,
                {
                    **submission,
                    "id": 100,
                    "verdict": "TIME_LIMIT_EXCEEDED",
                    "testset": "PRETESTS",
                    "passedTestCount": 1,
                },
            ],
        }

        def api_query(method, **kwargs):
            return {"status": "OK", "result": responses[method]}

        with (
            mock.patch.object(codeforces, "_get", return_value="<div>Problem 1234A - Easy</div>"),
            mock.patch.object(codeforces, "api_query", side_effect=api_query) as query,
        ):
            standings = Statistic(contest=self.contest).get_standings()

        rows = standings["result"]
        assert query.call_count == 3
        assert rows["alice"]["place"] == 1
        assert rows["alice"]["rating_rank"] == 2
        assert "attempts" not in rows["alice"]["problems"]["A"]
        assert "place" not in rows["bob"]
        assert rows["bob"]["member"] == "bob"
        assert rows["bob"]["old_rating"] == 612
        assert rows["bob"]["new_rating"] == 833
        assert rows["bob"]["rating_rank"] == 4020
        assert rows["bob"]["rating_update_time"] == 1795345500
        assert {"rating_rank", "rating_update_time"} <= set(standings["hidden_fields"])
        assert standings["fields_types"]["rating_update_time"] == ["timestamp"]
        assert rows["bob"]["problems"]["A"]["binary"] is True
        assert rows["bob"]["problems"]["A"]["attempts"] == 2
        assert rows["bob"]["problems"]["A"]["time_in_seconds"] == 3725
        assert rows["bob"]["problems"]["A"]["time"] == "1:02"
        assert "attempts" not in rows["bob"]["problems"]["A"]["upsolving"]
        assert rows["bob"]["solving"] == 1
        assert "place" not in rows["carol"]
        assert rows["carol"]["problems"] == {}

        self.contest.start_time -= timedelta(days=110)
        self.contest.end_time -= timedelta(days=110)
        carol_submission = {**submission, "author": {"participantType": "CONTESTANT", "members": [{"handle": "carol"}]}}
        responses["contest.status"] = [carol_submission] * 100000
        with (
            mock.patch.object(codeforces, "_get", return_value="<div>Problem 1234A - Easy</div>"),
            mock.patch.object(codeforces, "api_query", side_effect=api_query),
        ):
            limited_rows = Statistic(contest=self.contest).get_standings(statistics=rows)["result"]
        assert "attempts" not in limited_rows["carol"]["problems"]["A"]
        assert limited_rows["bob"]["problems"]["A"]["attempts"] == 2

        responses["contest.status"] = [{**submission, "verdict": "WRONG_ANSWER"}]
        rows["alice"]["problems"]["A"]["attempts"] = 0
        with mock.patch.object(codeforces, "api_query", side_effect=api_query):
            rows = Statistic(contest=self.contest).get_standings(users=list(rows), statistics=rows)["result"]
        assert "attempts" not in rows["alice"]["problems"]["A"]
        assert rows["bob"]["problems"]["A"]["attempts"] == 1
        assert "place" not in rows["bob"]
        assert rows["bob"]["rating_rank"] == 4020
        assert rows["bob"]["rating_update_time"] == 1795345500
        assert rows["bob"]["problems"]["A"]["binary"] is False
        assert rows["bob"]["solving"] == 0

    def test_submission_metrics_follow_the_selected_attempt(self):
        submission = {
            "id": 101,
            "author": {"members": [{"handle": "bob"}, {"handle": "alice"}]},
            "problem": {"index": "A"},
            "verdict": "WRONG_ANSWER",
            "testset": "TESTS",
            "passedTestCount": 4,
            "timeConsumedMillis": 31,
            "memoryConsumedBytes": 0,
        }
        result = {
            "bob": {"problems": {"A": {"upsolving": {"result": "-", "submission_id": 101, "test": 5}}}},
            "alice": {},
        }
        problem = result["bob"]["problems"]["A"]
        info = Statistic.process_submission(submission, result, upsolve=True, contest=self.contest)
        metrics = {"testset": "TESTS", "passed_test_count": 4, "max_time_usage": 31, "max_memory_usage": 0}
        assert info["updated"]
        assert all(info[k] == problem["upsolving"][k] == v for k, v in metrics.items())
        assert problem["upsolving"]["test"] == 5
        assert "testset" not in problem
        assert "updated" not in result["alice"]["problems"]["A"]["upsolving"]
        assert problem["upsolving"]["result"] == "-"
        assert result["alice"]["problems"]["A"]["upsolving"]["binary"] is False
        assert info["binary"] is False
        assert "updated" not in Statistic.process_submission(submission, result, upsolve=True, contest=self.contest)

        submission.update(id=102, passedTestCount=0)
        Statistic.process_submission(submission, result, upsolve=True, contest=self.contest)
        assert problem["upsolving"]["passed_test_count"] == 4

        submission.update(id=103, verdict="OK", passedTestCount=8)
        del submission["memoryConsumedBytes"]
        Statistic.process_submission(submission, result, upsolve=True, contest=self.contest)
        assert problem["upsolving"]["binary"] is True
        assert problem["upsolving"]["result"] == 1
        assert problem["upsolving"]["passed_test_count"] == 8
        assert "test" not in problem["upsolving"]
        assert "max_memory_usage" not in problem["upsolving"]

    def test_submission_preserves_standings_score_and_penalty_attempts(self):
        submission = {
            "id": 101,
            "author": {"members": [{"handle": "bob"}, {"handle": "alice"}]},
            "problem": {"index": "A"},
            "verdict": "OK",
        }
        for score in (750, "+2"):
            with self.subTest(score=score):
                result = {"bob": {}, "alice": {"problems": {"A": {"result": score}}}}
                Statistic.process_submission(submission, result, upsolve=False, contest=self.contest)
                assert result["bob"]["problems"]["A"]["binary"] is True
                problem = result["alice"]["problems"]["A"]
                assert problem["result"] == score
                assert "binary" not in problem


class CodeforcesUsersInfoTest(SimpleTestCase):
    def test_normalizes_photo_urls_before_building_avatar_url(self):
        resource = Resource(
            host="codeforces.com",
            avatar_url="https://codeforces.com/{info[avatar]}",
        )
        avatar = "userpic.codeforces.org/1706822/avatar/b7d7c24d111ea1df.jpg"
        title_photo = "userpic.codeforces.org/1706822/title/b7d7c24d111ea1df.jpg"
        for prefix in (
            "https://",
            "http://",
            "//",
            "",
            "/",
            "https://codeforces.com/",
            "//codeforces.com/",
            "codeforces.com/",
        ):
            with (
                self.subTest(prefix=prefix),
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(
                    codeforces,
                    "api_query",
                    return_value={
                        "status": "OK",
                        "result": [{"handle": "coder", "avatar": prefix + avatar, "titlePhoto": prefix + title_photo}],
                    },
                ),
            ):
                (result,) = Statistic.get_users_infos(["coder"], resource)

            assert result["info"]["avatar"] == avatar
            assert result["info"]["titlePhoto"] == title_photo
            account = Account(resource=resource, key="coder", info=result["info"])
            assert account.avatar_url() == f"https://codeforces.com/{avatar}"

    def test_preserves_other_photo_hosts_and_paths(self):
        photos = {
            "avatar": "https://codeforces.com/images/custom-avatar.jpg",
            "titlePhoto": "https://sta.codeforces.com/images/custom-title.jpg",
        }
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                codeforces,
                "api_query",
                return_value={"status": "OK", "result": [{"handle": "coder", **photos}]},
            ),
        ):
            (result,) = Statistic.get_users_infos(["coder"])

        for field, photo in photos.items():
            assert result["info"][field] == photo

    def test_removes_default_and_empty_photos(self):
        resource = Resource(host="codeforces.com", avatar_url="https://codeforces.com/{info[avatar]}")
        for prefix in ("https://", "//", ""):
            photos = {
                "avatar": f"{prefix}userpic.codeforces.org/no-avatar.jpg",
                "titlePhoto": f"{prefix}userpic.codeforces.org/no-title.jpg",
            }
            self.assert_photos_removed(resource, photos)
        for value in ("", None):
            self.assert_photos_removed(resource, {"avatar": value, "titlePhoto": value})

    def assert_photos_removed(self, resource, photos):
        with (
            self.subTest(photos=photos),
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(
                codeforces,
                "api_query",
                return_value={"status": "OK", "result": [{"handle": "coder", **photos}]},
            ),
        ):
            (result,) = Statistic.get_users_infos(["coder"], resource)

        assert "avatar" not in result["info"]
        assert "titlePhoto" not in result["info"]
        assert Account(resource=resource, key="coder", info=result["info"]).avatar_url() is None

    def test_retries_after_missing_handle_response_without_result(self):
        responses = [
            {
                "status": "FAILED",
                "comment": "handles: User with handle missing_handle not found",
            },
            {
                "status": "OK",
                "result": [{"handle": "tourist"}],
            },
        ]

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch("ranking.management.modules.codeforces.api_query", side_effect=responses) as api_query,
            mock.patch.object(REQ, "get") as request_get,
            mock.patch.object(REQ, "geturl", return_value="https://codeforces.com/"),
        ):
            infos = list(Statistic.get_users_infos(["missing_handle", "tourist"]))

        assert infos == [
            {"delete": True},
            {
                "info": {"handle": "tourist", "name": ""},
                "canonical_key": "tourist",
                "special_info_fields": {"name_ru"},
            },
        ]
        assert api_query.call_count == 2
        request_get.assert_not_called()
