import gzip
import hashlib
import json
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

import jwt
import urllib3
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now
from jwt.utils import base64url_encode
from telegram.error import Forbidden

from my_oauth import oidc
from my_oauth.models import Form, Service, Token
from tg.models import Chat
from true_coders.models import Coder


@override_settings(ENVIRONMENT="prod", TELEGRAM_TOKEN="123:test-bot")
class TelegramLoginTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key(), as_dict=True)
        jwks = gzip.compress(json.dumps({"keys": [{**jwk, "kid": "test"}]}).encode())
        response = urllib3.HTTPResponse(
            body=BytesIO(jwks), headers={"Content-Encoding": "gzip"}, status=200, preload_content=False
        )
        cls.enterClassContext(patch("urllib3.HTTPSConnectionPool.urlopen", return_value=response))
        cls.addClassCleanup(oidc._keys.cache_clear)

    def setUp(self):
        issuer = "https://oauth.telegram.org"
        self.service = Service.objects.create(
            name="telegram",
            title="Telegram",
            app_id="123",
            secret="test-secret",
            code_uri=f"{issuer}/auth",
            token_uri=f"{issuer}/token",
            code_args=json.dumps({
                "scope": "openid profile",
                "notification_provider": "telegram",
                "notification_scope": "telegram:bot_access",
                "notification_id_field": "id",
            }),
            signed_args={"oidc": True, "issuer": issuer, "jwks_uri": f"{issuer}/.well-known/jwks.json"},
            signed_field="id_token",
            signed_method="RS256",
            user_id_field="sub",
            email_field=None,
        )
        self.user = User.objects.create_user(username="owner")
        self.coder = Coder.objects.create(user=self.user, username=self.user.username)
        self.social = reverse("coder:settings", args=["social"])
        self.query = reverse("auth:query", args=["telegram"])
        self.post = self.enterContext(patch("my_oauth.oidc.requests.post"))
        self.post.return_value.status_code = 200
        self.bot = self.enterContext(patch("tg.transport.telegram_transport.request"))

    def start(self, *, connect=True):
        if connect:
            self.client.force_login(self.user)
            response = self.client.post(self.query, {"connect": ""}, query_params={"next": self.social})
        else:
            response = self.client.post(reverse("auth:login"), {"service": "telegram"})
        return dict(parse_qsl(urlsplit(response.url).query))

    def complete(self, params, *, scope=None, **claims):
        timestamp = int(now().timestamp())
        profile = {
            "iss": self.service.signed_args["issuer"],
            "aud": self.service.app_id,
            "sub": "subject-42",
            "id": 42,
            "iat": timestamp,
            "exp": timestamp + 60,
            **claims,
        }
        token = jwt.encode(profile, self.key, algorithm="RS256", headers={"kid": "test"})
        self.post.return_value.json.return_value = {"id_token": token, "scope": scope, "id": 999}
        return self.client.get(reverse("auth:response", args=["telegram"]), {"state": params["state"], "code": "test"})

    def test_connect_enables_notifications_after_delivery(self):
        params = self.start()
        assert params["scope"] == "openid profile telegram:bot_access"
        assert self.complete(params, id="42", preferred_username="owner").url == self.social
        exchange = self.post.call_args.kwargs
        assert exchange["auth"] == (self.service.app_id, self.service.secret)
        verifier = exchange["data"]["code_verifier"]
        assert params["code_challenge"] == base64url_encode(hashlib.sha256(verifier.encode()).digest()).decode()
        assert self.coder.token_set.get().user_id == "subject-42"
        assert self.bot.call_args.kwargs["chat_id"] == "42"
        chat = self.coder.chat_set.get(is_group=False)
        assert (chat.chat_id, chat.title) == ("42", "@owner")
        assert "telegram" in dict(self.coder.get_notifications())

    def test_login_without_email_does_not_reconnect_unlinked_bot(self):
        self.complete(self.start())
        self.client.post(reverse("telegram:unlink"))
        self.bot.reset_mock()
        self.client.logout()
        params = self.start(connect=False)
        assert params["scope"] == "openid profile"
        self.client.get(self.complete(params).url)
        assert self.client.session[SESSION_KEY] == str(self.user.pk)
        assert not Chat.objects.exists()
        self.bot.assert_not_called()

    def test_legacy_chat_alone_cannot_sign_in_or_register(self):
        Chat.objects.create(coder=self.coder, chat_id="42")
        self.assertRedirects(self.complete(self.start(connect=False)), reverse("auth:login"))
        assert SESSION_KEY not in self.client.session
        assert not Token.objects.exists()
        assert Coder.objects.count() == 1

    def test_connect_requires_post_and_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        assert client.get(self.query).status_code == 400
        assert client.post(self.query, {"connect": ""}).status_code == 403

    def test_callback_requires_matching_one_time_state(self):
        params = self.start()
        assert self.complete({"state": "wrong"}).status_code == 400
        self.post.assert_not_called()
        assert self.complete(params).url == self.social
        assert self.complete(params).status_code == 400
        self.post.assert_called_once()

    def test_invalid_claims_or_signature_cannot_connect(self):
        for claims in ({"iss": "other"}, {"aud": "other"}, {"exp": 1}, {"sub": ""}):
            with self.subTest(claims=claims):
                self.complete(self.start(), **claims)
                assert not Token.objects.exists()
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with self.assertLogs("my_oauth.views", "WARNING") as logs:
            self.complete(self.start())
        assert "InvalidSignatureError" in logs.output[0]
        assert not Token.objects.exists()
        self.bot.assert_not_called()

    def test_changed_issuer_cannot_sign_in_or_replace_last_working_login(self):
        self.complete(self.start())
        google = self.coder.token_set.create(service=Service.objects.create(name="google"), user_id="owner")
        self.service.signed_args["issuer"] = "https://other.example"
        self.service.save()
        self.client.post(reverse("auth:unlink", args=["google"]))
        assert self.coder.token_set.filter(pk=google.pk).exists()
        self.client.logout()
        self.assertRedirects(self.complete(self.start(connect=False)), reverse("auth:login"))
        assert SESSION_KEY not in self.client.session

    @override_settings(ENVIRONMENT="dev", TELEGRAM_TOKEN="456:dev-bot", TELEGRAM_OIDC_CLIENT_SECRET="dev-secret")
    def test_dev_credentials_are_restricted_to_telegram(self):
        params = self.start()
        assert params["client_id"] == "456"
        self.complete(params, aud="456")
        assert self.post.call_args.kwargs["auth"] == ("456", "dev-secret")
        assert self.coder.chat_set.get().chat_id == "42"
        self.service.token_uri = "https://other.example/token"
        self.service.save()
        assert self.client.post(self.query, {"connect": ""}).status_code == 400

    def test_cannot_link_another_users_chat_or_identity(self):
        other = Coder.objects.create(user=User.objects.create_user("other"), username="other")
        Chat.objects.create(coder=other, chat_id="42")
        self.complete(self.start())
        assert not self.coder.token_set.exists()
        other.token_set.create(service=self.service, user_id="other", data={"iss": self.service.signed_args["issuer"]})
        self.complete(self.start(), sub="other", id=43)
        assert self.client.session[SESSION_KEY] == str(self.user.pk)
        assert not self.coder.token_set.exists()
        self.bot.assert_not_called()

    def test_retry_notifications_after_failed_delivery(self):
        self.bot.side_effect = Forbidden("write access denied")
        Chat.objects.create(coder=self.coder, chat_id="-7", is_group=True, title="Team")
        with self.assertLogs("notification.providers", "WARNING") as logs:
            self.complete(self.start(), scope="openid profile")
        assert "Forbidden" in logs.output[0]
        assert "write access denied" not in logs.output[0]
        token = self.coder.token_set.get()
        assert not self.coder.chat_set.filter(is_group=False).exists()
        methods = dict(self.coder.get_notifications())
        assert "telegram" not in methods
        assert "telegram:-7" in methods

        self.bot.reset_mock(side_effect=True)
        page = BeautifulSoup(self.client.get(self.social).content, "html.parser")
        button = page.find("button", title="Connect Telegram notifications")
        response = self.client.post(button["formaction"], {button["name"]: ""})
        params = dict(parse_qsl(urlsplit(response.url).query))
        assert "telegram:bot_access" in params["scope"].split()
        assert self.complete(params, scope="openid profile", id="42").url == self.social
        self.bot.assert_called_once()
        assert self.coder.token_set.get() == token
        assert self.coder.chat_set.get(is_group=False).chat_id == "42"
        self.assertNotContains(self.client.get(self.social), "Connect Telegram notifications")

    def test_connect_and_unlink_preserve_existing_chat(self):
        chat = Chat.objects.create(coder=self.coder, chat_id="43")
        self.coder.token_set.create(service=Service.objects.create(name="other"), user_id="owner")
        self.complete(self.start())
        assert self.coder.token_set.filter(service=self.service).exists()
        self.client.post(reverse("auth:unlink", args=["telegram"]))
        assert not self.coder.token_set.filter(service=self.service).exists()
        assert self.coder.chat_set.get(pk=chat.pk).chat_id == "43"
        self.bot.assert_not_called()

    def test_form_claims_are_temporary_and_survive_account_linking(self):
        form = Form.objects.create(
            name="Form", service=self.service, code="Phone {phone_number}", service_code_args='{"scope":"phone"}'
        )
        url = reverse("auth:form", args=[form.pk])
        response = self.client.get(url, {"action": "login"})
        params = dict(parse_qsl(urlsplit(self.client.get(response.url).url).query))
        assert params["scope"] == "openid phone"
        assert self.complete(params, phone_number="12345").url == url
        assert "phone_number" not in Token.objects.get().data
        assert "phone_number" not in json.dumps(dict(self.client.session))
        self.complete(self.start())
        assert self.coder.token_set.exists()
        self.assertContains(self.client.get(url), "Phone 12345")
        cache.delete(self.client.session["form_token_key"])
        self.assertContains(self.client.get(url), "Log in with Telegram")
