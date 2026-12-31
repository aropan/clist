import ast
import copy
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from queue import Queue
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import mock
from urllib.error import HTTPError

import sentry_sdk
from django.core.management import call_command
from django.db import connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from sentry_sdk.integrations.logging import LoggingIntegration

from clist.models import Contest, Problem, Resource
from clist.templatetags.extras import md_url_text
from notification.models import Subscription, Task
from pyclist.sentry import tag_parser_event
from ranking import standings, views
from ranking.management.commands import parse_statistic
from ranking.management.commands.calculate_rating_prediction import ELO_MMR_RATING_FIELDS
from ranking.management.commands.parse_statistic import Command, get_standings_log_summary, log_long_operation
from ranking.management.modules import atcoder, hackerrank, yandex
from ranking.management.modules.common import BaseModule
from ranking.models import Account, AccountRenaming, AccountType, Module, Statistics
from ranking.tests import test_calculate_rating_prediction
from ranking.utils import create_upsolving_statistic, rename_account
from submissions.models import Language, Submission, Verdict
from true_coders.models import Coder
from utils.requester import FailOnGetResponse


class ParseStatisticDiagnosticsTest(SimpleTestCase):
    def test_uncaught_rq_failure_keeps_parser_tags_after_the_scope_exits(self):
        job = {
            "func": "django.core.management.call_command",
            "args": ["parse_accounts_infos"],
            "kwargs": {"resources": ["example.org"]},
        }
        error = RuntimeError("parser failed")
        error.__cause__ = HTTPError("https://example.org", 429, "Too Many Requests", {}, None)
        hint = {"exc_info": (RuntimeError, error, None)}
        event = tag_parser_event({"extra": {"rq-job": job}}, hint)
        assert event["tags"] == {"command": "parse_accounts_infos", "resource": "example.org", "http_status": "429"}
        job["args"] = ["sendout_tasks"]
        assert "tags" not in tag_parser_event({"extra": {"rq-job": job}}, hint)

    def test_legacy_channel_handler_and_tqdm_monkeypatch_are_removed(self):
        assert not hasattr(parse_statistic, "ChannelLayerHandler")
        assert not hasattr(parse_statistic, "_tqdm")
        assert not hasattr(parse_statistic, "async_to_sync")

    @mock.patch("ranking.management.commands.parse_statistic.threading.Timer")
    def test_long_operation_warning_contains_caller_stack(self, timer):
        logger = logging.getLogger("ranking.parse.statistic.test")

        with (
            mock.patch("pyclist.sentry.sentry_logger.warning") as warn,
            self.assertLogs(logger, level=logging.WARNING) as logs,
            log_long_operation(logger, "Apply standings", warning_seconds=10, resource="example.org", contest_id=123),
        ):
            timer.call_args.args[1]()

        assert "Apply standings is still running after 10 seconds" in logs.output[0]
        assert "contest_id=123" in logs.output[0]
        assert "Caller thread stack:" in logs.output[0]
        body = warn.call_args.args[0]
        assert "resource=example.org contest_id=123 " in body
        assert "Caller thread stack" not in body
        assert warn.call_args.kwargs["attributes"]["stage"] == "apply_standings"
        assert timer.return_value.daemon is True
        timer.return_value.start.assert_called_once_with()
        timer.return_value.cancel.assert_called_once_with()

    def test_standings_summary_only_contains_allowlisted_metadata(self):
        standings = {
            "result": {"private-user": {"token": "row-secret"}},
            "problems": [{"url": "https://example.com?api_key=problem-secret"}],
            "parsed_percentage": 68.75,
            "action": ("delete", "action-secret"),
            "cookie": "cookie-secret",
        }

        summary = get_standings_log_summary(standings)

        assert summary == "rows=1, problems=1, fields=5, parsed=68.75%, action=delete"
        assert "secret" not in summary
        assert "private-user" not in summary

    def test_unknown_standings_action_is_not_logged_verbatim(self):
        summary = get_standings_log_summary({"action": ["token=action-secret"]})

        assert summary == "rows=0, problems=0, fields=1, action=other"

    def test_parser_modules_use_live_tqdm_adapter(self):
        modules_path = Path(parse_statistic.__file__).parents[1] / "modules"
        direct_imports = []
        for path in modules_path.rglob("*.py"):
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import) and any(alias.name == "tqdm" for alias in node.names):
                    direct_imports.append(str(path.relative_to(modules_path)))
                if isinstance(node, ast.ImportFrom) and node.module == "tqdm":
                    direct_imports.append(str(path.relative_to(modules_path)))

        assert direct_imports == []


class ParseStatisticSelectionTest(TestCase):
    def test_split_by_resource_selects_due_contests_without_duplicates(self):
        resource = Resource(host="selection.example", url="https://selection.example", enable=True)
        Resource.objects.bulk_create([resource])
        Module.objects.create(
            resource=resource,
            path="dummy.py",
            min_delay_after_end=timedelta(0),
            max_delay_after_end=timedelta(days=1),
            delay_on_error=timedelta(minutes=10),
        )
        now = timezone.now()
        contests = {}
        for key, start, end, delay in (
            ("live-empty", -1, 1, -1),
            ("live-one", -1, 1, -1),
            ("live-many", -1, 1, -1),
            ("not-due", -1, 1, 1),
            ("future", 1, 2, -1),
            ("finished", -2, -1, -1),
            ("old", -49, -48, -1),
        ):
            contests[key] = Contest(
                resource=resource,
                title=key,
                key=key,
                host=resource.host,
                url=f"https://selection.example/{key}",
                start_time=now + timedelta(hours=start),
                end_time=now + timedelta(hours=end),
                duration_in_secs=(end - start) * 3600,
                statistic_timing=now + timedelta(minutes=delay),
            )
        Contest.objects.bulk_create(contests.values())
        accounts = [Account(resource=resource, key=f"account-{i}") for i in range(2)]
        Account.objects.bulk_create(accounts)
        Statistics.objects.bulk_create([
            Statistics(resource=resource, contest=contests[key], account=account)
            for key, count in (("live-one", 1), ("live-many", 2), ("not-due", 1), ("future", 1))
            for account in accounts[:count]
        ])

        with (
            mock.patch.object(parse_statistic, "timezone_now", return_value=now),
            mock.patch.object(parse_statistic, "tqdm") as progress,
            mock.patch.object(parse_statistic.django_rq, "get_queue") as get_queue,
            mock.patch.object(parse_statistic, "is_job_active", return_value=True),
        ):
            call_command("parse_statistic", split_by_resource=True, stdout=io.StringIO())

        selected = progress.call_args.args[0]
        assert {contest.key for contest in selected} == {"live-one", "live-many", "finished"}
        assert len(selected) == 3
        get_queue.return_value.enqueue.assert_not_called()


class StandingsFixture:
    def setUp(self):
        self.resource = Resource(host="concurrent-parser.example", enable=True, url="https://concurrent-parser.example")
        Resource.objects.bulk_create([self.resource])
        Module.objects.create(
            resource=self.resource,
            path="dummy.py",
            max_delay_after_end=timedelta(hours=1),
            delay_on_success=timedelta(minutes=10),
            delay_on_error=timedelta(minutes=10),
        )
        now = timezone.now()
        self.contest = Contest(
            resource=self.resource,
            title="Concurrent parser test",
            start_time=now - timedelta(hours=2),
            end_time=now - timedelta(hours=1),
            duration_in_secs=3600,
            url="https://concurrent-parser.example/contest",
            key="concurrent-parser-test",
            host=self.resource.host,
            parsed_time=now - timedelta(minutes=30),
        )
        Contest.objects.bulk_create([self.contest])

    def run_with_plugin(self, statistic_class, *, contest=None, **kwargs):
        plugin = SimpleNamespace(Statistic=statistic_class)
        parse_kwargs = {
            "with_check": False,
            "without_subscriptions": True,
            **kwargs,
        }
        with mock.patch.object(Resource, "plugin", new_callable=mock.PropertyMock, return_value=plugin):
            return Command().parse_statistic(
                Contest.objects.filter(pk=(contest or self.contest).pk),
                **parse_kwargs,
            )

    def parse_rows(self, rows, *, standings=None, **kwargs):
        class Statistic(BaseModule):
            def get_standings(self, **kwargs):
                return {"result": copy.deepcopy(rows), **(standings or {})}

        with CaptureQueriesContext(connection) as queries:
            result = self.run_with_plugin(Statistic, without_set_coder_problems=True, **kwargs)
        assert result.status == parse_statistic.EventStatus.COMPLETED
        return [q["sql"] for q in queries]


