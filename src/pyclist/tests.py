import json
import logging
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote, urlencode

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.log import log_response

from clist.models import Contest, Resource
from clist.tests import MIDDLEWARE_WITHOUT_DEBUG_TOOLING
from events.models import Event, Participant
from pyclist.middleware import LocalhostCookieMiddleware, UpdateCoderLastActivity
from pyclist.sentry import prepare_event, prepare_transaction, sample_http_trace
from true_coders.models import Coder, Party

COOKIE_NAMES = (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME, "_skip_promotion_id")


@override_settings(ALLOWED_HOSTS=["localhost", "127.0.0.1", "dev.clist.by"])
class LocalhostCookieMiddlewareTest(SimpleTestCase):
    def setUp(self):
        self.request_factory = RequestFactory()
        self.middleware = LocalhostCookieMiddleware(self.get_response)

    @staticmethod
    def get_response(request):
        response = HttpResponse()
        for cookie_name in COOKIE_NAMES:
            response.set_cookie(cookie_name, "value", domain=".clist.by", secure=True)
        return response

    def test_localhost_cookies_are_host_only_and_work_over_http(self):
        for host in ("localhost:10042", "127.0.0.1:10042"):
            with self.subTest(host=host):
                response = self.middleware(self.request_factory.get("/", HTTP_HOST=host))

                for cookie_name in COOKIE_NAMES:
                    cookie = response.cookies[cookie_name]
                    assert cookie["domain"] == ""
                    assert not cookie["secure"]

    def test_dev_host_keeps_secure_domain_cookies(self):
        response = self.middleware(self.request_factory.get("/", HTTP_HOST="dev.clist.by"))

        for cookie_name in COOKIE_NAMES:
            cookie = response.cookies[cookie_name]
            assert cookie["domain"] == ".clist.by"
            assert cookie["secure"]


class CoderLastActivityMiddlewareTest(TestCase):
    def test_activity_is_throttled_and_cannot_regress(self):
        user = User.objects.create_user("activity-user")
        coder = Coder.objects.create(user=user, username=user.username)
        other = Coder.objects.create(username="impersonated")
        request = RequestFactory().get("/")
        request.user = User.objects.select_related("coder").get(pk=user.pk)
        request.as_coder = other
        middleware = UpdateCoderLastActivity(lambda request: HttpResponse())
        started = timezone.now()
        for offset in (0, -1, 59, 60):
            now = started + timedelta(seconds=offset)
            with patch("pyclist.middleware.timezone.now", return_value=now), self.assertNumQueries(1):
                middleware(request)
            coder.refresh_from_db()
            assert coder.last_activity == coder.modified == (started if offset < 60 else now)
        other.refresh_from_db()
        assert other.last_activity is None

    def test_anonymous_and_missing_profiles_do_not_interrupt_response(self):
        request = RequestFactory().get("/")
        middleware = UpdateCoderLastActivity(lambda request: HttpResponse())
        for user, expected_queries in ((AnonymousUser(), 0), (User.objects.create_user("no-profile"), 1)):
            request.user = user
            with self.assertNumQueries(expected_queries):
                assert middleware(request).status_code == 200


