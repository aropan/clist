from django.conf import settings
from django.core.exceptions import ValidationError
from telegram.error import TelegramError

from tg.models import Chat
from tg.transport import telegram_transport


class TelegramNotificationProvider:
    connect_separately = "Telegram sign-in connected. Connect the bot separately to receive notifications."

    @staticmethod
    def is_connected(coder):
        return bool(coder.chat and coder.chat.chat_id and not coder.settings.get("telegram", {}).get("unauthorized"))

    @staticmethod
    def validate_link(coder, token):
        user_id = token.data.get(token.service.oidc_args["notification_id_field"])
        if user_id and Chat.objects.filter(chat_id=str(user_id)).exclude(coder=coder).exists():
            raise ValidationError("This Telegram chat is already linked to another user.")

    @classmethod
    def connect(cls, coder, token, granted_scope):
        # Telegram's OIDC subject is distinct from the Bot API user ID.
        args = token.service.oidc_args
        user_id = token.data.get(args["notification_id_field"])
        if type(user_id) is not int or user_id <= 0:
            return cls.connect_separately
        chat_id = str(user_id)
        if coder.chat and coder.chat.chat_id and coder.chat.chat_id != chat_id:
            return "Telegram sign-in connected. Notifications will continue to use your existing Telegram chat."
        if cls.is_connected(coder):
            return None

        if granted_scope is not None and not set(args["notification_scope"].split()).issubset(granted_scope.split()):
            return cls.connect_separately
        client_id, _ = token.service.oidc_credentials
        if not settings.TELEGRAM_TOKEN or settings.TELEGRAM_TOKEN.partition(":")[0] != client_id:
            return cls.connect_separately

        # bot_access has no ID token claim. Confirm delivery before enabling this destination.
        try:
            telegram_transport.request(
                "send_message",
                chat_id=chat_id,
                text="CLIST can now send you notifications. Choose your notifications in CLIST settings.",
                read_timeout=5,
                connect_timeout=5,
            )
        except TelegramError, RuntimeError:
            return cls.connect_separately

        if not Chat.link_private(coder.pk, chat_id):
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