class StandingsBatchTest(StandingsFixture, TestCase):
    def attach_submission(self, row):
        # Cached model instances can outlive the rollback of a previous test run.
        self.enterContext(self.settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}))
        Problem.objects.create(resource=self.resource, contest=self.contest, name="Test", key="test-a", short="A")
        Language.objects.create(id="test-lang", name="Test language")
        Verdict.objects.create(id="test-ac", name="Accepted", solved=True)
        row.update(
            problems={"A": {"result": "+"}},
            submissions=[
                {
                    "id": "17",
                    "language": "test-lang",
                    "verdict": "test-ac",
                    "problem_short": "A",
                    "contest_time": timedelta(minutes=5),
                    "current_result": "+",
                }
            ],
        )

    def test_insert_conflict_publishes_actual_ids_and_dispatches_once(self):
        rows = {key: {"member": key, "solving": 1} for key in ("new", "winner", "recipient")}
        rows["recipient"]["_subscription_messages"] = CUSTOM_MESSAGES
        accounts = {key: Account.objects.create(resource=self.resource, key=key) for key in rows}
        coder = Coder.objects.create(username="watcher")
        Subscription.objects.create(coder=coder, method="telegram:100").accounts.add(accounts["recipient"])
        insert = standings._insert_statistics
        winners = []

        def inject_winner(missing):
            stat, _ = create_upsolving_statistic(self.resource, self.contest, accounts["winner"])
            winners.append(stat.pk)
            insert(missing)

        with (
            self.assertLogs("ranking.parse.statistic", level="INFO") as log,
            mock.patch.object(standings, "_insert_statistics", side_effect=inject_winner),
            mock.patch.object(parse_statistic, "publish_standings") as publish,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.parse_rows(rows, force_socket=True, without_subscriptions=False)
        saved = {s.account.key: s for s in self.contest.statistics_set.select_related("account")}
        assert winners == [saved["winner"].pk]
        assert "Number of created statistics: 2 of 3" in log.output[-1]
        publish.assert_called_once_with(self.contest.pk, [saved[key].pk for key in rows])
        assert Task.objects.filter(message__isnull=False).count() == 1
        assert all(stat.account.solving == 1 for stat in saved.values())

    @mock.patch.object(parse_statistic, "STATISTICS_BATCH_SIZE", 1)
    def test_unrelated_primary_key_collision_aborts_insert_and_previous_batches(self):
        Account.objects.bulk_create([Account(resource=self.resource, key=key) for key in "ab"])
        bulk_create = Statistics.objects.bulk_create
        inserted = []

        def collide(objects):
            if inserted:
                objects[0].pk = inserted[0].pk
            result = bulk_create(objects)
            inserted.extend(result)
            return result

        class Statistic(BaseModule):
            def get_standings(self, **kwargs):
                return {"result": {key: {"member": key, "solving": 3, "new_rating": 1550} for key in "ab"}}

        with (
            mock.patch.object(Statistics.objects, "bulk_create", side_effect=collide) as create,
            mock.patch.object(standings, "_reconcile_missing") as retry,
            mock.patch.object(parse_statistic, "publish_standings") as publish,
            self.captureOnCommitCallbacks(execute=True),
            self.assertLogs("ranking.parse.statistic", level="ERROR") as log,
        ):
            result = self.run_with_plugin(Statistic, force_socket=True)
        assert result.status == parse_statistic.EventStatus.WARNING
        assert "ranking_statistics_pkey" in log.output[0]
        assert create.call_count == 2
        retry.assert_not_called()
        publish.assert_not_called()
        assert not self.contest.statistics_set.exists()
        assert self.resource.account_set.filter(solving=0, n_contests=0, rating=None).count() == 2
        self.resource.refresh_from_db()
        assert self.resource.rating_update_time is None

    @mock.patch.object(parse_statistic, "STATISTICS_BATCH_SIZE", 2)
    def test_standings_writes_across_batches(self):
        rows = {key: {"member": key, "place": 10 + i, "solving": 5 - i} for i, key in enumerate(("c", "a", "b"), 1)}
        for key in sorted(rows):
            Account.objects.create(resource=self.resource, key=key, info={"keep": True})

        ids = None
        for phase in ("first", "rating", "places", "unchanged"):
            if phase == "rating":
                for row, rating in zip(rows.values(), (1600, 0, -75), strict=True):
                    row["new_rating"] = rating
            elif phase == "places":
                for row in rows.values():
                    row["place"] += 1
            before = timezone.now()
            with (
                mock.patch.object(parse_statistic, "publish_standings") as publish,
                self.captureOnCommitCallbacks(execute=True),
            ):
                statements = self.parse_rows(rows, force_socket=True)
                publish.assert_not_called()
            saved = {s.account.key: s for s in self.contest.statistics_set.select_related("account")}
            if ids is None:
                ids = [saved[key].pk for key in rows]
            publish.assert_called_once_with(self.contest.pk, ids)
            for key, row in rows.items():
                stat = saved[key]
                account = stat.account
                assert stat.modified >= before
                assert stat.place == str(row["place"])
                assert stat.place_as_int == row["place"]
                assert stat.solving == account.solving == row["solving"]
                assert account.n_contests == 1
                assert account.info["keep"] is True
                assert account.last_activity == self.contest.start_time
                if phase != "first":
                    assert account.rating == account.info["rating"] == stat.addition["new_rating"] == row["new_rating"]
                    assert account.rating50 == int(account.rating / 50)
                    assert account.rating_update_time == self.contest.end_time
                    assert account.last_rating_activity == self.contest.start_time
            writes = [
                sum(sql.startswith(prefix) for sql in statements)
                for prefix in (
                    'INSERT INTO "ranking_statistics"',
                    'UPDATE "ranking_statistics"',
                    'UPDATE "ranking_account"',
                    'UPDATE "clist_resource"',
                )
            ]
            assert writes[-1] == (phase == "rating")
            assert sum('FROM "clist_resource"' in s and "FOR NO KEY UPDATE" in s for s in statements) == 1
            if phase == "first":
                assert writes[:3] == [2, 0, 2], writes
            elif phase == "rating":
                assert writes[:3] == [0, 2, 2], writes
            elif phase == "unchanged":
                assert writes == [0, 2, 0, 0]

    @mock.patch.object(parse_statistic, "STATISTICS_BATCH_SIZE", 3)
    def test_partial_batch_preserves_omitted_columns_and_json_types(self):
        rows = {key: {"member": key, "place": i, "penalty": 10, "bonus": 1} for i, key in enumerate("abcde", 1)}
        self.parse_rows(rows)
        self.contest.statistics_set.update(rating_prediction={"rank": 5})
        saved = {s.account.key: s for s in self.contest.statistics_set.select_related("account")}
        before = timezone.now()
        rows["a"].update(place=parse_statistic.UNCHANGED, bonus=True, penalty=None)
        rows["b"]["bonus"] = True
        rows["e"].update(_skip_update=True, penalty=1000)
        rows.pop("d")
        statements = self.parse_rows(rows, standings={"keep_results": True})
        writes = [sql for sql in statements if sql.startswith('UPDATE "ranking_statistics"')]
        assert sum("jsonb_to_recordset" in sql for sql in writes) == 2
        assert sum('"addition"' not in sql for sql in writes) == 1
        for key, stat in saved.items():
            stat.refresh_from_db()
            assert stat.rating_prediction == {"rank": 5}
            assert stat.place == str(stat.place_as_int) == str("abcde".index(key) + 1)
            assert (stat.modified >= before) == (key in "abc")
            assert stat.penalty == (None if key == "a" else 10)
            if key in "ab":
                assert stat.addition["bonus"] is True
            else:
                assert type(stat.addition["bonus"]) is int

    def test_omitted_rated_result_keeps_submission_and_contribution(self):
        self.resource.info["standings"] = {"keep_rating_fields": True}
        self.resource.save(update_fields=["info"])
        rows = {
            "a": {"member": "a", "place": 3, "solving": 2, "old_rating": 1400, "new_rating": 1550},
            "b": {"member": "b", "place": 2, "solving": 3},
            "c": {"member": "c", "place": 4, "solving": 1, "bonus": 10},
            "d": {"member": "d", "new_rating": 1200, "_no_update_n_contests": True},
        }
        self.attach_submission(rows["a"])
        self.parse_rows(rows)
        saved = self.contest.statistics_set.get(account__key="a")
        previous = saved.modified
        self.parse_rows({"b": {"member": "b", "place": 1, "solving": 4}})
        saved.refresh_from_db()
        assert saved.modified == previous
        assert (saved.place, saved.solving, saved.addition["new_rating"]) == ("3", 2, 1550)
        assert saved.addition["problems"]["A"]["result"] == "+"
        assert Submission.objects.get().statistic_id == saved.pk
        assert (saved.account.n_contests, saved.account.solving) == (1, 2)
        self.contest.refresh_from_db()
        assert self.contest.n_statistics == self.contest.statistics_set.filter(skip_in_stats=False).count() == 2
        assert self.contest.statistics_set.get(account__key="d").skip_in_stats
        assert self.contest.statistics_set.get(account__key="b").solving == 4
        info = self.contest.info
        assert {"old_rating", "rating_change", "new_rating", "problems"} <= set(info["fields"])
        assert {"old_rating", "rating_change"} <= set(info["hidden_fields"])
        assert info["fields_types"]["new_rating"] == ["int"]
        assert info["fields_types"]["rating_change"] == ["str"]
        assert "bonus" not in info["fields"]
        assert "bonus" not in info["fields_types"]

    def test_partial_page_key_collision_preserves_omitted_participant(self):
        row = {"member": "a", "place": 1, "solving": 1}
        self.attach_submission(row)
        self.parse_rows({"a": row})
        saved = self.contest.statistics_set.get()
        for demote in (False, True):
            page = {"keep_results_to_skip" if demote else "keep_results": True}
            self.parse_rows({"a": {"member": "b", "place": 1, "solving": 3}}, standings=page)
            saved.refresh_from_db()
            assert (saved.account.key, saved.solving, saved.skip_in_stats) == ("a", 1, demote)
            assert Submission.objects.get().statistic_id == saved.pk
            assert self.contest.statistics_set.get(account__key="b").solving == 3

    def test_merge_cascade_invalidates_later_lookups_regardless_of_batch_size(self):
        for size in (1, 3):
            with transaction.atomic(), mock.patch.object(parse_statistic, "STATISTICS_BATCH_SIZE", size):
                self.parse_rows({key: {"member": key, "solving": 1} for key in "abc"})
                source = self.contest.statistics_set.get(account__key="a")
                self.contest.statistics_set.filter(account__key="c").update(related=source)
                self.parse_rows({
                    "x": {"member": "x", "previous_member": "a", "solving": 2},
                    "b": {"member": "b", "previous_member": "x", "solving": 3},
                    "c": {"member": "c", "solving": 4},
                })
                results = {
                    s.account.key: (s.solving, s.account.solving, s.account.n_contests)
                    for s in self.contest.statistics_set.select_related("account")
                }
                assert results == {"b": (3, 3, 1), "c": (4, 4, 1)}
                transaction.set_rollback(True)

    def test_deferred_message_uses_subscriptions_from_before_the_merge(self):
        self.parse_rows({"a": {"member": "a", "solving": 0}})
        saved = self.contest.statistics_set.get()
        target = self.resource.account_set.create(key="b")
        for account, method in ((saved.account, "telegram:100"), (target, "telegram:200")):
            coder = Coder.objects.create(username=f"watch-{account.key}")
            Subscription.objects.create(coder=coder, method=method).accounts.add(account)

        self.parse_rows(
            {
                "first": {"member": "a", "solving": 1, "_subscription_messages": CUSTOM_MESSAGES},
                "b": {"member": "b", "solving": 1, "previous_member": "a"},
            },
            without_subscriptions=False,
        )
        saved = self.contest.statistics_set.get()
        assert saved.account_id == target.pk
        message = Task.objects.get(message__isnull=False)
        assert message.notification.method == "telegram:100"
        assert f"find_me={saved.pk}" in message.message

    def tied_first_accept_rows(self):
        rows = {
            key: {
                "member": key,
                "place": place,
                "solving": 1,
                "problems": {"A": {"result": "+", "time": "0:30", "time_in_seconds": 30}},
            }
            for place, key in enumerate("ab", 1)
        }
        rows["a"]["problems"]["A"]["first_ac"] = True
        return rows

    def test_partial_page_preserves_legacy_tie_break(self):
        rows = self.tied_first_accept_rows()
        self.parse_rows(rows)
        winner = self.contest.statistics_set.get(account__key="a")
        # Old standings recorded the winner without recording who chose it.
        winner.addition["problems"]["A"].pop("_first_ac_declared")
        self.contest.statistics_set.filter(pk=winner.pk).update(addition=winner.addition)

        self.parse_rows({"b": rows["b"]}, standings={"keep_results": True})
        assert self.contest.statistics_set.get(n_first_ac=1).pk == winner.pk

    def test_only_standings_can_change_the_declared_first_solver(self):
        rows = self.tied_first_accept_rows()
        self.parse_rows(rows)
        rows["a"]["problems"]["A"].pop("first_ac")
        rows["b"]["problems"]["A"]["first_ac"] = True

        for member in "ab":
            self.parse_rows({member: rows[member]}, specific_users=[member])
            assert self.contest.statistics_set.get(n_first_ac=1).account.key == "a"

        self.parse_rows(rows)
        assert self.contest.statistics_set.get(n_first_ac=1).account.key == "b"

    def test_copied_problems_do_not_override_joint_first_accepts(self):
        rows = self.tied_first_accept_rows()
        self.parse_rows(rows)

        class CopyPrevious(BaseModule):
            def get_standings(self, statistics, **kwargs):
                for member, row in rows.items():
                    row["problems"] = statistics[member]["problems"]
                return {"result": rows}

        # This source now reports only times. Both participants were equally fast.
        self.run_with_plugin(CopyPrevious, without_set_coder_problems=True, stop_on_error=True)
        assert self.contest.statistics_set.filter(n_first_ac=1, account__n_first_ac=1).count() == 2

    def test_notify_only_the_new_first_solver_once(self):
        rows = self.tied_first_accept_rows()
        rows["a"]["problems"]["A"].pop("first_ac")
        rows["b"]["problems"]["A"] = {"result": "-"}
        self.parse_rows(rows, standings={"problems": [{"short": "A", "name": "Problem A"}]})
        coder = Coder.objects.create(username="watcher")
        Subscription.objects.create(coder=coder, method="telegram:100", with_first_accepted=True)
        for member, seconds, count in (("b", 40, 0), ("c", 10, 1), ("c", 10, 1)):
            problem = {"result": "+", "time": f"0:{seconds}", "time_in_seconds": seconds}
            row = {"member": member, "solving": 1, "problems": {"A": problem}}
            self.parse_rows({member: row}, standings={"keep_results": True}, without_subscriptions=False)
            assert Task.objects.filter(message__isnull=False).count() == count
        winner = self.contest.statistics_set.get(n_first_ac=1)
        assert winner.account.key == "c"
        assert f"find_me={winner.pk}" in Task.objects.get(message__isnull=False).message

    def test_partial_pages_reconcile_omitted_awards_without_refreshing_results(self):
        self.resource.has_statistic_medal = True
        self.resource.save(update_fields=["has_statistic_medal"])
        self.contest.info["standings"] = {"medals": [{"name": "gold", "count": 1}]}
        self.contest.save(update_fields=["info"])

        def replay(member, place, problem):
            self.parse_rows(
                {member: {"member": member, "place": place, "solving": 1, "problems": {"A": problem}}},
                standings={"keep_results": True, "problems": [{"short": "A", "name": "Problem A"}]},
            )
            self.contest.refresh_from_db()
            return self.contest.statistics_set.select_related("account").get(account__key="leader")

        leader = replay("leader", 1, {"result": "+", "time": "0:30", "time_in_seconds": 30})
        assert leader.n_first_ac == leader.account.n_gold == leader.account.n_win == 1
        call_command("set_resources_accounts", resources=[self.resource.host], stdout=io.StringIO())
        earlier = {"result": "+", "time": "0:10", "time_in_seconds": 10}
        for _ in range(2):
            saved = replay("other", 2, earlier)
            assert self.contest.info["problems"][0]["first_ac"]["accounts"] == ["other"]
            assert saved.n_first_ac == saved.account.n_first_ac == 0
            assert (saved.pk, saved.modified, saved.solving) == (leader.pk, leader.modified, leader.solving)
            other = self.contest.statistics_set.get(account__key="other")
            assert other.n_first_ac == other.account.n_first_ac == 1

        frozen = replay("other", 2, {"result": "?1"})
        assert self.contest.has_hidden_results
        assert not self.contest.with_medals
        assert "medal" not in self.contest.info["fields"]
        assert "medal" not in self.contest.info["fields_types"]
        assert frozen.modified == leader.modified
        assert frozen.n_first_ac == frozen.account.n_first_ac == 1
        assert frozen.medal is None
        assert frozen.account.n_gold == frozen.account.n_win == 0
        call_command("set_resources_accounts", resources=[self.resource.host], stdout=io.StringIO())
        visible = replay("other", 2, earlier)
        assert self.contest.with_medals
        assert "medal" in self.contest.info["fields"]
        assert visible.modified == leader.modified
        assert visible.medal == "gold"
        assert visible.account.n_gold == visible.account.n_win == 1

    def test_implicit_rating_restored_by_merge_shares_the_standings_timestamp(self):
        self.parse_rows({"old": {"member": "old", "solving": 1}})
        old = self.resource.account_set.get()
        old.info = {"rating": 1500}
        old.deleted = True
        old.save()
        future = timezone.now() + timedelta(days=1)
        Resource.objects.filter(pk=self.resource.pk).update(rating_update_time=future)
        sql = self.parse_rows({
            "new": {"member": "new", "previous_member": "old", "solving": 1},
            "b": {"member": "b", "solving": 2, "new_rating": 1650},
        })
        self.resource.refresh_from_db()
        assert dict(self.resource.account_set.values_list("key", "rating")) == {"new": 1500, "b": 1650}
        assert sum(q.startswith('UPDATE "clist_resource"') and '"rating_update_time"' in q for q in sql) == 1
        assert self.resource.rating_update_time == future


class ParseStatisticConcurrencyTest(StandingsFixture, TestCase):
    def test_reparse_locks_only_statistics_and_refreshes_unchanged_rows_in_bulk(self):
        self.contest.calculate_time = True
        self.contest.info["standings"] = {"timeline": {"time_factor": {"2": [60, 1]}}}
        self.contest.save(update_fields=["calculate_time", "info"])

        class Statistic(BaseModule):
            def get_standings(self, statistics, **kwargs):
                problem = {"result": "-1"}
                if not statistics:
                    problem["time"] = "12:34"
                rows = {
                    "alice": {"member": "alice", "place": 1, "problems": {"A": problem}},
                    "bob": {"member": "bob", "place": 2, "info": {"name": "Bob", "deleted": False}},
                }
                return {"result": rows}

        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        before = timezone.now()
        with CaptureQueriesContext(connection) as queries:
            result = self.run_with_plugin(Statistic)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        statements = [q["sql"] for q in queries if q["sql"].startswith(("SELECT", "UPDATE"))]
        locks = [sql for sql in statements if 'FROM "ranking_statistics"' in sql and "FOR UPDATE" in sql]
        assert len(locks) == 1
        assert locks[0].endswith('FOR UPDATE OF "ranking_statistics"')
        assert sum('FROM "ranking_account" WHERE' in sql for sql in statements) == 1
        assert not any(sql.startswith('UPDATE "ranking_account"') for sql in statements)
        writes = [sql for sql in statements if sql.startswith('UPDATE "ranking_statistics"')]
        assert len(writes) == 1
        assert '"addition"' not in writes[0]
        saved = self.contest.statistics_set.filter(modified__gte=before)
        assert saved.count() == 2
        assert saved.get(account__key="alice").addition["problems"]["A"]["time"] == "12:34"

    def test_reparse_updates_activity_on_new_solve_and_late_rating(self):
        problems = {"A": {"result": "+", "time": "15", "time_in_seconds": 15 * 60}}
        row = {"member": "alice", "place": 1, "solving": 1, "problems": problems}

        class Statistic(BaseModule):
            def get_standings(self, **kwargs):
                return {"result": {"alice": copy.deepcopy(row)}}

        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        account = Account.objects.get(resource=self.resource, key="alice")
        assert account.last_activity == self.contest.start_time + timedelta(minutes=15)

        problems["B"] = {"result": "+", "time": "35", "time_in_seconds": 35 * 60}
        row["solving"] = 2
        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        account.refresh_from_db()
        last_solve = self.contest.start_time + timedelta(minutes=35)
        assert account.last_activity == last_solve
        assert account.last_rating_activity is None

        row["new_rating"] = 1500
        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        account.refresh_from_db()
        assert account.last_rating_activity == last_solve
        assert account.n_contests == 1

    def test_reparse_updates_changed_rows_and_preserves_partial_results(self):
        class Statistic(BaseModule):
            def get_standings(self, statistics, **kwargs):
                info = {"name": "Alice", "deleted": True} if statistics else {"is_team": False}
                rows = {
                    "alice": {"member": "alice", "place": 1, "solving": 2 if statistics else 1, "info": info},
                    "bob": {"member": "bob", "place": 2, "bonus": True if statistics else 1},
                    "carol": {"member": "carol", "place": 3},
                }
                if not statistics:
                    rows["dan"] = {"member": "dan", "place": 4}
                return {"result": rows, "keep_results": True}

        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        before = timezone.now()
        with mock.patch.object(parse_statistic, "STATISTICS_BATCH_SIZE", 2):
            result = self.run_with_plugin(Statistic)
        assert result.status == parse_statistic.EventStatus.COMPLETED
        saved = {s.account.key: s for s in self.contest.statistics_set.select_related("account")}
        assert saved["alice"].solving == saved["alice"].account.solving == 2
        alice = saved["alice"].account
        assert alice.name == "Alice"
        assert alice.deleted
        assert alice.info["is_team"] is False
        assert saved["bob"].addition["bonus"] is True
        assert saved["carol"].modified >= before
        assert saved["dan"].modified < before

    def test_standings_publication_is_deferred_and_retried(self):
        class Statistic(BaseModule):
            get_standings = mock.Mock(
                side_effect=lambda **kwargs: {
                    "result": {"participant": {"member": "participant", "place": 1, "solving": 1}}
                }
            )

        send = mock.AsyncMock(side_effect=[RuntimeError("channel unavailable"), None])
        with (
            mock.patch.object(views, "get_channel_layer", return_value=SimpleNamespace(group_send=send)),
            mock.patch.object(parse_statistic.django_rq, "get_queue") as queue,
        ):
            with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
                self.run_with_plugin(Statistic, force_socket=True, without_set_coder_problems=True)
                transaction.set_rollback(True)
            assert not Statistics.objects.filter(contest=self.contest).exists()
            send.assert_not_called()
            queue.assert_not_called()

            with self.assertLogs("ranking.standings.publication", "ERROR"), self.captureOnCommitCallbacks(execute=True):
                result = self.run_with_plugin(Statistic, force_socket=True, without_set_coder_problems=True)
                send.assert_not_called()
            assert result.status == parse_statistic.EventStatus.COMPLETED
            statistic = Statistics.objects.get(contest=self.contest)
            enqueue = queue.return_value.enqueue
            enqueue.assert_called_once_with(parse_statistic.publish_standings, self.contest.pk, [statistic.pk], False)
            job, *args = enqueue.call_args.args
            job(*args)
            assert send.await_count == 2
            assert "participant" in send.call_args.args[1]["rows"]
            assert Statistic.get_standings.call_count == 2

    def test_empty_main_score_with_upsolving(self):
        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                return {
                    "default_problem_full_score": 100,
                    "problems": [{"short": "E"}, {"short": "F"}],
                    "result": {
                        "participant": {
                            "member": "participant",
                            "place": 1,
                            "solving": 0,
                            "problems": {
                                "E": {"result": "", "upsolving": {"result": 10}},
                                "F": {"result": 0},
                            },
                        },
                    },
                }

        result = self.run_with_plugin(Statistic)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        statistic = Statistics.objects.get(contest=self.contest)
        assert statistic.addition["solved"]["solving"] == 0
        problems = statistic.addition["problems"]
        assert problems["E"]["result"] == ""
        assert "partial" not in problems["E"]
        assert problems["E"]["upsolving"]["partial"] is True
        assert statistic.upsolving == 10
        assert problems["F"]["result"] == 0
        assert problems["F"]["partial"] is True

    def test_selected_users_preserve_contest_hidden_results(self):
        class Statistic(BaseModule):
            has_hidden_results = None

            def get_standings(self, users=None, **kwargs):
                rows = {"alice": {"member": "alice"}, "bob": {"member": "bob", "problems": {"A": {"result": "?1"}}}}
                standings = {"result": {handle: rows[handle] for handle in users or rows}}
                if self.has_hidden_results is not None:
                    standings["has_hidden_results"] = self.has_hidden_results
                return standings

        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        assert self.contest.has_hidden_results is True

        for flag in (None, False):
            Statistic.has_hidden_results = flag
            result = self.run_with_plugin(Statistic, specific_users=["alice"])
            assert result.status == parse_statistic.EventStatus.COMPLETED
            self.contest.refresh_from_db()
            assert self.contest.has_hidden_results is True

    def test_partial_standings_preserve_columns_from_omitted_rows(self):
        class Statistic(BaseModule):
            def get_standings(self, statistics, **kwargs):
                if statistics:
                    return {
                        "keep_results": True,
                        "result": {"alice": {"member": "alice", "place": 1, "Bonus": 3, "ScoreType": "shared"}},
                    }
                return {
                    "hidden_fields": ["TeamName"],
                    "result": {
                        "alice": {"member": "alice", "place": 1},
                        "bob": {"member": "bob", "place": 2, "TeamName": "Blue", "ScoreType": 2},
                    },
                }

        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        old_fields = self.contest.info["fields"]
        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        assert self.contest.info["fields"] == [*old_fields, "bonus"]
        assert self.contest.info["hidden_fields"] == ["team_name"]
        types = self.contest.info["fields_types"]
        assert types["team_name"] == ["str"]
        assert types["bonus"] == ["int"]
        assert set(types["score_type"]) == {"int", "str"}

    def test_partial_standings_without_stats_preserve_saved_results(self):
        account = Account.objects.create(resource=self.resource, key="bob")
        saved = Statistics.objects.create(resource=self.resource, contest=self.contest, account=account, solving=100)
        self.contest.require_statistics_update()

        class Statistic(BaseModule):
            def get_standings(self, **kwargs):
                return {"keep_results": True, "result": {"alice": {"member": "alice", "place": 1}}}

        self.run_with_plugin(Statistic, with_stats=False, with_reparse=True)
        event_log = parse_statistic.EventLog.objects.get(name="parse_statistic", object_id=self.contest.pk)
        assert event_log.status == parse_statistic.EventStatus.WARNING
        assert "--no-stats" in event_log.error
        assert list(Statistics.objects.filter(contest=self.contest).values_list("pk", "solving")) == [(saved.pk, 100)]
        self.contest.refresh_from_db()
        assert self.contest.statistics_update_required

    def test_empty_adt_standings_preserve_pending_reparse(self):
        self.contest.key = "adt_easy_20261127_1"
        self.contest.statistics_update_required = True
        self.contest.save(update_fields=["key", "statistics_update_required"])
        parsed_time = self.contest.parsed_time

        def get_page(url):
            if url == self.contest.url:
                return ""
            if url.endswith("/results/"):
                return "var results = [];"
            raise FailOnGetResponse(HTTPError(url, 404, "Not Found", {}, None))

        with mock.patch.object(atcoder.Statistic, "_get", side_effect=get_page):
            self.run_with_plugin(atcoder.Statistic, with_reparse=True)
        event_log = parse_statistic.EventLog.objects.get(name="parse_statistic", object_id=self.contest.pk)
        assert event_log.status == parse_statistic.EventStatus.WARNING
        assert "No ADT results" in event_log.error
        self.contest.refresh_from_db()
        assert self.contest.statistics_update_required
        assert self.contest.parsed_time == parsed_time

    def test_yandex_no_results_retries_soon_after_finish(self):
        self.contest.url = "https://official.contest.yandex.ru/CYF/contest/76068/standings"
        self.contest.has_unlimited_statistics = True
        self.contest.parsed_time = None
        self.contest.save()
        now = self.contest.end_time + timedelta(minutes=10)
        empty = '<div class="msg msg_type_info">Нет результатов</div>'
        with (
            mock.patch.object(parse_statistic, "timezone_now", return_value=now),
            mock.patch.object(yandex, "request_get", return_value=empty),
        ):
            result = self.run_with_plugin(yandex.Statistic)
        self.contest.refresh_from_db()
        assert result.status == parse_statistic.EventStatus.COMPLETED
        assert self.contest.statistic_timing == now + timedelta(minutes=5)

    def test_yandex_no_results_preserves_standings_and_uses_unlimited_schedule(self):
        self.contest.url = "https://official.contest.yandex.ru/CYF/contest/76068/standings"
        self.contest.upsolving_url = "https://official.contest.yandex.ru/CYF/contest/76115/standings"
        self.contest.start_time -= timedelta(days=30)
        self.contest.end_time -= timedelta(days=30)
        self.contest.has_unlimited_statistics = True
        self.contest.statistics_update_required = True
        self.contest.parsed_time = None
        self.contest.save()
        empty = '<div class="msg msg_type_info"><span class="hr-icon"><svg></svg></span>Нет результатов</div>'
        with mock.patch.object(yandex, "request_get", return_value=empty):
            result = self.run_with_plugin(yandex.Statistic, with_reparse=True)
        self.contest.refresh_from_db()
        assert result.status == parse_statistic.EventStatus.COMPLETED
        assert not self.contest.statistics_update_required
        assert self.contest.statistic_timing == self.contest.parsed_time + timedelta(days=1)
        assert not Statistics.objects.filter(contest=self.contest).exists()

        account = Account.objects.create(resource=self.resource, key="alice")
        stat = Statistics.objects.create(
            resource=self.resource, contest=self.contest, account=account, place="1", solving=10
        )
        self.contest.info["problems"] = [{"short": "A"}]
        self.contest.save(update_fields=["info"])
        with mock.patch.object(yandex, "request_get", return_value='<div class="msg msg_type_info">No results</div>'):
            result = self.run_with_plugin(yandex.Statistic)
        assert result.status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        stat.refresh_from_db()
        assert (stat.place, stat.solving) == ("1", 10)
        assert self.contest.info["problems"] == [{"short": "A"}]

        now = timezone.now()
        with (
            mock.patch.object(parse_statistic, "timezone_now", return_value=now),
            mock.patch.object(yandex, "request_get", return_value='<div class="msg msg_type_info">Unavailable</div>'),
        ):
            result = self.run_with_plugin(yandex.Statistic)
        self.contest.refresh_from_db()
        assert result.status == parse_statistic.EventStatus.WARNING
        assert self.contest.statistic_timing == now + self.resource.module.delay_on_error

    def test_no_update_results_does_not_advance_cursors(self):
        class Statistic(hackerrank.Statistic):
            def get_standings(self, **kwargs):
                standings = {
                    "result": {"alice": {"member": "alice", "place": 1}},
                    "submissions_info": {"last_submission_id": 10},
                }
                self._standings_page_batch(3, 2, standings)
                return standings

        self.run_with_plugin(Statistic, no_update_results=True)

        self.contest.refresh_from_db()
        assert self.contest.submissions_info == {}
        assert "_pages_offset" not in self.contest.info
        assert not Statistics.objects.filter(contest=self.contest).exists()

        assert self.run_with_plugin(Statistic).status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        assert self.contest.info["_pages_offset"] == 3
        assert Statistics.objects.filter(contest=self.contest, account__key="alice").exists()

    def test_partial_profile_refresh_reschedules_only_unchanged_pending_accounts(self):
        accounts = self.resource.account_set
        Account.objects.bulk_create([Account(resource=self.resource, key=key) for key in "abcd"])
        before = timezone.now()
        original = accounts.get(key="c").updated
        later = before + timedelta(days=7)
        accounts.filter(key="a").update(updated=before - timedelta(days=1))

        class Plugin(BaseModule):
            @staticmethod
            def get_users_infos(**kwargs):
                yield {"info": {}}
                accounts.filter(key="b").update(updated=later)
                accounts.filter(key="c").update(key="renamed")

        with mock.patch.object(Resource, "plugin", SimpleNamespace(Statistic=Plugin)):
            call_command("parse_accounts_infos", resources=[self.resource.host], stdout=io.StringIO())

        times = dict(accounts.values_list("key", "updated"))
        assert times["a"] > later
        assert times["b"] == later
        assert times["renamed"] == original
        assert before + timedelta(days=1) < times["d"] < later

    def test_sentry_tags_follow_parser_errors_only(self):
        events = []
        logs = []

        def collect(event, hint):
            events.append(tag_parser_event(event, hint).get("tags", {}))

        class Statistic(BaseModule):
            status = 403

            def get_standings(self, **kwargs):
                raise FailOnGetResponse(HTTPError("https://example.org", self.status, "Error", {}, None))

            @staticmethod
            def get_users_infos(**kwargs):
                raise ValueError("missing account")

        client = sentry_sdk.Client(
            dsn="http://public@localhost/1",
            default_integrations=False,
            integrations=[LoggingIntegration(event_level=logging.ERROR)],
            before_send=collect,
            before_send_log=lambda log, hint: logs.append(log),
        )
        with sentry_sdk.isolation_scope() as scope:
            scope.set_client(client)
            with self.assertLogs("ranking.parse.statistic", level=logging.WARNING) as warnings:
                self.run_with_plugin(Statistic)
            assert [record.levelno for record in warnings.records] == [logging.WARNING]
            assert "HTTP 403" in warnings.output[0]
            Statistic.status = 500
            self.run_with_plugin(Statistic)
            with mock.patch.object(Resource, "plugin", SimpleNamespace(Statistic=Statistic)):
                call_command("parse_accounts_infos", resources=[self.resource.host], all=True, stdout=io.StringIO())
            sentry_sdk.capture_message("outside the parser")
        assert events == [
            {"command": "parse_statistic", "resource": self.resource.host, "http_status": "500"},
            {"command": "parse_accounts_infos", "resource": self.resource.host},
            {},
        ]
        standings, failed, accounts = logs
        assert f"resource={self.resource.host} contest_id={self.contest.pk} " in standings["body"]
        assert standings["attributes"]["http_status"] == 403
        assert standings["attributes"]["stage"] == "get_standings"
        assert standings["severity_text"] == "warn"
        assert failed["attributes"]["http_status"] == 500
        assert failed["severity_text"] == "error"
        assert "contest_id=" not in accounts["body"]
        assert accounts["attributes"]["resource"] == self.resource.host
        assert accounts["attributes"]["error_type"] == "ValueError"
        assert accounts["severity_text"] == "error"
        assert "missing account" not in accounts["body"]

    def test_completed_result_does_not_append_applied_name_override(self):
        self.contest.info["additions"] = {
            "Original Name": {"name": "Corrected Name"},
            "manual": {"member": "manual", "name": "Manual row", "place": 3, "solving": 0},
        }
        self.contest.save(update_fields=["info"])

        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                result = {
                    member: {"member": member, "name": "Original Name", "place": 1, "solving": 1}
                    for member in ("first", "second")
                }
                inner_self.complete_result(result)
                return {"result": result}

        result = self.run_with_plugin(Statistic)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        names = dict(Statistics.objects.filter(contest=self.contest).values_list("account__key", "addition__name"))
        assert names == {"first": "Corrected Name", "second": "Corrected Name", "manual": "Manual row"}

    def test_reparse_preserves_saved_elo_ratings_with_unchanged_standings(self):
        self.check_reparse_preserves_saved_elo_ratings()

    def test_reparse_preserves_saved_member_elo_ratings_and_fields(self):
        self.check_reparse_preserves_saved_elo_ratings(account_type="member")

    def test_reparse_restores_missing_elo_rating_additions(self):
        self.check_reparse_preserves_saved_elo_ratings(clear_rating_additions=True)

    def check_reparse_preserves_saved_elo_ratings(self, account_type=None, clear_rating_additions=False):
        Resource.objects.filter(pk=self.resource.pk).update(
            rating_prediction=test_calculate_rating_prediction.EloMmrRatingPredictionTest.rating_prediction(
                account_type=account_type
            )
        )
        places = {"first": 1, "second": 2}
        custom_field = "initial"

        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                result = {
                    member: {
                        "member": member,
                        "place": place,
                        "solving": 3 - place,
                        "custom_field": custom_field,
                        "info": {"is_member": account_type == "member"},
                    }
                    for member, place in places.items()
                }
                options = {"fixed_fields": ["solving"]}
                if account_type == "member":
                    result["user"] = {"member": "user", "place": 3, "solving": 0}
                    options = {"account_type_fields": {"member": options}}
                return {"result": result, "options": options}

        previous_hash = None
        previous_timing = None
        expected_ratings = None
        with mock.patch.object(Resource, "update_icon"):
            for parse_kwargs in ({}, {"with_stats": False, "without_calculate_rating_prediction": True}, {}):
                if clear_rating_additions and expected_ratings:
                    for statistic in Statistics.objects.filter(contest=self.contest):
                        for field in ELO_MMR_RATING_FIELDS:
                            statistic.addition.pop(field, None)
                        statistic.save(update_fields=["addition"])

                result = self.run_with_plugin(Statistic, without_calculate_problem_rating=True, **parse_kwargs)
                assert result.status == parse_statistic.EventStatus.COMPLETED
                self.contest.refresh_from_db()
                ratings = {}
                for statistic in Statistics.objects.filter(contest=self.contest).select_related("account"):
                    if statistic.account.key == "user":
                        assert not any(field in statistic.addition for field in ELO_MMR_RATING_FIELDS)
                        continue
                    ratings[statistic.account.key] = {
                        field: statistic.addition[field] for field in ELO_MMR_RATING_FIELDS
                    }
                    assert statistic.account.rating == statistic.addition["new_rating"]
                    assert statistic.addition["custom_field"] == custom_field
                if previous_hash is not None:
                    assert self.contest.rating_prediction_hash == previous_hash
                    assert self.contest.rating_prediction_timing == previous_timing
                    assert ratings == expected_ratings
                previous_hash = self.contest.rating_prediction_hash
                previous_timing = self.contest.rating_prediction_timing
                expected_ratings = ratings
                assert self.contest.is_rated is True
                assert set(ELO_MMR_RATING_FIELDS) <= set(self.contest.info["fields"])
                assert all(self.contest.info["fields_types"][field] == ["int"] for field in ELO_MMR_RATING_FIELDS)
                standings = self.contest.info["standings"]
                if account_type == "member":
                    standings = standings["account_type_fields"]["member"]
                assert set(ELO_MMR_RATING_FIELDS) <= set(standings["fixed_fields"])
                assert "solving" in standings["fixed_fields"]
                custom_field = "updated"

            places.update(first=2, second=1)
            result = self.run_with_plugin(Statistic, without_calculate_problem_rating=True)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        assert self.contest.rating_prediction_hash != previous_hash
        assert self.contest.rating_prediction_timing != previous_timing
        for statistic in Statistics.objects.filter(contest=self.contest).select_related("account"):
            if statistic.account.key == "user":
                continue
            assert statistic.addition["new_rating"] != expected_ratings[statistic.account.key]["new_rating"]
            assert statistic.account.rating == statistic.addition["new_rating"]

    def test_changed_parsed_time_rejects_fetched_standings(self):
        changed_parsed_time = timezone.now()

        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                Contest.objects.filter(pk=inner_self.contest.pk).update(parsed_time=changed_parsed_time)
                return {
                    "result": {
                        "tourist": {
                            "member": "tourist",
                            "place": 1,
                            "solving": 1,
                        }
                    }
                }

        result = self.run_with_plugin(Statistic)

        assert result.status == parse_statistic.EventStatus.WARNING
        event_log = parse_statistic.EventLog.objects.get(name="parse_statistic", object_id=self.contest.pk)
        assert "parsed_time changed" in event_log.error
        self.contest.refresh_from_db()
        assert self.contest.parsed_time == changed_parsed_time
        assert not Statistics.objects.filter(contest=self.contest).exists()

    def test_concurrent_contest_change_is_not_overwritten_after_fetch(self):
        changed_title = "Changed while standings were fetched"

        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                Contest.objects.filter(pk=inner_self.contest.pk).update(title=changed_title)
                return {
                    "result": {
                        "tourist": {
                            "member": "tourist",
                            "place": 1,
                            "solving": 1,
                        }
                    }
                }

        result = self.run_with_plugin(Statistic)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        self.contest.refresh_from_db()
        assert self.contest.title == changed_title
        assert Statistics.objects.filter(contest=self.contest).exists()

    def test_no_update_results_keeps_live_root_cancelled(self):
        live_event_log = parse_statistic.EventLog.objects.create(
            name="parse_statistic",
            related=self.contest,
            status=parse_statistic.EventStatus.IN_PROGRESS,
            is_live_stream=True,
        )

        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                return {"result": {}}

        result = self.run_with_plugin(
            Statistic,
            live_event_log=live_event_log,
            no_update_results=True,
        )

        assert result.status == parse_statistic.EventStatus.CANCELLED
        assert result.message == "no_update_results"
        live_event_log.refresh_from_db()
        assert live_event_log.status == parse_statistic.EventStatus.CANCELLED
        assert live_event_log.message == "no_update_results"


class StandingsLockTest(StandingsFixture, TransactionTestCase):
    def prepare_wait_rating(self, divisions):
        self.resource.info = {"statistics": {"wait_rating": {"days": 2}}}
        self.resource.save(update_fields=["info"])
        rows = {key: {"member": key, "division": division, "solving": 1} for key, division in divisions.items()}
        self.parse_rows(rows)
        scheduled = timezone.now() + timedelta(days=1)
        self.resource.account_set.update(updated=scheduled)
        return rows, scheduled

    def test_wait_rating_checks_each_division_only_after_commit(self):
        rows, scheduled = self.prepare_wait_rating({"a": 1, "b": 2, "c": 3, "d": 3})
        probes = []

        def get_users_infos(users, resource, accounts):
            probes.append((users[0], connection.in_atomic_block))
            if users == ["a"]:
                raise TimeoutError
            if users == ["b"]:
                yield {"contest_addition_update": {"other": {}}}
            else:
                history = {self.contest.start_time: {}}
                yield {"contest_addition_update_params": {"by": ["start_time"], "update": history}}

        before = timezone.now()
        with mock.patch.object(BaseModule, "get_users_infos", side_effect=get_users_infos):
            with transaction.atomic():
                self.parse_rows(rows)
                transaction.set_rollback(True)
            with transaction.atomic():
                self.parse_rows(rows)
                assert not probes
        assert probes == [("a", False), ("b", False), ("c", False)]
        times = dict(self.resource.account_set.values_list("key", "updated"))
        assert times["a"] == times["b"] == scheduled
        assert times["c"] == times["d"]
        assert before <= times["c"] - timedelta(minutes=10) <= timezone.now()

    def test_wait_rating_preserves_concurrent_rescheduling_and_renames(self):
        rows, scheduled = self.prepare_wait_rating(dict.fromkeys("abcd", 1))
        earlier = timezone.now()
        later = scheduled + timedelta(days=1)

        def get_users_infos(users, resource, accounts):
            resource.account_set.filter(key="a").update(updated=earlier)
            resource.account_set.filter(key="b").update(updated=later)
            resource.account_set.filter(key="c").update(key="renamed")
            yield {"contest_addition_update": {self.contest.key: {}}}

        with mock.patch.object(BaseModule, "get_users_infos", side_effect=get_users_infos):
            self.parse_rows(rows)
        times = dict(self.resource.account_set.values_list("key", "updated"))
        assert times["a"] == earlier
        assert times["b"] == later
        assert times["renamed"] == scheduled
        assert earlier < times["d"] < scheduled

    def test_empty_account_cleanup_rechecks_after_waiting_for_standings(self):
        from scripts.remove_empty_accounts import run

        def cleanup(pid, script):
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pid.put(cursor.fetchone()[0])
                if script:
                    run(host=self.resource.host)
                else:
                    call_command(
                        "set_resources_accounts",
                        resources=[self.resource.host],
                        remove_empty=True,
                        stdout=io.StringIO(),
                    )
            finally:
                connections.close_all()

        self.resource.has_statistic_place = False
        self.resource.save(update_fields=["has_statistic_place"])
        for script in (False, True):
            pid = Queue()
            account = self.resource.account_set.create(key=f"competing-{script}")
            empty = self.resource.account_set.create(key=f"empty-{script}")
            with ThreadPoolExecutor(max_workers=1) as pool:
                with transaction.atomic(), connection.cursor() as cursor:
                    Resource.objects.select_for_update(no_key=True).get(pk=self.resource.pk)
                    worker = pool.submit(cleanup, pid, script)
                    self.wait_for_blocked_backend(cursor, pid)
                    Account.objects.select_for_update(nowait=True).get(pk=account.pk)
                    Statistics.objects.create(account=account, contest=self.contest, resource=self.resource, solving=1)
                worker.result(timeout=5)
            assert self.contest.statistics_set.filter(account=account).exists()
            assert not Account.objects.filter(pk=empty.pk).exists()

    def other_contest(self, offset=timedelta()):
        other = copy.copy(self.contest)
        other.pk = None
        other.key = "other"
        other.start_time += offset
        other.end_time += offset
        other.save()
        return other

    def parse_on_connection(self, pid, rows, contest=None):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid.put(cursor.fetchone()[0])
            self.parse_rows(rows, contest=contest)
        finally:
            connections.close_all()

    def wait_for_blocked_backend(self, cursor, pid):
        backend = pid.get(timeout=5)
        start = monotonic()
        while True:
            cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [backend])
            if cursor.fetchone()[0]:
                return
            assert monotonic() - start < 5
            sleep(0.01)

    def update_profiles(self, pid, **kwargs):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid.put(cursor.fetchone()[0])
            call_command("parse_accounts_infos", resources=[self.resource.host], stdout=io.StringIO(), **kwargs)
        finally:
            connections.close_all()

    def test_profile_response_waiting_on_standings_keeps_the_new_rating(self):
        account = self.resource.account_set.create(key="a", deleted=False, info={"rating": 1500})
        rows = {"a": {"member": "a", "new_rating": 1650, "solving": 1}}
        pid = Queue()

        class Plugin(BaseModule):
            @staticmethod
            def get_users_infos(users, **kwargs):
                assert users == ["a"]
                yield {
                    "info": {"rating": 1500, "name": "Alice"},
                    "contest_addition_update_params": {
                        "update": {"older": {"new_rating": 1500}},
                        "clear_rating_change": True,
                    },
                }

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                self.parse_rows(rows)
                with mock.patch.object(Resource, "plugin", new=SimpleNamespace(Statistic=Plugin)):
                    worker = pool.submit(self.update_profiles, pid, query=["a"])
                    self.wait_for_blocked_backend(cursor, pid)
            worker.result(timeout=5)

        for replay in (False, True):
            if replay:
                self.parse_rows(rows)
            account.refresh_from_db()
            assert (account.name, account.n_contests, account.solving) == ("Alice", 1, 1)
            assert account.info["rating"] == account.rating == 1650
            assert (account.rating50, account.rating_update_time) == (33, self.contest.end_time)
            assert account.statistics_set.get().addition["new_rating"] == 1650
            assert account.updated <= timezone.now()

        # A later profile fetched without an overlapping rating update still applies.
        with mock.patch.object(Resource, "plugin", new=SimpleNamespace(Statistic=Plugin)):
            call_command("parse_accounts_infos", resources=[self.resource.host], query=["a"], stdout=io.StringIO())
        account.refresh_from_db()
        assert account.info["rating"] == account.rating == 1500
        assert "new_rating" not in account.statistics_set.get().addition

    def create_contest_on_another_resource(self):
        source_resource = Resource(host="linked-parser.example", enable=True)
        Resource.objects.bulk_create([source_resource])
        source_contest = self.other_contest()
        source_contest.resource = source_resource
        source_contest.save(update_fields=["resource"])
        module = copy.copy(self.resource.module)
        module.pk = None
        module.resource = source_resource
        module.save()
        return source_contest

    def test_delete_waits_for_related_resource_before_locking_accounts(self):
        source_contest = self.create_contest_on_another_resource()
        source_resource = source_contest.resource
        source = source_resource.account_set.create(key="source")
        related = self.resource.account_set.create(key="related", related=source)
        duplicate = source_resource.account_set.create(key="duplicate", duplicate=related)
        rows = {"source": {"member": "source", "action": "delete"}}
        pid = Queue()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                Account.lock_resource(self.resource.pk)
                worker = pool.submit(self.parse_on_connection, pid, rows, source_contest)
                self.wait_for_blocked_backend(cursor, pid)
                # The earlier resource must be acquired before the source and its accounts.
                Resource.objects.select_for_update(no_key=True, nowait=True).get(pk=source_resource.pk)
                Account.objects.select_for_update(no_key=True, nowait=True).get(pk=related.pk)
                self.parse_rows({"related": {"member": "related", "solving": 2}})
                assert self.contest.statistics_set.get().solving == 2
            worker.result(timeout=5)

        assert not Account.objects.filter(pk__in=[source.pk, related.pk, duplicate.pk]).exists()
        assert not self.contest.statistics_set.exists()
        for resource in (self.resource, source_resource):
            resource.refresh_from_db()
            assert resource.n_accounts == 0

    def test_profile_edit_after_preload_wins_without_losing_the_standings_delta(self):
        self.parse_rows({"a": {"member": "a", "solving": 1}})
        later = timezone.now()
        save_batch = parse_statistic.save_standings_batch

        def edit_profile():
            try:
                self.resource.account_set.filter(key="a").update(
                    info={"rating": 1725, "country": "FR"},
                    rating=1725,
                    rating50=34,
                    rating_update_time=later,
                    last_activity=later,
                    last_rating_activity=later,
                )
            finally:
                connections.close_all()

        def after_preload(*args):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(edit_profile).result(timeout=5)
            save_batch(*args)

        with mock.patch.object(parse_statistic, "save_standings_batch", side_effect=after_preload) as save:
            self.parse_rows({"a": {"member": "a", "solving": 5, "new_rating": 1420}})
        save.assert_called_once()
        stat = self.contest.statistics_set.select_related("account").get()
        account = stat.account
        assert stat.addition["new_rating"] == 1420
        assert account.solving == 5
        assert account.info == {"rating": 1725, "country": "FR"}
        assert (account.rating, account.rating50, account.rating_update_time) == (1725, 34, later)
        assert account.last_activity == account.last_rating_activity == later
        self.resource.refresh_from_db()
        assert self.resource.rating_update_time is None

        # A profile supplied by the same old contest must respect the same cutoff.
        self.parse_rows({"a": {"member": "a", "solving": 5, "new_rating": 1420, "info": {"rating": 1400, "x": 1}}})
        account.refresh_from_db()
        assert account.info == {"rating": 1725, "country": "FR", "x": 1}
        assert (account.rating, account.rating50, account.rating_update_time) == (1725, 34, later)
        self.resource.refresh_from_db()
        assert self.resource.rating_update_time is None

    @mock.patch.object(parse_statistic, "STATISTICS_BATCH_SIZE", 1)
    def test_rated_parses_wait_for_the_resource_before_locking_a_second_contest(self):
        second = self.other_contest(offset=timedelta(minutes=5))
        rows = {key: {"member": key, "solving": 1} for key in "ab"}
        self.parse_rows(rows)
        self.parse_rows(rows, contest=second)
        pid = Queue()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                self.parse_rows({key: {"member": key, "solving": 2, "new_rating": 1500} for key in "ab"})
                rows = {key: {"member": key, "solving": 3, "new_rating": -75} for key in "ba"}
                worker = pool.submit(self.parse_on_connection, pid, rows, second)
                self.wait_for_blocked_backend(cursor, pid)
                Contest.objects.select_for_update(nowait=True).get(pk=second.pk)
            worker.result(timeout=5)
        for account in self.resource.account_set.all():
            assert (account.n_contests, account.solving, account.rating, account.rating50) == (2, 5, -75, -1)
            assert account.last_activity == account.last_rating_activity == second.start_time
        self.resource.refresh_from_db()
        assert self.resource.rating_update_time is not None


