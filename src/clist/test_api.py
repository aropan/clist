from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken

from clist.api.common import BaseModelResource
from clist.models import Contest, Problem, Resource
from ranking.models import Account, Statistics
from true_coders.models import Coder, Filter


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class ApiFilterTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user("filter-reader")
        cls.coder = Coder.objects.create(user=user, username=user.username, settings={"api_throttle_at": 100})
        cls.resource = Resource(host="filters.example", enable=True)
        Resource.objects.bulk_create([cls.resource])
        now = timezone.now()

        def contest(title, days, minutes):
            start = now + timedelta(days=days)
            return Contest.objects.create(
                resource=cls.resource,
                title=title,
                key=title,
                start_time=start,
                end_time=start + timedelta(minutes=minutes),
            )

        contest("Yesterday", -1, 120)
        cls.today = contest("Today", 0, 120)
        cls.later = contest("Later", 2, 30)

    def setUp(self):
        self.client.force_login(self.coder.user)

    def test_problem_list_filters(self):
        single = Problem.objects.create(resource=self.resource, key="a", name="Single")
        single.contests.add(self.today)
        shared = Problem.objects.create(resource=self.resource, key="b", name="Shared")
        shared.contests.add(self.today, self.later)
        Problem.objects.create(resource=self.resource, key="c", name="No contests")

        for param, value, expected in (
            ("contest_ids__exact", f"{{{self.today.pk}}}", {single.pk}),
            ("contest_ids__contains", "{}", {single.pk, shared.pk}),
            ("contest_ids__contains", f'{{"{self.later.pk}"}}', {shared.pk}),
            ("contest_ids__contains", self.later.pk, {shared.pk}),
            ("contest_ids__contains", f"{self.today.pk},{self.later.pk}", {shared.pk}),
        ):
            with self.subTest(param=param, value=value):
                response = self.client.get("/api/v4/problem/", {param: value})
                assert response.status_code == 200
                assert {obj["id"] for obj in response.json()["objects"]} == expected

    def test_invalid_filters_explain_the_expected_format_without_echoing_input(self):
        for path, param, value, hint in (
            ("v4/problem", "contest_ids__contains", "1,private-value", "1,2"),
            ("v4/problem", "contest_ids__contains", '{"1,2"}', "1,2"),
            ("v4/problem", "contest_ids", str(2**31), "1,2"),
            ("v4/account", "resource_id__in", "true", "integer"),
            ("v4/statistics", "rating_change__isnull", "private-value", "true"),
            ("v1/contest", "filtered", "private-value", "true"),
            ("v4/resource", "total_count", "private-value", "true"),
            ("v2/contest", "start_time__during", "private-value", "seconds"),
            ("v4/contest", "start__gt", "private-value", "YYYY-MM-DD"),
            ("v4/contest", "order_by", "duration__private-value", "field"),
            ("v1/resource", "offset", str(2**63), "integer"),
        ):
            with self.subTest(path=path, param=param):
                response = self.client.get(f"/api/{path}/", {param: value})
                assert response.status_code == 400
                error = response.json()["error"]
                assert param in error
                assert hint in error
                assert "private-value" not in error
                assert value not in error

    def test_contest_filters_and_counts(self):
        for version in (1, 4):
            with self.subTest(version=version):
                params = {"id__in": [f"0,{self.today.pk}", self.later.pk], "duration__gte": "1 hour"}
                response = self.client.get(f"/api/v{version}/contest/", params)
                assert [row["id"] for row in response.json()["objects"]] == [self.today.pk]

        params = {"end_time__during": "1 day", "upcoming": "yes", "total_count": "yes"}
        response = self.client.get("/api/v4/contest/", params)
        assert [row["id"] for row in response.json()["objects"]] == [self.today.pk]
        assert response.json()["meta"]["total_count"] == 1
        response = self.client.get("/api/v4/contest/", {"id": 2**40})
        assert response.json()["objects"] == []
        assert response.json()["meta"]["estimated_count"] == 0

    def test_statistics_coder_and_rating_filters(self):
        account = Account.objects.create(key="player", resource=self.resource)
        account.coders.add(self.coder)
        other = Account.objects.create(key="other", resource=self.resource)
        Statistics.objects.create(
            resource=self.resource, account=other, contest=self.today, addition={"new_rating": 1200}
        )
        Statistics.objects.create(resource=self.resource, account=account, contest=self.later)
        stat = Statistics.objects.create(
            resource=self.resource, account=account, contest=self.today, addition={"new_rating": 1500}
        )
        params = {"coder_id": self.coder.pk, "new_rating__isnull": "false"}
        response = self.client.get("/api/v4/statistics/", params)
        assert [row["id"] for row in response.json()["objects"]] == [stat.pk]


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
)
class CoderApiTest(TestCase):
    def test_list_serializes_coders_with_missing_fields(self):
        user = get_user_model().objects.create_user(username="api-reader")
        coder = Coder.objects.create(user=user, username=user.username, country=None)
        virtual_coder = Coder.objects.create(username="api-virtual", is_virtual=True, country="PL")
        self.client.force_login(user)

        for version in (2, 3, 4):
            with self.subTest(version=version):
                response = self.client.get(f"/api/v{version}/coder/")
                assert response.status_code == 200, (response.status_code, response.content)
                profiles = {profile["id"]: profile for profile in response.json()["objects"]}
                assert profiles[coder.pk]["country"] is None
                assert "accounts" not in profiles[coder.pk]
                virtual_profile = profiles[virtual_coder.pk]
                assert virtual_profile["country"] == "PL"
                if version == 2:
                    assert virtual_profile["first_name"] is None
                    assert virtual_profile["last_name"] is None
                else:
                    assert virtual_profile["display_name"] is None
                    schema = self.client.get(f"/api/v{version}/doc/schema/coder/")
                    assert schema.status_code == 200, (schema.status_code, schema.content)
                    properties = schema.json()["models"]["coder"]["properties"]
                    assert properties["display_name"]["required"] is False

        me = self.client.get("/api/v4/coder/me/", {"with_accounts": "true"}).json()
        assert me["id"] == coder.pk
        assert me["accounts"] == []

    def test_regex_and_default_contest_filters(self):
        user = get_user_model().objects.create_user("query-viewer")
        Coder.objects.create(user=user, username=user.username)
        self.client.force_login(user)
        resource = Resource(host="query.example", enable=True)
        Resource.objects.bulk_create([resource])
        now = timezone.now()
        contest = Contest.objects.create(
            resource=resource, title="Example", key="one", start_time=now, end_time=now + timedelta(days=1)
        )
        invalid_regex = "(?P<n>Example)"  # Accepted by Python, rejected by PostgreSQL.
        assert self.client.get("/api/v2/contest/", {"event__iregex": invalid_regex}).status_code == 400
        assert self.client.get("/api/v2/contest/", {"event__iregex": ""}).status_code == 400
        response = self.client.get("/api/v2/contest/", {"event__iregex": r"\mExample\M"})
        assert [row["id"] for row in response.json()["objects"]] == [contest.pk]
        Filter.objects.create(coder=user.coder, categories=["api"], contest=contest, to_show=False)
        for version in (1, 4):
            url = f"/api/v{version}/contest/"
            assert self.client.get(url, {"filtered": "true"}).json()["objects"] == []
            response = self.client.get(url, {"filtered": "false"})
            assert [row["id"] for row in response.json()["objects"]] == [contest.pk]

    def test_session_api_response_cannot_be_loaded_as_jsonp(self):
        user = get_user_model().objects.create_user("jsonp-viewer")
        Coder.objects.create(user=user, username=user.username)
        self.client.force_login(user)
        response = self.client.get("/api/v4/coder/me/", {"format": "jsonp", "callback": "testCallback"})
        assert "javascript" not in response.headers["Content-Type"]
        assert b"testCallback(" not in response.content

    def test_production_errors_hide_exception_details(self):
        with self.settings(DEBUG=False), self.assertLogs("clist.api.common", level="ERROR"):
            response = BaseModelResource()._handle_500(
                RequestFactory().get("/api/v2/contest/"), RuntimeError("internal detail")
            )
            assert response.status_code == 500
            assert b"internal detail" not in response.content

    def test_userless_and_user_bound_bearer_requests(self):
        expires = timezone.now() + timedelta(days=1)
        app_token = AccessToken.objects.create(token="fixture-app", expires=expires, scope="read")
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {app_token.token}"}
        for version in (1, 4):
            assert self.client.get(f"/api/v{version}/contest/", {"filtered": "true"}, **bearer).status_code == 400
        assert self.client.get("/api/v4/coder/me/", **bearer).status_code == 404
        assert self.client.get("/api/v4/problem/", **bearer).status_code == 200
        response = self.client.get("/api/v4/problem/", {"note": "private-value"}, **bearer)
        assert response.status_code == 400
        assert "profile" in response.json()["error"]
        user = get_user_model().objects.create_user("throttle-viewer")
        Coder.objects.create(user=user, username=user.username, settings={"api_throttle_at": 1})
        token = AccessToken.objects.create(user=user, token="fixture-user", expires=expires, scope="read")
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {token.token}"}
        assert self.client.get("/api/v4/contest/", **bearer).status_code == 200
        assert self.client.get("/api/v4/contest/", **bearer).status_code == 429
