from datetime import timedelta
from unittest.mock import PropertyMock, patch

from asgiref.sync import async_to_sync
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from guardian.shortcuts import assign_perm
from lxml import html

from clist.models import Contest, Problem, ProblemTag, ProblemVerdict, Resource
from clist.tests import MIDDLEWARE_WITHOUT_DEBUG_TOOLING
from ranking.consumers import ContestConsumer
from ranking.models import Account, Module, Stage, Statistics, VirtualStart
from ranking.views import render_standings_paging
from true_coders.models import Coder, CoderList, Filter, Party


@override_settings(
    MIDDLEWARE=MIDDLEWARE_WITHOUT_DEBUG_TOOLING,
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "contest-visibility-tests"}
    },
)
class ContestVisibilityTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        now = timezone.now()
        with patch.object(Resource, "update_icon"):
            cls.resource = Resource.objects.create(
                host="visibility.example", enable=True, url="https://visibility.example"
            )
        Module.objects.create(
            resource=cls.resource, max_delay_after_end=timedelta(days=1), delay_on_error=timedelta(minutes=1)
        )
        cls.account = Account.objects.create(key="player", resource=cls.resource)
        cls.user = User.objects.create_user("viewer")
        cls.coder = Coder.objects.create(user=cls.user, username=cls.user.username)
        for key in ("public", "private", "stage", "upcoming"):
            contest = Contest.objects.create(
                key=key,
                title=key.title(),
                kind="stage" if key == "stage" else None,
                resource=cls.resource,
                host=cls.resource.host,
                url=f"https://visibility.example/{key}",
                start_time=now + timedelta(hours=2 if key == "upcoming" else -2),
                end_time=now + timedelta(hours=3),
                invisible=key in {"private", "stage"},
                info={"problems": [{"short": "A"}]},
            )
            setattr(cls, key, contest)
            Statistics.objects.create(
                account=cls.account,
                resource=cls.resource,
                contest=contest,
                addition={"problems": {"A": {"solution": "sample source", "result": "+"}}},
            )
        Contest.objects.update(n_statistics=1)
        Stage.objects.create(contest=cls.stage).contests.add(cls.private)

    def test_solutions_require_contest_access_and_ownership_until_end(self):
        self.client.force_login(self.user)
        self.user.is_staff = True
        self.user.save()
        for contest in (self.public, self.stage):
            assign_perm("view_private_fields", self.user, contest)
        url = reverse("ranking:solution", args=[self.public.statistics_set.get().pk, "A"])
        stage_stat = self.stage.statistics_set.get()
        self.stage.statistics_set.update(addition={"problems": {"A": {"external_solution": True}}})
        with patch.object(Resource, "plugin", new_callable=PropertyMock) as fetch:
            assert self.client.get(reverse("ranking:solution", args=[stage_stat.pk, "A"])).status_code == 403
            fetch.assert_not_called()
        assert self.client.get(url).status_code == 403
        self.account.coders.add(self.coder)
        self.assertContains(self.client.get(url), "sample source")
        private_url = reverse("ranking:solution", args=[self.private.statistics_set.get().pk, "A"])
        assert self.client.get(private_url).status_code == 404

        self.account.coders.remove(self.coder)
        self.user.is_superuser = True
        self.user.save()
        self.assertContains(self.client.get(url), "sample source")
        self.user.is_superuser = False
        self.user.save()
        Contest.objects.filter(pk=self.public.pk).update(end_time=timezone.now())
        self.assertContains(self.client.get(url), "sample source")

    def test_live_solution_data_is_private_across_public_views(self):
        self.client.force_login(self.user)
        link = "https://visibility.example/submission/1"
        participant_link = "https://visibility.example/submissions/player"
        extra_link = "https://visibility.example/details"
        result = {"url": link, "result": "+", "solution": "stored source", "user_solution": "uploaded source"}
        self.public.statistics_set.update(
            addition={
                "url": participant_link,
                "problems": {"A": {**result, "upsolving": result}},
                "history": [{**result, "label": "Round A"}, {"label": "Round B", "url": extra_link}],
            }
        )
        standings_url = reverse("ranking:standings_by_id", args=[self.public.pk])
        self.assertNotContains(self.client.get(standings_url), participant_link)
        self.public.info["fields"] = ["history"]
        self.public.save(update_fields=["info"])
        self.resource.statistics_fields = {"types": {"history": ["list"]}}
        self.resource.save(update_fields=["statistics_fields"])

        profile_url = reverse("coder:account", args=[self.account.key, self.resource.host])
        private_values = (link, participant_link, extra_link, "stored source", "uploaded source")
        for path, params in (
            (standings_url, {"field": "history", "field_instead_key": "history"}),
            (profile_url, {"field": "history"}),
        ):
            response = self.client.get(path, params)
            self.assertContains(response, "Round A")
            for private_value in private_values:
                self.assertNotContains(response, private_value)

        params = {"contest_id": self.public.pk, "with_problems": "true", "with_more_fields": "true"}
        response = self.client.get("/api/v2/statistics/", params)
        (row,) = response.json()["objects"]
        assert row["problems"]["A"]["upsolving"]["result"] == "+"
        for private_value in private_values:
            self.assertNotContains(response, private_value)
        self.account.coders.add(self.coder)
        shared_rows = render_standings_paging(self.public, [self.public.statistics_set.get().pk])["page"]
        for private_value in private_values:
            assert private_value not in shared_rows

        for superuser in (False, True):
            if superuser:
                self.account.coders.remove(self.coder)
                self.user.is_superuser = True
                self.user.save(update_fields=["is_superuser"])
            self.assertContains(self.client.get(standings_url), f'href="{participant_link}"')
            profile = self.client.get(profile_url, {"field": "history"})
            api = self.client.get("/api/v2/statistics/", params)
            for private_value in private_values:
                self.assertNotContains(profile, private_value)
                self.assertNotContains(api, private_value)
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        Contest.objects.filter(pk=self.public.pk).update(end_time=timezone.now())
        response = self.client.get("/api/v2/statistics/", params)
        self.assertContains(response, link)
        self.assertContains(response, participant_link)
        self.assertNotContains(response, "stored source")
        self.assertContains(self.client.get(profile_url), participant_link)

    def test_combined_standings_use_each_contests_end_time(self):
        for contest in (self.public, self.stage):
            result = {"url": f"https://visibility.example/results/{contest.key}", "result": "+"}
            contest.statistics_set.update(
                addition={"url": f"https://visibility.example/participant/{contest.key}", "problems": {"A": result}}
            )
        Contest.objects.filter(pk=self.public.pk).update(end_time=timezone.now())
        page = self.client.get(f"/standings/{self.public.pk},{self.stage.pk}/")
        self.assertContains(page, "https://visibility.example/results/public")
        self.assertNotContains(page, "https://visibility.example/results/stage")
        self.assertContains(page, "https://visibility.example/participant/public")
        self.assertNotContains(page, "https://visibility.example/participant/stage")

    def test_live_suggestions_page_only_scalar_values(self):
        self.public.info["fields"] = ["school", "url"]
        self.public.save(update_fields=["info"])
        self.public.statistics_set.update(addition={"url": "/submission/1"})
        round_link = f"/standings/{self.public.pk}/?find_me={self.public.statistics_set.get().pk}"
        schools = (
            "Avon University",
            "Avon University",
            "City School",
            {"name": "University", "solution": "sample"},
            ["University", {"url": "/submission/2"}],
            "York University",
        )
        for key, school in enumerate(schools):
            Statistics.objects.create(
                account=Account.objects.create(resource=self.resource, key=f"school-{key}"),
                contest=self.public,
                resource=self.resource,
                addition={"school": school, "url": round_link},
            )
        params = {
            "query": "field-to-select",
            "cid": self.public.pk,
            "field": "school",
            "text": "university",
            "count": 1,
            "page": 2,
        }
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("coder:search"), params)
        assert [item["id"] for item in response.json()["items"]] == ["York University"]
        assert any("SELECT DISTINCT" in q["sql"] and "LIMIT 1 OFFSET 1" in q["sql"] for q in queries)
        url = reverse("coder:search")
        assert self.client.get(url, {**params, "page": 3}).json()["items"] == []
        links = self.client.get(url, {**params, "field": "url", "text": "", "page": 1, "count": 10})
        assert [item["id"] for item in links.json()["items"]] == [round_link]
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        self.client.force_login(self.user)
        assert self.client.get(url, {**params, "page": 3}).json()["items"] == []
        Contest.objects.filter(pk=self.public.pk).update(end_time=timezone.now())
        response = self.client.get(url, {**params, "text": "", "page": 1, "count": 20})
        assert schools[3] in [item["id"] for item in response.json()["items"]]

    def test_live_stage_preserves_round_standings_links(self):
        round_stat = self.public.statistics_set.get()
        round_link = reverse("ranking:standings_by_id", args=[self.public.pk]) + f"?find_me={round_stat.pk}"
        self.stage.statistics_set.update(
            addition={"url": round_link, "problems": {"A": {"result": 100, "url": round_link}}}
        )
        page = self.client.get(reverse("ranking:standings_by_id", args=[self.stage.pk]))
        self.assertContains(page, f'href="{round_link}"', count=2)

    def test_standings_and_submissions_scope_all_contests(self):
        for path in (
            f"/standings/{self.private.slug}/",
            f"/submissions/{self.private.pk}/",
            f"/standings/{self.stage.pk},{self.private.pk}/",
            f"/standings/{self.private.pk},{self.stage.pk}/",
        ):
            assert self.client.get(path).status_code == 404, path
        for switch in ("all", "parsed"):
            response = self.client.get("/standings/", {"switch": switch})
            self.assertNotContains(response, f"/standings/private-{self.private.pk}/")
        self.client.force_login(self.user)
        assign_perm("view_contest", self.user, self.private)
        assert self.client.get(f"/standings/{self.private.pk}/").status_code == 200

    def test_hidden_standings_require_a_verified_link_to_the_participant(self):
        self.client.force_login(self.user)
        url = reverse("ranking:standings", args=[self.private.slug, self.private.pk])
        listing = reverse("ranking:standings_list")
        self.account.coders.add(self.coder)
        self.account.verified_accounts.create(coder=Coder.objects.create(username="other"))
        unrelated = Account.objects.create(key="unrelated", resource=self.resource)
        unrelated.coders.add(self.coder)
        unrelated.verified_accounts.create(coder=self.coder)
        assert self.client.get(url).status_code == 404
        self.assertNotContains(self.client.get(listing), url)

        self.account.verified_accounts.create(coder=self.coder)
        self.assertNotContains(self.client.get(url), 'id="update_statistics_btn"')
        for switch in ("all", "parsed"):
            self.assertContains(self.client.get(listing, {"switch": switch}), url)
        assert self.client.get(f"/standings/{self.public.pk},{self.private.pk}/").status_code == 200
        assert self.client.get(f"/submissions/{self.private.pk}/").status_code == 200

        self.account.coders.remove(self.coder)
        assert self.client.get(url).status_code == 404

    def test_verified_participation_only_opens_hidden_competitions(self):
        self.account.coders.add(self.coder)
        self.account.verified_accounts.create(coder=self.coder)
        self.private.statistics_set.update(skip_in_stats=True)
        Contest.objects.filter(pk=self.public.pk).update(invisible=True, kind="algorithm")
        contests = Contest.objects.for_viewer(self.user, published_stages=True)
        assert not contests.filter(pk__in=[self.public.pk, self.private.pk]).exists()

    @patch("true_coders.views.call_command_parse_statistics.delay")
    def test_hidden_standings_update_requires_verified_participation_and_enabled_updates(self, delay):
        self.client.force_login(self.user)
        self.account.coders.add(self.coder)
        reset_url = reverse("ranking:standings_action")
        reset = {"action": "reset_contest_statistic_timing", "cid": self.private.pk}
        update_url = reverse("coder:change")
        update = {"pk": self.coder.pk, "name": "update-statistics", "id": self.private.pk}
        contest = Contest.objects.filter(pk=self.private.pk)
        contest.update(allow_updating_statistics_for_participants=True, statistic_timing=timezone.now())
        assert self.client.post(reset_url, reset).status_code == 403
        assert self.client.post(update_url, update).status_code == 400
        delay.assert_not_called()

        self.account.verified_accounts.create(coder=self.coder)
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(reverse("ranking:standings_by_id", args=[self.private.pk]))
        self.assertContains(page, 'id="update_statistics_btn"')
        assert sum("ranking_verifiedaccount" in q["sql"] for q in queries) <= 2
        for response in (page, self.client.get(reverse("ranking:standings_list"))):
            self.assertContains(response, f'data-contest-id="{self.private.pk}"')
        assert self.client.post(reset_url, reset).status_code == 200
        self.private.refresh_from_db()
        assert self.private.statistic_timing is None
        response = self.client.post(update_url, update)
        assert response.status_code == 200
        assert response.json()["can_view_live_log"] is False
        delay.assert_called_once_with(contest_id=str(self.private.pk), job_id=response.json()["job_id"])
        assert self.client.post(reverse("ranking:standings_list"), {"action": "reparse"}).status_code == 403

        contest.update(allow_updating_statistics_for_participants=False)
        assert self.client.post(reset_url, reset).status_code == 403
        assert self.client.post(update_url, update).status_code == 400
        delay.assert_called_once()

    def test_websocket_standings_access(self):
        async def handshake(value, user):
            ws = WebsocketCommunicator(ContestConsumer.as_asgi(), f"/?pk={value}")
            ws.scope["user"] = user
            accepted, _ = await ws.connect()
            await ws.disconnect()
            return accepted

        # Keep the TestCase transaction available to the consumer's async database adapter.
        with patch("channels.db.close_old_connections"):
            assert async_to_sync(handshake)(self.stage.pk, AnonymousUser())
            for value in (self.private.pk, "", "invalid"):
                assert not async_to_sync(handshake)(value, AnonymousUser())
            self.account.coders.add(self.coder)
            assert not async_to_sync(handshake)(self.private.pk, self.user)
            self.account.verified_accounts.create(coder=self.coder)
            assert async_to_sync(handshake)(self.private.pk, self.user)

    def test_rating_and_score_history_respect_contest_visibility(self):
        self.client.force_login(self.user)
        self.account.coders.add(self.coder)
        self.resource.has_rating_history = True
        self.resource.info["ratings"] = {"score_history": {"charts": []}}
        self.resource.save(update_fields=["has_rating_history", "info"])
        Contest.objects.filter(pk__in=[self.public.pk, self.private.pk]).update(is_rated=True)
        public, private = (contest.statistics_set.get() for contest in (self.public, self.private))
        Statistics.objects.filter(pk__in=[public.pk, private.pk]).update(
            addition={"new_rating": 1500, "_score_history": [{"timestamp": timezone.now().timestamp(), "score": 1}]}
        )

        def rating_contests():
            response = self.client.get(reverse("coder:ratings", args=[self.coder.username]))
            return {
                row["cid"]
                for resource in response.json()["data"]["resources"].values()
                for series in resource["data"]
                for row in series
            }

        assert rating_contests() == {self.public.pk}
        private_url = reverse("ranking:score-history", args=[private.pk])
        assert self.client.get(private_url).status_code == 404
        mixed_url = reverse("ranking:score-histories", args=[f"{public.pk},{private.pk}"])
        response = self.client.get(mixed_url)
        assert list(response.context["statistics"]) == [public]

        assign_perm("view_contest", self.user, self.private)
        assert rating_contests() == {self.public.pk, self.private.pk}
        assert self.client.get(private_url).status_code == 200

    def test_search_and_api_visibility(self):
        self.client.force_login(self.user)
        for query in ("contests", "notpast"):
            response = self.client.get("/settings/search/", {"query": query})
            assert {item["id"] for item in response.json()["items"]} == {self.public.pk, self.upcoming.pk}
        options = self.client.get(
            "/settings/search/", {"query": "field-to-select", "cid": self.private.pk, "field": "rating"}
        )
        assert options.status_code == 404
        other = Coder.objects.create(username="party-owner")
        published = Party.objects.create(name="Public party", author=other)
        Party.objects.create(name="Private party", author=other, is_hidden=True)
        response = self.client.get("/settings/search/", {"query": "party", "text": "party"})
        assert [item["id"] for item in response.json()["items"]] == [published.pk]
        problem = Problem.objects.create(resource=self.resource, key="a", name="Shown")
        problem.contests.add(self.public, self.private)
        hidden = Problem.objects.create(resource=self.resource, key="b", name="Hidden", visible=False)
        hidden.contests.add(self.public)
        objects = self.client.get("/api/v4/problem/").json()["objects"]
        assert [(o["id"], o["contest_ids"]) for o in objects] == [(problem.pk, [self.public.pk])]
        stats = self.client.get("/api/v2/statistics/", {"account_id": self.account.pk}).json()["objects"]
        assert {o["contest_id"] for o in stats} == {self.public.pk, self.upcoming.pk}
        self.account.coders.add(self.coder)
        search_url = reverse("coder:search")
        for query in ("accounts", "coders"):
            assert self.client.get(search_url, {"query": query, "contest": self.private.pk}).json()["items"] == []
            assert self.client.get(search_url, {"query": query, "contest": self.public.pk}).json()["items"]
        for name, key in (("coder:accounts", "accounts"), ("coder:coders", "coders")):
            response = self.client.get(reverse(name), {"contest": self.private.pk})
            assert not list(response.context[key])
        catalog = reverse("clist:problems")
        response = self.client.get(catalog, {"contest": self.public.pk})
        assert [p.pk for p in response.context["problems"]] == [problem.pk]
        assert [c.pk for c in response.context["problems"][0].contests.all()] == [self.public.pk]
        assert not list(self.client.get(catalog, {"contest": self.private.pk}).context["problems"])

    def test_autocomplete_uses_literal_optional_search_text(self):
        self.client.force_login(self.user)
        search_url = reverse("coder:search")
        tag = ProblemTag.objects.create(name="Sample [tag]")
        party = Party.objects.create(name="Sample [party]", author=self.coder)
        for query, text, expected in (
            ("tags", "[", tag.pk),
            ("resources", "VISIBILITY", self.resource.pk),
            ("resources-for-add-account", "visibility.", self.resource.pk),
            ("contests", "pub", self.public.pk),
            ("notpast", "upcom", self.upcoming.pk),
            ("party", "[", party.pk),
        ):
            response = self.client.get(search_url, {"query": query, "text": text})
            assert [item["id"] for item in response.json()["items"]] == [expected]
            assert self.client.get(search_url, {"query": query, "text": ".*"}).json()["items"] == []
        for query in ("tags", "resources-for-add-account"):
            assert self.client.get(search_url, {"query": query, "text": ""}).json()["items"]

    def test_standings_preferences(self):
        self.client.force_login(self.user)
        standings_url = reverse("ranking:standings_by_id", args=[self.public.pk])
        params = {"detail": "true", "solution": "true", "autoreload": "false"}
        response = self.client.get(standings_url, params)
        for key, value in (("detail", True), ("solution", True), ("autoreload", False)):
            assert response.context[f"with_{key}"] == value
        self.coder.refresh_from_db()
        assert all(f"standings_with_{key}" not in self.coder.settings for key in params)
        for key, action in (("detail", "detail"), ("solution", "solution"), ("autoreload", "auto-reload")):
            response = self.client.post(
                reverse("coder:change"), {"pk": self.coder.pk, "name": f"standings-{action}", "value": params[key]}
            )
            assert response.status_code == 200
        self.coder.refresh_from_db()
        assert [self.coder.settings[f"standings_with_{key}"] for key in params] == [True, True, False]

    def test_virtual_start_picks_only_eligible_contests(self):
        self.client.force_login(self.user)
        url = reverse("ranking:virtual_start")
        for value in (self.private.pk, self.stage.pk, self.upcoming.pk):
            assert self.client.get(url, {"contest": value}).status_code == 404
        assert not VirtualStart.objects.exists()
        response = self.client.get(url, {"resource": self.resource.pk, "contest": "auto"})
        assert response.context["params"]["contests"] == [self.public]
        problem = Problem.objects.create(resource=self.resource, key="a", name="A")
        problem.contests.add(self.public)
        self.coder.verdicts.create(problem=problem, verdict=ProblemVerdict.SOLVED)
        self.client.post(url, {"contest": self.public.pk, "action": "start"})
        assert not VirtualStart.objects.exists()

    def test_virtual_start_submits_the_displayed_round(self):
        self.client.force_login(self.user)
        url = reverse("ranking:virtual_start") + f"?resource={self.resource.pk}"
        page = html.fromstring(self.client.get(url).content)
        (form,) = page.xpath('//form[.//button[@value="start"]]')
        Contest.objects.filter(pk=self.upcoming.pk).update(start_time=timezone.now() - timedelta(minutes=1))
        self.client.post(url, {**dict(form.form_values()), "action": "start"})
        assert VirtualStart.objects.get(coder=self.coder).object_id == self.public.pk

    def test_private_list_alias_requires_access(self):
        other = Coder.objects.create(username="list-owner")
        restricted = CoderList.objects.create(owner=other, name="Restricted", custom_names=True)
        public = CoderList.objects.create(owner=other, name="Public", access_level="public", custom_names=True)
        for group_list, alias in ((restricted, "private-alias"), (public, None)):
            group = group_list.groups.create(name=alias)
            group.values.create(coder_list=group_list, account=self.account)
        self.client.force_login(self.user)
        paths = {
            "/accounts/": "accounts",
            f"/resource/{self.resource.host}/": "top",
            f"/standings/{self.public.pk}/": "statistics",
        }
        Account.objects.filter(pk=self.account.pk).update(rating=1700)
        selection = {"list": [str(public.uuid), str(restricted.uuid)]}
        for path, key in paths.items():
            response = self.client.get(path, selection)
            assert [row.value_instead_key for row in response.context[key]] == [None], path
        restricted.owner = self.coder
        restricted.save(update_fields=["owner"])
        accounts = self.client.get("/accounts/", selection).context["accounts"]
        assert [row.value_instead_key for row in accounts] == ["private-alias"]

    def test_foreign_filters_are_private_in_api_and_calendar(self):
        self.client.force_login(self.user)
        other = Coder.objects.create(username="filter-owner")
        for owner in (self.coder, other):
            Filter.objects.create(coder=owner, categories=["api"], contest=self.public, to_show=False)
        for category, expected in ((f"api@{other.username}", True), (f"api@{self.coder.username}", False)):
            response = self.client.get("/api/v2/contest/", {"filtered": "true", "category": category})
            assert (self.public.pk in {o["id"] for o in response.json()["objects"]}) == expected
            events = self.client.post("/get/events/", {"categories": [category]})
            assert (self.public.pk in {o["id"] for o in events.json()}) == expected
