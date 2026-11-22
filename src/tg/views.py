import logging
from datetime import timedelta
from secrets import token_hex

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseRedirect
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.utils.timezone import now
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from django.views.generic.base import View

from tg.bot import Bot
from tg.constants import TELEGRAM_LOGGER_NAME, TELEGRAM_UPDATE_FAILURE_MESSAGE, TELEGRAM_WEBHOOK_SECRET_HEADER
from tg.models import Chat
from true_coders.models import Coder

logger = logging.getLogger(TELEGRAM_LOGGER_NAME)


@login_required
@never_cache
@transaction.atomic
def me(request):
    coder = Coder.objects.select_for_update().get(user=request.user)
    url = f"https://telegram.me/{settings.TELEGRAM_NAME}?start"

    chat = Chat.objects.select_for_update().filter(coder=coder, is_group=False).first()
    if chat is None:
        chat = Chat.objects.create(coder=coder)
    if not chat.chat_id:
        key = token_hex(24)
        chat.chat_id = None
        chat.secret_key = Chat.link_key_digest(key)
        chat.secret_key_expires_at = now() + timedelta(minutes=15)
        chat.save(update_fields=["chat_id", "secret_key", "secret_key_expires_at"])
        url += "=" + key

    return HttpResponseRedirect(url)


@login_required
@require_POST
@transaction.atomic
def unlink(request):
    chat = Chat.objects.select_for_update().filter(coder=request.user.coder, is_group=False).first()
    cancel_link = request.POST.get("cancel_link")
    if chat and (
        cancel_link is None or (chat.has_active_link_key and chat.secret_key_expires_at.isoformat() == cancel_link)
    ):
        chat.delete()
    return HttpResponseRedirect(reverse("coder:settings", kwargs={"tab": "social"}))


class Incoming(View):
    def post(self, request):
        secret = settings.TELEGRAM_WEBHOOK_SECRET
        supplied = request.headers.get(TELEGRAM_WEBHOOK_SECRET_HEADER, "")
        if not settings.TELEGRAM_TOKEN or not secret or not constant_time_compare(secret, supplied):
            return HttpResponseForbidden()
        try:
            Bot().incoming(request.body)
        except Exception as error:
            logger.error(TELEGRAM_UPDATE_FAILURE_MESSAGE, type(error).__name__)
        return HttpResponse("ok")
