import re
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from importlib import import_module
from io import StringIO
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from bs4 import BeautifulSoup
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import transaction
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.timezone import now
from django_ical.views import ICalFeed
from filelock import FileLock, Timeout
from requests.exceptions import ConnectionError
from telegram.error import BadRequest, ChatMigrated, Forbidden, InvalidToken, NetworkError
from webpush.utils import WebPushException

from clist.models import Contest, Resource
from clist.templatetags.extras import md_url
from clist.tests import MIDDLEWARE_WITHOUT_DEBUG_TOOLING
from notification.management.commands.sendout_tasks import Command
from notification.models import Calendar, Notification, NotificationMessage, Subscription, Task
from notification.rendering import format_inbox_link
from notification.utils import (
    CUSTOM_MESSAGE_PLACEHOLDERS,
    compose_message_by_custom_messages,
    render_custom_message,
)
from ranking.models import Account, Statistics
from true_coders.models import Coder


@override_settings(MIDDLEWARE=MIDDLEWARE_WITHOUT_DEBUG_TOOLING)
class InboxRenderingTest(TestCase):
    def test_retained_and_new_messages_share_the_safe_rendering_boundary(self):
        user = User.objects.create_user("inbox-reader")
        coder = Coder.objects.create(user=user, username=user.username)
        resource = Resource.objects.create(
            host="inbox.example",
            enable=True,
            url="https://inbox.example/",
            profile_url="https://inbox.example/user/{account}",
            icon_file="resources/test.png",
            icon_updated_at=now(),
        )
        account = Account.objects.create(resource=resource, key="player")
        NotificationMessage.objects.create(
            to=coder,
            text=(
                '<div><b>Old notice &lt;Final&gt;</b> <a href="/coder/" class="alert-link" data-extra="old">Profile</a>'
                ' <a href="https://inbox.example/contest?a=1&amp;b=2" target="_blank">Contest</a>'
                ' <a href="mailto:fixture@example.com">Old source</a>'
                ' <span style="color: red" data-html="true">Old description</span></div>'
            ),
        )
        new_title = 'New contest <Final> & "Co"'
        new_url = "https://inbox.example/contest/new?a=1&b=2"
        assert "<a " not in format_inbox_link("Source", new_title, "mailto:fixture@example.com")
        NotificationMessage.link_accounts(
            to=coder,
            accounts=[account],
            message=format_inbox_link("Source", new_title, new_url),
        )

        self.client.force_login(user)
        response = self.client.get(reverse("notification:messages"))

        assert response.status_code == 200
        soup = BeautifulSoup(response.content, "html.parser")
        current, historical = soup.select(".alert .text")
        assert historical.b.string == "Old notice <Final>"
        assert {link["href"] for link in historical.select("a[href]")} == {
            "/coder/",
            "https://inbox.example/contest?a=1&b=2",
        }
        assert historical.find("a", string="Contest")["rel"] == ["noopener", "noreferrer"]
        assert "Old source" in historical.get_text()
        assert not historical.select("[data-extra], [data-html], [style]")
        assert new_title in current.get_text()
        assert not current.find("final")
        links = {link["href"] for link in current.select("a[href]")}
        assert links == {
            "/coder/",
            reverse("coder:account", args=[account.key, resource.host]),
            "https://inbox.example/user/player",
            new_url,
        }, links
        assert current.find("img", title=resource.host)
        assert "player" in current.get_text()


