import functools
import io
import json
from datetime import timedelta
from unittest import mock
from urllib.error import HTTPError

import pytest
from django.test import SimpleTestCase
from django.utils.timezone import now

from logify.live import tqdm
from ranking.management.modules import atcoder


class AtCoderMissingTasksTest(SimpleTestCase):
    def setUp(self):
        key = "adt_easy_20261127_1"
        url = f"https://atcoder.jp/contests/{key}"
        self.statistic = atcoder.Statistic(key=key, url=url, standings_url=None, info={}, end_time=now())
        self.statistic.resource = mock.Mock()
        self.statistic.resource.account_set.filter.return_value.exists.return_value = False
        self.pages = {url: "", f"{url}/results/": "var results = [];"}
        self.get = self.enterContext(mock.patch.object(self.statistic, "_get", side_effect=self.get_page))

    def get_page(self, url):
        response = self.pages.get(url, 404)
        if isinstance(response, int):
            raise atcoder.FailOnGetResponse(HTTPError(url, response, "error", {}, None))
        return response

    def test_tasks_404_continues_to_virtual_standings_and_submissions(self):
        end = self.statistic.end_time
        self.statistic.start_time = end - timedelta(hours=1)
        self.pages[f"{self.statistic.url}/submissions?page=1"] = f"""
            <table><thead><tr><th>Submission Time</th><th>User</th><th>Task</th>
            <th>Score</th><th>Status</th></tr></thead>
            <tbody><tr><td>{end.isoformat()}</td><td><a href="/users/alice">alice</a></td>
            <td>A - First</td><td>100</td><td>AC</td></tr>
            <tr><td>{(end - timedelta(minutes=1)).isoformat()}</td><td><a href="/users/alice">alice</a></td>
            <td>A - First</td><td>50</td><td>AC</td></tr>
            <tr><td>{(end - timedelta(minutes=1)).isoformat()}</td><td><a href="/users/bob">bob</a></td>
            <td>A - First</td><td>0</td><td>WA</td></tr></tbody></table>
        """
        standings = self.statistic.get_standings()
        assert not standings["problems"]
        row = standings["result"]["alice"]
        assert row["solving"] == 50
        assert row["problems"]["A"]["upsolving"]["result"] == 100
        bob = standings["result"]["bob"]
        assert bob["problems"]["A"]["result"] == 0
        assert "_no_update_n_contests" not in bob
        assert standings["keep_results"]
        assert "url" not in standings
        self.get.assert_any_call(f"{self.statistic.url}/standings/virtual/json")
        self.get.assert_any_call(f"{self.statistic.url}/submissions?page=1")

        self.statistic.standings_url = self.statistic.url
        standings_url = f"{self.statistic.url}/standings"
        self.pages[f"{standings_url}/json"] = json.dumps({"TaskInfo": [], "StandingsData": []})
        assert self.statistic.get_standings()["url"] == standings_url

    def test_tasks_404_uses_virtual_tasks_and_keeps_saved_results(self):
        self.pages[f"{self.statistic.url}/standings/virtual/json"] = json.dumps({
            "TaskInfo": [{"TaskScreenName": "adt_a", "Assignment": "A", "TaskName": "First"}],
            "StandingsData": [
                {
                    "UserScreenName": "alice",
                    "Country": "JP",
                    "TaskResults": {"adt_a": {"Score": 10000, "Elapsed": 0, "Penalty": 0}},
                }
            ],
        })
        self.pages[f"{self.statistic.url}/submissions?page=1"] = f"""
            <table><thead><tr><th>Submission Time</th><th>User</th><th>Task</th><th>Score</th><th>Status</th>
            </tr></thead><tbody><tr><td>{self.statistic.end_time.isoformat()}</td>
            <td><a href="/users/alice">alice</a></td><td>A - First</td><td>50</td><td>WA</td></tr></tbody></table>
        """
        standings = self.statistic.get_standings(
            statistics={"alice": {"problems": {"B": {"result": 50}}}},
            more_statistics={"alice": {"place": "3", "score": 50}},
        )
        row = standings["result"]["alice"]
        assert [p["short"] for p in standings["problems"]] == ["A"]
        assert row["place"] == "3"
        assert row["solving"] == 50
        assert row["problems"]["B"]["result"] == 50
        assert row["problems"]["A"]["upsolving"]["result"] == 100

    def test_tasks_server_error_propagates(self):
        self.pages[f"{self.statistic.url}/tasks"] = 503
        with pytest.raises(atcoder.FailOnGetResponse) as error:
            self.statistic.get_standings()
        assert error.value.code == 503


class AtCoderSubmissionsProgressTest(SimpleTestCase):
    def test_early_stop_completes_single_cumulative_pages_progress(self):
        statistic = object.__new__(atcoder.Statistic)
        statistic._stop = None
        statistic._forbidden = None

        class NonEmptyTable:
            def __iter__(self):
                return iter(())

        def fetch_submissions(fuser=None, c_page=1):
            if c_page == 5:
                return None
            return "url", "page", NonEmptyTable(), c_page

        statistic.fetch_submissions = mock.Mock(side_effect=fetch_submissions)
        standings = {
            "result": {},
            "_submissions_info": {
                "last_page": 1,
            },
        }

        session = mock.Mock()
        session.next_bar_id.side_effect = ["first-pages", "submission-pages"]
        progress_output = io.StringIO()
        live_tqdm = functools.partial(tqdm, file=progress_output, mininterval=0)

        with (
            mock.patch("logify.live.get_current_session", return_value=session),
            mock.patch("ranking.management.modules.atcoder.tqdm", live_tqdm),
        ):
            statistic._update_submissions([None], standings)

        events = [call.kwargs for call in session.progress.call_args_list]
        assert {event["bar_id"] for event in events} == {"first-pages", "submission-pages"}

        submissions_events = [event for event in events if event["bar_id"] == "submission-pages"]
        assert submissions_events[-1]["description"] == "getting submissions: pages (1;7]", submissions_events
        assert submissions_events[-1]["current"] == 6
        assert submissions_events[-1]["total"] == 6
        assert submissions_events[-1]["completed"] is True
        assert sum(event["completed"] for event in submissions_events) == 1
        assert statistic._stop is True