class CredentialErrorEventTest(SimpleTestCase):
    def test_redacts_credentials_from_request_errors(self):
        key = "synthetic-credential"
        incoming = reverse("telegram:incoming")
        unsubscribe = reverse("coder:unsubscribe")
        join_party = reverse("coder:party-action", args=(key, "join"))
        leave_party = reverse("coder:party-action", args=(key, "leave"))
        login = reverse("auth:login")
        login_query = urlencode({"next": join_party})
        for target, expected in (
            (f"{incoming}{key}/", incoming),
            (f"{unsubscribe}?pk=1&secret={key}", unsubscribe),
            (join_party, "/party/[key]/join/"),
            (leave_party.removesuffix("/"), "/party/[key]/leave/"),
            (f"{login}?{login_query}", login),
        ):
            with self.subTest(target=target):
                path, _, query = target.partition("?")
                event = {
                    "request": {
                        "method": "GET",
                        "url": f"https://clist.invalid{path}",
                        "query_string": query,
                    },
                    "transaction": target,
                    "logentry": {"message": "Internal Server Error: %s", "params": [target], "formatted": target},
                    "extra": {"request": target},
                    "breadcrumbs": {"values": [{"message": target}]},
                    "exception": {
                        "values": [
                            {
                                "type": "ValueError",
                                "value": target,
                                "stacktrace": {"frames": [{"filename": "views.py", "vars": {"key": key}}]},
                            },
                        ],
                    },
                }

                result = prepare_event(event, {})
                assert key not in json.dumps(result)
                assert result["request"] == {"method": "GET", "url": f"https://clist.invalid{expected}"}
                assert result["exception"]["values"] == [
                    {"type": "ValueError", "stacktrace": {"frames": [{"filename": "views.py"}]}},
                ]

    def test_django_request_log_redacts_party_key(self):
        key = "synthetic-party-key"
        request = RequestFactory().get(reverse("coder:party-action", args=(key, "join")))
        response = HttpResponse(status=500)
        with self.assertLogs("django.request", "ERROR") as logs:
            try:
                raise ValueError(request.path)
            except ValueError as error:
                log_response(
                    "%s: %s", response.reason_phrase, request.path, response=response, request=request, exception=error
                )

        (record,) = logs.records
        formatter = next(handler.formatter for handler in logging.getLogger().handlers if handler.name == "production")
        output = formatter.format(record)
        assert key not in output
        assert "GET /party/[key]/join/ returned 500 (ValueError)" in output
        assert "in test_django_request_log_redacts_party_key" in output

    def test_django_request_log_escapes_control_characters(self):
        request = RequestFactory().get(quote("/api/v4/coder/label\r\n\t\u0085\u2028/"))
        response = HttpResponse(status=500)
        with self.assertLogs("django.request", "ERROR") as logs:
            log_response("%s: %s", response.reason_phrase, request.path, response=response, request=request)

        (record,) = logs.records
        formatter = next(handler.formatter for handler in logging.getLogger().handlers if handler.name == "production")
        assert formatter.format(record).endswith(r"GET /api/v4/coder/label\r\n\t\x85\u2028/ returned 500")


class SentryTransactionTest(SimpleTestCase):
    def test_error_transactions_use_the_route_of_the_slash_redirect(self):
        for path, expected in (
            ("/resource/2", "/resource/{var}/"),
            ("/resource/42", "/resource/{var}/"),
            ("/standings/contest-123", "/standings/{title_slug}-{contest_id}/"),
            ("/unknown-route/42", None),
        ):
            with self.subTest(path=path):
                event = {
                    "request": {"url": f"https://clist.invalid{path}"},
                    "transaction": path,
                    "transaction_info": {"source": "url"},
                }
                result = prepare_event(event, {})
                assert result["transaction"] == (expected or path)
                assert result["transaction_info"]["source"] == ("route" if expected else "url")

    def test_samples_http_requests_locally(self):
        contexts = [{"wsgi_environ": {}}, {"asgi_scope": {"type": "http"}}]
        for context in contexts:
            with self.subTest(context=context), patch("pyclist.sentry.random", side_effect=[0.005, 0.02]):
                assert sample_http_trace({**context, "parent_sampled": False}, rate=0.01)
                assert not sample_http_trace({**context, "parent_sampled": True}, rate=0.01)

        assert not sample_http_trace({"asgi_scope": {"type": "websocket"}}, rate=1.0)
        assert not sample_http_trace({"transaction_context": {"op": "queue.task"}}, rate=1.0)

    def test_keeps_only_route_and_span_timings(self):
        credential = "synthetic-credential"
        event = {
            "type": "transaction",
            "transaction": "/party/{key}/join/",
            "transaction_info": {"source": "route"},
            "request": {"method": "POST", "url": f"https://clist.invalid/party/{credential}/join/"},
            "user": {"id": credential},
            "breadcrumbs": {"values": [{"message": credential}]},
            "contexts": {"trace": {"op": "http.server", "status": "ok", "data": {"body": credential}}},
            "spans": [{"op": "db", "start_timestamp": 1, "timestamp": 2, "description": credential}],
        }

        transaction = prepare_transaction(event, {})
        assert credential not in json.dumps(transaction)
        assert transaction["transaction"] == "/party/{key}/join/"
        assert transaction["contexts"] == {"trace": {"op": "http.server", "status": "ok"}}
        assert transaction["request"] == {"method": "POST"}
        assert transaction["spans"] == [{"op": "db", "start_timestamp": 1, "timestamp": 2}]

        event["transaction_info"] = {"source": "url"}
        assert prepare_transaction(event, {}) is None