@override_settings(MIDDLEWARE=MIDDLEWARE_WITHOUT_DEBUG_TOOLING)
class CalendarFeedTest(TestCase):
    def test_overlapping_subscriptions_render_their_own_calendar(self):
        urls = []
        for name in ("alpha", "beta"):
            resource = Resource(host=f"{name}.example", enable=True)
            Resource.objects.bulk_create([resource])
            Contest.objects.create(
                resource=resource,
                title=name,
                key=name,
                host=resource.host,
                url=f"https://{resource.host}/contest",
                start_time=now(),
                end_time=now() + timedelta(days=1),
            )
            calendar = Calendar.objects.create(
                coder=Coder.objects.create(username=name),
                name=f"{name} calendar",
                resources=[resource.pk],
                descriptions=[Calendar.EventDescription.HOST if name == "alpha" else Calendar.EventDescription.URL],
            )
            urls.append(reverse("notification:calendar", args=[calendar.uuid]))

        first, second = urls
        render_feed = ICalFeed.__call__

        def interleave(feed, request):
            if request.path == first:
                response = self.client.get(second)
                self.assertContains(response, "X-WR-CALNAME:beta calendar")
                self.assertContains(response, "SUMMARY:beta")
                self.assertContains(response, "DESCRIPTION:Link: https://beta.example/contest")
                self.assertContains(response, f"URL:{settings.HTTPS_HOST_URL_}")
                self.assertNotContains(response, "alpha")
            return render_feed(feed, request)

        with patch.object(ICalFeed, "__call__", interleave):
            response = self.client.get(first)
        self.assertContains(response, "X-WR-CALNAME:alpha calendar")
        self.assertContains(response, "SUMMARY:alpha")
        self.assertContains(response, "DESCRIPTION:Host: alpha.example")
        self.assertContains(response, "URL:https://alpha.example/contest")
        self.assertNotContains(response, "beta")


