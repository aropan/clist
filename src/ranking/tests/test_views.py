import json
import re
from datetime import timedelta
from unittest import mock
from urllib.parse import urlencode

from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.db import connection
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm

from clist.models import Contest, Resource
from ranking.enums import AccountType
from ranking.models import Account, Stage, Statistics, VirtualStart
from ranking.views import (
    _get_standings_row,
    get_standings_account_type,
    get_standings_fields,
    render_standings_paging,
    versus,
)
from submissions.models import Language, Submission, Testing, Verdict
from true_coders.models import Coder


class VirtualStartTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        resource = Resource.objects.create(
            host="virtual-start.example.com",
            enable=True,
            url="https://virtual-start.example.com/",
            color="#336699",
            icon_file="resources/test.png",
            icon_updated_at=now,
        )
        cls.contest = Contest.objects.create(
            resource=resource,
            title="Virtual start",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            duration_in_secs=3600,
            url="https://virtual-start.example.com/contest?tab=problems&lang=en",
            key="virtual-start",
            host=resource.host,
        )
        cls.user = get_user_model().objects.create_user(username="virtual-starter")
        cls.coder = Coder.objects.create(user=cls.user, username=cls.user.username)

    def test_start_redirects_to_contest_url(self):
        self.client.force_login(self.user)
        url = reverse("ranking:virtual_start")
        params = {"resource": self.contest.resource_id, "contest": self.contest.pk}

        self.client.get(url, {**params, "action": "start"})
        assert not VirtualStart.objects.filter(coder=self.coder).exists()
        response = self.client.post(url, {**params, "action": "start"})

        self.assertRedirects(response, self.contest.url, fetch_redirect_response=False)
        assert VirtualStart.objects.filter(coder=self.coder, contest=self.contest).count() == 1

        response = self.client.post(f"{url}?{urlencode(params)}", {"action": "start"})

        self.assertRedirects(response, f"{url}?{urlencode(params)}", fetch_redirect_response=False)
        assert VirtualStart.objects.filter(coder=self.coder, contest=self.contest).count() == 1


class VersusTest(SimpleTestCase):
    def test_invalid_remove_index_is_rejected(self):
        request = RequestFactory().get("/versus/", {"remove": "not-an-integer"})
        response = versus(request, "first/vs/second")
        assert response.status_code == 400


class StandingsVersusColumnsTemplateTest(SimpleTestCase):
    def test_renders_table_cells_without_tag_context(self):
        content = render_to_string(
            "standings_versus_columns.html",
            {
                "versus_data": {"fields": []},
                "versus_data_row": {"win": 1, "lose": 0, "draw": 0, "total": 1},
            },
        )

        assert '<td class="versus-cell">' in content
        assert content.count("<td") == 3
        assert "<>" not in content


class VersusRatingTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.resource, cls.accounts = cls.make_rating_resource("versus-rating.example.com")

    @staticmethod
    def make_rating_resource(host, keys=("first", "second")):
        now = timezone.now()
        resource = Resource.objects.create(
            host=host,
            enable=True,
            url=f"https://{host}/",
            has_rating_history=True,
            color="#336699",
            icon_file="resources/test.png",
            icon_updated_at=now,
        )
        contest = Contest.objects.create(
            resource=resource,
            title="Versus rating",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            duration_in_secs=3600,
            url=f"https://{host}/contest",
            key="versus-rating",
            host=host,
            parsed_time=now,
            is_rated=True,
        )
        accounts = [Account.objects.create(resource=resource, key=key) for key in keys]
        for place, account in enumerate(accounts, start=1):
            Statistics.objects.create(
                account=account,
                contest=contest,
                resource=resource,
                place=str(place),
                place_as_int=place,
                solving=3 - place,
                addition={"old_rating": 1500, "rating_change": place * 10, "new_rating": 1500 + place * 10},
            )
        return resource, accounts

    def test_different_accounts_share_resource_rating_chart(self):
        query = "/vs/".join(f"{self.resource.host}:{account.key}" for account in self.accounts)

        response = self.client.get(reverse("ranking:versus", args=[query]))

        assert response.status_code == 200
        ratings = response.context["versus_data"]["ratings"]
        assert set(ratings["resources"]) == {self.resource.host}
        assert len(ratings["resources"][self.resource.host]["data"]) == 2
        assert response.content.count(b'class="rating_history"') == 1

    def test_chart_labels_round_trip_in_separate_resource_payloads(self):
        label = 'First <final> & "Co"'
        other, accounts = self.make_rating_resource("versus-other.example.com", (label, "second"))
        groups = [
            f"{self.resource.host}:{primary.key},{other.host}:{secondary.key}"
            for primary, secondary in zip(self.accounts, accounts)
        ]
        response = self.client.get(reverse("ranking:versus", args=["/vs/".join(groups)]))

        assert response.status_code == 200
        soup = BeautifulSoup(response.content, "html.parser")
        ratings = response.context["versus_data"]["ratings"]
        dates = soup.find_all("script", id="versus-rating-dates", type="application/json")
        assert len(dates) == 1
        assert json.loads(dates[0].string) == ratings["dates"]
        hosts = []
        canvases = soup.select("canvas[data-versus-rating]")
        assert len({canvas["id"] for canvas in canvases}) == len(canvases) == 2
        for canvas in canvases:
            sources = soup.find_all("script", id=canvas["data-versus-rating"], type="application/json")
            assert len(sources) == 1
            source = sources[0].string
            info = json.loads(source)
            assert info == ratings["resources"][info["host"]]
            assert info["datasets"]["labels"] == [[group] for group in groups]
            assert "<final>" not in source
            assert len(soup.find_all("select", id=canvas["id"] + "-fields")) == 1
            hosts.append(info["host"])
        assert set(hosts) == {self.resource.host, other.host}


class StandingsFieldsTest(SimpleTestCase):
    @staticmethod
    def create_contest(default_account_type=AccountType.USER, with_account_type=True):
        resource = Resource(info={}, default_account_type=default_account_type)
        return Contest(
            resource=resource,
            info={
                "fields": ["n_gold"],
                "standings": {
                    "with_account_type": with_account_type,
                    "account_type_fields": {"member": {"fixed_fields": ["n_gold"]}},
                },
            },
        )

    def test_member_account_type_scopes_its_fixed_fields(self):
        contest = self.create_contest()

        for with_detail in (False, True):
            with self.subTest(with_detail=with_detail):
                member_fields = get_standings_fields(
                    contest, division=None, with_detail=with_detail, account_type="member"
                )
                user_fields = get_standings_fields(contest, division=None, with_detail=with_detail, account_type="user")

                assert "n_gold" in member_fields
                assert "n_gold" not in user_fields

    def test_account_type_is_normalized(self):
        contest = self.create_contest()

        for value in ("member", "MEMBER"):
            with self.subTest(value=value):
                account_type, account_type_value = get_standings_account_type(contest, value)
                assert account_type == AccountType.MEMBER
                assert account_type_value == "member"

    def test_default_account_type_is_used(self):
        contest = self.create_contest(default_account_type=AccountType.MEMBER)

        account_type, account_type_value = get_standings_account_type(contest, None)

        assert account_type == AccountType.MEMBER
        assert account_type_value == "member"

    def test_account_type_is_ignored_when_filter_is_disabled(self):
        contest = self.create_contest(with_account_type=False)

        assert get_standings_account_type(contest, "member") == (None, None)

    def test_saved_rating_prediction_does_not_duplicate_rating_fields(self):
        contest = self.create_contest()
        contest.resource.rating_prediction = {}
        contest.has_fixed_rating_prediction_field = True
        contest.rating_prediction_hash = "hash"
        contest.info["fields"].extend(["old_rating", "new_rating", "rating_change", "rating_perf"])
        contest.info["_rating_calculation"] = {"config": {"save_rating": True}}

        fields = get_standings_fields(contest, division=None, with_detail=True, account_type="member")

        assert "new_rating" in fields
        assert "rating_perf" in fields
        assert "predicted_new_rating" not in fields
        assert "predicted_rating_perf" not in fields

        contest.info["_rating_calculation"]["config"]["save_rating"] = False
        fields = get_standings_fields(contest, division=None, with_detail=True, account_type="member")

        assert "predicted_new_rating" in fields
        assert "predicted_rating_perf" in fields

    def test_rating_prediction_fields_are_scoped_to_configured_account_type(self):
        contest = self.create_contest()
        contest.resource.rating_prediction = {}
        contest.has_fixed_rating_prediction_field = True
        contest.rating_prediction_hash = "hash"
        contest.info["_rating_calculation"] = {"config": {"account_type": "member", "save_rating": False}}

        member_fields = get_standings_fields(contest, division=None, with_detail=True, account_type="member")
        user_fields = get_standings_fields(contest, division=None, with_detail=True, account_type="user")

        assert "predicted_new_rating" in member_fields
        assert "predicted_rating_perf" in member_fields
        assert "predicted_new_rating" not in user_fields
        assert "predicted_rating_perf" not in user_fields


class MixedTeamStandingsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        cls.resource = Resource.objects.create(
            host="mixed-teams.example.com",
            enable=True,
            url="https://mixed-teams.example.com/",
            color="#336699",
            icon_file="resources/test.png",
            icon_updated_at=now,
        )
        cls.contest = Contest.objects.create(
            resource=cls.resource,
            title="Mixed team standings",
            key="mixed-teams",
            url="https://mixed-teams.example.com/contest",
            host=cls.resource.host,
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            duration_in_secs=3600,
            parsed_time=now,
            n_statistics=4,
            info={"fields": ["team_id", "name", "penalty"], "grouped_team": True},
        )
        cls.statistics = {}
        for handle, team_id in (
            ("alice", None),
            ("bob", None),
            ("carol", "first"),
            ("dave", "first"),
            ("eve", "second"),
        ):
            account = Account.objects.create(resource=cls.resource, key=handle)
            addition = {"team_id": team_id, "name": team_id} if team_id else {}
            statistic = Statistics.objects.create(
                contest=cls.contest,
                resource=cls.resource,
                account=account,
                place="1",
                place_as_int=1,
                solving=100,
                penalty=0,
                addition=addition,
            )
            cls.statistics[handle] = statistic
            if handle == "bob":
                cls.bob = statistic

    def assert_rendered_rows(self, **params):
        response = self.client.get(reverse("ranking:standings_by_id", args=[self.contest.pk]), params)
        assert response.status_code == 200
        statistic_ids = re.findall(rb'data-statistic-id="([0-9]+)"', response.content)
        assert len(statistic_ids) == 4
        statistics = Statistics.objects.filter(pk__in=[int(pk) for pk in statistic_ids])
        assert set(statistics.filter(addition__team_id__isnull=True).values_list("account__key", flat=True)) == {
            "alice",
            "bob",
        }
        assert statistics.filter(addition__team_id="first").count() == 1
        assert statistics.filter(addition__team_id="second").count() == 1

    def test_small_mixed_standings_keep_tied_individuals_and_group_team_members(self):
        self.contest.info["grouped_team"] = False
        self.contest.save(update_fields=["info"])
        self.assert_rendered_rows()

    def test_highlight_keeps_one_row_per_team(self):
        self.contest.info["standings"] = {"n_highlight": 2}
        self.contest.save(update_fields=["info"])
        self.assert_rendered_rows()

    @override_settings(STANDINGS_SMALL_N_STATISTICS=0)
    def test_forced_grouping_keeps_tied_individuals_and_supports_find_me(self):
        self.assert_rendered_rows(find_me=self.bob.pk)

    def test_search_finds_any_team_member(self):
        for handle in ("carol", "dave"):
            with self.subTest(handle=handle):
                response = self.client.get(
                    reverse("ranking:standings_by_id", args=[self.contest.pk]), {"search": handle}
                )
                assert response.status_code == 200
                statistic_ids = re.findall(rb'data-statistic-id="([0-9]+)"', response.content)
                assert len(statistic_ids) == 1
                assert Statistics.objects.get(pk=int(statistic_ids[0])).account.key == handle

    def test_mode_filter_supports_source_values_and_multiple_selection(self):
        self.contest.info = {"fields": ["mode"]}
        self.contest.n_statistics = len(self.statistics)
        self.contest.save(update_fields=["info", "n_statistics"])
        modes = ("Solo", "Team", "Relay", "Solo", "Team")
        for statistic, mode in zip(self.statistics.values(), modes, strict=True):
            statistic.addition = {"mode": mode}
            statistic.save(update_fields=["addition"])

        url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        for selected in ([], ["Solo"], ["Team"], ["Relay"], ["Solo", "Team"]):
            with self.subTest(selected=selected):
                response = self.client.get(url, {"mode": selected})
                assert response.status_code == 200
                assert "mode" in response.context["fields_to_select"]
                statistic_ids = re.findall(rb'data-statistic-id="([0-9]+)"', response.content)
                expected = {
                    str(statistic.pk).encode()
                    for statistic, mode in zip(self.statistics.values(), modes, strict=True)
                    if not selected or mode in selected
                }
                assert set(statistic_ids) == expected

        response = self.client.get(
            reverse("coder:search"), {"query": "field-to-select", "cid": self.contest.pk, "field": "mode"}
        )
        assert response.status_code == 200
        assert {item["id"] for item in response.json()["items"]} == set(modes)

    def test_ip_groups_require_contest_permission(self):
        group = "192.0.2.10: B A"
        other_group = "192.0.2.11: C"
        groups = [group, other_group] * 25 + [group]
        values = {"_ip_groups": groups, "_n_ip_groups": len(groups)}
        self.bob.addition.update(values)
        self.bob.save(update_fields=["addition"])
        self.contest.info["fields"].extend(values)
        self.contest.info["fields_types"] = {"_ip_groups": ["list"], "_n_ip_groups": ["int"]}
        self.contest.save(update_fields=["info"])
        self.resource.statistics_fields = {"types": self.contest.info["fields_types"]}
        self.resource.save(update_fields=["statistics_fields"])
        url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        profile_url = reverse("coder:account", args=[self.bob.account.key, self.resource.host])
        user = get_user_model().objects.create_user(username="ip-groups-reader")
        Coder.objects.create(user=user, username=user.username)
        self.client.force_login(user)

        def participant_label(field):
            response = self.client.get(url, {"field_instead_key": field})
            assert response.status_code == 200
            return BeautifulSoup(response.content, "html.parser").select_one(
                f'[data-statistic-id="{self.bob.pk}"] .handle-div'
            )

        def filter_options(field):
            return self.client.get(
                reverse("coder:search"), {"query": "field-to-select", "cid": self.contest.pk, "field": field}
            )

        columns = {"field": list(values)}
        self.assertNotContains(self.client.get(url, columns), group)
        self.assertNotContains(self.client.get(profile_url, columns), group)
        for field in values:
            assert participant_label(field).get_text(strip=True) == self.bob.account.key
            assert filter_options(field.lstrip("_")).status_code == 400

        assign_perm("view_private_fields", user, self.contest)
        assert participant_label("_ip_groups").find(title=str(groups))
        assert participant_label("_n_ip_groups").get_text(strip=True) == str(len(groups))
        self.assertContains(self.client.get(profile_url, columns), group)
        for field, expected in (("ip_groups", [group, other_group]), ("n_ip_groups", [len(groups)])):
            assert [item["id"] for item in filter_options(field).json()["items"]] == expected

        response = self.client.get(url, {"field": "_ip_groups", "groupby": "ip_groups"})
        assert response.status_code == 200
        assert {row["groupby"]: row["n_accounts"] for row in response.context["statistics"]} == {
            group: 1,
            other_group: 1,
        }

        response = self.client.get(
            "/api/v4/statistics/", {"account_id": self.bob.account_id, "with_more_fields": "true"}
        )
        (row,) = response.json()["objects"]
        assert values.keys().isdisjoint(row["more_fields"] or {})

    def test_find_me_paginates_by_grouped_rows(self):
        with mock.patch.object(Contest, "standings_per_page", new_callable=mock.PropertyMock, return_value=2):
            response = self.client.get(
                reverse("ranking:standings_by_id", args=[self.contest.pk]), {"find_me": self.bob.pk}
            )

        assert response.status_code == 200
        assert int(response.wsgi_request.GET["standings_paging"]) == 2
        assert re.findall(rb'data-statistic-id="([0-9]+)"', response.content) == [
            str(self.statistics["alice"].pk).encode(),
            str(self.bob.pk).encode(),
        ]
        assert re.findall(rb'<tr\b[^>]*\bfind-me-row\b[^>]*data-statistic-id="([0-9]+)"', response.content) == [
            str(self.bob.pk).encode()
        ]

    def test_find_me_highlights_team_for_nonrepresentative_member(self):
        Statistics.objects.filter(contest=self.contest, addition__team_id="first").update(place="2", place_as_int=2)
        with mock.patch.object(Contest, "standings_per_page", new_callable=mock.PropertyMock, return_value=2):
            response = self.client.get(
                reverse("ranking:standings_by_id", args=[self.contest.pk]),
                {"find_me": self.statistics["dave"].pk},
            )

        assert response.status_code == 200
        assert int(response.wsgi_request.GET["standings_paging"]) == 2
        assert response.context["find_me"] == self.statistics["carol"].pk
        assert re.findall(rb'<tr\b[^>]*\bfind-me-row\b[^>]*data-statistic-id="([0-9]+)"', response.content) == [
            str(self.statistics["carol"].pk).encode()
        ]

    def test_charts_find_me_highlights_any_team_member_and_individual(self):
        Statistics.objects.filter(contest=self.contest, addition__team_id="first").update(solving=200)
        for handle, representative, score in (("carol", "carol", 200), ("dave", "carol", 200), ("alice", "alice", 100)):
            with self.subTest(handle=handle):
                response = self.client.get(
                    reverse("ranking:standings_by_id", args=[self.contest.pk]),
                    {"charts": "yes", "find_me": self.statistics[handle].pk},
                )

                assert response.status_code == 200
                assert response.context["find_me"] == self.statistics[representative].pk
                scores_chart = next(chart for chart in response.context["charts"] if chart["field"] == "scores")
                assert scores_chart["my_value"] == score

    def test_grouped_find_me_uses_one_query_without_loading_account_payloads(self):
        response = self.client.get(reverse("ranking:standings_by_id", args=[self.contest.pk]))
        statistics = response.context["groupby_data"]

        with CaptureQueriesContext(connection) as queries:
            row = _get_standings_row(statistics, list(statistics.query.order_by), self.statistics["dave"].pk)

        assert row == {"pk": self.statistics["carol"].pk, "place_as_int": 1, "row_number": 1}
        assert len(queries) == 1
        sql = queries[0]["sql"]
        assert 'JOIN "ranking_account"' not in sql
        assert 'JOIN "clist_resource"' not in sql
        assert '"ranking_statistics"."addition" AS "addition"' not in sql

    def test_grouped_find_me_respects_search_filter(self):
        response = self.client.get(reverse("ranking:standings_by_id", args=[self.contest.pk]), {"search": "alice"})
        statistics = response.context["groupby_data"]

        assert _get_standings_row(statistics, list(statistics.query.order_by), self.statistics["dave"].pk) is None


class StandingsRowTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        cls.resource = Resource.objects.create(
            host="standings-row.example.com",
            enable=True,
            url="https://standings-row.example.com/",
            color="#336699",
            icon_file="resources/test.png",
            icon_updated_at=now,
        )
        cls.contest = Contest.objects.create(
            resource=cls.resource,
            title="Standings row",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            duration_in_secs=3600,
            url="https://standings-row.example.com/contest",
            key="standings-row",
            host=cls.resource.host,
            parsed_time=now,
        )
        statistics = []
        for key, place, solving, penalty in (
            ("alice", 1, 100, 20),
            ("bob", 1, 100, 10),
            ("carol", 2, 90, 0),
        ):
            account = Account.objects.create(
                resource=cls.resource,
                key=key,
                info={"payload": "x" * 4096},
            )
            statistics.append(
                Statistics.objects.create(
                    account=account,
                    contest=cls.contest,
                    resource=cls.resource,
                    place_as_int=place,
                    solving=solving,
                    penalty=penalty,
                    addition={"payload": "x" * 4096},
                )
            )
        cls.alice, cls.bob, cls.carol = statistics

    def create_upsolving(self, key):
        return Statistics.objects.create(
            account=Account.objects.create(resource=self.resource, key=key),
            contest=self.contest,
            resource=self.resource,
            skip_in_stats=True,
            solving=0,
            addition={"problems": {"A": {"upsolving": {"result": "+"}}}},
        )

    def test_find_me_pins_only_visible_upsolving_without_ownership(self):
        self.contest.n_statistics = 3
        self.contest.save(update_fields=["n_statistics"])
        target = self.create_upsolving("dave")
        url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        response = self.client.get(url, {"find_me": target.pk})
        rows = BeautifulSoup(response.content, "html.parser").select("tr.stat-cell")
        assert [int(row["data-statistic-id"]) for row in rows] == [self.alice.pk, self.bob.pk, self.carol.pk, target.pk]
        assert {"starred", "find-me-row"} <= set(rows[-1]["class"])
        assert "my-stat" not in rows[-1]["class"]

        response = self.client.get(url, {"find_me": target.pk, "search": "alice"})
        self.assertContains(response, f'data-statistic-id="{self.alice.pk}"')
        self.assertNotContains(response, f'data-statistic-id="{target.pk}"')

    def create_tied_statistics(self):
        self.contest.n_statistics = 66
        self.contest.info = {"fields": ["penalty"]}
        self.contest.save(update_fields=["n_statistics", "info"])
        accounts = Account.objects.bulk_create([Account(resource=self.resource, key=f"tied{i}") for i in range(63)])
        return Statistics.objects.bulk_create([
            Statistics(contest=self.contest, resource=self.resource, account=a, place_as_int=2, solving=90, penalty=0)
            for a in accounts
        ])

    def test_stage_timeline_loads_all_rows_without_attempt_times(self):
        self.create_tied_statistics()
        self.contest.kind = "stage"
        self.contest.save(update_fields=["kind"])
        Stage.objects.create(contest=self.contest)
        self.contest.statistics_set.update(addition={"problems": {"A": {"result": "-"}}})

        url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        response = self.client.get(url, {"timeline": "show"})
        assert response.context["timeline"] == "show"
        self.assertContains(response, 'data-statistic-id="', count=self.contest.n_statistics)

    def test_pagination_with_multiple_accounts(self):
        self.create_tied_statistics()
        target = self.create_upsolving("dave")
        user = get_user_model().objects.create_user(username="viewer")
        coder = Coder.objects.create(user=user, username=user.username)
        self.alice.account.coders.add(coder)
        target.account.coders.add(coder)
        self.client.force_login(user)
        url = reverse("ranking:standings_by_id", args=[self.contest.pk])

        first = BeautifulSoup(self.client.get(url).content, "html.parser")
        assert len(first.select(".standings-remainder a")) == 1
        response = self.client.get(url, {"find_me": target.pk})
        page = BeautifulSoup(response.content, "html.parser")
        assert len(page.select(".endless_more")) == 1
        rows = page.select(f'tr.find-me-row.my-stat[data-statistic-id="{target.pk}"]')
        assert len(rows) == 1
        assert "pinned-upsolving" in rows[0]["class"]

    def standings_fragment(self, link):
        return self.client.get(f"{link}&querystring_key=standings_paging", HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_remainder_detects_a_shift_without_duplicate_rows(self):
        tied = self.create_tied_statistics()
        url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        first = BeautifulSoup(self.client.get(url, {"search": "score:90"}).content, "html.parser")
        link = first.select_one(".standings-remainder a")["href"]

        # A row leaves the first 50 and another enters at the end of the filtered table.
        Statistics.objects.filter(pk=tied[0].pk).update(solving=0)
        Statistics.objects.filter(pk=self.alice.pk).update(solving=90, place_as_int=3)
        assert self.standings_fragment(link).status_code == 204

        # Moving a later row to the front restores the original 50th row.
        Statistics.objects.filter(pk=tied[-1].pk).update(place_as_int=1)
        assert self.standings_fragment(link).status_code == 204

    def test_stale_remainder_does_not_repeat_first_page(self):
        self.create_tied_statistics()
        url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        first = BeautifulSoup(self.client.get(url).content, "html.parser")
        link = first.select_one(".standings-remainder a")["href"]

        self.contest.info["problems"] = [{"short": "A"}]
        self.contest.save(update_fields=["info"])
        assert self.standings_fragment(link).status_code == 204

        del self.contest.info["problems"]
        self.contest.n_statistics = 501
        self.contest.save(update_fields=["info", "n_statistics"])
        assert self.standings_fragment(link).status_code == 204

    def test_pagination_across_tied_places_and_upsolving(self):
        tied = self.create_tied_statistics()
        unplaced = [self.create_upsolving(key) for key in ("dave", "eve")]
        url = reverse("ranking:standings_by_id", args=[self.contest.pk])

        first = BeautifulSoup(self.client.get(url, {"search": "regex:.*"}).content, "html.parser")
        link = first.select_one(".standings-remainder a")["href"]
        rest = BeautifulSoup(self.standings_fragment(link).content, "html.parser")
        link = rest.select_one(".endless_more")["href"]
        assert "standings_paging=2" in link
        more = BeautifulSoup(self.standings_fragment(link).content, "html.parser")
        rows = [part.select("tr.stat-cell") for part in (first, rest, more)]
        assert list(map(len, rows)) == [50, 16, 2]
        expected = [self.bob, self.alice, self.carol, *tied, *unplaced]
        for i, row in enumerate(rows[0] + rows[1] + rows[2], 1):
            assert int(row["data-statistic-id"]) == expected[i - 1].pk
            assert f"({i})" in row.select_one(".place-cell").text

        # After a 204 or a Cloudflare challenge, only upsolving should require another request.
        for params in ({"standings_paging": 1}, {"__cf_chk__": ""}):
            retry = self.client.get(url, params)
            assert not retry.context["paginate_on_scroll"]
            self.assertContains(retry, 'data-statistic-id="', count=self.contest.n_statistics)

    def test_submission_identifiers_round_trip_as_data_and_link_text(self):
        standings_url = reverse("ranking:standings_by_id", args=[self.contest.pk])
        response = self.client.get(standings_url)
        self.assertContains(response, '<script id="standings-submissions" type="application/json">false</script>')

        self.contest.has_submissions = self.contest.has_submissions_tests = True
        self.contest.save(update_fields=["has_submissions", "has_submissions_tests"])
        submission = Submission.objects.create(
            contest=self.contest,
            statistic=self.alice,
            account=self.alice.account,
            secondary_key="1",
            problem_short='A<B>&"C"',
            verdict=Verdict.objects.create(id="V<X>", name="Verdict"),
            language=Language.objects.create(id="C<T>", name="Language"),
            contest_time=timedelta(seconds=90),
            current_result="+",
            current_attempt=1,
        )
        Testing.objects.create(submission=submission, verdict=submission.verdict, secondary_key="1")

        response = self.client.get(standings_url)
        timeline = BeautifulSoup(response.content, "html.parser").select_one("body script#standings-submissions")
        assert timeline["type"] == "application/json"
        assert "standings-submissions" in timeline.find_next_sibling("script").string
        assert "<" not in timeline.string
        assert json.loads(timeline.string) == {str(self.alice.pk): {submission.problem_short: [[90, "+", 1]]}}

        url = reverse("submissions:submissions_by_id", args=[self.contest.pk])
        response = self.client.get(url)
        row = BeautifulSoup(response.content, "html.parser").select_one("#submissions tbody tr")
        for field, value in (
            ("problem", submission.problem_short),
            ("verdict", submission.verdict_id),
            ("language", submission.language_id),
        ):
            link = row.find("a", string=value)
            self.assertURLEqual(link["href"], f"{url}?{urlencode({field: value})}")
        assert row.select_one(".testing-verdict-result .badge").string == submission.verdict_id

    def test_get_standings_row_sorts_only_required_columns(self):
        order = ["place_as_int", "-solving", "penalty", "pk"]
        statistics = (
            Statistics.objects
            .filter(contest=self.contest)
            .select_related("account__resource")
            .prefetch_related("account__coders")
            .order_by(*order)
        )

        with CaptureQueriesContext(connection) as queries:
            row = _get_standings_row(statistics, order, self.alice.pk)

        assert row == {"pk": self.alice.pk, "place_as_int": 1, "row_number": 2}
        assert len(queries) == 1
        sql = queries[0]["sql"]
        assert '"ranking_statistics"."addition"' not in sql
        assert 'JOIN "ranking_account"' not in sql
        assert 'JOIN "clist_resource"' not in sql

    def test_get_standings_row_returns_none_for_filtered_out_statistic(self):
        order = ["place_as_int", "-solving", "penalty", "pk"]
        statistics = Statistics.objects.filter(contest=self.contest, place_as_int=1).order_by(*order)

        assert _get_standings_row(statistics, order, self.carol.pk) is None

    def test_get_standings_row_uses_queryset_database(self):
        order = ["place_as_int", "-solving", "penalty", "pk"]
        statistics = Statistics.objects.filter(contest=self.contest).order_by(*order)

        raw_row = mock.Mock(pk=self.alice.pk, place_as_int=1, row_number=1)
        with mock.patch.object(Statistics.objects, "raw", return_value=[raw_row]) as raw:
            row = _get_standings_row(statistics, order, self.alice.pk)

        assert raw.call_args.kwargs["using"] == statistics.db
        assert row == {"pk": self.alice.pk, "place_as_int": 1, "row_number": 1}

    @mock.patch("ranking.views.get_template")
    def test_live_render_uses_full_small_contest_page_size(self, get_template):
        self.contest.n_statistics = 163
        statistic_ids = [self.alice.pk, self.bob.pk, self.carol.pk]
        get_template.return_value.render.side_effect = lambda context: str(context["per_page"])

        rendered = render_standings_paging(self.contest, statistic_ids, with_detail=False)

        assert rendered == {"page": "163", "total": 3}

    def test_live_render_escapes_parser_markup(self):
        attack = '<img src=x onerror="alert(1)">'
        self.contest.info = {"problems": [{"short": "A", "full_score": 100}]}
        self.contest.save(update_fields=["info"])
        self.alice.account.url = "javascript:alert(1)"
        self.alice.account.save(update_fields=["url"])
        self.alice.addition = {"url": "javascript:alert(1)", "problems": {"A": {"result": attack, "icon": attack}}}
        self.alice.save(update_fields=["addition"])

        page = render_standings_paging(self.contest, [self.alice.pk], with_detail=False)["page"]

        assert attack not in page
        assert "&lt;img" in page
        assert 'href="javascript:' not in page