class ChartDeleteTest(TransactionTestCase):
    def test_only_a_confirmed_unchanged_subset_can_be_deleted(self):
        client = Client(enforce_csrf_checks=True)
        user = User.objects.create_superuser(username="operator")
        Coder.objects.create(user=user, username=user.username)
        client.force_login(user)
        selected = Event.objects.create(slug="selected", registration_deadline=timezone.now())
        retained = Event.objects.create(slug="retained", registration_deadline=timezone.now())
        charts = reverse("charts") + "?source=events.Event"
        selection = f"{charts}&selection=id&id={selected.pk}"
        preview_url = selection + "&action=pre-delete"

        page = client.get(selection + "&action=delete", secure=True)
        assert page.status_code == 200
        assert b'form="chart-delete"' in page.content
        assert client.get(charts + "&action=pre-delete", secure=True).status_code == 400
        all_rows = f"{selection}&id={retained.pk}&action=pre-delete"
        assert client.get(all_rows, secure=True).status_code == 400
        preview = client.get(preview_url, secure=True)
        assert preview.status_code == 200
        confirmation = {"confirmation": preview.json()["confirmation"]}
        assert client.post(selection, confirmation, secure=True).status_code == 403

        csrf = {"HTTP_X_CSRFTOKEN": client.cookies["csrftoken"].value, "HTTP_ORIGIN": "https://testserver"}
        assert client.post(charts, confirmation, secure=True, **csrf).status_code == 400
        child = Participant.objects.create(event=selected)
        assert client.post(selection, confirmation, secure=True, **csrf).status_code == 400
        assert Event.objects.filter(pk=selected.pk).exists()
        assert Participant.objects.filter(pk=child.pk).exists()

        preview = client.get(preview_url, secure=True).json()
        assert "Delete events.Participant: 1" in preview["data"]
        confirmation = {"confirmation": preview["confirmation"]}
        assert client.post(selection, confirmation, secure=True, **csrf).status_code == 302
        assert not Participant.objects.filter(pk=child.pk).exists()
        assert list(Event.objects.values_list("pk", flat=True)) == [retained.pk]
        assert client.post(selection, confirmation, secure=True, **csrf).status_code == 400

        Event.objects.create(pk=selected.pk, slug=selected.slug, registration_deadline=selected.registration_deadline)
        Participant.objects.create(pk=child.pk, event_id=selected.pk)
        assert client.post(selection, confirmation, secure=True, **csrf).status_code == 400
        assert Event.objects.filter(pk=selected.pk).exists()


@override_settings(MIDDLEWARE=MIDDLEWARE_WITHOUT_DEBUG_TOOLING)
class BrowserMutationTest(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.user = User.objects.create_user("browser-user")
        self.coder = Coder.objects.create(user=self.user, username=self.user.username)

    def test_lightrope_requires_csrf_and_explicit_endpoint(self):
        url = reverse("lightrope")
        self.client.force_login(self.user)
        assert self.client.get(url, {"lightrope": "on"}).status_code == 405
        csrf = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        self.client.post(reverse("privacy"), {"lightrope": "on"}, HTTP_X_CSRFTOKEN=csrf)
        assert self.client.post(url, {"lightrope": "on"}).status_code == 403
        self.coder.refresh_from_db()
        assert "lightrope" not in self.coder.settings
        assert "lightrope" not in self.client.session
        self.client.post(url, {"lightrope": "on"}, HTTP_X_CSRFTOKEN=csrf)
        self.coder.refresh_from_db()
        assert self.coder.settings["lightrope"] == "on"

    def test_calendar_and_party_actions_only_mutate_on_post(self):
        self.client.force_login(self.user)
        with patch.object(Resource, "update_icon"):
            resource = Resource.objects.create(host="actions.example", url="https://actions.example/", enable=True)
        now = timezone.now()
        contest = Contest.objects.create(
            resource=resource,
            title="Actions",
            key="actions",
            url=resource.url,
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
        )
        party = Party.objects.create(author=self.coder, name="Group", slug="group")
        for url, data, changed in (
            (reverse("coder:party-action", args=[party.secret_key, "join"]), {}, party.coders.exists),
            (
                reverse("clist:main"),
                {"action": "hide-contest-toggle", "pk": contest.pk},
                lambda: self.coder.filter_set.exists(),
            ),
            (
                reverse("coder:party-contests", args=[party.slug]),
                {"action": "party-contest-toggle", "pk": contest.pk},
                party.rating_set.exists,
            ),
        ):
            self.client.get(url, query_params=data)
            assert not changed(), url
            token = self.client.cookies[settings.CSRF_COOKIE_NAME].value
            self.client.post(url, data, HTTP_X_CSRFTOKEN=token)
            assert changed(), url