class UpdateGoogleCalendarsTest(SimpleTestCase):
    def test_cleanup_patches_only_unsupported_links_in_published_descriptions(self):
        service = Mock()
        with patch.dict("sys.modules", {"legacy.api.google_calendar.common": Mock(service=service)}):
            command = import_module("notification.management.commands.update_google_calendars")
        resource = Resource(host="example.com", uid="calendar-id")
        timestamp = (now() - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        updated = f"Updated: {timestamp}\n"
        calendar_events = service.events.return_value
        calendar_events.list.return_value.execute.side_effect = [
            {
                "items": [{"id": "valid", "description": f"Link: https://example.com/?part=1&round=2\n{updated}"}],
                "nextPageToken": "archive-page",
            },
            {
                "items": [
                    {"id": "old", "etag": '"v1"', "description": f"Link: ftp://example.com/contest\n{updated}"},
                    {"id": "clean", "description": updated},
                    {"id": "manual", "description": "Link: ftp://example.com/notes\nUpdated: yesterday"},
                ],
            },
        ]
        request = calendar_events.patch.return_value
        request.headers = {}
        with patch.object(command.Resource, "get", return_value=[resource]), patch.object(command, "service", service):
            call_command(command.Command(stdout=StringIO()), "--clean-old-links", "--resources", resource.host)

        fields = "nextPageToken,items(id,etag,description)"
        assert calendar_events.list.call_args_list == [
            call(calendarId=resource.uid, pageToken=None, fields=fields),
            call(calendarId=resource.uid, pageToken="archive-page", fields=fields),
        ]
        retries = call(num_retries=command.NUM_RETRIES)
        assert calendar_events.list.return_value.execute.call_args_list == [retries, retries]
        calendar_events.patch.assert_called_once_with(
            calendarId=resource.uid, eventId="old", body={"description": updated}, sendUpdates="none"
        )
        assert request.headers["If-Match"] == '"v1"'
        assert request.execute.call_args_list == [retries]
        calendar_events.delete.assert_not_called()

    def test_sync_keeps_valid_link_and_refreshes_event_with_unsupported_link(self):
        service = Mock()
        with patch.dict("sys.modules", {"legacy.api.google_calendar.common": Mock(service=service)}):
            command = import_module("notification.management.commands.update_google_calendars")
        current = now()
        resource = Resource(host="example.com", uid="calendar-id")
        valid = Contest(uid="valid", title="Normal contest", url="https://example.com/?a=1&b=2", modified=current)
        unsupported = Contest(uid="old", title="Historical contest", url="ftp://example.com/schedule", modified=current)
        for contest in (valid, unsupported):
            contest.start_time = current
            contest.end_time = current + timedelta(hours=1)
        updated = current.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        stale = (current - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        events = [
            {"id": valid.uid, "updated": stale},
            {"id": unsupported.uid, "updated": updated, "description": f"Link: {unsupported.url}\n"},
        ]
        update = service.events.return_value.update
        update.side_effect = [
            Mock(execute=Mock(return_value={"id": c.uid, "updated": updated})) for c in (valid, unsupported)
        ]
        with (
            patch.object(command.Resource, "get", return_value=[resource]),
            patch.object(command.Contest, "visible") as contests,
            patch.object(command, "service", service),
            patch.object(command, "get_all_calendars", return_value=[{"id": resource.uid, "summary": resource.host}]),
            patch.object(command, "get_all_events", return_value=events),
            redirect_stdout(StringIO()),
        ):
            contests.filter.side_effect = [[valid, unsupported], [valid], [unsupported]]
            command.Command().handle(resources=[resource.host], days=8)

        bodies = {call.kwargs["eventId"]: call.kwargs["body"] for call in update.call_args_list}
        assert bodies[valid.uid]["description"].startswith("Link: https://example.com/?a=1&amp;b=2\n")
        assert bodies[unsupported.uid]["description"] == f"Updated: {updated}\n"
        assert bodies[unsupported.uid]["summary"] == unsupported.title

    def test_removes_unnamed_orphan_events_and_continues_cleanup(self):
        for summary in ({}, {"summary": ""}, {"summary": None}):
            with self.subTest(summary=summary):
                service = Mock()
                with patch.dict("sys.modules", {"legacy.api.google_calendar.common": Mock(service=service)}):
                    command = import_module("notification.management.commands.update_google_calendars")
                    resource = Resource(pk=93, host="atcoder.jp", uid="calendar-id")
                    events = [
                        {"id": "unnamed-event", **summary},
                        {"id": "kept-event", "summary": "Current contest"},
                        {"id": "named-event", "summary": "Old contest"},
                    ]
                    stdout = StringIO()
                    with (
                        patch.object(command.Resource, "get", return_value=[resource]),
                        patch.object(command.Contest, "visible") as contests,
                        patch.object(command, "service", service),
                        patch.object(
                            command, "get_all_calendars", return_value=[{"id": resource.uid, "summary": resource.host}]
                        ),
                        patch.object(command, "get_all_events", return_value=events),
                        redirect_stdout(stdout),
                    ):
                        contests.filter.side_effect = [[], [], [Mock()], []]
                        command.Command().handle(resources=[resource.host], days=8)

                    delete = service.events.return_value.delete
                    assert delete.call_args_list == [
                        call(calendarId=resource.uid, eventId="unnamed-event"),
                        call(calendarId=resource.uid, eventId="named-event"),
                    ]
                    assert delete.return_value.execute.call_count == 2
                    assert "-   unnamed-event" in stdout.getvalue()
                    assert "-   Old contest" in stdout.getvalue()


class SendoutTasksLockTest(SimpleTestCase):
    def run_in_child(self, command):
        context = get_context("fork")
        reader, writer = context.Pipe(duplex=False)

        def run():
            try:
                command.handle()
                writer.send("processed")
            except Timeout:
                writer.send("locked")
            except Exception as error:
                writer.send(repr(error))
            finally:
                writer.close()

        process = context.Process(target=run)
        try:
            process.start()
            writer.close()
            assert reader.poll(10), "Sendout child did not finish"
            result = reader.recv()
            process.join(10)
            assert process.exitcode == 0
            return result
        finally:
            if process.is_alive():
                process.terminate()
                process.join(10)
            reader.close()

    def test_imported_command_can_run_after_fork(self):
        with (
            TemporaryDirectory() as directory,
            patch(
                "notification.management.commands.sendout_tasks.FileLock",
                side_effect=lambda _: FileLock(f"{directory}/sendout.lock", timeout=0),
            ),
            patch.object(Command, "_handle"),
        ):
            command = Command()
            command.handle()
            assert self.run_in_child(command) == "processed"

    def test_forked_command_still_respects_another_process_lock(self):
        with (
            TemporaryDirectory() as directory,
            patch(
                "notification.management.commands.sendout_tasks.FileLock",
                side_effect=lambda _: FileLock(f"{directory}/sendout.lock", timeout=0),
            ),
            patch.object(Command, "_handle"),
            FileLock(f"{directory}/sendout.lock"),
        ):
            assert self.run_in_child(Command()) == "locked"


class TaskDeletionTest(TestCase):
    def setUp(self):
        self.notification = Notification.objects.create(
            method=settings.NOTIFICATION_CONF.TELEGRAM, before=0, period=Notification.EVENT, clear_on_delete=True
        )
        self.task = Task.objects.create(
            notification=self.notification, response={"chat": {"id": 12345}, "message_id": 67890}
        )

    def test_telegram_message_is_deleted_only_after_commit(self):
        with patch("tg.bot.Bot") as bot:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                self.notification.delete()
                bot.assert_not_called()
            assert len(callbacks) == 1
            bot.return_value.delete_message.assert_called_once_with(12345, 67890)

    def test_telegram_cleanup_failure_logs_safe_details(self):
        task_id = self.task.pk
        marker = "synthetic-bot-credential"
        with (
            patch("tg.bot.Bot") as bot,
            redirect_stderr(StringIO()) as stderr,
            self.assertLogs("notification.models", level="ERROR") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            bot.return_value.delete_message.side_effect = InvalidToken(f"Rejected credential {marker}")
            self.task.delete()

        bot.return_value.delete_message.assert_called_once_with(12345, 67890)
        assert not Task.objects.filter(pk=task_id).exists()
        output = "\n".join(logs.output)
        assert marker not in output + stderr.getvalue()
        assert f"task {task_id} (InvalidToken)" in output

    def test_rollback_does_not_delete_telegram_message(self):
        task_id = self.task.pk
        with (
            patch("tg.bot.Bot") as bot,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            transaction.atomic(),
        ):
            self.task.delete()
            transaction.set_rollback(True)
        assert not callbacks
        bot.assert_not_called()
        assert Task.objects.filter(pk=task_id).exists()

    def test_disabled_message_cleanup_does_not_schedule_callback(self):
        self.notification.clear_on_delete = False
        self.notification.save(update_fields=["clear_on_delete"])
        with patch("tg.bot.Bot") as bot, self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.task.delete()
        assert not callbacks
        bot.assert_not_called()


class SendoutTasksCleanupTest(TestCase):
    def test_cleanup_does_not_evaluate_notification_prefetches(self):
        subscription = Subscription.objects.create(method=settings.NOTIFICATION_CONF.TELEGRAM)
        task = Task.objects.create(notification=subscription, is_sent=True)
        Task._base_manager.filter(pk=task.pk).update(modified=now() - timedelta(days=2))

        with TemporaryDirectory() as temp_dir, patch.object(Command, "CONFIG_FILE", f"{temp_dir}/config.yaml"):
            call_command("sendout_tasks")

        assert not Task._base_manager.filter(pk=task.pk).exists()

    def test_dryrun_preserves_queue(self):
        subscription = Subscription.objects.create(method=settings.NOTIFICATION_CONF.TELEGRAM)
        Task.objects.create(notification=subscription, message="Pending")
        expired = Task.objects.create(notification=subscription, is_sent=True)
        Task._base_manager.filter(pk=expired.pk).update(modified=now() - timedelta(days=2))
        before = list(Task._base_manager.order_by("pk").values())

        with TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            with (
                patch.object(Command, "CONFIG_FILE", str(config)),
                patch.object(Command, "send_message") as send,
                patch("notification.management.commands.sendout_tasks.log_operation") as operation,
            ):
                call_command("sendout_tasks", "--dryrun")
            assert not config.exists()
        send.assert_not_called()
        operation.assert_not_called()
        assert list(Task._base_manager.order_by("pk").values()) == before


class TelegramSendoutFailureTest(TestCase):
    def test_failed_send_remains_pending_and_logs_safe_details(self):
        coder = Coder.objects.create(username="telegram-subscriber")
        subscription = Subscription.objects.create(coder=coder, method=f"{settings.NOTIFICATION_CONF.TELEGRAM}:100")
        task = Task.objects.create(notification=subscription, message="Test message")
        marker = "synthetic-bot-credential"
        error = NetworkError(f"Connection failed at https://api.telegram.org/bot{marker}/sendMessage")

        with (
            TemporaryDirectory() as temp_dir,
            patch.object(Command, "CONFIG_FILE", f"{temp_dir}/config.yaml"),
            patch.object(Command.TELEGRAM_BOT, "send_message", side_effect=error) as send,
            patch("pyclist.sentry.sentry_logger.warning") as warn,
            self.assertLogs("notification.sendout.tasks", level="DEBUG") as logs,
        ):
            call_command("sendout_tasks")

        send.assert_called_once()
        task.refresh_from_db()
        assert not task.is_sent
        output = "\n".join(logs.output)
        assert marker not in output
        assert f"task {task.pk} (NetworkError)" in output
        warn.assert_called_once()
        summary = warn.call_args.kwargs["attributes"]
        assert (summary["done"], summary["failed"], summary["deleted"]) == (0, 1, 0)
        assert marker not in str(warn.call_args)


class WebPushSendoutFailureTest(TestCase):
    def test_temporary_failures_remain_pending_until_delivery(self):
        user = User.objects.create_user("push-subscriber")
        coder = Coder.objects.create(user=user, username=user.username)
        subscription = Subscription.objects.create(coder=coder, method=settings.NOTIFICATION_CONF.WEBBROWSER)
        task = Task.objects.create(notification=subscription, message="Test message")
        Task._base_manager.filter(pk=task.pk).update(created=now() - timedelta(hours=1))
        failures = [
            WebPushException("Unavailable", response=Mock(status_code=503, text="")),
            ConnectionError("Max retries exceeded with url"),
            None,
        ]
        with (
            TemporaryDirectory() as directory,
            patch.object(Command, "CONFIG_FILE", f"{directory}/config.yaml"),
            patch(
                "notification.management.commands.sendout_tasks.send_user_notification", side_effect=failures
            ) as send,
            patch("notification.management.commands.sendout_tasks.log_operation"),
        ):
            for _ in range(2):
                call_command("sendout_tasks")
                assert Task.unsent.filter(pk=task.pk).exists()
                assert Subscription.objects.filter(pk=subscription.pk).exists()
            call_command("sendout_tasks")
        assert Task.objects.filter(pk=task.pk, is_sent=True).exists()
        assert send.call_count == 3


class TelegramSendoutTest(SimpleTestCase):
    def setUp(self):
        self.command = Command()
        self.command.TELEGRAM_BOT = Mock()
        self.command.get_message = Mock(return_value=("subject", "message", {}))
        self.method = settings.NOTIFICATION_CONF.TELEGRAM

    def test_removes_old_unknown_chat_notification(self):
        notification = Mock()
        notification.delete.return_value = (1, {})
        task = Mock(created=now() - timedelta(hours=1))
        self.command.TELEGRAM_BOT.send_message.side_effect = BadRequest("Chat not found")

        status = self.command.send_message(
            Mock(),
            f"{self.method}:100",
            {},
            task=task,
            notification=notification,
        )

        assert status == "removed"
        notification.delete.assert_called_once_with()

    def test_updates_notification_after_chat_migration(self):
        notification = Mock()
        self.command.TELEGRAM_BOT.send_message.side_effect = ChatMigrated(200)

        self.command.send_message(Mock(), f"{self.method}:100", {}, notification=notification)

        assert notification.method == f"{self.method}:200"
        notification.save.assert_called_once_with()

    def test_deletes_personal_chat_when_bot_is_blocked(self):
        coder = Mock(settings={})
        coder.chat.chat_id = 100
        self.command.TELEGRAM_BOT.send_message.side_effect = Forbidden("Bot was blocked by the user")

        self.command.send_message(coder, self.method, {})

        coder.chat.delete.assert_called_once_with()
        coder.save.assert_not_called()

    def test_marks_other_personal_forbidden_error_as_unauthorized(self):
        coder = Mock(settings={})
        coder.chat.chat_id = 100
        self.command.TELEGRAM_BOT.send_message.side_effect = Forbidden("User is deactivated")

        self.command.send_message(coder, self.method, {})

        assert coder.settings["telegram"]["unauthorized"]
        coder.save.assert_called_once_with()

    def test_saves_each_batch_response(self):
        responses = [Mock(), Mock()]
        responses[0].to_dict.return_value = {"message_id": 1}
        responses[1].to_dict.return_value = {"message_id": 2}
        self.command.TELEGRAM_BOT.send_message.side_effect = responses
        tasks = [Mock(), Mock()]

        for task in tasks:
            self.command.send_message(
                Mock(),
                f"{self.method}:100",
                {},
                task=task,
                notification=Mock(),
            )

        assert [task.response for task in tasks] == [{"message_id": 1}, {"message_id": 2}]
        for task in tasks:
            task.save.assert_called_once_with()


class CustomSubscriptionMessagesTest(TestCase):
    def setUp(self):
        icon_patcher = patch.object(Resource, "update_icon")
        icon_patcher.start()
        self.addCleanup(icon_patcher.stop)
        self.resource = Resource.objects.create(
            host="custom-messages.example",
            enable=True,
            url="https://custom-messages.example",
        )
        current_time = now()
        self.contest = Contest.objects.create(
            resource=self.resource,
            title="Spring Challenge",
            start_time=current_time - timedelta(days=2),
            end_time=current_time - timedelta(days=1),
            url="https://custom-messages.example/contest",
            key="spring-challenge",
            host=self.resource.host,
        )
        self.account = Account.objects.create(resource=self.resource, key="player")
        self.statistic = Statistics.objects.create(
            account=self.account,
            contest=self.contest,
            resource=self.resource,
            place="1",
            place_as_int=1,
            solving=1,
        )

    def test_every_placeholder_renders_a_markdown_link(self):
        for name in CUSTOM_MESSAGE_PLACEHOLDERS:
            rendered = render_custom_message(f"{{{name}}}", self.statistic)
            assert re.fullmatch(r"\[[^]]+\]\(https://[^)]+\)", rendered), (name, rendered)

        account_url = md_url(f"/standings/{self.contest.pk}/?find_me={self.statistic.pk}")
        contest_url = md_url(f"/standings/{self.contest.pk}/")
        score_history_url = md_url(f"/score-history/{self.statistic.pk}/")
        assert render_custom_message("{account}", self.statistic) == f"[player]({account_url})"
        assert render_custom_message("{contest}", self.statistic) == f"[Spring Challenge]({contest_url})"
        assert render_custom_message("{score_history}", self.statistic) == f"[score history]({score_history_url})"

    def test_unknown_placeholder_is_kept_as_is(self):
        rendered = render_custom_message("{account} moved to {unknown} league", self.statistic)
        assert rendered.endswith(" moved to {unknown} league")

    def test_subscription_account_name_overrides_account_text(self):
        subscription = Mock()
        subscription.account_name.return_value = "Team Alpha"
        rendered = render_custom_message("{account}", self.statistic, subscription)
        assert rendered.startswith("[Team Alpha](")

    def test_messages_of_one_row_are_joined(self):
        custom_messages = [
            {"type": "league_change", "message": "{account} moved to `Bronze` league"},
            {"type": "best_place", "message": "{account} improved place `2` -> `1`"},
        ]
        message = compose_message_by_custom_messages(statistic=self.statistic, custom_messages=custom_messages)
        assert len(message.split("\n")) == 2
        assert "moved to `Bronze` league" in message
        assert "improved place `2` -> `1`" in message

    def test_message_without_custom_names_matches_general_message(self):
        custom_messages = [{"type": "best_place", "message": "{account} improved place `2` -> `1`"}]
        general_message = compose_message_by_custom_messages(
            statistic=self.statistic,
            custom_messages=custom_messages,
        )
        subscription = Mock(locale="en")
        subscription.account_name.return_value = None
        message = compose_message_by_custom_messages(
            statistic=self.statistic,
            custom_messages=custom_messages,
            subscription=subscription,
            general_message=general_message,
        )
        assert message == general_message
