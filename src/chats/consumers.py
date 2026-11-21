import json

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.db import transaction
from django.db.models import Subquery
from django.utils.timezone import now

from chats.models import Chat, ChatLog

GENERAL_ROOM_SLUG = "general"
GENERAL_ROOM = f"room__{GENERAL_ROOM_SLUG}"


@database_sync_to_async
def get_coder(user):
    return getattr(user, "coder", None)


def general_chat():
    return Chat.objects.filter(chat_type=Chat.ChatType.ROOM, slug=GENERAL_ROOM_SLUG).order_by("pk")


@database_sync_to_async
def add_chat_log(coder, context):
    with transaction.atomic():
        chat = general_chat().select_for_update().first()
        if chat is None:
            return False
        ChatLog.objects.create(chat=chat, coder=coder, action=context["type"], context=context)
    return True


@database_sync_to_async
def get_logs(from_id):
    logs = ChatLog.objects.filter(chat_id=Subquery(general_chat().values("pk")[:1]))
    if from_id is not None:
        logs = logs.filter(pk__lt=from_id)
    return list(logs.order_by("-created")[:20])


class ChatConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        user = self.scope["user"]
        self.coder = await get_coder(user) if user.is_authenticated else None
        await self.channel_layer.group_add(GENERAL_ROOM, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(GENERAL_ROOM, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        if text_data is None:
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict) or data.get("chat") != GENERAL_ROOM:
            return

        action = data.get("action")
        if action == "get_logs":
            cursor = data.get("id")
            try:
                from_id = None if cursor in (None, "") else int(str(cursor))
            except ValueError:
                return
            logs = await get_logs(from_id)
            await self.send(
                text_data=json.dumps({
                    "type": "history",
                    "history": [{"data": log.context, "id": log.pk} for log in logs],
                })
            )
        elif action == "new_message" and self.coder:
            message = data.get("message")
            if not isinstance(message, str) or not message:
                return
            context = {
                "type": action,
                "chat": GENERAL_ROOM,
                "when": str(now()),
                "from": {"coder": self.coder.username},
                "message": message,
            }
            if await add_chat_log(self.coder, context):
                await self.channel_layer.group_send(GENERAL_ROOM, context)

    async def new_message(self, event):
        if event.get("chat") == GENERAL_ROOM:
            await self.send(text_data=json.dumps(event))
