import logging
import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.urls import reverse
from telegram.error import TelegramError

from tg.models import Chat
from tg.transport import telegram_transport

logger = logging.getLogger(__name__)


class TelegramNotificationProvider:
    connect_separately = "Telegram sign-in connected. Connect the bot separately to receive notifications."

    @staticmethod
    def is_connected(coder):
        return bool(coder.chat and coder.chat.chat_id and not coder.settings.get("telegram", {}).get("unauthorized"))

    @staticmethod
    def validate_link(coder, token):
        user_id = token.data.get(token.service.oidc_args["notification_id_field"])
        if user_id and Chat.objects.filter(chat_id=str(user_id)).exclude(coder=coder).exists():
            logger.warning("Telegram chat already linked to another user")
            raise ValidationError("This Telegram chat is already linked to another user.")

    @classmethod
    def connect(cls, coder, token, granted_scope):
        # Telegram's OIDC subject is distinct from the Bot API user ID.
        args = token.service.oidc_args
        chat_id = str(token.data.get(args["notification_id_field"]))
        if not re.fullmatch(r"[1-9][0-9]*", chat_id):
            logger.warning("Telegram notifications skipped (missing or invalid user ID)")
            return cls.connect_separately
        if coder.chat and coder.chat.chat_id and coder.chat.chat_id != chat_id:
            logger.warning("Telegram notifications kept on a different private chat")
            return "Telegram sign-in connected. Notifications will continue to use your existing Telegram chat."
        if cls.is_connected(coder):
            return None

        if settings.ENVIRONMENT == settings.DEV_ENV:
            logger.debug("Telegram OAuth scope returned=%.256r requested=%r", granted_scope, args["notification_scope"])
        client_id, _ = token.service.oidc_credentials
        if not settings.TELEGRAM_TOKEN or settings.TELEGRAM_TOKEN.partition(":")[0] != client_id:
            logger.warning("Telegram notifications skipped (missing or mismatched bot token)")
            return cls.connect_separately

        # Telegram may omit bot_access from the returned scope even when the bot can send messages.
        settings_url = settings.HTTPS_HOST_URL_ + reverse("coder:settings", kwargs={"tab": "notifications"})
        try:
            telegram_transport.request(
                "send_message",
                chat_id=chat_id,
                text=f"CLIST can now send you notifications. Manage them in [settings]({settings_url}).",
                parse_mode="Markdown",
                disable_web_page_preview=True,
                read_timeout=5,
                connect_timeout=5,
            )
        except (TelegramError, RuntimeError) as error:
            logger.warning("Telegram notification delivery failed (%s)", type(error).__name__)
            return cls.connect_separately

        title = f"@{token.data.get('preferred_username') or chat_id}"
        if not Chat.link_private(coder.pk, chat_id, title=title):
            logger.warning("Telegram private chat changed during setup")
            return "Telegram sign-in connected. Your Telegram chat changed during setup. Check Social settings."
        return None

    @staticmethod
    def get_methods(coder):
        for chat in coder.chat_set.filter(is_group=True):
            yield chat.get_notification_method(), chat.get_group_name()


NOTIFICATION_PROVIDERS = {settings.NOTIFICATION_CONF.TELEGRAM: TelegramNotificationProvider}


def get_notification_methods(coder):
    methods = []
    for method, title in settings.NOTIFICATION_CONF.METHODS_CHOICES:
        provider = NOTIFICATION_PROVIDERS.get(method)
        if not provider or provider.is_connected(coder):
            methods.append((method, title))
    for provider in NOTIFICATION_PROVIDERS.values():
        methods.extend(provider.get_methods(coder))
    return methods
