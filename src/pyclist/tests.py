from django.conf import settings
from django.contrib.auth.models import User
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from events.models import Event, Participant
from pyclist.middleware import LocalhostCookieMiddleware
from true_coders.models import Coder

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
