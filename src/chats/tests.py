from asgiref.sync import async_to_sync
from bs4 import BeautifulSoup
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth.models import User
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from chats.models import Chat, ChatLog
from true_coders.models import Coder


@override_settings(
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
    WEBSOCKET_ALLOWED_ORIGINS=["https://testserver"],
)
class GeneralChatTest(TransactionTestCase):
    def test_general_socket_isolates_history_and_messages(self):
        from pyclist.asgi import get_application

        user = User.objects.create_user("chat-writer")
        coder = Coder.objects.create(user=user, username=user.username)
        general = Chat.objects.create(name="General")
        private = Chat.objects.create(name="Private", chat_type=Chat.ChatType.PRIVATE)
        Chat.objects.create(name="Other room")
        history = ChatLog.objects.create(chat=general, action="new_message", context={"message": "General history"})
        hidden = ChatLog.objects.create(chat=private, action="new_message", context={"message": "Private history"})

        self.client.force_login(user)
        middleware = [m for m in settings.MIDDLEWARE if m != "pyclist.middleware.DebugPermissionOnlyMiddleware"]
        with self.settings(MIDDLEWARE=middleware):
            page = self.client.get(reverse("chats:index"))
        assert page.status_code == 200
        room = BeautifulSoup(page.content, "html.parser").select_one("#chat-name")["value"]
        assert room == "room__general"
        session = self.client.cookies[settings.SESSION_COOKIE_NAME].value

        async def exercise_socket():
            app = get_application()
            origin = (b"origin", b"https://testserver")
            cookie = (b"cookie", f"{settings.SESSION_COOKIE_NAME}={session}".encode())
            reader = WebsocketCommunicator(app, "/ws/chat/", headers=[origin])
            writer = WebsocketCommunicator(app, "/ws/chat/", headers=[origin, cookie])
            assert (await reader.connect())[0]
            assert (await writer.connect())[0]
            try:
                for other in ("priv__private", "room__other-room", "room__missing", None):
                    await reader.send_json_to({"chat": other, "action": "get_logs", "id": ""})
                    await writer.send_json_to({"chat": other, "action": "new_message", "message": "Ignored"})
                await reader.send_to(text_data="{")
                await reader.send_json_to({"chat": room, "action": "new_message", "message": "Anonymous message"})

                layer = get_channel_layer()
                event = {"type": "new_message", "chat": "priv__private", "message": "Private event"}
                await layer.group_send("priv__private", event)
                await layer.group_send(room, event)

                get_history = {"chat": room, "action": "get_logs", "id": ""}
                expected = {"type": "history", "history": [{"id": history.pk, "data": history.context}]}
                for socket in (reader, writer):
                    await socket.send_json_to(get_history)
                    assert await socket.receive_json_from() == expected
                await reader.send_json_to({**get_history, "id": str(history.pk)})
                assert await reader.receive_json_from() == {"type": "history", "history": []}

                await writer.send_json_to({"chat": room, "action": "new_message", "message": "Public reply"})
                delivered = await writer.receive_json_from()
                assert await reader.receive_json_from() == delivered
                return delivered
            finally:
                await writer.disconnect()
                await reader.disconnect()

        delivered = async_to_sync(exercise_socket)()
        assert delivered["chat"] == room
        assert delivered["message"] == "Public reply"
        assert delivered["from"] == {"coder": coder.username}
        log = ChatLog.objects.exclude(pk__in=[history.pk, hidden.pk]).get()
        assert log.chat_id == general.pk
        assert log.coder_id == coder.pk
        assert log.context == delivered