class CompleteResultAdditionsTest(TestCase):
    def setUp(self):
        ParseStatisticConcurrencyTest.setUp(self)
        Resource.objects.filter(pk=self.resource.pk).update(host="icpc.global", has_standings_renamed_account=True)
        self.resource.refresh_from_db()
        self.contest.key = "1998"
        self.rows = {}
        self.additions = {}
        for index, name in enumerate(("First University", "Second University"), start=1):
            source = f"{name} 1997-1998"
            self.rows[source] = {
                "member": source,
                "name": name,
                "place": index,
                "solving": 3 - index,
                "problems": {"A": {"result": "+", "time": "10:00"}},
                "_members": [{"name": f"Student {index}"}],
            }
            self.additions[source] = {
                "member": f"university:{name}",
                "name": name,
                "country": "US",
                "info": {"is_university": True},
                "__update_only": True,
            }
        self.extra_standings = {}
        self.save_additions()

    def save_additions(self, complete=True):
        self.contest.info.update(additions=copy.deepcopy(self.additions), additions_complete=complete)
        self.contest.save(update_fields=["key", "info"])

    def parse(self, **kwargs):
        standings = {"result": copy.deepcopy(self.rows), **copy.deepcopy(self.extra_standings)}

        class Statistic(BaseModule):
            def get_standings(self, **kwargs):
                return standings

        with mock.patch.object(Resource, "update_icon"):
            return ParseStatisticConcurrencyTest.run_with_plugin(
                self,
                Statistic,
                without_calculate_problem_rating=True,
                without_set_coder_problems=True,
                **kwargs,
            )

    def snapshot(self):
        return {
            "accounts": list(
                Account.objects
                .filter(resource=self.resource)
                .order_by("pk")
                .values("pk", "key", "name", "country", "info", "account_type", "n_contests", "n_places", "n_writers")
            ),
            "statistics": list(
                Statistics.objects
                .filter(contest=self.contest)
                .order_by("pk")
                .values("pk", "account_id", "place", "place_as_int", "solving", "addition")
            ),
            "contest": Contest.objects.filter(pk=self.contest.pk).values("title", "info", "parsed_time").get(),
            "writers": list(self.contest.writers.order_by("pk").values_list("pk", flat=True)),
        }

    def assert_rejected(self, message):
        before = self.snapshot()
        self.extra_standings["title"] = "Must be rolled back"
        result = self.parse()
        assert result.status == parse_statistic.EventStatus.WARNING
        log = parse_statistic.EventLog.objects.filter(object_id=self.contest.pk, name="parse_statistic").latest("pk")
        assert message in log.error, log.error
        assert self.snapshot() == before

    def test_complete_additions_preserve_migrated_statistics_on_two_updates(self):
        additions = self.additions
        self.additions = {}
        self.save_additions(complete=False)
        assert self.parse().status == parse_statistic.EventStatus.COMPLETED
        original_ids = set(Statistics.objects.filter(contest=self.contest).values_list("pk", flat=True))
        self.additions = additions
        for source, addition in additions.items():
            account = Account.objects.create(
                resource=self.resource,
                key=addition["member"],
                name=addition["name"],
                country=addition["country"],
                info=addition["info"],
            )
            rename_account(Account.objects.get(resource=self.resource, key=source), account)
        self.contest.refresh_from_db()
        self.save_additions()

        previous = None
        for _ in range(2):
            assert self.parse().status == parse_statistic.EventStatus.COMPLETED
            statistics = list(Statistics.objects.filter(contest=self.contest).select_related("account"))
            assert {s.pk for s in statistics} == original_ids
            for statistic in statistics:
                account = statistic.account
                assert account.account_type == AccountType.UNIVERSITY
                source = statistic.addition["_old_key"]
                assert account.key == additions[source]["member"]
                assert statistic.addition["_members"] == self.rows[source]["_members"]
                assert statistic.addition["problems"]["A"]["result"] == "+"
                assert statistic.addition["country"] == "US"
                assert account.n_contests == 1
            current = self.snapshot()
            current.pop("contest")
            if previous is not None:
                assert current == previous
            previous = current
        assert Account.objects.filter(resource=self.resource).count() == 2

    def test_unknown_key_cannot_match_by_name_or_redirect(self):
        source = next(iter(self.rows))
        row = self.rows.pop(source)
        row.update(member="unknown", name=source)
        self.rows["unknown"] = row
        AccountRenaming.objects.create(resource=self.resource, old_key="unknown", new_key=source)
        self.assert_rejected("new keys=['unknown']")

    def test_missing_source_cannot_be_synthesized_from_additions(self):
        self.rows.pop(next(iter(self.rows)))
        self.assert_rejected("missing keys=")

    def test_empty_source_cannot_remove_existing_statistics(self):
        assert self.parse().status == parse_statistic.EventStatus.COMPLETED
        self.rows.clear()
        self.assert_rejected("missing keys=")

    def test_source_member_must_match_outer_key(self):
        next(iter(self.rows.values()))["member"] = "different member"
        self.assert_rejected("Source member differs from result key")

    def test_duplicate_targets_are_rejected_before_rekeying(self):
        first, second = self.additions.values()
        second["member"] = first["member"]
        self.save_additions()
        self.assert_rejected("Duplicate target member")

    def test_later_redirect_cannot_replace_a_target(self):
        first, second = self.additions.values()
        AccountRenaming.objects.create(resource=self.resource, old_key=first["member"], new_key=second["member"])
        self.assert_rejected("Result keys changed")

    def test_later_overrides_cannot_replace_declared_fields(self):
        for field, value in (
            ("member", "university:Unknown"),
            ("member", next(iter(self.additions.values()))["member"]),
            ("name", "Changed name"),
            ("country", "CA"),
            ("info", {"is_university": False}),
        ):
            with self.subTest(field=field, value=value):
                self.contest.info["parse"] = {"addition": {field: value}}
                self.contest.save(update_fields=["info"])
                self.assert_rejected(f"field={field}")

    def test_later_modifiers_cannot_change_declared_targets(self):
        self.contest.info["standings"] = {"modifiers": [{"field": "member", "regex": r"^(?P<value>.*) University$"}]}
        self.contest.save(update_fields=["info"])
        self.assert_rejected("field=member")

    def test_standings_filters_cannot_hide_missing_rows(self):
        for regex in ("First", "No matching teams"):
            with self.subTest(regex=regex):
                self.contest.info["standings"] = {"filters": [{"field": "name", "regex": regex}]}
                self.contest.save(update_fields=["info"])
                self.assert_rejected("Result keys changed")

    def test_actions_cannot_delete_approved_accounts_or_contest(self):
        self.extra_standings["action"] = "delete"
        self.assert_rejected("Standings action conflicts")
        self.extra_standings.pop("action")
        self.contest.info["parse"] = {"addition": {"action": "delete"}}
        self.contest.save(update_fields=["info"])
        self.assert_rejected("Account action conflicts")

    def test_incomplete_configuration_does_not_enable_an_empty_allowlist(self):
        self.additions.clear()
        self.save_additions()
        self.assert_rejected("requires nonempty additions")

    def test_flag_works_on_another_resource(self):
        Resource.objects.filter(pk=self.resource.pk).update(host="another-resource.example")
        assert self.parse().status == parse_statistic.EventStatus.COMPLETED
        self.rows["other"] = {"member": "other", "place": 3, "solving": 0}
        self.assert_rejected("new keys=['other']")

    def test_another_resource_without_flag_keeps_existing_behavior(self):
        Resource.objects.filter(pk=self.resource.pk).update(host="another-resource.example")
        self.save_additions(complete=False)
        self.rows["other"] = {"member": "other", "place": 3, "solving": 0}
        assert self.parse().status == parse_statistic.EventStatus.COMPLETED
        assert Statistics.objects.filter(contest=self.contest, account__key="other").exists()

    def test_writers_are_updated_when_results_update_is_disabled(self):
        self.extra_standings["writers"] = ["author"]

        self.parse(no_update_results=True)

        assert list(self.contest.writers.values_list("key", flat=True)) == ["author"]
        assert not Statistics.objects.filter(contest=self.contest).exists()

    def test_writer_updates_are_rolled_back_on_later_addition_conflict(self):
        self.extra_standings["writers"] = ["author"]
        self.contest.info["parse"] = {"addition": {"country": "CA"}}
        self.contest.save(update_fields=["info"])

        with mock.patch.object(
            parse_statistic, "update_writers", wraps=parse_statistic.update_writers
        ) as update_writers:
            self.assert_rejected("field=country")

        update_writers.assert_called_once()

    def test_unflagged_finals_and_regionals_keep_existing_behavior(self):
        for key in ("1985", "1999", "2025", "1998 regional"):
            with self.subTest(key=key):
                self.contest.refresh_from_db()
                self.contest.key = key
                self.save_additions(complete=False)
                self.rows["other"] = {"member": "other", "place": 3, "solving": 0}
                assert self.parse().status == parse_statistic.EventStatus.COMPLETED
                assert Statistics.objects.filter(contest=self.contest, account__key="other").exists()

    def test_celebrity_remains_user_without_place_after_two_updates(self):
        for year, name in (("1988", "Celebrity Team"), ("1989", "Celebrity")):
            with self.subTest(year=year):
                source = f"{name} {int(year) - 1}-{year}"
                self.contest.refresh_from_db()
                self.contest.key = year
                self.rows[source] = {"member": source, "name": name, "place": 0, "solving": 10}
                self.additions[source] = {"member": source, "name": name, "place": None, "__update_only": True}
                self.save_additions()
                for _ in range(2):
                    assert self.parse().status == parse_statistic.EventStatus.COMPLETED
                    statistics = self.contest.statistics_set.order_by(*self.contest.get_statistics_order())
                    celebrity = statistics.get(account__key=source)
                    assert celebrity.place is None
                    assert celebrity.place_as_int is None
                    assert celebrity.account.account_type == AccountType.USER
                    assert not celebrity.account.info.get("is_university")
                    assert not celebrity.account.n_places
                    assert list(statistics.values_list("account__key", flat=True))[-1] == source
                response = self.client.get(f"/standings/{self.contest.pk}/", follow=True)
                assert response.status_code == 200
                assert list(response.context["statistics"])[-1].account.key == source
                self.contest.info["parse"] = {"addition": {"place": 0}}
                self.contest.save(update_fields=["info"])
                self.assert_rejected("field=place")
                self.contest.info.pop("parse")
                self.contest.save(update_fields=["info"])
                self.rows.pop(source)
                self.additions.pop(source)


