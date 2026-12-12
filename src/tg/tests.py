import json
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import Client, RequestFactory, SimpleTestCase, TransactionTestCase
from django.test.utils import modify_settings, override_settings
from django.urls import resolve, reverse
from django.utils.timezone import now
from telegram import Bot as TelegramBot
from telegram.error import BadRequest
from telegram.request import BaseRequest

from pyclist.paths import TELEGRAM_INCOMING_PATH
from tg.bot import Bot
from tg.constants import TELEGRAM_LOGGER_NAME, TELEGRAM_WEBHOOK_SECRET_HEADER
from tg.models import Chat, History
from tg.transport import TelegramTransport
from true_coders.models import Coder


class FakeTelegramClient:
    instances: ClassVar[list] = []

    def __init__(self, token):
        self.token = token
        self.initialized = 0
        self.shutdowns = 0
        self.calls = []
        self.instances.append(self)

    async def initialize(self):
        self.initialized += 1

    async def shutdown(self):
        self.shutdowns += 1

    async def send_message(self, **kwargs):
        self.calls.append(kwargs)
        return kwargs


class FakeTelegramRequest(BaseRequest):
    def __init__(self):
        self.calls = []
        self.initialized = 0
        self.shutdowns = 0

    @property
    def read_timeout(self):
        return None

    async def initialize(self):
        self.initialized += 1

    async def shutdown(self):
        self.shutdowns += 1

    async def do_request(self, url, method, request_data=None, **kwargs):
        api_method = url.rsplit("/", 1)[-1]
        parameters = request_data.parameters if request_data is not None else {}
        self.calls.append((api_method, parameters))
        if api_method == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Test", "username": "test_bot"}
        elif api_method == "sendMessage":
            result = {
                "message_id": len(self.calls),
                "date": 0,
                "chat": {"id": parameters["chat_id"], "type": "private"},
                "text": parameters["text"],
            }
        elif api_method == "setWebhook":
            result = True
        else:
            raise AssertionError(f"unexpected Telegram API method: {api_method}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class TelegramTransportTest(SimpleTestCase):
    def setUp(self):
        FakeTelegramClient.instances.clear()
        self.transport = TelegramTransport(lambda: "123456:test-token", client_factory=FakeTelegramClient)

    def tearDown(self):
        self.transport.close()

    def test_reuses_initialized_client(self):
        first = self.transport.request("send_message", chat_id="1", text="first")
        second = self.transport.request("send_message", chat_id="1", text="second")

        assert first["text"] == "first"
        assert second["text"] == "second"
        assert len(FakeTelegramClient.instances) == 1
        assert FakeTelegramClient.instances[0].initialized == 1

        client = FakeTelegramClient.instances[0]
        self.transport.close()
        assert client.shutdowns == 1

    @override_settings(TELEGRAM_WEBHOOK_SECRET="test-webhook-secret")
    def test_real_ptb_bot_uses_fake_request_for_batch(self):
        request = FakeTelegramRequest()
        transport = TelegramTransport(
            lambda: "123456:test-token",
            client_factory=lambda token: TelegramBot(token=token, request=request),
        )
        self.addCleanup(transport.close)

        first = transport.request("send_message", chat_id=100, text="first")
        second = transport.request("send_message", chat_id=100, text="second")
        assert Bot(transport=transport).webhook() is True

        assert first.text == "first"
        assert second.text == "second"
        assert [method for method, _ in request.calls] == ["getMe", "sendMessage", "sendMessage", "setWebhook"]
        assert request.calls[-1][1] == {
            "url": settings.HTTPS_HOST_URL_ + "/telegram/incoming/",
            "secret_token": settings.TELEGRAM_WEBHOOK_SECRET,
            "drop_pending_updates": False,
        }
        assert request.initialized == 1

        transport.close()
        assert request.shutdowns == 1


class TelegramLoggingTest(SimpleTestCase):
    def test_http_clients_do_not_log_request_urls_below_warning(self):
        assert settings.LOGGING["loggers"]["httpx"]["level"] == "WARNING"
        assert settings.LOGGING["loggers"]["httpcore"]["level"] == "WARNING"
        assert settings.LOGGING["loggers"]["telegram"]["level"] == "CRITICAL"


class BotTransportTest(SimpleTestCase):
    def test_retries_message_without_markdown(self):
        sent = Mock()
        transport = Mock()
        transport.request.side_effect = [BadRequest("Can't parse entities"), sent]
        bot = Bot(transport=transport)
        bot.from_id = "42"

        response = bot.send_message("broken _markdown", reply_markup=False)

        assert response is sent
        first_call, second_call = transport.request.call_args_list
        assert first_call.args == ("send_message",)
        assert first_call.kwargs["parse_mode"] == "Markdown"
        assert "parse_mode" not in second_call.kwargs

    def test_maps_thread_id_to_message_thread(self):
        transport = Mock()
        bot = Bot(transport=transport)
        bot.from_id = "42"

        bot.send_message("topic", chat_id="100:7", reply_markup=False)

        call = transport.request.call_args
        assert call.args == ("send_message",)
        assert call.kwargs["chat_id"] == "100"
        assert call.kwargs["message_thread_id"] == 7

    @override_settings(TELEGRAM_WEBHOOK_SECRET="test-webhook-secret")
    def test_maps_webhook_and_topic_methods(self):
        transport = Mock()
        bot = Bot(transport=transport)

        bot.get_webhook_info()
        bot.webhook()
        bot.unwebhook()
        bot.create_topic("100", "Finals")
        bot.delete_topic("100", 7)

        assert transport.request.call_args_list == [
            (("get_webhook_info",), {}),
            (
                ("set_webhook",),
                {
                    "url": settings.HTTPS_HOST_URL_ + reverse("telegram:incoming"),
                    "secret_token": settings.TELEGRAM_WEBHOOK_SECRET,
                    "drop_pending_updates": False,
                },
            ),
            (("delete_webhook",), {}),
            (("create_forum_topic",), {"chat_id": "100", "name": "Finals"}),
            (("delete_forum_topic",), {"chat_id": "100", "message_thread_id": 7}),
        ]


@override_settings(TELEGRAM_TOKEN="123456:test-token", TELEGRAM_WEBHOOK_SECRET="test-webhook-secret")
class TelegramWebhookCommandTest(SimpleTestCase):
    @patch("tg.management.commands.ensure_telegram_webhook.Bot")
    def test_updates_missing_webhook(self, bot_class):
        bot = bot_class.return_value
        bot.webhook_url = Bot().webhook_url
        bot.get_webhook_info.return_value = SimpleNamespace(url="")
        stdout = StringIO()

        call_command("ensure_telegram_webhook", stdout=stdout)

        bot.webhook.assert_called_once_with()
        assert "Telegram webhook updated" in stdout.getvalue()

    @patch("tg.management.commands.ensure_telegram_webhook.Bot")
    def test_keeps_current_webhook(self, bot_class):
        bot = bot_class.return_value
        bot.webhook_url = Bot().webhook_url
        bot.get_webhook_info.return_value = SimpleNamespace(url=bot.webhook_url)
        stdout = StringIO()

        call_command("ensure_telegram_webhook", stdout=stdout)

        bot.webhook.assert_not_called()
        assert "already configured" in stdout.getvalue()

        call_command("ensure_telegram_webhook", force=True, stdout=stdout)
        bot.webhook.assert_called_once_with()

        bot.webhook.side_effect = RuntimeError(settings.TELEGRAM_WEBHOOK_SECRET)
        with pytest.raises(CommandError, match="registration failed") as error:
            call_command("ensure_telegram_webhook", force=True, stdout=stdout)
        assert settings.TELEGRAM_WEBHOOK_SECRET not in str(error.value)
        assert error.value.__suppress_context__

    @override_settings(TELEGRAM_TOKEN=None)
    @patch("tg.management.commands.ensure_telegram_webhook.Bot")
    def test_skips_disabled_telegram(self, bot_class):
        stdout = StringIO()

        call_command("ensure_telegram_webhook", stdout=stdout)

        bot_class.assert_not_called()
        assert "Telegram is disabled" in stdout.getvalue()

    @patch("tg.views.Bot")
    def test_webhook_checks_secret_before_constructing_bot(self, bot_class):
        url = reverse("telegram:incoming")
        view = resolve(url).func
        body = '{"update_id": 1}'

        def post(headers=None):
            request = RequestFactory().post(url, body, content_type="application/json", headers=headers)
            return view(request).status_code

        assert post() == 403
        assert post({TELEGRAM_WEBHOOK_SECRET_HEADER: "wrong"}) == 403
        bot_class.assert_not_called()

        headers = {"X-Telegram-Bot-Api-Secret-Token": settings.TELEGRAM_WEBHOOK_SECRET}
        with self.settings(TELEGRAM_WEBHOOK_SECRET=""):
            assert post(headers) == 403
        bot_class.assert_not_called()
        assert post(headers) == 200
        bot_class.return_value.incoming.assert_called_once_with(body.encode())


@override_settings(TELEGRAM_TOKEN="123456:test-token", TELEGRAM_WEBHOOK_SECRET="test-webhook-secret")
@modify_settings(MIDDLEWARE={"remove": "pyclist.middleware.DebugPermissionOnlyMiddleware"})
class TelegramPairingTest(TransactionTestCase):
    def test_delivery_cleanup_preserves_pending_pairings(self):
        coder = Coder.objects.create(username="delivery")
        pending = Chat.objects.create(coder=coder)
        other = Chat.objects.create(coder=coder, chat_id="99")
        failed = Chat.objects.create(coder=coder, chat_id="42")
        transport = Mock()
        transport.request.side_effect = BadRequest("Chat not found")
        bot = Bot(transport=transport)
        with pytest.raises(BadRequest):
            bot.send_message({"text": "test", "chat_id": None})
        assert set(coder.chat_set.all()) == {pending, other, failed}

        with pytest.raises(BadRequest):
            bot.send_message({"text": "test", "chat_id": failed.chat_id})
        assert set(coder.chat_set.all()) == {pending, other}

    def pairing_key(self, coder):
        self.client.force_login(coder.user)
        response = self.client.get(reverse("telegram:me"))
        assert response.status_code == 302
        return parse_qs(urlsplit(response.url).query)["start"][0]

    def pairing_form(self):
        response = self.client.get(reverse("coder:settings", kwargs={"tab": "social"}))
        assert response.status_code == 200
        page = BeautifulSoup(response.content, "html.parser")
        return page.select_one(f'form[action="{reverse("telegram:unlink")}"]')

    def test_cancel_active_pairing_from_social_settings(self):
        self.client = Client(enforce_csrf_checks=True)
        user = User.objects.create_user("telegram-cancel")
        coder = Coder.objects.create(user=user, username=user.username)
        key = self.pairing_key(coder)
        form = self.pairing_form()
        assert form["method"].lower() == "post"
        assert form.find("a", href=reverse("telegram:me"))
        cancel = form.select_one('button[type="submit"][name="cancel_link"]')
        assert cancel.get_text(strip=True) == "Cancel"
        payload = {cancel["name"]: cancel["value"], "csrfmiddlewaretoken": form.find("input")["value"]}
        assert self.client.post(form["action"], payload).url == reverse("coder:settings", kwargs={"tab": "social"})
        assert Chat.claim_link(key, "42") is None
        assert self.pairing_form().find("button") is None

        # A stale form must not revoke a replacement link or unlink a confirmed chat.
        new_key = self.pairing_key(coder)
        assert self.client.post(form["action"], payload).status_code == 302
        replacement_form = self.pairing_form()
        payload["cancel_link"] = replacement_form.find("button")["value"]
        assert Chat.claim_link(new_key, "42")
        assert self.client.post(form["action"], payload).status_code == 302
        assert Chat.objects.get(coder=coder).chat_id == "42"

    def test_expired_pairing_can_be_restarted_from_social_settings(self):
        user = User.objects.create_user("telegram-pending")
        coder = Coder.objects.create(user=user, username=user.username)
        old_key = self.pairing_key(coder)
        chat = Chat.objects.get(coder=coder)
        chat.secret_key_expires_at = now()
        chat.save(update_fields=["secret_key_expires_at"])
        connect_url = reverse("telegram:me")

        form = self.pairing_form()
        link = form.find("a", href=connect_url)
        assert link.get_text(strip=True) == "Connect"
        assert "disabled" not in link["class"]
        assert form.find("button") is None
        new_key = parse_qs(urlsplit(self.client.get(link["href"]).url).query)["start"][0]
        assert new_key != old_key
        assert Chat.claim_link(new_key, "42")
        form = self.pairing_form()
        assert form.find("a", href=connect_url) is None
        assert form.select_one("a.disabled").get_text(strip=True) == "42"
        assert form.find("button")["aria-label"] == "Unlink Telegram"

    def send_command(self, chat_id, text):
        update = {
            "update_id": chat_id,
            "message": {
                "message_id": 1,
                "chat": {"id": chat_id, "type": "private"},
                "from": {"id": chat_id},
                "text": text,
            },
        }
        response = Client().post(
            reverse("telegram:incoming"),
            update,
            content_type="application/json",
            headers={TELEGRAM_WEBHOOK_SECRET_HEADER: settings.TELEGRAM_WEBHOOK_SECRET},
        )
        assert response.status_code == 200

    @patch("tg.bot.telegram_transport")
    def test_competing_claims_replay_and_relinking(self, transport):
        transport.request.side_effect = [
            SimpleNamespace(url=f"{settings.HTTPS_HOST_URL_}{TELEGRAM_INCOMING_PATH}old/"),
            True,
        ]
        call_command("ensure_telegram_webhook", stdout=StringIO())
        registration = transport.request.call_args
        assert registration.args == ("set_webhook",)
        assert registration.kwargs["url"] == settings.HTTPS_HOST_URL_ + reverse("telegram:incoming")
        transport.request.side_effect = None
        transport.reset_mock()

        owner = Coder.objects.create(user=User.objects.create_user("telegram-owner"), username="telegram-owner")
        key = self.pairing_key(owner)

        def race(*claims):
            barrier = Barrier(len(claims), timeout=5)

            def claim(attempt):
                chat_id, link_key = attempt
                try:
                    barrier.wait()
                    self.send_command(chat_id, f"/start {link_key}")
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=len(claims)) as executor:
                list(executor.map(claim, claims))

        race((41, key), (42, key))

        chat = Chat.objects.get(coder=owner)
        assert chat.chat_id in {"41", "42"}
        assert chat.secret_key is None
        assert chat.secret_key_expires_at is None
        assert sum("Successfully connected" in call.kwargs["text"] for call in transport.request.call_args_list) == 1
        assert list(History.objects.filter(chat=chat).values_list("message", flat=True)) == [
            {"update_id": int(chat.chat_id), "message_id": 1},
        ]

        self.send_command(43, f"/start {key}")
        assert Chat.objects.get(coder=owner).chat_id == chat.chat_id

        chat.last_command = {"command": "/start", "key": key}
        chat.save(update_fields=["last_command"])
        self.send_command(int(chat.chat_id), "/repeat")
        assert transport.request.call_args.kwargs["text"] == "Not found previous command"
        self.send_command(int(chat.chat_id), "/time")
        self.send_command(int(chat.chat_id), "/repeat")
        chat.refresh_from_db()
        assert chat.last_command["command"] == "/time"

        with (
            patch.object(Bot, "start", side_effect=RuntimeError(key)),
            self.assertLogs(TELEGRAM_LOGGER_NAME, "ERROR") as logs,
        ):
            self.send_command(int(chat.chat_id), f"/start {key}")
        assert key not in "\n".join(logs.output)
        assert key not in str(transport.request.call_args_list)

        other_user = User.objects.create_user("telegram-other")
        other = Coder.objects.create(user=other_user, username=other_user.username)
        other_key = self.pairing_key(other)
        pending = Chat.objects.get(coder=other)
        self.send_command(int(chat.chat_id), f"/start {other_key}")
        pending.refresh_from_db()
        assert pending.chat_id is None
        assert pending.secret_key == Chat.link_key_digest(other_key)
        with patch("tg.models.now", return_value=pending.secret_key_expires_at):
            assert Chat.claim_link(other_key, "43") is None

        peer_user = User.objects.create_user("telegram-peer")
        peer = Coder.objects.create(user=peer_user, username=peer_user.username)
        race((43, other_key), (43, self.pairing_key(peer)))
        assert Chat.objects.filter(chat_id="43").count() == 1

        self.client.force_login(owner.user)
        assert self.client.post(reverse("telegram:unlink")).status_code == 302
        replacement_key = self.pairing_key(owner)
        self.send_command(int(chat.chat_id), f"/start {key}")
        assert Chat.objects.get(coder=owner).chat_id is None
        self.send_command(int(chat.chat_id), f"/start {replacement_key}")
        assert Chat.objects.get(coder=owner).chat_id == chat.chat_id
