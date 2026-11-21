import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tg.bot import Bot

WEBHOOK_REGISTRATION_ERROR = "Telegram webhook registration failed"


class Command(BaseCommand):
    help = "Ensure the configured Telegram bot webhook points to this application"

    def add_arguments(self, parser):
        parser.add_argument("--force", action="store_true", help="Register again to update the webhook secret")

    def handle(self, *args, **options):
        if not settings.TELEGRAM_TOKEN:
            self.stdout.write("Telegram is disabled")
            return

        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", settings.TELEGRAM_WEBHOOK_SECRET):
            raise CommandError("Configure a valid TELEGRAM_WEBHOOK_SECRET before registering the webhook")

        try:
            bot = Bot()
            if not options["force"] and bot.get_webhook_info().url == bot.webhook_url:
                self.stdout.write("Telegram webhook is already configured")
                return
            updated = bot.webhook()
        except Exception as error:
            raise CommandError(f"{WEBHOOK_REGISTRATION_ERROR} ({type(error).__name__})") from None
        if not updated:
            raise CommandError(WEBHOOK_REGISTRATION_ERROR)
        self.stdout.write(self.style.SUCCESS("Telegram webhook updated"))