CUSTOM_MESSAGES = [{"type": "league_change", "message": "{account} moved to `Bronze` league. {contest}"}]


class CustomSubscriptionMessagesParseTest(TestCase):
    def setUp(self):
        ParseStatisticConcurrencyTest.setUp(self)
        self.coder = Coder.objects.create(username="subscriber")
        self.account = Account.objects.create(resource=self.resource, key="player")

    def subscribe(self, method="telegram:100", **fields):
        subscription = Subscription.objects.create(coder=self.coder, method=method, **fields)
        return subscription

    def parse(self, parse_kwargs=None, **row):
        rows = {"player": {"member": "player", "place": 1, "solving": 10, **row}}

        class Statistic(BaseModule):
            def get_standings(inner_self, **kwargs):
                return {"result": copy.deepcopy(rows)}

        return ParseStatisticConcurrencyTest.run_with_plugin(
            self, Statistic, **{"without_subscriptions": False, **(parse_kwargs or {})}
        )

    def sent_messages(self):
        return list(Task.objects.filter(message__isnull=False).values_list("message", flat=True))

    def test_row_without_custom_messages_does_not_send_anything(self):
        self.subscribe().accounts.add(self.account)

        self.parse()

        assert self.sent_messages() == []

    def test_skip_subscription_row_does_not_send_anything(self):
        self.subscribe().accounts.add(self.account)

        self.parse(_subscription_messages=CUSTOM_MESSAGES, _skip_subscription=True)

        assert self.sent_messages() == []

    def test_parse_without_statistics_does_not_send_custom_messages(self):
        self.subscribe().accounts.add(self.account)
        Statistics.objects.create(resource=self.resource, contest=self.contest, account=self.account)

        result = self.parse(parse_kwargs={"with_stats": False}, _subscription_messages=CUSTOM_MESSAGES)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        assert self.sent_messages() == []

    def test_archive_reparse_does_not_send_custom_messages(self):
        self.subscribe().accounts.add(self.account)
        old_time = timezone.now() - timedelta(days=60)
        Contest.objects.filter(pk=self.contest.pk).update(
            created=old_time, start_time=old_time, end_time=old_time + timedelta(hours=1)
        )

        result = self.parse(_subscription_messages=CUSTOM_MESSAGES)

        assert result.status == parse_statistic.EventStatus.COMPLETED
        assert self.sent_messages() == []

    def test_recipient_matched_twice_gets_single_message(self):
        self.subscribe().accounts.add(self.account)
        self.subscribe(top_n=10)

        self.parse(_subscription_messages=CUSTOM_MESSAGES)

        assert len(self.sent_messages()) == 1

    def test_top_n_subscriber_receives_message(self):
        other_coder = Coder.objects.create(username="top-watcher")
        Subscription.objects.create(coder=other_coder, method="telegram:200", top_n=10)

        self.parse(_subscription_messages=CUSTOM_MESSAGES)

        assert len(self.sent_messages()) == 1

    def test_message_is_sent_with_rendered_links(self):
        self.subscribe().accounts.add(self.account)

        self.parse(_subscription_messages=CUSTOM_MESSAGES)

        statistic = Statistics.objects.get(contest=self.contest, account=self.account)
        (message,) = self.sent_messages()
        assert f"/standings/{self.contest.pk}/?find_me={statistic.pk}" in message
        assert "moved to `Bronze` league." in message
        assert md_url_text(self.contest.title) in message
        assert "{" not in message
        assert "}" not in message

    def test_subscription_excluded_by_base_filter_does_not_compose_message(self):
        subscription = self.subscribe(exclude_contest=self.contest)
        subscription.accounts.add(self.account)

        target = "ranking.management.commands.parse_statistic.compose_message_by_custom_messages"
        with mock.patch(target) as compose:
            self.parse(_subscription_messages=CUSTOM_MESSAGES)

        compose.assert_not_called()
        assert self.sent_messages() == []

    def test_message_of_previous_parse_is_not_carried_over(self):
        self.subscribe().accounts.add(self.account)

        self.parse(_subscription_messages=CUSTOM_MESSAGES)
        assert len(self.sent_messages()) == 1

        self.parse()

        statistic = Statistics.objects.get(contest=self.contest, account=self.account)
        assert "_subscription_messages" not in statistic.addition
        assert len(self.sent_messages()) == 1

    def test_custom_messages_are_stored_as_a_special_addition_field(self):
        self.subscribe().accounts.add(self.account)

        self.parse(_subscription_messages=CUSTOM_MESSAGES)

        statistic = Statistics.objects.get(contest=self.contest, account=self.account)
        assert statistic.addition["_subscription_messages"] == CUSTOM_MESSAGES
        assert Statistics.is_special_addition_field("_subscription_messages")
