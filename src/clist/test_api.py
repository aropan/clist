from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken

from clist.api.common import BaseModelResource
from clist.models import Contest, Resource
from clist.tests import MIDDLEWARE_WITHOUT_DEBUG_TOOLING
from true_coders.models import Coder, Filter


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    MIDDLEWARE=MIDDLEWARE_WITHOUT_DEBUG_TOOLING,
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
        assert self.client.get("/api/v1/contest/", {"filtered": "true"}).json()["objects"] == []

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
        user = get_user_model().objects.create_user("throttle-viewer")
        Coder.objects.create(user=user, username=user.username, settings={"api_throttle_at": 1})
        token = AccessToken.objects.create(user=user, token="fixture-user", expires=expires, scope="read")
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {token.token}"}
        assert self.client.get("/api/v4/contest/", **bearer).status_code == 200
        assert self.client.get("/api/v4/contest/", **bearer).status_code == 429
