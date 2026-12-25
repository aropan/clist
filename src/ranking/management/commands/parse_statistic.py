#!/usr/bin/env python
# The row helpers in both result loops are called before the next iteration;
# no closure escapes its loop, so their captured row values cannot change.
# ruff: file-ignore[function-uses-loop-variable]

import copy
import logging
import operator
import os
import re
import sys
import threading
import traceback
from collections import Counter, OrderedDict, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache, partial
from html import unescape
from itertools import batched
from math import isclose
from random import shuffle
from time import monotonic

import arrow
import django_rq
import sentry_sdk
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, F, Max, OuterRef, Prefetch, Q
from django.utils.timezone import now as timezone_now
from django_print_sql import print_sql_decorator
from rq import get_current_job

from clist.models import Contest, Problem, Resource
from clist.templatetags.extras import (
    as_number,
    canonize,
    get_item,
    get_number_from_str,
    get_problem_key,
    get_problem_short,
    get_result_score,
    get_statistic_stats,
    is_hidden,
    is_scoring_result,
    is_solved,
    normalize_field,
    time_in_seconds,
    time_in_seconds_format,
)
from clist.utils import create_contest_problem_discussions, update_problems, update_writers
from logify.live import LiveLogSession, tqdm
from logify.models import EventLog, EventStatus
from logify.rq import fail_live_event_logs, interrupt_live_event_logs, interrupt_stale_event_logs
from notification.models import NotificationMessage, Subscription
from notification.utils import (
    compose_message_by_custom_messages,
    compose_message_by_problems,
    compose_message_by_submissions,
    send_messages,
)
from pyclist.decorators import analyze_db_queries
from pyclist.sentry import log_operation, parser_http_status
from ranking.management.commands.calculate_rating_prediction import (
    ELO_MMR_ALGORITHM,
    ELO_MMR_RATING_FIELDS,
    ELO_MMR_STATE_FIELD,
)
from ranking.management.commands.parse_accounts_infos import rename_account
from ranking.management.modules.common import LOG, REQ, UNCHANGED, available_result_key
from ranking.management.modules.excepts import (
    ExceptionParseStandings,
    FailOnGetResponse,
    InitModuleException,
    ProxyLimitReached,
)
from ranking.models import Account, AccountRenaming, Module, Stage, Statistics, StatisticsLog, collect_standings_changes
from ranking.standings import (
    StandingWrite,
    delete_accounts,
    lock_account_resources,
    locked_results,
    needs_account_save,
    prepare_statistic_update,
    refresh_standings_account,
    reset_standings_places,
    save_standings_awards,
    save_standings_batch,
    save_standings_rating,
)
from ranking.utils import account_update_contest_additions, clear_problems_fields, update_stage
from ranking.views import update_standings_socket
from submissions.models import Language, Submission, Testing, Verdict
from true_coders.models import Coder
from utils.attrdict import AttrDict
from utils.countrier import Countrier
from utils.logger import suppress_db_logging_context
from utils.mathutils import min_with_none
from utils.rq import get_resource_job_id, is_job_active
from utils.timetools import parse_datetime
from utils.tools import sum_data, sum_lists
from utils.traceback_with_vars import colored_format_exc

EPS = 1e-9
LONG_OPERATION_WARNING_SECONDS = 30 * 60
STATISTICS_BATCH_SIZE = 1000
SAFE_STANDINGS_ACTIONS = frozenset(("delete", "getRatingChanges", "skip"))


class ContestUpdatedDuringFetch(Exception):
    pass


@dataclass
class ParseStatisticResult:
    count: int = 0
    total: int = 0
    status: EventStatus = EventStatus.COMPLETED
    message: str | None = None


@contextmanager
def log_long_operation(logger, operation, warning_seconds=LONG_OPERATION_WARNING_SECONDS, **context):
    context_string = ", ".join(f"{key}={value}" for key, value in context.items())
    caller_thread_id = threading.get_ident()
    started = monotonic()

    def log_warning():
        log_operation(
            "Slow standings stage",
            status=EventStatus.WARNING,
            stage=operation.lower().replace(" ", "_"),
            elapsed_ms=round((monotonic() - started) * 1000),
            **context,
        )
        frame = sys._current_frames().get(caller_thread_id)
        stack = "".join(traceback.format_stack(frame)) if frame is not None else "unavailable"
        logger.warning(
            f"{operation} is still running after {warning_seconds} seconds: {context_string}\n"
            f"Caller thread stack:\n{stack}",
        )

    timer = threading.Timer(warning_seconds, log_warning)
    timer.daemon = True
    timer.start()
    logger.info(f"{operation} started: {context_string}")
    completed = False
    try:
        yield
        completed = True
    finally:
        timer.cancel()
        if completed:
            elapsed = monotonic() - started
            logger.info(
                f"{operation} finished in {elapsed:.3f} seconds: {context_string}",
            )


def get_standings_log_summary(standings):
    if not isinstance(standings, dict):
        return "rows=unknown, problems=unknown, fields=unknown"

    def collection_size(field):
        value = standings.get(field)
        if value is None:
            return 0
        return len(value) if isinstance(value, (dict, list, set, tuple)) else "unknown"

    summary = [
        f"rows={collection_size('result')}",
        f"problems={collection_size('problems')}",
        f"fields={len(standings)}",
    ]

    parsed_percentage = standings.get("parsed_percentage")
    if isinstance(parsed_percentage, (int, float)) and not isinstance(parsed_percentage, bool):
        summary.append(f"parsed={parsed_percentage:.2f}%")

    action = standings.get("action")
    if isinstance(action, tuple):
        action = action[0] if action else None
    if action is not None:
        safe_action = action if isinstance(action, str) and action in SAFE_STANDINGS_ACTIONS else "other"
        summary.append(f"action={safe_action}")

    return ", ".join(summary)


def canonize_name(name):
    while True:
        v = unescape(name)
        if v == name:
            break
        name = v
    if len(name) > 1024:
        name = name[:1020] + "..."
    return name


@contextmanager
def locked_standings(logger, resource, contest, parsed_time, include_related):
    """Match the lock order of rating replay and reject a stale fetch before any writes."""
    started = monotonic()
    logger.info(f"Standings lock waiting: resource_id={resource.pk}, contest_id={contest.pk}")
    resources = lock_account_resources(resource.pk, include_related=include_related)
    contest = Contest.objects.select_for_update().get(pk=contest.pk)
    logger.info(
        f"Standings locks acquired in {monotonic() - started:.3f} seconds: "
        f"resource_id={resource.pk}, contest_id={contest.pk}"
    )
    if contest.parsed_time != parsed_time:
        raise ContestUpdatedDuringFetch(
            f"Contest {contest.pk} was parsed by another process while standings were fetched "
            f"(parsed_time changed from {parsed_time} to {contest.parsed_time})"
        )
    with collect_standings_changes(resources) as rating_updates:
        yield contest, resources, rating_updates


class StandingsSnapshot:
    """Compare the rows sent to the plugin with a fresh read under the resource lock."""

    def __init__(self, statistics, with_stats, counters):
        self.rows = statistics.values_list("pk", "account__key", "addition", "place", "solving", "skip_in_stats")
        self.additions = {}
        self.details = {}
        self.history = {}
        self.history_ratings = {}
        self.removed_ratings = {}
        self.changed_problems = {}
        self.pending = set()
        for pk, member, addition, place, score, skip in self.rows.iterator():
            if addition and addition.get("_skip_on_update"):
                self.history[pk] = member
                counters["skip_on_update"] += 1
                continue
            self.pending.add(pk)
            if with_stats:
                self.additions[member] = addition or {}
                self.details[member] = {"pk": pk, "place": place, "score": score, "_no_update_n_contests": skip}

    def plugin_statistics(self):
        # A plugin may copy old problems verbatim. Only fresh flags are declarations.
        rows = copy.deepcopy(self.additions)
        for row in list(rows.values()):
            clear_problems_fields(row.get("problems"))
            if old_key := row.get("_old_key"):
                rows[old_key] = row
        return rows

    def refresh(self, contest, keep_ratings, protect_archive):
        # A targeted parse or an update to rating history need not advance parsed_time.
        rated = set()
        count = 0
        for pk, member, addition, place, score, skip in self.rows.iterator():
            count += 1
            addition = addition or {}
            history = addition.get("_skip_on_update")
            if history and self.history.get(pk) == member:
                if keep_ratings:
                    self.history_ratings[member] = addition
                continue
            if history or self.details.get(member, {}).get("pk") != pk:
                raise ContestUpdatedDuringFetch(
                    f"Contest {contest.pk} result {pk} changed identity during standings fetch"
                )
            previous = self.additions[member]
            if previous.get("problems") != addition.get("problems"):
                self.changed_problems[pk] = previous.get("problems", {})
            if keep_ratings:
                for field in Resource.ALL_RATING_FIELDS:
                    if field in previous and field not in addition:
                        self.removed_ratings.setdefault(pk, {})[field] = previous[field]
                # A rating received mid-fetch must not bypass the archive deletion guard.
                saved = previous if protect_archive else addition
                if any(field in saved for field in Resource.ALL_RATING_FIELDS):
                    rated.add(member)
            self.details[member].update(place=place, score=score, _no_update_n_contests=skip)
            self.additions[member] = addition
        if count != len(self.additions) + len(self.history):
            raise ContestUpdatedDuringFetch(f"Contest {contest.pk} lost results during standings fetch")
        return rated

    def check_problems(self, contest, row, saved):
        if not saved or saved.get("pk") not in self.changed_problems:
            return
        if repeats_stale_solve(row, self.changed_problems[saved["pk"]], saved.get("problems", {})):
            raise ContestUpdatedDuringFetch(f"Contest {contest.pk} result changed during standings fetch")


def standings_problem(problem):
    # Facebook uses "+?" for a hidden verdict. Don't count it as a solve.
    if problem.get("result") == "+?" and not problem.get("result_verdict"):
        return {**problem, "result_verdict": "hidden"}
    return problem


def same_problem_result(problem, other):
    # Equal points can describe a rejected, partial, hidden or accepted attempt.
    if problem.get("result") != other.get("result"):
        return False
    problem = standings_problem(problem)
    other = standings_problem(other)
    return is_solved(problem) == is_solved(other) and is_hidden(problem) == is_hidden(other)


def has_problem_update(problem, previous):
    if not same_problem_result(problem, previous):
        return True
    verdict = problem.get("verdict")
    old_verdict = previous.get("verdict")
    return bool(verdict and old_verdict and verdict != old_verdict and not is_solved(problem))


def repeats_stale_solve(row, before, current):
    """Detect a cached verdict or judge flag replaced while the plugin was fetching."""

    def outcome(problem):
        return (
            is_solved(standings_problem(problem)),
            is_hidden(standings_problem(problem)),
            problem.get("result"),
            problem.get("result_verdict"),
            problem.get("verdict"),
            problem.get("time"),
            problem.get("time_in_seconds"),
            problem.get("first_ac"),
            problem.get("first_ac_of_all"),
            problem.get("_first_ac_declared"),
        )

    incoming = row.get("problems", {})
    for key in before.keys() | current.keys():
        previous = before.get(key, {})
        saved = current.get(key, {})
        if previous == saved:
            continue
        problem = incoming.get(key, {})
        # A fresh response may already include the correction. Otherwise retry
        # conflicting updates, including newly added and removed solves.
        if outcome(previous) != outcome(saved) and outcome(problem) != outcome(saved):
            return True
    return False


def record_last_accept(summary, member, problem):
    seconds = problem["time_in_seconds"]
    last = summary.get("last_ac")
    if last is None or seconds - last["in_seconds"] >= EPS:
        summary["last_ac"] = {"in_seconds": seconds, "time": problem["time"], "accounts": [member]}
    elif abs(seconds - last["in_seconds"]) < EPS:
        last["accounts"].append(member)


def hold_first_accepts(row, saved, *, targeted):
    """Keep existing awards until a standings page can compare all solves."""
    problems = row.get("problems", {})
    if targeted:
        # --users cannot award a first solve or decide between tied winners.
        clear_problems_fields(problems)
    for key, old in saved.get("problems", {}).items():
        if not (old.get("first_ac") or old.get("try_first_ac")):
            continue
        problem = problems.get(key)
        if not problem:
            continue
        if old.get("try_first_ac") and is_hidden(problem):
            problem["try_first_ac"] = True
        if not old.get("first_ac") or not is_solved(problem):
            continue
        if targeted:
            for field in ("first_ac", "first_ac_of_all", "_first_ac_declared"):
                if field in old:
                    problem[field] = old[field]
        elif old.get("_first_ac_declared") is False and not problem.get("_first_ac_declared"):
            # Avoid writing an inferred winner twice while awaiting the final comparison.
            problem["first_ac"] = True
            problem["_first_ac_declared"] = False


class FirstAccept:
    """Candidates for one problem in one division, in standings order."""

    def __init__(self):
        self.declared = []
        self.fastest = []
        self.seconds = float("inf")

    def add(self, identity, member, problem):
        seconds = problem.get("time_in_seconds") if problem.get("time") else None
        if problem.get("_first_ac_declared") or problem.get("first_ac_of_all"):
            self.declared.append((identity, member, problem))
        elif seconds is None:
            # Older versions could only infer a winner from a timed solve.
            if problem.get("first_ac") and "_first_ac_declared" not in problem:
                self.declared.append((identity, member, problem))
        elif not self.declared and seconds - self.seconds < EPS:
            if self.seconds - seconds >= EPS:
                self.fastest.clear()
            self.seconds = min(seconds, self.seconds)
            self.fastest.append((identity, member, problem))

    def winners(self):
        if self.declared:
            return self.declared
        # Until a full refresh, preserve a legacy tie-break but allow a faster solve.
        legacy = [
            (identity, member, problem)
            for identity, member, problem in self.fastest
            if problem.get("first_ac") and "_first_ac_declared" not in problem
        ]
        return legacy or self.fastest


class ProblemTotals:
    """Prepare incoming problems once. Count only rows that survive the apply."""

    def __init__(self, contest, definitions, options, has_hidden):
        self.contest = contest
        self.definitions = definitions or []
        self.grouped = "division" in self.definitions
        self.default_score = contest.info.get("default_problem_full_score") or options.get("default_problem_full_score")
        self.extreme = {"max": max, "min": min}.get(self.default_score)
        self.with_last_ac = options.get("with_last_ac")
        self.hidden = has_hidden
        self.kinds = {"icpc", "scoring"}
        self.counts = defaultdict(int)
        self.teams = set()
        self.problems = {}
        self.has_stats = False
        self.first_accepts = defaultdict(FirstAccept)
        self.winners = defaultdict(set)
        self.award_check_ids = set()
        self.full_scores = {}
        if self.default_score and not self.extreme:
            groups = self.definitions["division"] if self.grouped else {None: self.definitions}
            for division, group in groups.items():
                for problem in group:
                    if "full_score" in problem:
                        self.full_scores[division, get_problem_short(problem)] = problem["full_score"]

    def prepare(self, row, types, timeline):
        contest = self.contest
        skip = bool(row.get("_no_update_n_contests"))
        division = row.get("division") if self.grouped else None
        last_activity = contest.start_time
        if row.get("submit_time") and "timestamp" in types.get("submit_time", []):
            last_activity = datetime.fromtimestamp(row["submit_time"], tz=UTC)
        total = 0
        solved = {"solving": 0}
        problems = row.get("problems", {})
        for key, problem in problems.items():
            problems[key] = problem = standings_problem(problem)
            if self.grouped and not division:
                continue
            if self.default_score and not self.extreme and is_scoring_result(problem):
                full_score = self.full_scores.get((division, key), self.default_score)
                for field, attempt in (("solving", problem), ("upsolving", problem.get("upsolving"))):
                    if not attempt:
                        continue
                    score = (
                        as_number(attempt.get("result"), force=True)
                        if field == "solving"
                        else as_number(attempt["result"], default=0)
                    )
                    if score is None:
                        continue
                    if "partial" not in attempt and full_score - score > EPS:
                        attempt["partial"] = True
                    if not attempt.get("partial"):
                        solved[field] = solved.get(field, 0) + 1
            if "result" not in problem:
                continue
            score = 0 if is_hidden(problem) else get_result_score(str(problem["result"]))
            total += score
            if contest.info.get("with_last_submit_time") and score:
                row["_last_submit_time"] = max(row.get("_last_submit_time", problem["time"]), problem["time"])
            accepted = is_solved(problem)
            if not accepted or contest.info.get("without_problem_first_ac"):
                problem.pop("first_ac", None)
                problem.pop("first_ac_of_all", None)
            elif problem.get("first_ac") or problem.get("first_ac_of_all"):
                problem["_first_ac_declared"] = True
            if contest.info.get("without_problem_time"):
                problem.pop("time", None)
            if skip or not accepted or not problem.get("time"):
                continue
            if contest.info.get("with_time_from_timeline") and "time_in_seconds" not in problem and timeline:
                problem["time_in_seconds"] = time_in_seconds(timeline, problem["time"])
            if (seconds := problem.get("time_in_seconds")) is not None:
                activity = contest.start_time + timedelta(seconds=seconds)
                if contest.start_time <= activity <= contest.end_time:
                    last_activity = max(last_activity, activity)
        if "default_problem_full_score" in contest.info:
            row.setdefault("solved", solved)
        row.setdefault("last_activity", last_activity)
        return total

    def observe(self, member, row, skip, *, pk=None):
        count = not skip and ("team_id" not in row or row["team_id"] not in self.teams)
        if count:
            if "team_id" in row:
                self.teams.add(row["team_id"])
            if not row.get("_skip_for_n_statistics"):
                self.counts["__total__"] += 1
                if row.get("division"):
                    self.counts[row["division"]] += 1

        division = row.get("division") if self.grouped else None
        if self.grouped and not division:
            return
        group = self.problems.setdefault(division, {}) if self.grouped else self.problems
        for key, problem in row.get("problems", {}).items():
            problem = standings_problem(problem)
            totals = group.setdefault(key, {})
            number = as_number(problem.get("result"), force=True)
            if self.default_score and is_scoring_result(problem):
                if not self.extreme:
                    totals["full_score"] = self.full_scores.get((division, key), self.default_score)
                elif number is not None:
                    field = f"{self.default_score}_score"
                    totals[field] = self.extreme(totals.get(field, number), number)
            hidden = is_hidden(problem)
            if pk is not None and (hidden or problem.get("first_ac") or problem.get("try_first_ac")):
                self.award_check_ids.add(pk)
            if "result" not in problem:
                continue
            result = str(problem["result"])
            self.hidden |= hidden
            if result and result[0] not in "+-?":
                self.kinds.discard("icpc")
            if result and number is None:
                self.kinds.discard("scoring")
            accepted = is_solved(problem)
            if not skip and accepted:
                # New results have no primary key until the batch insert completes.
                identity = member if pk is None else pk
                self.first_accepts[division, key].add(identity, member, problem)
                if self.with_last_ac and problem.get("time") and problem.get("time_in_seconds") is not None:
                    record_last_accept(totals, member, problem)
            if not count or row.get("_skip_for_problem_stat"):
                continue
            self.has_stats = True
            totals["n_teams"] = totals.get("n_teams", 0) + 1
            if accepted:
                field = "n_accepted"
            elif not hidden and problem.get("partial") and get_result_score(result):
                field = "n_partial"
            else:
                field = "n_hidden" if hidden else "n_failed"
            totals[field] = totals.get(field, 0) + 1
            if result and result[0] in "+-?":
                attempts = as_number(result[1:], default=0) + accepted
            elif self.contest.standings_kind == "icpc" and problem.get("binary") is not None:
                attempts = problem.get("attempts", 0) + accepted
            else:
                continue
            totals["n_submissions"] = totals.get("n_submissions", 0) + attempts

    def resolve_first_accepts(self):
        for (division, key), candidates in self.first_accepts.items():
            winners = candidates.winners()
            for identity, _, _ in winners:
                self.winners[identity].add(key)
            timed = (p for _, _, p in winners if p.get("time") and p.get("time_in_seconds") is not None)
            if first := next(timed, None):
                group = self.problems[division] if self.grouped else self.problems
                group[key]["first_ac"] = {
                    "in_seconds": first["time_in_seconds"],
                    "time": first["time"],
                    "accounts": [member for _, member, _ in winners],
                }

    def mark_first_accepts(self, identity, row, skip):
        group = self.problems.get(row.get("division"), {}) if self.grouped else self.problems
        winners = self.winners.get(identity, ())
        changed = False
        for key, problem in row.get("problems", {}).items():
            if key not in group:
                continue
            if not skip and (key in winners) != bool(problem.get("first_ac")):
                if key in winners:
                    problem["first_ac"] = True
                    problem.setdefault("_first_ac_declared", False)
                else:
                    problem.pop("first_ac")
                    problem.pop("first_ac_of_all", None)
                    problem.pop("_first_ac_declared", None)
                changed = True
            totals = group[key]
            if totals.get("n_teams") and not totals.get("n_accepted") and is_hidden(standings_problem(problem)):
                if not problem.get("try_first_ac"):
                    problem["try_first_ac"] = True
                    changed = True
            elif problem.pop("try_first_ac", None):
                changed = True
        return changed

    def update_contest(self, standings, specific_users, is_archive_contest):
        contest = self.contest
        if (
            "standings_kind" not in standings
            and len(self.kinds) == 1
            and (not contest.standings_kind or contest.standings_kind in ("icpc", "scoring"))
            and contest.standings_kind != (standings_kind := self.kinds.pop())
        ):
            contest.standings_kind = standings_kind
            contest.save(update_fields=["standings_kind"])
        if self.hidden and not contest.has_hidden_results and is_archive_contest:
            raise ExceptionParseStandings("archive contest has hidden results")
        if not specific_users and self.hidden != contest.has_hidden_results and "has_hidden_results" not in standings:
            contest.has_hidden_results = self.hidden
            contest.save(update_fields=["has_hidden_results"])

    def save_problems(self, incoming, previous_total, force):
        """Refresh computed fields on cached definitions, preserving source totals and ratings."""
        contest = self.contest
        saved = contest.info.get("problems", [])
        old = sum_lists(saved["division"].values()) if "division" in saved else saved
        ratings = {get_problem_key(p): p["rating"] for p in old if "rating" in p}
        problems = copy.deepcopy(saved) if incoming is None else incoming
        groups = problems["division"] if self.grouped else {None: problems}
        previous = problems.get("n_statistics", {}) if self.grouped else {None: previous_total}
        derived = {"first_ac", "last_ac", "n_teams", "n_accepted", "n_partial", "n_hidden", "n_failed", "n_submissions"}
        if self.extreme:
            derived.add(f"{self.default_score}_score")
        for division, group in groups.items():
            cached = incoming is None or any("n_teams" in p for p in group)
            totals = self.problems.get(division, {}) if self.grouped else self.problems
            for problem in group:
                if "n_total" in problem and not problem.get("_source_n_total"):
                    if cached and problem["n_total"] == previous.get(division, 0):
                        problem.pop("n_total")
                    else:
                        problem["_source_n_total"] = True
                if cached:
                    for field in derived:
                        problem.pop(field, None)
                if not (short := get_problem_short(problem)):
                    continue
                problem.update(totals.get(short, {}))
                if self.has_stats:
                    problem.setdefault("n_total", self.counts[division] if self.grouped else contest.n_statistics)
                if (key := get_problem_key(problem)) in ratings:
                    problem["rating"] = ratings[key]
        if self.grouped:
            if isinstance(groups, OrderedDict):
                problems["divisions_order"] = list(groups)
            problems["n_statistics"] = self.counts
            problems["n_problems"] = {d: len(group) for d, group in groups.items()}
        update_problems(contest, problems=problems, force=force)
        if force:
            create_contest_problem_discussions(contest)


def displayed_medal(addition):
    if medal := addition.get("medal"):
        field = addition.get("_medal_title_field")
        return medal, field, addition.get(field)
    return None


def automatic_medal(addition, medals):
    """Return only the configured award fields present on a saved result."""
    if "medal" not in addition:
        return {}
    for medal in medals:
        if addition["medal"] != medal["name"]:
            continue
        field = medal.get("field")
        if field != addition.get("_medal_title_field"):
            continue
        award = {"medal": medal["name"]}
        if field:
            key = normalize_field(field)
            if key not in addition or addition[key] != medal["value"]:
                continue
            award.update({key: addition[key], "_medal_title_field": field})
        return award
    return {}


def hold_medal(defaults, previous, medals):
    """Preserve an automatic award until the full table is known, avoiding a redundant write."""
    addition = defaults["addition"]
    if "medal" in addition or (defaults["skip_in_stats"] and not defaults.get("place_as_int")):
        return None
    award = automatic_medal(previous, medals)
    if not award or any(addition.get(k, v) != v for k, v in award.items()):
        return None
    held = award.keys() - addition.keys()
    addition.update(award)
    defaults["medal"] = award["medal"]
    return held


def apply_rating_overrides(row, overrides):
    # Compare aliases as StandingsFields.add_row does, without renaming the original columns.
    keys = {field: k for k in overrides if (field := normalize_field(k)) in Resource.ALL_RATING_FIELDS}
    manual = {field: overrides[k] for field, k in keys.items()}
    columns = {k: field for k in row if (field := normalize_field(k)) in Resource.ALL_RATING_FIELDS}
    ratings = {field: row[k] for k, field in columns.items()}
    endpoints = ("old_rating", "new_rating")
    changed = [k for k in endpoints if k in manual and manual[k] != ratings.get(k)]
    if changed and "rating_change" not in manual and "rating_change" in ratings:
        if "old_rating" not in manual and ratings.get("old_rating") is None:
            # Some rating histories store only the new rating and the change.
            new_rating = as_number(ratings.get("new_rating"), force=True)
            delta = as_number(ratings["rating_change"], force=True)
            if new_rating is not None and delta is not None:
                row["old_rating"] = ratings["old_rating"] = new_rating - delta
        if any(manual[k] is None for k in changed) or all(manual.get(k, ratings.get(k)) is not None for k in endpoints):
            for key, field in columns.items():
                if field == "rating_change":
                    row.pop(key)
    # Keep only the last override of each rating, regardless of the order
    # of the original columns in the plugin result.
    for key, field in columns.items():
        if field in keys and key != keys[field]:
            row.pop(key)
    for key, value in overrides.items():
        if keys.get(normalize_field(key), key) == key:
            row[key] = value


def merge_alias_submissions(contest, row, aliases):
    """Keep distinct attempts, selecting one payload before creating tests or sending messages."""
    for alias in aliases:
        latest = alias.get("_last_submission")
        if latest and (not row.get("_last_submission") or latest > row["_last_submission"]):
            row["_last_submission"] = latest

    for field in ("submissions", "upsolving_submissions"):
        if not any(alias.get(field) for alias in aliases):
            continue
        submissions = {}
        for source in [*aliases, row]:
            for entry in source.get(field) or ():
                if field == "submissions":
                    key = entry["problem_short"], str(entry["id"])
                else:
                    info = entry["info"]
                    event_id = info.get("id", info.get("submission_id"))
                    event_type = info.get("type", StatisticsLog.LogType.SUBMISSION)
                    contest_id = getattr(entry.get("contest"), "pk", contest.pk)
                    key = (contest_id, event_type, str(event_id)) if event_id is not None else object()
                submissions.pop(key, None)
                submissions[key] = entry
        row[field] = list(submissions.values())
        if field == "upsolving_submissions" and all(
            isinstance(item["info"].get("submission_time"), (int, float)) for item in row[field]
        ):
            row[field].sort(key=lambda item: item["info"]["submission_time"], reverse=True)


def translate_standings_members(contest, result, omitted_rows):
    """Resolve aliases before a participation can be created or its rating accepted."""
    incoming = {key: row["member"] for key, row in result.items() if row is not omitted_rows.get(key)}
    aliases = AccountRenaming.objects.filter(resource=contest.resource, old_key__in=set(incoming.values()))
    renamings = {old: (new, pk) for old, new, pk in aliases.values_list("old_key", "new_key", "pk")}
    if not renamings:
        return
    targets = {new for new, _ in renamings.values()}
    selected = {}
    for key, original in incoming.items():
        row = result[key]
        member, alias_id = renamings.get(original, (original, 0))
        if member != original:
            if contest.info.get("additions_complete"):
                raise ExceptionParseStandings("Result keys changed after complete additions")
            if member is None:
                result.pop(key)
                continue
            row["_old_key"] = original
            row["member"] = member
            row["_no_update_name"] = True
            row.pop("info", None)
        # A page can change order on replay. Prefer the current identity,
        # then the most recently registered alias, and use skips only as a
        # fallback. Repeated rows of the winning identity stay in input order.
        if member in targets:
            priority = (not row.get("_skip_update"), member == original, alias_id)
            if member not in selected or priority >= selected[member][0]:
                selected[member] = priority, key
    displaced = defaultdict(list)
    for key, original in incoming.items():
        if key not in result or result[key]["member"] not in selected:
            continue
        row = result[key]
        _, winner = selected[row["member"]]
        if incoming[winner] == original:
            continue
        result.pop(key)
        if not row.get("_skip_update") and not row.get("action"):
            displaced[winner].append((renamings[original][1], row))
    for key, sources in displaced.items():
        sources.sort(key=lambda pair: pair[0])
        merge_alias_submissions(contest, result[key], [row for _, row in sources])


class StandingsFields:
    """Collect columns across rows and merge their metadata once per contest."""

    def __init__(self, hidden_fields):
        self.normalize = cache(normalize_field)
        self.names = {}
        self.problem_values = defaultdict(set)
        self.types = defaultdict(set)
        self.preceding = defaultdict(set)
        self.preserve_order = False
        self.hidden_order = list(hidden_fields)
        self.hidden_aliases = {name: name for name in self.hidden_order}
        self.hidden = set()
        self.retained = set()

    def add_value(self, addition, name, value, preceding=None):
        self.names[name] = None
        if preceding is not None:
            self.preceding[name].update(preceding)
        # A missing rating still declares a column, but is not a stored value.
        if name in Resource.ALL_RATING_FIELDS and value is None:
            return
        self.types[name].add(type(value).__name__)
        addition[name] = value

    def update_addition_fields(self, row, previous, rules, contest, now):
        if not previous:
            return
        for rule in rules:
            name = rule["out"]
            value = row.get(rule["field"])
            old_value = previous.get(rule.get("vs_field", name))
            on_update = rule.get("on_update_value")
            if on_update == "now":
                self.types[name].add("timestamp")
            elif on_update:
                raise ValueError(f"Unknown on_update_value = {on_update} in addition field = {rule}")

            if rule.get("skip_after_end") and contest.end_time < now:
                value = previous.get(name)
            else:
                comparator = rule.get("comparator")
                if old_value is not None and (
                    value is None or (comparator and getattr(operator, comparator)(old_value, value))
                ):
                    value = int(now.timestamp()) if on_update == "now" else old_value
                elif rule.get("on_update"):
                    value = previous.get(name)
            if value is not None:
                row[name] = value

    def add_row(self, row, skip):
        addition = type(row)()
        self.preserve_order |= isinstance(addition, OrderedDict)
        preceding = None if skip else set()
        for key, value in row.items():
            name = self.normalize(key)
            if key in self.hidden_aliases:
                self.hidden_aliases[key] = name
                self.hidden.add(name)
            self.add_value(addition, name, value, preceding)
            if preceding is not None:
                preceding.add(name)

        old, new = addition.get("old_rating"), addition.get("new_rating")
        if "rating_change" not in addition and old is not None and new is not None:
            # Convert only for subtraction. The original columns can contain strings.
            if isinstance(old, str):
                old = as_number(old)
            if isinstance(new, str):
                new = as_number(new)
            delta = new - old
            self.add_value(addition, "rating_change", f"{'+' if delta > 0 else ''}{delta}", preceding)
        return addition

    def register_medals(self, medals):
        for name in [m["field"] for m in medals if "field" in m] or ["medal"]:
            self.names[name] = None

    def retain(self, addition):
        self.retained.update(addition)
        for field in Resource.ALL_RATING_FIELDS:
            if addition.get(field) is not None:
                self.names[field] = None
                self.types[field].add(type(addition[field]).__name__)

    def ordered_names(self):
        names = [name for name in self.names if name not in self.preceding]
        if not self.preserve_order:
            names.sort()
        for name in ("old_rating", "rating_change", "new_rating"):
            if name in names:
                names.remove(name)
                names.append(name)

        # Rows can disagree on column order. Prefer the fewest remaining
        # predecessors, breaking ties in the order the columns were seen.
        remaining = {name: before.copy() for name, before in self.preceding.items()}
        while remaining:
            name = min(remaining, key=lambda key: len(remaining[key]))
            names.append(name)
            remaining.pop(name)
            for predecessors in remaining.values():
                predecessors.discard(name)
        return names

    def update_contest(self, contest, custom_types, *, keep_results, revoked):
        for _, field, contest_field in settings.PROBLEM_STATISTIC_FIELDS:
            values = self.problem_values.get(contest_field)
            if values or contest.info.get(contest_field):
                contest.info[contest_field] = sorted(values or ())
            if contest.info.get(contest_field):
                self.names[field] = None

        names = self.ordered_names()
        hidden = [self.hidden_aliases.get(name, name) for name in self.hidden_order]
        hidden = [name for name in hidden if name in self.hidden]
        types = {name: list(values) for name, values in self.types.items()}
        for name, values in custom_types.items():
            types.setdefault(name, []).extend(values)

        if keep_results or self.retained:
            revoked = revoked.difference(self.names, self.retained)

            def keep(name):
                return (keep_results and name not in revoked) or name in self.retained

            def merge(key, current):
                saved = [name for name in contest.info.get(key, []) if keep(name)]
                return list(dict.fromkeys([*saved, *current]))

            names = merge("fields", names)
            hidden = merge("hidden_fields", hidden)
            for name, saved in contest.info.get("fields_types", {}).items():
                if keep(name):
                    types[name] = list(dict.fromkeys([*saved, *types.get(name, [])]))

        for name, values in types.items():
            if set(values) == {"float", "int"}:
                types[name] = ["float"]
        contest.info.update(fields=names, hidden_fields=hidden, fields_types=types)
        if "problems" in types:
            contest.has_problem_statistic = True


def statistic_defaults(row, resource, fields, skip_result):
    place = row.pop("place", None)
    defaults = {
        "resource": resource,
        "place": place,
        "place_as_int": UNCHANGED if place == UNCHANGED else get_number_from_str(place),
        "solving": row.pop("solving", 0),
        "upsolving": row.pop("upsolving", None),
        "total_solving": row.pop("total_solving", 0),
        "n_solved": row.pop("n_solved", 0),
        "n_upsolved": row.pop("n_upsolved", None),
        "n_total_solved": row.pop("n_total_solved", 0),
        "n_first_ac": row.pop("n_first_ac", 0),
        "medal": row.get("medal"),
        "penalty": as_number(row.get("penalty"), force=True),
        "skip_in_stats": skip_result,
        "advanced": bool(row.get("advanced")),
        "last_activity": row.pop("last_activity", None),
    }
    defaults = {k: v for k, v in defaults.items() if v != UNCHANGED}

    defaults["addition"] = fields.add_row(row, skip_result)
    return defaults


def update_problem_times(row, statistic, contest, timeline, now):
    calculate_time = False
    problems = row.get("problems", {})
    previous = statistic.addition.get("problems", {})

    ts = int((now - contest.start_time).total_seconds())
    ts = min(ts, contest.duration_in_secs)
    time = time_in_seconds_format(timeline, ts, num=2)

    for k, v in problems.items():
        v_result = v.get("result", "")
        if isinstance(v_result, str) and "?" in v_result:
            calculate_time = True
        if "time" in v or "result" not in v:
            continue
        p = previous.get(k, {})
        has_change = v.get("result") != p.get("result")
        if (not has_change or contest.end_time < now) and "time" in p:
            v["time"] = p["time"]
        else:
            v["time"] = time
    return calculate_time


def update_problem_values(addition, problem_values):
    problems = addition.get("problems", {})
    updated_addition = False
    for problem_field, field, contest_field in settings.PROBLEM_STATISTIC_FIELDS:
        values = {value for p in problems.values() if (value := p.get(problem_field))}
        if problem_values is not None and values:
            problem_values[contest_field].update(values)
        if values and values != set(addition.get(field) or ()):
            addition[field] = sorted(values)
            updated_addition = True
        elif not values and field in addition:
            addition.pop(field)
            updated_addition = True
    return updated_addition


def link_account(statistic, resource):
    account_keys = {
        member["account"] for member in statistic.addition.get("_members", []) if member and member.get("account")
    }
    link_accounts = resource.account_set.filter(key__in=account_keys).prefetch_related("coders")
    for link_account in link_accounts:
        coders = link_account.coders.all()
        if len(coders) != 1:
            continue
        coder = coders[0]
        if coder.account_set.filter(pk=statistic.account_id).exists():
            continue
        statistic.account.coders.add(coder)
        NotificationMessage.link_accounts(to=coder, accounts=[statistic.account])


def set_matched_coders_to_members(statistic, matched_coders):
    with_countries = not statistic.addition.get("_countries")
    to_update = False
    for member in statistic.addition.get("_members", []):
        if "name" not in member or len(member) > 1:
            continue
        matched_coder_key = (member["name"], statistic.pk)
        if matched_coder_key in matched_coders:
            member["coder"], country = matched_coders[matched_coder_key]
            if country and with_countries:
                statistic.addition.setdefault("_countries", []).append(country)
            to_update = True
    if to_update:
        statistic.save(update_fields=["addition"])


def update_submissions_statistics_log(statistic, submissions, now, counters):
    for submission in reversed(submissions):
        submission_id = submission.get("id", submission.get("submission_id"))
        submission_time = submission.get("time", submission.get("submission_time"))
        log_type = submission.pop("type", StatisticsLog.LogType.SUBMISSION)
        _, statistics_log_created = StatisticsLog.objects.update_or_create(
            resource_id=statistic.contest.resource_id,
            contest=statistic.contest,
            account=statistic.account,
            statistic=statistic,
            log_type=log_type,
            log_id=submission_id,
            defaults={
                "time": datetime.fromtimestamp(submission_time, tz=UTC),
                "data": submission,
                "updated": now,
            },
        )
        counters["statistics_log_total"] += 1
        counters["statistics_log_created"] += statistics_log_created


class StandingsNotifications:
    """Select recipients at row time, but send only after the winners are known."""

    def __init__(self, contest, resource, definitions, counters, enabled, upsolving, versus):
        self.contest = contest
        self.resource = resource
        self.definitions = definitions or []
        self.counters = counters
        self.enabled = enabled
        self.submission_managers = []
        if upsolving:
            self.submission_managers.append(Subscription.for_upsolving)
        if versus:
            self.submission_managers.append(Subscription.for_statistics)
        self.pending = []
        self.base = Q()
        self.top_n = None
        self.first_ac = False
        if enabled:
            self.base = (
                (Q(resource__isnull=True) | Q(resource=resource))
                & (Q(contest__isnull=True) | Q(contest=contest))
                & ~Q(exclude_contest=contest)
            )
            subscriptions = Subscription.for_statistics.filter(self.base)
            self.top_n = subscriptions.aggregate(n=Max("top_n"))["n"]
            self.first_ac = subscriptions.filter(with_first_accepted=True).exists()

    @staticmethod
    def direct(account, *, before_merge=False):
        recipients = Q()
        if account.n_subscribers:
            if before_merge:
                # A subsequent merge changes the subscriptions of both accounts.
                recipients |= Q(pk__in=list(account.subscribers.values_list("pk", flat=True)))
            else:
                recipients |= Q(accounts=account)
        if coders := getattr(account, "subscribed_coders", None):
            recipients |= Q(coders__in=coders)
        return recipients

    def _send(self, recipients, compose, **kwargs):
        if not recipients:
            return
        sent = set()
        general = None
        for subscription in Subscription.for_statistics.filter(recipients & self.base):
            if subscription.notification_key in sent:
                continue
            sent.add(subscription.notification_key)
            if general is None:
                general = compose(**kwargs)
            message = compose(subscription=subscription, general_message=general, **kwargs)
            subscription.send(message=message, contest=self.contest)
            self.counters["statistics_subscription"] += 1

    def send(self, stat, updates, previous, submissions):
        direct = updates.get("recipients")
        if direct is None:
            direct = self.direct(stat.account)
        if self.enabled and not stat.skip_in_stats and not stat.addition.get("_skip_subscription"):
            recipients = direct
            if self.top_n and stat.place_as_int and stat.place_as_int <= self.top_n:
                recipients |= Q(top_n__gte=stat.place_as_int)
            if updates["problems"]:
                problem_recipients = recipients
                if self.first_ac and updates["has_first_ac"]:
                    problem_recipients |= Q(with_first_accepted=True)
                self._send(
                    problem_recipients,
                    compose_message_by_problems,
                    statistic=stat,
                    problem_shorts=updates["problems"],
                    previous_addition=previous,
                    contest_or_problems=self.definitions,
                )
            if custom := stat.addition.get("_subscription_messages"):
                self._send(recipients, compose_message_by_custom_messages, statistic=stat, custom_messages=custom)

        if not submissions or not direct:
            return
        cache = set()
        for manager in self.submission_managers:
            for subscription in manager.filter(direct & self.base):
                message = compose_message_by_submissions(
                    self.resource, stat.account, submissions, cache=cache, subscription=subscription
                )
                if message:
                    for part in message if isinstance(message, list) else [message]:
                        subscription.send(message=part)
                    self.counters["statistics_subscription"] += 1

    def defer(self, stat, updates, previous, submissions=(), *, independent, before_merge=False):
        account = stat.account
        direct = account.n_subscribers or getattr(account, "subscribed_coders", None)
        top = self.top_n and stat.place_as_int and stat.place_as_int <= self.top_n
        notify = self.enabled and not stat.skip_in_stats and not stat.addition.get("_skip_subscription")
        personal = notify and (direct or top) and (updates["problems"] or stat.addition.get("_subscription_messages"))
        upsolving = submissions and direct and self.submission_managers
        first = notify and self.first_ac and updates["problems"]
        if not (personal or upsolving or first):
            return
        # Independent rows observed only for first solves need no JSON snapshot.
        snapshot = stat if personal or upsolving or not independent else None
        if snapshot is not None and before_merge:
            updates["recipients"] = self.direct(account, before_merge=True)
        self.pending.append((stat.pk, snapshot, updates, previous, copy.deepcopy(submissions) if upsolving else ()))

    def send_deferred(self, saved_rows, accounts, winners, grouped):
        announced = set()
        for batch in batched(self.pending, STATISTICS_BATCH_SIZE, strict=False):
            ids = {pk for pk, snapshot, *_ in batch if snapshot is not None or pk in winners}
            current = {row.pk: row for row in saved_rows(ids)}
            for pk, snapshot, updates, previous, submissions in batch:
                if pk not in current:
                    continue
                final = current[pk]
                if snapshot is None:
                    snapshot = final
                    snapshot.account = accounts[final.account.key]
                    snapshot.contest = self.contest
                final_problems = final.addition.get("problems", {})
                same_division = not grouped or snapshot.addition.get("division") == final.addition.get("division")
                updates["has_first_ac"] = False
                for key, problem in snapshot.addition.get("problems", {}).items():
                    saved = final_problems.get(key, {})
                    same_solve = (
                        same_division
                        and same_problem_result(problem, saved)
                        and problem.get("time") == saved.get("time")
                        and problem.get("time_in_seconds") == saved.get("time_in_seconds")
                    )
                    for flag in ("first_ac", "try_first_ac"):
                        if same_solve and saved.get(flag):
                            problem[flag] = saved[flag]
                        else:
                            problem.pop(flag, None)
                    if not problem.get("first_ac"):
                        continue
                    if (pk, key) in announced:
                        problem.pop("first_ac")
                    elif (
                        not snapshot.skip_in_stats
                        and not snapshot.addition.get("_skip_subscription")
                        and key in updates["problems"]
                        and not same_problem_result(problem, previous.get("problems", {}).get(key, {}))
                    ):
                        announced.add((pk, key))
                        updates["has_first_ac"] = True
                self.send(snapshot, updates, previous, submissions)


def iter_results_with_statistics(results, accounts, statistics, flush):
    """Preload independent members, ending each batch at a possible merge cascade."""
    occurrences = Counter(row["member"] for row in results)
    occurrences.update(row["previous_member"] for row in results if row.get("previous_member"))
    start = 0
    for end, row in enumerate(results, 1):
        if end - start < STATISTICS_BATCH_SIZE and end < len(results) and not row.get("previous_member"):
            continue
        batch = results[start:end]
        start = end
        account_ids = {
            r["member"]: accounts[r["member"]].pk
            for r in batch
            if r["member"] in accounts
            and occurrences[r["member"]] == 1
            and not r.get("previous_member")
            and not r.get("contest_addition_update")
        }
        locked = statistics.filter(account_id__in=account_ids.values()).order_by("pk")
        existing = {s.account_id: s for s in locked}
        for result in batch:
            account_id = account_ids.get(result["member"])
            yield result, existing.get(account_id), account_id is not None
        flush()


def publish_standings(contest_id, statistics_ids, allow_retry=True):
    logger = logging.getLogger("ranking.standings.publication")
    try:
        contest = Contest.objects.get(pk=contest_id)
        update_standings_socket(contest, statistics_ids)
    except Exception:
        if not allow_retry:
            logger.exception("Standings publication retry failed: contest_id=%s", contest_id)
            raise
        logger.exception("Standings publication failed: contest_id=%s", contest_id)
        try:
            django_rq.get_queue("system").enqueue(publish_standings, contest_id, statistics_ids, False)
        except Exception:
            logger.exception("Could not enqueue standings publication retry: contest_id=%s", contest_id)


class Command(BaseCommand):
    help = "Parsing statistics"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.logger = logging.getLogger("ranking.parse.statistic")

    def add_arguments(self, parser):
        parser.add_argument("-d", "--days", type=int, help="how previous days for update")
        parser.add_argument("-f", "--freshness_days", type=float, help="how previous days skip by modified date")
        parser.add_argument("-r", "--resources", metavar="HOST", nargs="*", help="host name for update")
        parser.add_argument("-e", "--event", help="regex event name")
        parser.add_argument("-y", "--year", type=int, help="event year")
        parser.add_argument("-l", "--limit", type=int, help="limit count parse contest by resource", default=None)
        parser.add_argument("-lo", "--limit-order", type=str, help="order for limit count", default=None)
        parser.add_argument("-c", "--no-check-timing", action="store_true", help="no check timing statistic")
        parser.add_argument("-o", "--only-new", action="store_true", default=False, help="parse without statistics")
        parser.add_argument("-s", "--stop-on-error", action="store_true", default=False, help="stop on exception")
        parser.add_argument("-u", "--users", nargs="*", default=None, help="users for parse statistics")
        parser.add_argument("-q", "--query", help="Query to filter contets")
        parser.add_argument("--reparse", action="store_true", default=False, help="Reparse statistics")
        parser.add_argument("--random-order", action="store_true", default=False, help="Random order contests")
        parser.add_argument("--with-problems", action="store_true", default=False, help="Contests with problems")
        parser.add_argument("--no-stats", action="store_true", default=False, help="Do not pass statistics to module")
        parser.add_argument("--no-update-results", action="store_true", default=False, help="Do not update results")
        parser.add_argument("--update-without-new-rating", action="store_true", default=False, help="Update account")
        parser.add_argument("--stage", action="store_true", default=False, help="Stage contests")
        parser.add_argument("--division", action="store_true", default=False, help="Contests with divisions")
        parser.add_argument("--force-problems", action="store_true", default=False, help="Force update problems")
        parser.add_argument("--updated-before", help="Updated before date")
        parser.add_argument("--force-socket", action="store_true", default=False, help="Force update socket")
        parser.add_argument("--without-n_statistics", action="store_true", default=False, help="Force update")
        parser.add_argument("--before-date", default=False, help="Update contests that have been updated to date")
        parser.add_argument("--after-date", default=False, help="Update contests that have been updated after date")
        parser.add_argument("--with-medals", action="store_true", default=False, help="Contest with medals")
        parser.add_argument("--without-set-coder-problems", action="store_true", default=False)
        parser.add_argument("--without-calculate-problem-rating", action="store_true", default=False)
        parser.add_argument("--without-calculate-rating-prediction", action="store_true", default=False)
        parser.add_argument("--without-stage", action="store_true", default=False, help="Without update stage contests")
        parser.add_argument("--without-subscriptions", action="store_true", default=False, help="Without subscriptions")
        parser.add_argument("--contest-id", "-cid", help="Contest id")
        parser.add_argument("--no-update-problems", action="store_true", default=False, help="No update problems")
        parser.add_argument("--is-rated", action="store_true", default=False, help="Contest is rated")
        parser.add_argument("--after", type=str, help="Events after date")
        parser.add_argument("--for-account", type=str, help="Events for account")
        parser.add_argument("--disabled", action="store_true", default=False, help="Disabled module only")
        parser.add_argument("--without-delete-statistics", action="store_true")
        parser.add_argument("--allow-delete-statistics", action="store_true")
        parser.add_argument("--clear-submissions-info", action="store_true")
        parser.add_argument("--split-by-resource", action="store_true", help="Separately for each resource")

    @suppress_db_logging_context()
    def update_submissions(self, statistic, submissions, timeline, counters, problem_values):
        account, contest = statistic.account, statistic.contest

        if not contest.has_submissions:
            contest.has_submissions = True
            contest.save(update_fields=["has_submissions"])

        statistic_problems = statistic.addition.get("problems", {})
        updated_submission_problems = False
        submission_ids = set()
        for result_submission in submissions:
            language = Language.cached_get(result_submission["language"])
            verdict = Verdict.cached_get(result_submission["verdict"])
            problem_short = result_submission["problem_short"]
            problem = Problem.cached_get(contest=contest, short=problem_short)

            defaults = {
                "problem": problem,
                "contest_time": result_submission["contest_time"],
                "language": language,
                "verdict": verdict,
                "time": result_submission.get("time"),
                "current_result": result_submission.get("current_result"),
                "current_attempt": result_submission.get("current_attempt"),
                "problem_key": problem.key if problem is not None else None,
            }

            for field in ("run_time", "failed_test"):
                if field in result_submission:
                    defaults[field] = result_submission[field]

            submission, submission_created = Submission.objects.update_or_create(
                account=account,
                contest=contest,
                statistic=statistic,
                secondary_key=result_submission["id"],
                problem_short=problem_short,
                defaults=defaults,
            )
            submission_ids.add(submission.pk)

            counters["submissions_total"] += 1
            if submission_created:
                counters["submissions_created"] += 1

            if result_submission.get("testing") and not contest.has_submissions_tests:
                contest.has_submissions_tests = True
                contest.save(update_fields=["has_submissions_tests"])

            if "testing" in result_submission and submission_created:
                update_fields = {}
                for testing in result_submission["testing"]:
                    verdict = Verdict.cached_get(testing["verdict"])
                    test_number = testing.get("test_number")
                    run_time = testing.get("run_time")

                    if (
                        not verdict.solved
                        and test_number is not None
                        and "failed_test" not in defaults
                        and ("failed_test" not in update_fields or test_number < update_fields["failed_test"])
                    ):
                        update_fields["failed_test"] = test_number

                    if (
                        verdict.solved
                        and run_time is not None
                        and "run_time" not in defaults
                        and ("run_time" not in update_fields or run_time > update_fields["run_time"])
                    ):
                        update_fields["run_time"] = run_time

                    _, testing_created = Testing.objects.update_or_create(
                        submission=submission,
                        secondary_key=testing["id"],
                        defaults={
                            "verdict": verdict,
                            "test_number": test_number,
                            "run_time": run_time,
                            "contest_time": testing.get("contest_time"),
                            "time": testing.get("time"),
                        },
                    )
                    counters["testing_total"] += 1
                    if testing_created:
                        counters["testing_created"] += 1

                if update_fields:
                    for field, value in update_fields.items():
                        setattr(submission, field, value)
                    submission.save(update_fields=list(update_fields))

            statistic_problem = statistic_problems.get(problem_short, {})
            if statistic_problem and submission.current_result == statistic_problem.get("result"):
                fields_values = (
                    ("language", submission.language_id),
                    ("verdict", submission.verdict_id),
                    ("run_time", submission.run_time),
                    ("failed_test", submission.failed_test),
                )
                if contest.calculate_time and not is_solved(submission.current_result):
                    time = time_in_seconds_format(timeline, int(submission.contest_time.total_seconds()), num=2)
                    fields_values += (("time", time),)

                for field, value in fields_values:
                    if value is not None and statistic_problem.get(field) != value:
                        statistic_problem[field] = value
                        updated_submission_problems = True
        if update_problem_values(statistic.addition, problem_values):
            updated_submission_problems = True
        if updated_submission_problems:
            statistic.save(update_fields=["addition"])
        if os.environ.get("DELETE_SUBMISSIONS"):
            extra = Submission.objects.filter(statistic=statistic)
            extra = extra.exclude(pk__in=submission_ids)
            n_deleted, delete_info = extra.delete()
            if n_deleted:
                self.logger.warning(f"Delete extra submissions: {delete_info}")
                counters["submissions_deleted"] += n_deleted

    def schedule_rating_updates(self, contest, plugin, candidates, check_at, counters):
        """Probe one profile per division after commit, then advance eligible profile checks together."""
        accounts = Account.objects.filter(resource_id=contest.resource_id)
        ready = {}
        for group in candidates.values():
            pk, (key, _) = next(iter(group.items()))
            account = accounts.filter(pk=pk, key=key).first()
            if account is None:
                continue
            try:
                with REQ:
                    info = next(plugin.get_users_infos([key], contest.resource, [account]))
                params = info.get("contest_addition_update_params", {})
                fields = info.get("contest_addition_update_by") or params.get("by") or "key"
                history = info.get("contest_addition_update") or params.get("update") or {}
                if isinstance(fields, str):
                    fields = [fields]
                if any(getattr(contest, field) in history for field in fields):
                    ready.update(group)
            except Exception:
                self.logger.debug(colored_format_exc())

        if not ready:
            return
        # A profile may have been renamed or rescheduled while the requests were in flight.
        with transaction.atomic():
            Account.lock_resource(contest.resource_id)
            current = accounts.filter(pk__in=ready).order_by("pk").select_for_update(no_key=True)
            rows = current.values_list("pk", "key", "updated")
            unchanged = [pk for pk, key, updated in rows if ready[pk] == (key, updated)]
            count = accounts.filter(pk__in=unchanged).update(updated=check_at, modified=timezone_now())
            counters["account_time_update"] += count

    @sentry_sdk.isolation_scope()
    def parse_statistic(
        self,
        contests,
        previous_days=None,
        freshness_days=None,
        before_date=None,
        after_date=None,
        limit=None,
        limit_order=None,
        with_check=True,
        stop_on_error=False,
        random_order=False,
        no_update_results=False,
        title_regex=None,
        specific_users=None,
        with_stats=True,
        update_without_new_rating=None,
        force_problems=False,
        force_socket=False,
        without_n_statistics=False,
        contest_id=None,
        query=None,
        without_set_coder_problems=False,
        without_calculate_problem_rating=False,
        without_calculate_rating_prediction=False,
        without_stage=False,
        without_subscriptions=False,
        no_update_problems=None,
        is_rated=None,
        for_account=None,
        with_reparse=None,
        enabled=True,
        without_delete_statistics=None,
        allow_delete_statistics=None,
        clear_submissions_info=None,
        split_by_resource=None,
        live_event_log=None,
    ) -> ParseStatisticResult | None:
        sentry_sdk.set_tag("command", "parse_statistic")
        now = timezone_now()
        stage_delay = timedelta(days=1)

        contests = contests.select_related("resource__module")

        if query:
            query = eval(query, {"Q": Q, "F": F}, {})
            contests = contests.filter(query)

        if contest_id:
            if "," in str(contest_id):
                contest_id = contest_id.split(",")
                contests = contests.filter(pk__in=contest_id)
            else:
                contests = contests.filter(pk=contest_id)
        else:
            if with_check:
                if previous_days is not None:
                    contests = contests.filter(end_time__gt=now - timedelta(days=previous_days), end_time__lt=now)
                else:
                    contests = contests.filter(Q(statistic_timing=None) | Q(statistic_timing__lt=now))
                    has_statistics = Statistics.objects.filter(contest_id=OuterRef("pk"))
                    parsed_contests = contests.filter(Exists(has_statistics), start_time__lt=now, end_time__gt=now)

                    before_end_limit_query = (
                        Q(end_time__gt=now - F("resource__module__max_delay_after_end"))
                        | Q(statistic_timing=None)
                        | Q(has_unlimited_statistics=True)
                    )

                    after_start_limit_query = Q(
                        resource__module__min_delay_after_end__isnull=False,
                        end_time__lt=now - F("resource__module__min_delay_after_end"),
                    )
                    start_limit = now - (F("end_time") - F("start_time")) / F("resource__module__long_contest_divider")
                    after_start_divider_query = Q(
                        resource__module__min_delay_after_end__isnull=True,
                        resource__module__long_contest_divider__isnull=False,
                        start_time__lt=start_limit,
                    )
                    long_contest_query = Q(
                        resource__module__long_contest_idle__isnull=False,
                        start_time__lt=now - F("resource__module__long_contest_idle"),
                    )
                    after_start_query = after_start_limit_query | after_start_divider_query | long_contest_query
                    in_range_contests = contests.filter(before_end_limit_query & after_start_query)

                    inherit_stage_query = Q(stage__isnull=True, info___inherit_stage=True, start_time__lt=now)
                    inherit_contests = contests.filter(before_end_limit_query & inherit_stage_query)

                    contests_query = (
                        Q(pk__in=parsed_contests) | Q(pk__in=in_range_contests) | Q(pk__in=inherit_contests)
                    )
                    contests = Contest.objects.filter(contests_query).filter(stage__isnull=True)
                contests = contests.filter(resource__module__enable=enabled)
            else:
                contests = contests.filter(start_time__lt=now)
            if title_regex:
                contests = contests.filter(title__iregex=title_regex)
            if without_n_statistics:
                contests = contests.filter(Q(n_statistics__isnull=True) | Q(n_statistics__lte=0))

        if freshness_days is not None:
            contests = contests.filter(updated__lt=now - timedelta(days=freshness_days))
        if before_date:
            before_date = parse_datetime(before_date)
            contests = contests.filter(Q(parsed_time__isnull=True) | Q(parsed_time__lt=before_date))
        if after_date:
            after_date = parse_datetime(after_date)
            contests = contests.filter(Q(parsed_time__isnull=True) | Q(parsed_time__gt=after_date))
        if is_rated:
            contests = contests.filter(is_rated=True)
        if for_account:
            contests = contests.filter(statistics__account__key=for_account, statistics__skip_in_stats=False)

        if limit:
            contests = contests.order_by((limit_order or "-start_time").strip(), "-id")[:limit]

        contests = list(contests)

        if random_order:
            shuffle(contests)
        else:
            contests.sort(key=lambda contest: contest.start_time)

        countrier = Countrier()

        has_error = False
        parse_result = ParseStatisticResult()
        n_account_time_update = 0
        n_statistics_total = 0
        n_statistics_created = 0
        n_calculated_rating_prediction = 0
        n_calculated_problem_rating = 0
        n_inherited_medals = 0
        progress_bar = tqdm(contests)
        stages_ids = []

        resources = {contest.resource for contest in contests}
        if split_by_resource:
            queue = django_rq.get_queue("parse_statistics")
            for resource in resources:
                job_id = get_resource_job_id("parse_statistics", resource.host)

                job = queue.fetch_job(job_id)
                if not is_job_active(queue, job_id, job):
                    job_status = job.get_status() if job else "missing"
                    error = f"RQ job {job_id} is no longer active (status: {job_status})"
                    n_interrupted = interrupt_stale_event_logs(job_id, error)
                    if n_interrupted:
                        self.logger.warning(f"Interrupted {n_interrupted} stale event logs for job = {job_id}")
                    kwargs = {"resources": [resource.host]}
                    job = queue.enqueue(
                        call_command,
                        "parse_statistic",
                        **kwargs,
                        job_id=job_id,
                        on_failure=fail_live_event_logs,
                        on_stopped=interrupt_live_event_logs,
                    )
                    self.logger.info(f"Added {resource} parse_statistics job to queue: job = {job}")
                else:
                    self.logger.info(f"{resource} parse_statistics job is active: job = {job or job_id}")
            return None

        processed_group = set()
        error_counter = defaultdict(int)
        for contest in progress_bar:
            if stop_on_error and has_error:
                break

            resource = contest.resource
            sentry_sdk.set_tag("resource", resource.host)
            if not hasattr(resource, "module"):
                log_operation(
                    "Standings parse",
                    status=EventStatus.FAILED,
                    resource=resource.host,
                    contest_id=contest.pk,
                    reason="missing_module",
                )
                self.logger.warning(f"contest = {contest}")
                self.logger.warning(f"resource = {resource}")
                self.logger.error("Not found module")
                parse_result.status = EventStatus.WARNING
                continue
            if resource.has_upsolving and not with_stats:
                self.logger.warning(
                    f"Skip parse statistic contest = {contest} because run without stats and resource has upsolving"
                )
                continue

            group = contest.info.get("__parse_statistics_group")
            if group and group in processed_group:
                self.logger.info(f"Skip contest = {contest} because already processed group = {group}")
                continue
            processed_group.add(group)

            self.logger.info(f"Contest = {contest}")
            progress_bar.set_description(f"contest = {contest}")
            progress_bar.refresh()
            parse_result.total += 1

            inherit_stage = contest.info.get("_inherit_stage")
            has_stage = hasattr(contest, "stage")
            if not has_stage and inherit_stage:
                contest.statistic_timing = now + stage_delay
                contest.save(update_fields=["statistic_timing"])
                call_command("inherit_stage", contest_id=contest.pk)
                contest.refresh_from_db()
                has_stage = hasattr(contest, "stage")
                if not has_stage:
                    raise Exception(f"Not found stage for contest = {contest}")
            if has_stage:
                self.logger.info(f"update stage = {contest.stage}")
                stages_ids.append(contest.stage.pk)
                parse_result.count += 1
                continue

            parsed = False
            exception_error = None
            to_update_socket = contest.is_running() or contest.has_hidden_results or force_socket
            is_live_contest_event_log = (
                live_event_log is not None
                and live_event_log.related_is(Contest)
                and live_event_log.object_id == contest.pk
            )
            event_log = (
                live_event_log
                if is_live_contest_event_log
                else EventLog.objects.create(
                    name="parse_statistic",
                    related=contest,
                    status=EventStatus.IN_PROGRESS,
                )
            )
            contest_log_counter = defaultdict(int)
            operation_context = {
                "resource": resource.host,
                "contest_id": contest.pk,
                "event_log_id": event_log.pk,
                "job_id": event_log.job_id,
            }
            started = monotonic()
            stage = "prepare"
            result_fields = {}
            event_status = EventStatus.FAILED

            try:
                now = timezone_now()
                is_coming = now < contest.start_time
                is_archive_contest = (
                    max(contest.created, contest.end_time) + timedelta(days=30) < now and contest.parsed_time
                )
                is_fast_reparse = contest.parsed_time and now - contest.parsed_time < timedelta(minutes=5)
                is_unlimited_statistics = contest.has_unlimited_statistics and contest.end_time < now

                with_subscription = not without_subscriptions and not is_archive_contest and with_stats
                with_upsolving_subscription = not without_subscriptions and not resource.has_upsolving
                with_versus_subscription = not without_subscriptions and get_item(contest.info, "_has_versus.enable")
                with_submissions_statistics_log = resource.has_submissions_statistics_log
                prefetch_subscribed_coders = Prefetch(
                    "coders", queryset=Coder.objects.filter(n_subscribers__gt=0), to_attr="subscribed_coders"
                )
                plugin = resource.plugin.Statistic(contest=contest)
                parsed_time_before_fetch = contest.parsed_time

                statistics_users = copy.deepcopy(specific_users)
                if resource.has_standings_renamed_account and specific_users:
                    renamings = AccountRenaming.objects.filter(resource=resource, old_key__in=specific_users)
                    renamings = renamings.values_list("new_key", flat=True)
                    statistics_users.extend(renamings)

                statistics = Statistics.objects.filter(contest=contest)
                if specific_users:
                    statistics = statistics.filter(account__key__in=statistics_users)
                snapshot = StandingsSnapshot(
                    statistics.none() if no_update_results else statistics, with_stats, contest_log_counter
                )
                statistics_by_key = snapshot.additions
                has_statistics = bool(statistics_by_key)
                skipped_filter_ids = set(snapshot.history)
                statistics_to_delete = snapshot.pending
                if clear_submissions_info:
                    contest.submissions_info = {}
                keep_rating_fields = get_item(resource, "info.standings.keep_rating_fields")
                standings_statistics = snapshot.plugin_statistics()

                stage = "get_standings"
                with log_long_operation(self.logger, "Get standings", **operation_context), REQ:
                    standings = plugin.get_standings(
                        users=copy.deepcopy(specific_users),
                        statistics=standings_statistics,
                        more_statistics=copy.deepcopy(snapshot.details),
                    )
                if isinstance(standings, dict) and isinstance(standings.get("result", {}), dict):
                    result_fields["rows"] = len(standings.get("result", {}))
                self.logger.info(
                    f"Standings summary: {get_standings_log_summary(standings)}, "
                    f"contest_id={contest.pk}, resource={resource.host}"
                )

                stage = "apply_standings"
                # Resolve the complete set of locks before a merge or deletion can cascade.
                sources = (
                    (get_item(contest, "info.parse.addition") or {},),
                    (contest.info.get("additions") or {}).values(),
                    (standings.get("result") or {}).values(),
                )
                include_related = not no_update_results and any(
                    row.get("action") or row.get("previous_member") for rows in sources for row in rows
                )
                with (
                    log_long_operation(self.logger, "Apply standings", **operation_context),
                    transaction.atomic(),
                    REQ,
                    locked_standings(self.logger, resource, contest, parsed_time_before_fetch, include_related) as (
                        contest,
                        locked_resources,
                        rating_updates,
                    ),
                ):
                    has_standings_result = bool(standings.get("result"))
                    plugin.prepare_result_additions(contest, standings)

                    # A different contest can update this rating history without changing
                    # parsed_time while the plugin fetches the standings.
                    protect_archive = (
                        is_archive_contest
                        and not allow_delete_statistics
                        and not resource.allow_delete_archived_statistics
                    )
                    retained_members = set()
                    # Check identities before synthesizing omitted rows or applying filters.
                    returned = standings.get("result") or {}
                    partial_standings = (
                        standings.get("keep_results")
                        or standings.get("keep_results_to_skip")
                        or without_delete_statistics
                        or any(row.get("_skip_update") for row in returned.values())
                    )
                    if with_stats and not no_update_results and (keep_rating_fields or partial_standings):
                        retained_members = snapshot.refresh(contest, keep_rating_fields, protect_archive)
                    skip_not_solving = get_item(resource, "info.standings.skip_not_solving")
                    if standings_filters := get_item(contest, "info.standings.filters"):
                        result = standings.setdefault("result", {})
                        changed = False
                        for member in list(result.keys()):
                            row = result[member]
                            for filter_ in standings_filters:
                                if (value := row.get(filter_["field"])) and not re.search(filter_["regex"], value):
                                    result.pop(member)
                                    # A rating-only row has no score and would also be filtered below.
                                    if skip_not_solving:
                                        retained_members.discard(row.get("member", member))
                                    changed = True
                                    break
                        if changed:
                            rows = [row for row in result.values() if row.get("place")]
                            rows.sort(key=lambda row: row["place"])
                            last_place, last_rank = None, None
                            for rank, row in enumerate(rows, start=1):
                                if last_place != row["place"]:
                                    last_place, last_rank = row["place"], rank
                                row["place"] = last_rank

                    # Filtered participants count as omissions for rating history. Later rules
                    # such as skip_not_solving can still remove a returned participant.
                    returned_rated = set()
                    if retained_members:
                        returned_rated = retained_members.intersection(
                            row.get("member", key) for key, row in returned.items()
                        )
                        retained_members.difference_update(returned_rated)

                    if standings_modifiers := get_item(contest, "info.standings.modifiers"):
                        result = standings.setdefault("result", {})
                        for row in result.values():
                            for modifier in standings_modifiers:
                                if (value := row.get(modifier["field"])) and (
                                    match := re.search(modifier["regex"], value)
                                ):
                                    row[modifier["field"]] = match.group("value")

                    keep_results = standings.pop("keep_results", False)
                    # A temporarily unavailable table carries scheduling and visibility
                    # metadata only. It cannot revoke awards or change previous results.
                    unavailable = keep_results and standings.get("action") == "skip" and not has_standings_result
                    skip_instead_update = standings.pop("keep_results_to_skip", False)
                    omitted_rows = {}
                    reset_place_ids = set()
                    if resource.has_upsolving or keep_results or skip_instead_update:
                        result = standings.setdefault("result", {})
                        page_keys = {row.get("member", key): key for key, row in result.items()}

                    def add_omitted_row(member, row):
                        key = available_result_key(result, member)
                        omitted_rows[key] = result[key] = row

                    if resource.has_upsolving:
                        for member, row in statistics_by_key.items():
                            result_row = result[page_keys[member]] if member in page_keys else None
                            saved_details = snapshot.details[member]
                            has_skip_stats = row.get("_no_update_n_contests") and saved_details["_no_update_n_contests"]
                            if result_row is None:
                                # A missing row on a partial page can have a score without
                                # problem details. Let the page policy preserve that score.
                                if (keep_results or skip_instead_update) and not has_skip_stats:
                                    continue
                                has_problem_result = any("result" in p for p in row.get("problems", {}).values())
                                if has_problem_result:
                                    continue
                                has_rating_field = any(field in row for field in Resource.ALL_RATING_FIELDS)
                                if (
                                    protect_archive
                                    and keep_rating_fields
                                    and has_rating_field
                                    and not saved_details["_no_update_n_contests"]
                                    and member not in retained_members
                                ):
                                    # A rating received during the fetch cannot exempt a counted
                                    # participant from the archive guard, even without problem data.
                                    continue
                                if has_rating_field or has_skip_stats:
                                    statistics_to_delete.remove(saved_details["pk"])
                                    if saved_details["_no_update_n_contests"]:
                                        skipped_filter_ids.add(saved_details["pk"])
                                    else:
                                        retained_members.add(member)
                                    contest_log_counter["skip_no_update"] += 1
                                    continue
                                row = copy.deepcopy(row)
                                row["member"] = member
                                row["_no_update_n_contests"] = True
                                add_omitted_row(member, row)
                            elif (
                                result_row.get("_no_update_n_contests")
                                and canonize(result_row.get("problems")) == canonize(row.get("problems"))
                                and (
                                    "solving" not in result_row
                                    or isclose(result_row["solving"], saved_details["score"])
                                )
                                and (
                                    "place" not in result_row or str(result_row["place"]) == str(saved_details["place"])
                                )
                                and has_skip_stats
                            ):
                                statistics_to_delete.remove(saved_details["pk"])
                                skipped_filter_ids.add(saved_details["pk"])
                                contest_log_counter["skip_no_update"] += 1
                                result.pop(page_keys[member])

                    previous_medals = contest.info.get("standings", {}).get("medals")
                    omitted_page_ids = set()
                    parsed_percentage = standings.pop("parsed_percentage", None)
                    if (
                        not with_stats
                        and statistics_to_delete
                        and (
                            keep_results
                            or skip_instead_update
                            or any(row.get("_skip_update") for row in standings.get("result", {}).values())
                        )
                    ):
                        raise ExceptionParseStandings(
                            "Cannot apply partial standings over saved results with --no-stats",
                            preserve_reparse=True,
                        )
                    reset_place = not unavailable and parsed_percentage and not contest.parsed_percentage

                    def preserve_page_omission(member):
                        saved_details = snapshot.details[member]
                        pk = saved_details["pk"]
                        if pk in statistics_to_delete:
                            statistics_to_delete.remove(pk)
                            row = copy.deepcopy(statistics_by_key[member])
                            row["member"] = member
                            if skip_instead_update:
                                row["solving"] = saved_details["score"]
                                for problem in row.get("problems", {}).values():
                                    if not problem.get("_first_ac_declared") and not problem.get("first_ac_of_all"):
                                        problem.pop("first_ac", None)
                                        problem.pop("_first_ac_declared", None)
                                if saved_details["place"]:
                                    # This row is synthesized from the previous standings. Its
                                    # automatic award is not an explicit medal for a guest.
                                    for field in automatic_medal(row, previous_medals or ()):
                                        row.pop(field)
                                    row["_last_place"] = saved_details["place"]
                                    row["place"] = None
                                row["_no_update_n_contests"] = True
                                contest_log_counter["skip_instead_update"] += 1
                            else:
                                row["_skip_update"] = True
                                omitted_page_ids.add(pk)
                                contest_log_counter["skip_update"] += 1
                            add_omitted_row(member, row)
                            if reset_place:
                                row.pop("place", None)
                                if saved_details["place"] is not None:
                                    reset_place_ids.add(pk)

                    if keep_results or skip_instead_update:
                        for member in statistics_by_key:
                            if member not in page_keys:
                                preserve_page_omission(member)

                    if skip_not_solving:
                        result = standings.setdefault("result", {})
                        for member in list(result):
                            row = result[member]
                            if not row.get("_skip_update") and not row.get("solving"):
                                contest_log_counter["skip_not_solving"] += 1
                                result.pop(member)

                    if get_item(resource, "info.standings.skip_country"):
                        result = standings.setdefault("result", {})
                        for row in result.values():
                            if "country" in row:
                                row["__country"] = row.pop("country")
                                contest_log_counter["skip_country"] += 1

                    update_fields = []
                    for field, attr in (
                        ("url", "standings_url"),
                        ("contest_url", "url"),
                        ("title", "title"),
                        ("invisible", "invisible"),
                        ("duration_in_secs", "duration_in_secs"),
                        ("kind", "kind"),
                        ("standings_kind", "standings_kind"),
                        ("is_rated", "is_rated"),
                        ("has_hidden_results", "has_hidden_results"),
                        ("submissions_info", "submissions_info"),
                        ("variables", "variables"),
                        ("elimination_tournament_info", "elimination_tournament_info"),
                    ):
                        if attr == "submissions_info" and no_update_results:
                            continue
                        if attr == "has_hidden_results" and specific_users:
                            continue
                        if field in standings and standings[field] != getattr(contest, attr):
                            setattr(contest, attr, standings[field])
                            update_fields.append(attr)
                    if parsed_percentage is not None:
                        contest.parsed_percentage = parsed_percentage if parsed_percentage < 100 else None
                        if contest.parsed_percentage:
                            self.logger.info(f"parsed percentage = {contest.parsed_percentage}")
                        update_fields.append("parsed_percentage")
                    if update_fields:
                        contest.save(update_fields=update_fields)

                    if "series" in standings:
                        contest.set_series(standings.pop("series"))

                    if "options" in standings:
                        contest_options = contest.info.get("standings", {})
                        standings_options = dict(contest_options)
                        standings_options.update(standings.pop("options"))

                        options_groups = [(contest_options, standings_options)]
                        for account_type, previous_options in contest_options.get("account_type_fields", {}).items():
                            current_options = standings_options.setdefault("account_type_fields", {}).setdefault(
                                account_type, {}
                            )
                            options_groups.append((previous_options, current_options))
                        for previous_options, current_options in options_groups:
                            canonized_fixed_fields = {canonize(f) for f in current_options.get("fixed_fields", [])}
                            for field in previous_options.get("fixed_fields", []):
                                canonize_field = canonize(field)
                                if canonize_field not in canonized_fixed_fields:
                                    canonized_fixed_fields.add(canonize_field)
                                    current_options.setdefault("fixed_fields", []).append(field)

                        if canonize(standings_options) != canonize(contest_options):
                            contest.info["standings"] = standings_options
                            contest.save(update_fields=["info"])

                    if raw_info := standings.pop("raw_info", None):
                        contest_raw_info = copy.deepcopy(contest.raw_info)
                        outdated_info = contest_raw_info.pop("_outdated", {})
                        if raw_info != contest_raw_info:
                            for k, v in raw_info.items():
                                if v == contest_raw_info.get(k):
                                    contest_raw_info.pop(k, None)
                            outdated_info.update(contest_raw_info)
                            contest_raw_info.update(raw_info)
                            if outdated_info:
                                contest_raw_info["_outdated"] = outdated_info
                            contest.raw_info = contest_raw_info
                            contest.save(update_fields=["raw_info"])

                    info_fields = standings.pop("info_fields", [])
                    if not no_update_results:
                        info_fields.extend(standings.pop("result_info_fields", []))
                    info_fields += [
                        "divisions_order",
                        "divisions_addition",
                        "advance",
                        "grouped_team",
                        "fields_values",
                        "default_problem_full_score",
                        "custom_start_time",
                        "skip_problem_rating",
                    ]
                    changed_info = {
                        key: standings[key]
                        for key in info_fields
                        if standings.get(key) is not None and standings[key] != contest.info.get(key)
                    }
                    if changed_info:
                        contest.info.update(changed_info)
                        contest.save(update_fields=["info"])

                    update_writers(
                        contest,
                        standings.pop("writers", None),
                        case_sensitive=standings.pop("writers_case_sensitive", False),
                    )

                    fields = StandingsFields(standings.pop("hidden_fields", []))

                    standings_problems = standings.pop("problems", None)
                    result = standings.setdefault("result", {})

                    if is_coming:
                        for row in result.values():
                            for field in ("place", "solving", "problems", "penalty"):
                                row.pop(field, None)
                        standings_problems = {}

                    if no_update_results:
                        if standings_problems and not no_update_problems:
                            standings_problems = plugin.merge_dict(standings_problems, contest.info.get("problems"))
                            update_problems(contest, standings_problems, force=force_problems)
                        parse_result.count += 1
                        event_log.update_status(status=EventStatus.CANCELLED, message="no_update_results")
                        if is_live_contest_event_log:
                            parse_result.status = EventStatus.CANCELLED
                            parse_result.message = "no_update_results"
                        if specific_users and not is_live_contest_event_log:
                            event_log.delete()
                        event_status = EventStatus.CANCELLED
                        result_fields["reason"] = "no_update_results"
                        continue

                    # A manual redirect can turn a reported member into an omission.
                    parse_info = contest.info.get("parse", {})
                    parse_addition = parse_info.get("addition", {})
                    original_members = []
                    if (keep_results or skip_instead_update or returned_rated) and (
                        "member" in parse_addition
                        or contest.info.get("additions")
                        or resource.has_standings_renamed_account
                    ):
                        original_members = [
                            (row, row.get("member", key))
                            for key, row in result.items()
                            if row is not omitted_rows.get(key)
                        ]

                    if resource.has_standings_renamed_account:
                        translate_standings_members(contest, result, omitted_rows)

                    skip_rating = get_item(resource, "info.standings.skip_rating")

                    # Resolve history after deletes and merges when the surviving
                    # participation depends on an earlier operation in this page.
                    defer_history = (
                        with_stats
                        and keep_rating_fields
                        and include_related
                        and not contest.info.get("additions_complete")
                    )
                    deferred_ratings = {}

                    def apply_ratings(row, saved, removed, overrides):
                        # A plugin may have copied a rating removed during the fetch.
                        if removed and any(
                            (field := fields.normalize(key)) in removed and removed[field] == value
                            for key, value in row.items()
                        ):
                            raise ContestUpdatedDuringFetch(
                                f"Contest {contest.pk} result lost rating fields during standings fetch"
                            )
                        if saved:
                            row.update({field: saved[field] for field in Resource.ALL_RATING_FIELDS if field in saved})
                        if skip_rating:
                            for field in Resource.ALL_RATING_FIELDS:
                                if field in row:
                                    row[f"__{field}"] = row.pop(field)
                                    contest_log_counter["skip_rating"] += 1
                            row.update(overrides)
                        elif overrides:
                            apply_rating_overrides(row, overrides)

                    def merge_result_ratings(key, row, overrides):
                        member = overrides.get("member", row.get("member", key))
                        omitted = row is omitted_rows.get(key)
                        if omitted and member != row["member"]:
                            # An override cannot redirect the saved result of an omitted participant.
                            overrides = {}
                            member = row["member"]
                        if not keep_rating_fields and not skip_rating:
                            row.update(overrides)
                            return
                        # Merge overrides once so the inferred change does not depend on
                        # whether an unrelated deletion deferred the history lookup.
                        if parse_addition and not omitted:
                            overrides = {k: v for k, v in overrides.items() if k not in parse_addition} | parse_addition
                        if defer_history and not omitted:
                            row.setdefault("member", key)
                            ratings = deferred_ratings[id(row)] = {}
                            for field, value in overrides.items():
                                if fields.normalize(field) in Resource.ALL_RATING_FIELDS:
                                    ratings[field] = value
                                else:
                                    row[field] = value
                            return
                        member = overrides.get("member", member)
                        saved = (
                            statistics_by_key.get(member, snapshot.history_ratings.get(member))
                            if keep_rating_fields
                            else None
                        )
                        if saved is not None:
                            row.setdefault("member", key)
                        pk = snapshot.details.get(member, {}).get("pk")
                        apply_ratings(row, saved, snapshot.removed_ratings.get(pk), overrides)

                    require_statistics_update = standings.pop("require_statistics_update", False)
                    if require_statistics_update:
                        contest.require_statistics_update()

                    if standings_counters := standings.pop("counters", {}):
                        contest_log_counter = sum_data(contest_log_counter, standings_counters)

                    plugin.apply_result_additions(
                        contest,
                        result,
                        add_missing=bool(result or specific_users),
                        update_row=merge_result_ratings if keep_rating_fields or skip_rating or omitted_rows else None,
                    )

                    # Global overrides describe incoming rows. Applying them to a saved omission
                    # can redirect it back onto the real result and overwrite the new score.
                    if parse_addition and not (keep_rating_fields or skip_rating):
                        for key, row in result.items():
                            if row is not omitted_rows.get(key):
                                row.update(parse_addition)
                    redirected = {member for row, member in original_members if row.get("member", member) != member}
                    if omitted_rows or redirected:
                        # An override or merge can supply a participant after page synthesis.
                        # Never let the placeholder overwrite the real result or recreate its old account.
                        supplied = set()
                        for key, row in result.items():
                            if row is not omitted_rows.get(key):
                                supplied.add(row["member"])
                                if not row.get("_skip_update") and row.get("action") != "delete":
                                    supplied.add(row.get("previous_member"))
                        for key, row in omitted_rows.items():
                            if key in result and result[key] is row and row["member"] in supplied:
                                result.pop(key)
                        for member in supplied & snapshot.details.keys():
                            pk = snapshot.details[member]["pk"]
                            reset_place_ids.discard(pk)
                            omitted_page_ids.discard(pk)
                        redirected.difference_update(supplied)
                        retained_members.update(redirected & returned_rated)
                        if keep_results or skip_instead_update:
                            for member in redirected & statistics_by_key.keys():
                                preserve_page_omission(member)
                        if reset_place_ids:
                            reset_standings_places(reset_place_ids, contest, resource, batch_size=STATISTICS_BATCH_SIZE)

                    for key, saved_details in snapshot.details.items():
                        statistics_by_key[key].update(saved_details)

                    resource_statistics = resource.info.get("statistics") or {}
                    wait_rating = resource_statistics.get("wait_rating") or {}
                    rating_candidates = defaultdict(dict)
                    rating_check_time = now + timedelta(minutes=10)
                    title_re = wait_rating.get("title_re")
                    check_rating = (
                        "days" in wait_rating
                        and contest.end_time + timedelta(days=wait_rating["days"]) > now
                        and (not title_re or re.search(title_re, contest.title))
                    )
                    has_hidden = standings.pop("has_hidden", False)
                    with_link_accounts = standings.pop("link_accounts", False)
                    is_major_kind = resource.is_major_kind(contest.kind)
                    custom_fields_types = standings.pop("fields_types", {})
                    has_more_solving = bool(contest.info.get("_more_solving"))
                    updated_statistics_ids = {}
                    contest_timeline = contest.get_timeline_info()
                    lazy_fetch_accounts = standings.pop("lazy_fetch_accounts", False)

                    saved_rating_additions = {}
                    rating_calculation = contest.info.get("_rating_calculation") or {}
                    if rating_calculation.get("algorithm") == ELO_MMR_ALGORITHM and get_item(
                        rating_calculation, "config.save_rating"
                    ):
                        statistics_with_ratings = Statistics.objects.filter(
                            contest=contest,
                            **{f"rating_prediction__{ELO_MMR_STATE_FIELD}__algorithm": ELO_MMR_ALGORITHM},
                        )
                        saved_rating_additions = {
                            account_id: {
                                field: value for field, value in zip(ELO_MMR_RATING_FIELDS, values) if value is not None
                            }
                            for account_id, *values in statistics_with_ratings.values_list(
                                "account_id", *(f"rating_prediction__{field}" for field in ELO_MMR_RATING_FIELDS)
                            )
                        }

                    results = []
                    if not unavailable and (result or specific_users):
                        calculate_time = False
                        medals_skip = defaultdict(set)
                        medals_skip_places = defaultdict(int)
                        # A page may omit definitions without changing the saved division boundaries.
                        definitions = contest.info.get("problems") if standings_problems is None else standings_problems
                        grouped = bool(definitions and "division" in definitions)

                        default_division = contest.info.get("default_division")
                        skipped_members = set()
                        deleted_accounts = False

                        for row in result.values():
                            for k, v in row.items():
                                if isinstance(v, str) and chr(0x00) in v:
                                    row[k] = v.replace(chr(0x00), "")
                            if retained_members:
                                # Partial results, overrides and renames can supply an omitted member.
                                retained_members.discard(row["member"])

                            account_action = row.pop("action", None)
                            if account_action == "delete":
                                accounts_to_delete = Account.objects.filter(resource=resource, key=row["member"])
                                delete_accounts(accounts_to_delete, locked_resources=locked_resources)
                                deleted_accounts = True
                                continue

                            if row.get("_skip_update"):
                                if row["member"] in statistics_by_key:
                                    skipped_members.add(row["member"])
                                continue

                            retained_members.discard(row.get("previous_member"))
                            if default_division:
                                row.setdefault("division", default_division)

                            member = row["member"]
                            if snapshot.changed_problems:
                                snapshot.check_problems(contest, row, statistics_by_key.get(member))
                            results.append(row)

                        if deleted_accounts and omitted_rows:
                            # Do not recreate an omitted account deleted by a related account's cascade.
                            surviving_keys = set(statistics.values_list("account__key", flat=True))
                            removed = {id(row) for row in omitted_rows.values() if row["member"] not in surviving_keys}
                            results = [row for row in results if id(row) not in removed]

                        # A skip may supply only a member key. Count the saved result after deletions.
                        returned_members = {row["member"] for row in results}
                        rename_sources = {row["previous_member"] for row in results if row.get("previous_member")}
                        if skipped_members:
                            skipped_members.difference_update(returned_members)
                            skipped_members.difference_update(rename_sources)
                            retained_members.update(skipped_members)
                        # Only an explicit skip freezes awards. Other pages can change the first solver
                        # or medal eligibility of an omitted participant without changing their result.
                        skipped_ids = {snapshot.details[key]["pk"] for key in skipped_members} - omitted_page_ids
                        # Links can change during the fetch. Check for possible cascades under the lock.
                        may_remove = bool(statistics_to_delete) and (
                            not with_stats or not returned_members.issuperset(statistics_by_key)
                        )
                        medal_options = contest.info.get("standings", {})
                        medals = medal_options.get("medals") if contest.end_time < now else None
                        # Exclusions shift the cutoff for lower places. Even a full page
                        # can arrive out of order, so resolve these awards in place order.
                        defer_awards = not specific_users and (
                            bool(retained_members)
                            or len(returned_members) != len(results)
                            or not rename_sources.isdisjoint(statistics_by_key)
                            or not rename_sources.isdisjoint(returned_members)
                            or (
                                medals
                                and (medal_options.get("medals_skip") or any(row.get("_skip_medal") for row in results))
                            )
                            or (
                                may_remove
                                and (without_delete_statistics or statistics.filter(related__isnull=False).exists())
                            )
                        )
                        summary = ProblemTotals(contest, definitions, resource_statistics, has_hidden)
                        # Deferred awards rebuild filters from the final saved rows.
                        live_filters = None if defer_awards else fields.problem_values
                        problem_totals = []
                        for row in results:
                            total = summary.prepare(row, custom_fields_types, contest_timeline)
                            if has_more_solving:
                                problem_totals.append(total)
                            if not defer_awards:
                                summary.observe(row["member"], row, bool(row.get("_no_update_n_contests")))

                        # A hidden page can clear the rules before we revoke awards on other pages.
                        if defer_awards and medals == []:
                            medals = previous_medals
                        if not defer_awards:
                            if not specific_users:
                                summary.resolve_first_accepts()
                            summary.update_contest(standings, specific_users, is_archive_contest)

                        saved_medals = (previous_medals or medals) if medals is not None else None
                        held_medal_fields = {}
                        eligible_medal_teams = set()

                        def skips_medal(member, row):
                            return row.get("_skip_medal") or member in medal_options.get("medals_skip", [])

                        def medal_for(member, row):
                            divisions = medal_options.get("medals_divisions")
                            if "place" not in row or (divisions and row.get("division") not in divisions):
                                return {}
                            place = get_number_from_str(row["place"])
                            if not place:
                                return {}
                            division = row.get("division")
                            skipped = medals_skip[division]
                            if skips_medal(member, row):
                                # Teammates share one place. Excluding only some teammates
                                # leaves the team's place occupied by the eligible members.
                                unit = row.get("medal_team", member)
                                if unit not in eligible_medal_teams and unit not in skipped:
                                    skipped.add(unit)
                                    medals_skip_places[division, place] += 1
                                return {}
                            place -= len(skipped) - medals_skip_places.get((division, place), 0)
                            for medal in medals:
                                if ("count" in medal and place <= medal["count"]) or (
                                    "score" in medal and row.get("solving", 0) >= medal["score"]
                                ):
                                    award = {"medal": medal["name"]}
                                    if "field" in medal:
                                        field = medal["field"]
                                        if (
                                            not Statistics.is_special_addition_field(field)
                                            and field not in fields.hidden
                                        ):
                                            fields.hidden_order.append(field)
                                            fields.hidden.add(field)
                                        award[field] = medal["value"]
                                        award["_medal_title_field"] = field
                                    return award
                                if "count" in medal:
                                    place -= medal["count"]
                            return {}

                        if medals and not defer_awards and not contest.has_hidden_results:
                            fields.register_medals(medals)

                        accounts = {}
                        if not lazy_fetch_accounts:
                            members = [row["member"] for row in results]
                            accounts = resource.account_set
                            if with_subscription:
                                accounts = accounts.prefetch_related(prefetch_subscribed_coders)
                            accounts = accounts.filter(key__in=members)
                            accounts = {a.key: a for a in accounts}

                        if contest.set_matched_coders_to_members:
                            matched_coders = contest.account_matchings
                            matched_coders = matched_coders.filter(account__coders=F("coder"))
                            matched_coders = matched_coders.values(
                                "name", "statistic_id", "coder__username", "coder__country"
                            )
                            matched_coders = {
                                (m["name"], m["statistic_id"]): (m["coder__username"], m["coder__country"])
                                for m in matched_coders
                            }

                        statistics_objects = Statistics.objects.select_for_update(of=("self",))
                        rating_time = min(contest.end_time, now) if is_major_kind else None
                        unchanged_ids = []
                        pending = []
                        processed_ids = {}
                        notifications = StandingsNotifications(
                            contest,
                            resource,
                            definitions,
                            contest_log_counter,
                            with_subscription,
                            with_upsolving_subscription,
                            with_versus_subscription,
                        )

                        def record_result(statistic, created, row, previous):
                            nonlocal n_statistics_total, n_statistics_created
                            n_statistics_total += 1
                            n_statistics_created += created
                            contest_log_counter["statistics_total"] += 1
                            if created:
                                contest_log_counter["statistics_created"] += 1
                            else:
                                statistics_to_delete.discard(statistic.pk)
                                # A missing rank supplied by history has become an ordinary result.
                                snapshot.history.pop(statistic.pk, None)
                            if defer_awards:
                                processed_ids[statistic.pk] = None

                            updates = {"has_first_ac": False, "problems": []}
                            updated_problems = updates["problems"]
                            problems = row.get("problems", {})
                            previous_problems = previous.get("problems", {})

                            # Removed problems need a live refresh but cannot trigger solve notifications.
                            if force_socket or (
                                to_update_socket
                                and (
                                    displayed_medal(statistic.addition) != displayed_medal(previous)
                                    or not previous_problems.keys() <= problems.keys()
                                )
                            ):
                                updated_statistics_ids[statistic.pk] = None

                            for k, problem in problems.items():
                                previous_problem = previous_problems.get(k, {})
                                if not has_problem_update(problem, previous_problem):
                                    # Refresh the live row without sending a second solve notification.
                                    if to_update_socket and any(
                                        bool(problem.get(flag)) != bool(previous_problem.get(flag))
                                        for flag in ("first_ac", "first_ac_of_all", "try_first_ac")
                                    ):
                                        updated_statistics_ids[statistic.pk] = None
                                    continue
                                if problem.get("first_ac") and not same_problem_result(problem, previous_problem):
                                    updates["has_first_ac"] = True
                                updated_problems.append(k)
                                if statistic.pk in updated_statistics_ids:
                                    continue
                                contest_log_counter["updated_statistics_problem"] += 1
                                updated_statistics_ids[statistic.pk] = None

                            for field, lhs, rhs in (
                                ("place", str(statistic.place), str(previous.get("place"))),
                                ("score", statistic.solving, previous.get("score")),
                            ):
                                if lhs != rhs and statistic.pk not in updated_statistics_ids:
                                    contest_log_counter[f"updated_statistics_{field}"] += 1
                                    updated_statistics_ids[statistic.pk] = None

                            return updates

                        def notify_result(statistic, updates, previous, submissions, *, independent):
                            if not (
                                updates["problems"] or statistic.addition.get("_subscription_messages") or submissions
                            ):
                                return
                            if defer_awards:
                                notifications.defer(
                                    statistic,
                                    updates,
                                    previous,
                                    submissions,
                                    independent=independent,
                                    before_merge=include_related,
                                )
                            else:
                                notifications.send(statistic, updates, previous, submissions)

                        def flush_results():
                            if not pending:
                                return
                            save_standings_batch(pending, rating_time, rating_updates)
                            for write in pending:
                                updates = record_result(write.statistic, write.created, write.row, write.previous)
                                if with_subscription:
                                    notify_result(write.statistic, updates, write.previous, (), independent=True)
                            pending.clear()

                        rows = iter_results_with_statistics(
                            results, accounts, statistics_objects.filter(contest=contest), flush_results
                        )
                        for index, (row, statistic, prefetched) in enumerate(
                            tqdm(rows, total=len(results), desc="update results")
                        ):
                            member = row.pop("member")
                            skip_result = bool(row.get("_no_update_n_contests"))

                            batchable = (
                                prefetched
                                and not with_link_accounts
                                and not contest.set_matched_coders_to_members
                                and not row.get("submissions")
                                and not row.get("upsolving_submissions")
                            )
                            if not batchable:
                                flush_results()

                            if lazy_fetch_accounts:
                                account = Account.objects
                                if with_subscription:
                                    account = account.prefetch_related(prefetch_subscribed_coders)
                                account, account_created = account.get_or_create(resource=resource, key=member)
                            elif member not in accounts:
                                account = resource.account_set.create(key=member)
                                accounts[member] = account
                                account_created = True
                            else:
                                account = accounts[member]
                                account_created = False

                            previous_member = row.pop("previous_member", None)
                            previous = statistics_by_key.get(member, {})
                            if previous_member and previous_member in statistics_by_key and previous_member != member:
                                previous_account = resource.account_set.filter(key=previous_member).first()
                                if previous_account:
                                    account = rename_account(
                                        previous_account, account, locked_resources=locked_resources
                                    )
                                    if with_subscription:
                                        account.subscribed_coders = list(account.coders.filter(n_subscribers__gt=0))
                                    renamed = statistics_by_key.pop(previous_member)
                                    statistic = statistics_objects.filter(contest=contest, account=account).first()
                                    if statistic and statistic.pk == renamed["pk"]:
                                        previous = statistics_by_key[member] = renamed
                                    if not lazy_fetch_accounts:
                                        accounts.pop(previous_member, None)
                                        accounts[member] = account
                                    contest_log_counter["renamed_accounts"] += 1

                            # A rename may transfer a corrected result to a key that
                            # did not refer to it when the incoming page was checked.
                            if snapshot.changed_problems and previous.get("pk") != snapshot.details.get(member, {}).get(
                                "pk"
                            ):
                                snapshot.check_problems(contest, row, previous)

                            # A targeted parse or an earlier row can change values after the fetch.
                            rating_overrides = deferred_ratings.pop(id(row), None)
                            preserve_awards = (
                                specific_users
                                and row.get("problems")
                                and not skip_result
                                and not contest.info.get("without_problem_first_ac")
                            )
                            reserved = False
                            if statistic is None and (row.get("solving") == UNCHANGED or row.get("place") == UNCHANGED):
                                # Resolve a concurrent insert before computing score-dependent fields.
                                flush_results()
                                batchable = False
                                statistic, reserved = statistics_objects.get_or_create(
                                    contest=contest,
                                    account=account,
                                    defaults={"resource": resource, "skip_in_stats": skip_result},
                                )
                            elif (
                                statistic is None
                                and not prefetched
                                and (preserve_awards or (rating_overrides is not None and not account_created))
                            ):
                                statistic = statistics_objects.filter(contest=contest, account=account).first()

                            if rating_overrides is not None:
                                apply_ratings(
                                    row,
                                    statistic.addition if statistic else None,
                                    snapshot.removed_ratings.get(statistic.pk) if statistic else None,
                                    rating_overrides,
                                )
                            if row.get("solving") == UNCHANGED:
                                row["solving"] = statistic.solving
                            if has_more_solving and "solving" in row:
                                more_solving = row["solving"] - problem_totals[index]
                                if more_solving:
                                    row["_more_solving"] = more_solving
                                else:
                                    row.pop("_more_solving", None)

                            result_submissions = row.pop("submissions", [])
                            if contest.has_submissions and not result_submissions:
                                self.logger.warning(f"Not found submissions for account = {account}")

                            result_upsolving_submissions = row.pop("upsolving_submissions", [])
                            if result_upsolving_submissions:
                                contest_log_counter["n_upsolving_submissions"] += len(result_upsolving_submissions)

                            def update_account_time():
                                if (
                                    contest.info.get("_no_update_account_time")
                                    or skip_result
                                    or contest.end_time > now
                                    or specific_users
                                ):
                                    return

                                n_rating_fields = sum(
                                    f in previous for f in ("new_rating", "rating_change", "old_rating")
                                )
                                no_rating = with_stats and n_rating_fields < 2

                                updated_delta = resource_statistics.get("account_updated_delta", {"hours": 12})
                                updated = now + timedelta(**updated_delta)

                                has_coder = wait_rating.get("has_coder")
                                top_rank_percent = wait_rating.get("top_rank_percent")
                                assert bool(has_coder is None) == bool(top_rank_percent is None)
                                if has_coder and top_rank_percent:
                                    rank = get_number_from_str(row.get("place"))
                                    n_top_rank = len(result) * top_rank_percent
                                    if (rank is None or rank > n_top_rank) and not account.coders.exists():
                                        return

                                if no_rating and wait_rating:
                                    updated = rating_check_time

                                if updated > account.updated:
                                    return

                                update_on_parsed_time = (
                                    contest.parsed_time is None or contest.parsed_time < contest.end_time
                                ) and now < contest.end_time + timedelta(days=1)

                                to_update_account = (
                                    account_created
                                    or not has_statistics
                                    or update_on_parsed_time
                                    or (update_without_new_rating and no_rating)
                                )

                                if to_update_account:
                                    contest_log_counter["account_time_update"] += 1
                                    account.updated = updated
                                    account.save(update_fields=["updated"])
                                elif no_rating and check_rating:
                                    rating_candidates[row.get("division")][account.pk] = (account.key, account.updated)

                            def save_profile(update_fields):
                                # Repeated profile data can stay in a batch. Order actual
                                # profile writes after all preceding participant changes.
                                nonlocal batchable
                                flush_results()
                                batchable = False
                                account.save(update_fields=update_fields)

                            def update_account_info():
                                nonlocal statistic
                                if contest.info.get("_push_name_instead_key"):
                                    row["_name_instead_key"] = True

                                no_update_name = row.pop("_no_update_name", False)
                                no_update_name |= "team_id" in row and "_field_update_name" not in row
                                field_update_name = row.pop("_field_update_name", "name")
                                if row.get(field_update_name):
                                    row[field_update_name] = canonize_name(row[field_update_name])
                                    if (
                                        not no_update_name
                                        and account.name != row[field_update_name]
                                        and account.key != row[field_update_name]
                                    ):
                                        account.name = row[field_update_name]
                                        save_profile(["name"])

                                country = row.get("country", None)
                                if country:
                                    country = countrier.get(country)
                                    if country and country != account.country:
                                        account.country = country
                                        save_profile(["country"])

                                contest_addition_update = row.pop("contest_addition_update", {})
                                if contest_addition_update:
                                    account_update_contest_additions(
                                        account, contest_addition_update, timedelta(days=31) if with_check else None
                                    )
                                    if statistic is not None and contest.key in contest_addition_update:
                                        # History can fill the place or change the contribution
                                        # after an early lookup. Rebase the next write on that save.
                                        statistic = statistics_objects.get(pk=statistic.pk)

                                account_info = row.pop("info", None) or {}
                                if contest.info.get("_push_name_instead_key_to_account"):
                                    account_info.setdefault("_name_instead_key", True)
                                if account_info:
                                    update_fields = []
                                    if "rating" in account_info and not is_major_kind:
                                        account_info.pop("rating")
                                    if "name" in account_info:
                                        name = account_info.pop("name")
                                        name = name if name and name != account.key else None
                                        if account.name != name:
                                            account.name = name
                                            update_fields.append("name")
                                    deleted = account_info.pop("deleted", UNCHANGED)
                                    if any(
                                        key not in account.info or canonize(account.info[key]) != canonize(value)
                                        for key, value in account_info.items()
                                    ):
                                        if not account_created:
                                            flush_results()
                                            refresh_standings_account(account)
                                        if (
                                            "rating" in account_info
                                            and "rating" in account.info
                                            and account.rating_update_time
                                            and account.rating_update_time >= rating_time
                                        ):
                                            account_info.pop("rating")
                                        account.info.update(account_info)
                                        if account_info:
                                            update_fields.append("info")
                                    if deleted != UNCHANGED and account.deleted != deleted:
                                        account.deleted = deleted
                                        update_fields.append("deleted")
                                    if update_fields:
                                        save_profile(update_fields)

                                if (last_submission := row.pop("_last_submission", None)) and (
                                    not account.last_submission or last_submission > account.last_submission
                                ):
                                    account.last_submission = last_submission
                                    save_profile(["last_submission"])

                            def update_stat_info():
                                advance = contest.info.get("advance")
                                if advance:
                                    k = "advanced"
                                    row.pop(k, None)
                                    for cond in advance["filter"]:
                                        field = cond["field"]
                                        value = row.get(field)
                                        value = get_number_from_str(value)
                                        if value is None:
                                            continue
                                        row[k] = getattr(operator, cond["operator"])(value, cond["threshold"])

                                # A plugin may copy an automatic award even on a complete page.
                                if saved_medals and "medal" in row and not skip_result and not specific_users:
                                    copied = automatic_medal(previous, saved_medals)
                                    if copied and copied.items() <= row.items():
                                        for field in copied:
                                            row.pop(field)
                                if medals and not defer_awards and not contest.has_hidden_results:
                                    award_row = row
                                    if row.get("place") == UNCHANGED and statistic:
                                        award_row = {**row, "place": statistic.place_as_int}
                                    if not skip_result or get_number_from_str(award_row.get("place")):
                                        row.pop("medal", None)
                                        row.update(medal_for(member, award_row))

                                if "is_rated" in row and not row["is_rated"]:
                                    row.pop("old_rating", None)
                                    row.pop("rating_change", None)
                                    row.pop("new_rating", None)

                            fields.update_addition_fields(
                                row, previous, parse_info.get("addition_fields", ()), contest, now
                            )
                            update_account_time()
                            update_account_info()
                            update_stat_info()
                            update_problem_values(row, None if result_submissions else live_filters)
                            if preserve_awards:
                                saved = statistic.addition if statistic else {}
                                if grouped and saved.get("division") != row.get("division"):
                                    saved = {}
                                hold_first_accepts(row, saved, targeted=True)
                            elif defer_awards and not skip_result:
                                hold_first_accepts(row, previous, targeted=False)
                            elif not specific_users and not defer_awards:
                                summary.mark_first_accepts(member, row, skip_result)
                            row.update(get_statistic_stats(row))
                            row.update(saved_rating_additions.get(account.pk, {}))
                            defaults = statistic_defaults(row, resource, fields, skip_result)
                            try_calculate_time = contest.calculate_time or (
                                contest.start_time <= now < contest.end_time
                                and not get_item(resource, "info.parse.no_calculate_time")
                                and contest.full_duration < resource.module.long_contest_idle
                                and "penalty" in fields.names
                                and is_fast_reparse
                            )
                            if medals and defer_awards:
                                held_medal_fields.pop(member, None)
                                if fields_held := hold_medal(defaults, previous, saved_medals):
                                    held_medal_fields[member] = fields_held

                            if batchable and not try_calculate_time and not needs_account_save(account):
                                created = statistic is None
                                if created:
                                    statistic = Statistics(account=account, contest=contest, **defaults)
                                else:
                                    statistic.account, statistic.contest = account, contest
                                changed = created or prepare_statistic_update(statistic, defaults)
                                if not changed:
                                    unchanged_ids.append(statistic.pk)
                                pending.append(StandingWrite(statistic, defaults, row, previous, changed, created))
                                continue

                            # Ordered writes must see all preceding rows, including their IDs.
                            flush_results()
                            save_standings_rating(account, defaults["addition"], rating_time)
                            statistic_created = False
                            if statistic is None:
                                statistic, statistic_created = statistics_objects.get_or_create(
                                    account=account, contest=contest, defaults=defaults
                                )
                            if not statistic_created:
                                statistic.account, statistic.contest = account, contest
                                if contest_timeline and try_calculate_time:
                                    calculate_time |= update_problem_times(
                                        row, statistic, contest, contest_timeline, now
                                    )
                                if prepare_statistic_update(statistic, defaults):
                                    statistic.save(update_fields=None if try_calculate_time else list(defaults))
                                else:
                                    unchanged_ids.append(statistic.pk)

                            updates = record_result(statistic, statistic_created or reserved, row, previous)

                            # A later row may rename a participation first created on this
                            # page. Such rows always take the ordered, non-batched path.
                            if member in rename_sources and member not in statistics_by_key:
                                statistics_by_key[member] = {"pk": statistic.pk}

                            if result_submissions:
                                self.update_submissions(
                                    statistic,
                                    result_submissions,
                                    contest_timeline,
                                    contest_log_counter,
                                    live_filters,
                                )
                            if with_link_accounts:
                                link_account(statistic, resource)
                            if contest.set_matched_coders_to_members:
                                set_matched_coders_to_members(statistic, matched_coders)

                            notify_result(
                                statistic, updates, previous, result_upsolving_submissions, independent=prefetched
                            )
                            if with_submissions_statistics_log:
                                upsolving = [submission["info"] for submission in result_upsolving_submissions]
                                for submissions in (result_submissions, upsolving):
                                    update_submissions_statistics_log(statistic, submissions, now, contest_log_counter)

                        # Rating history updates use modified to select recent participations.
                        for ids in batched(unchanged_ids, STATISTICS_BATCH_SIZE, strict=False):
                            Statistics.objects.filter(pk__in=ids).update(modified=timezone_now())

                        if not specific_users:
                            retained_ids = {snapshot.details[member]["pk"] for member in retained_members}
                            statistics_to_delete.difference_update(retained_ids)
                            if without_delete_statistics:
                                retained_ids.update(statistics_to_delete)

                            if (
                                statistics_to_delete
                                and not without_delete_statistics
                                and (
                                    first_deleted := Statistics.objects.filter(
                                        pk__in=statistics_to_delete, skip_in_stats=False
                                    ).first()
                                )
                            ):
                                self.logger.info(f"First deleted: {first_deleted}")
                                prefix_size = 5
                                prefix_deleted = list(statistics_to_delete)[:prefix_size]
                                prefix_deleted = ", ".join(map(str, prefix_deleted))
                                if len(statistics_to_delete) > prefix_size:
                                    prefix_deleted += ", ..."
                                self.logger.info(f"{len(statistics_to_delete)} statistics to delete: {prefix_deleted}")

                                if protect_archive:
                                    raise ExceptionParseStandings(
                                        f"archive contest has {len(statistics_to_delete)} statistics to delete"
                                    )

                                delete_info = Statistics.objects.filter(pk__in=statistics_to_delete).delete()
                                self.logger.info(f"Delete info: {delete_info}")
                                progress_bar.set_postfix(deleted=str(delete_info))
                                n_deleted, _ = delete_info
                                contest_log_counter["statistics_deleted"] += n_deleted
                            elif not without_delete_statistics:
                                # The deletion guard keeps a set containing only unofficial results.
                                skipped_filter_ids.update(statistics_to_delete)

                            # A cascade or rename can remove a candidate after the fetch.
                            if defer_awards:
                                ordered_ids = [*processed_ids, *sorted(retained_ids - processed_ids.keys())]
                                saved_rows = partial(locked_results, statistics, batch_size=STATISTICS_BATCH_SIZE)
                                medal_rows = {}
                                medal_ids = set()

                                saved = {}
                                # Rebuild summaries from surviving rows without keeping their JSON.
                                for stat in saved_rows(ordered_ids):
                                    member = stat.account.key
                                    retained = stat.pk not in processed_ids
                                    if (
                                        retained
                                        and stat.pk not in statistics_to_delete
                                        and member not in retained_members
                                    ):
                                        continue
                                    saved[stat.pk] = member
                                    addition = stat.addition
                                    summary.observe(member, addition, stat.skip_in_stats, pk=stat.pk)
                                    # An always-unplaced guest can only have an explicit medal.
                                    # A place cleared on this page may have earned an automatic one.
                                    if medals and (
                                        not stat.skip_in_stats or stat.place_as_int or stat.pk in reset_place_ids
                                    ):
                                        # Never keep the full JSON for a standings page in memory.
                                        row = {
                                            key: addition[key] for key in ("division", "_skip_medal") if key in addition
                                        }
                                        row.update(place=stat.place_as_int, solving=stat.solving)
                                        if addition.get("team_id") is not None:
                                            team = row["medal_team"] = (addition.get("division"), addition["team_id"])
                                            if not skips_medal(member, row):
                                                eligible_medal_teams.add(team)
                                        if "medal" in addition:
                                            medal_ids.add(stat.pk)
                                        medal_rows[stat.pk] = row
                                    # A medal and its custom fields may disappear on refreeze.
                                    if retained and (stat.pk not in medal_ids or stat.pk in skipped_ids):
                                        fields.retain(addition)
                                    # The standings filters query these arrays on the persisted rows.
                                    for _, field, contest_field in settings.PROBLEM_STATISTIC_FIELDS:
                                        fields.problem_values[contest_field].update(addition.get(field) or ())

                                for pk in processed_ids.keys() - saved.keys():
                                    updated_statistics_ids.pop(pk, None)
                                summary.resolve_first_accepts()
                                summary.update_contest(standings, specific_users, is_archive_contest)
                                awards = {}
                                if medals:
                                    visible = bool(medal_options.get("medals")) and not contest.has_hidden_results
                                    if visible:
                                        fields.register_medals(medals)
                                    for pk, row in sorted(medal_rows.items(), key=lambda item: item[1]["place"] or 0):
                                        member = saved[pk]
                                        # Explicit medals from the current page survive a refreeze.
                                        if not visible and pk in processed_ids and member not in held_medal_fields:
                                            continue
                                        award = medal_for(member, row) if visible else {}
                                        if award or pk in medal_ids:
                                            awards[pk] = award

                                def apply_medal(stat):
                                    if stat.pk not in awards:
                                        return False
                                    member = stat.account.key
                                    previous = stat.addition.copy()
                                    previous_fields = (
                                        held_medal_fields.get(member, ())
                                        if stat.pk in processed_ids
                                        else automatic_medal(stat.addition, saved_medals)
                                    )
                                    for field in previous_fields:
                                        stat.addition.pop(field, None)
                                    if stat.pk in processed_ids and visible:
                                        stat.addition.pop("medal", None)
                                    for field, value in awards[stat.pk].items():
                                        field = fields.normalize(field)
                                        preceding = None if stat.skip_in_stats else stat.addition.keys() - {field}
                                        fields.add_value(stat.addition, field, value, preceding)
                                    if stat.addition == previous:
                                        return False
                                    stat.medal = stat.addition.get("medal")
                                    return True

                                def changed_results():
                                    # The first pass locked these results. Reload only potential
                                    # corrections, keeping explicit skips and their timestamps intact.
                                    candidates = summary.award_check_ids | summary.winners.keys() | awards.keys()
                                    ids = (pk for pk in saved if pk in candidates and pk not in skipped_ids)
                                    for stat in saved_rows(ids):
                                        changed = summary.mark_first_accepts(stat.pk, stat.addition, stat.skip_in_stats)
                                        if changed:
                                            problems = stat.addition.get("problems", {})
                                            stat.n_first_ac = sum(bool(p.get("first_ac")) for p in problems.values())
                                        changed |= apply_medal(stat)
                                        if stat.pk not in processed_ids and stat.pk in medal_ids:
                                            fields.retain(stat.addition)
                                        if changed:
                                            updated_statistics_ids.setdefault(stat.pk, None)
                                            yield stat

                                save_standings_awards(
                                    changed_results(),
                                    contest,
                                    resource,
                                    batch_size=STATISTICS_BATCH_SIZE,
                                )
                                if to_update_socket:
                                    # Award-only changes are discovered last. Publish them in standings order.
                                    updated_statistics_ids = {pk: None for pk in saved if pk in updated_statistics_ids}

                                notifications.send_deferred(saved_rows, accounts, summary.winners, grouped)

                            # Skipped upsolving and history rows bypass both result aggregation paths.
                            # Read only their filter arrays after any cascades or renames.
                            filter_fields = {
                                f"addition__{field}": contest_field
                                for _, field, contest_field in settings.PROBLEM_STATISTIC_FIELDS
                            }
                            for ids in batched(sorted(skipped_filter_ids), STATISTICS_BATCH_SIZE, strict=False):
                                for values in statistics.filter(pk__in=ids).values_list(*filter_fields):
                                    for name, options in zip(filter_fields.values(), values, strict=True):
                                        if options:
                                            fields.problem_values[name].update(options)

                            # A refreeze can revoke the last automatic medal on an omitted page.
                            revoked = set()
                            if (
                                keep_results
                                and saved_medals
                                and (contest.has_hidden_results or saved_medals != medal_options.get("medals"))
                            ):
                                revoked = {"medal", "_medal_title_field"}
                                revoked.update(fields.normalize(m["field"]) for m in saved_medals if "field" in m)
                            fields.update_contest(
                                contest, custom_fields_types, keep_results=keep_results, revoked=revoked
                            )

                            if calculate_time and not contest.calculate_time:
                                contest.calculate_time = True

                            previous_total = contest.n_statistics
                            contest.n_statistics = summary.counts.pop("__total__", 0)
                            if snapshot.history:
                                contest.n_statistics += statistics.filter(pk__in=snapshot.history).count()
                            if contest.is_over() and (
                                contest.parsed_time is None or contest.parsed_time < contest.end_time
                            ):
                                resource.contest_update_time = now
                                resource.save(update_fields=["contest_update_time"])
                            contest.parsed_time = now

                            if not no_update_problems:
                                refresh = (
                                    defer_awards
                                    or keep_results
                                    or summary.problems
                                    or any(row.get("problems") for row in statistics_by_key.values())
                                )
                                if standings_problems is not None or (definitions and refresh):
                                    summary.save_problems(standings_problems, previous_total, force_problems)

                            contest.save()

                            if to_update_socket:
                                transaction.on_commit(
                                    partial(publish_standings, contest.pk, list(updated_statistics_ids))
                                )

                            progress_bar.set_postfix(
                                n_fields=len(contest.info["fields"]), n_updated=len(updated_statistics_ids)
                            )
                    else:
                        if standings_problems is not None and standings_problems and not no_update_problems:
                            standings_problems = plugin.merge_dict(standings_problems, contest.info.get("problems"))
                            update_problems(contest, problems=standings_problems, force=force_problems)

                    if contest_log_counter.get("statistics_subscription"):
                        send_messages()

                    if not specific_users:
                        timing_delta = None
                        if contest.full_duration < resource.module.long_contest_idle or standings.get(
                            "force_timing_statistic_delta"
                        ):
                            timing_delta = standings.get("timing_statistic_delta", timing_delta)
                        if updated_statistics_ids and contest.end_time < now < contest.end_time + timedelta(hours=1):
                            timing_delta = timing_delta or timedelta(minutes=20)
                        if contest.has_hidden_results and contest.end_time < now < contest.end_time + timedelta(days=1):
                            timing_delta = timing_delta or timedelta(minutes=60)
                        if wait_rating and not has_statistics and results and "days" in wait_rating:
                            timing_delta = timing_delta or timedelta(days=wait_rating["days"]) / 10
                        timing_delta = timedelta(**timing_delta) if isinstance(timing_delta, dict) else timing_delta
                        if is_unlimited_statistics:
                            last_action_time = contest.submissions_info.get("last_upsolving_submission_time")
                            last_action_time = arrow.get(last_action_time or contest.end_time).datetime
                            unlimited_delay_factor = resource_statistics.get("unlimited_delay_factor", 1)
                            last_action_delta = (now - last_action_time) * unlimited_delay_factor
                            last_action_delta = min(max(last_action_delta, timedelta(hours=1)), timedelta(days=1))
                            timing_delta = min_with_none(timing_delta, last_action_delta)
                        if timing_delta is not None:
                            self.logger.info(f"Statistic timing delta = {timing_delta}")
                            contest.info["_timing_statistic_delta_seconds"] = timing_delta.total_seconds()
                        else:
                            contest.info.pop("_timing_statistic_delta_seconds", None)
                        if not require_statistics_update:
                            contest.statistics_update_done()
                        contest.save()
                    else:
                        without_calculate_rating_prediction = True

                    action = standings.get("action")
                    if action is not None:
                        args = []
                        if isinstance(action, tuple):
                            action, *args = action
                        self.logger.info(f"Action {action} with {args}, contest = {contest}, url = {contest.url}")
                        if action == "delete":
                            force = standings.get("force")
                            if not force and Statistics.objects.filter(contest=contest).exists():
                                self.logger.info("No deleted. Contest have statistics")
                            elif not force and now < contest.end_time:
                                self.logger.info(f"No deleted. Try after = {contest.end_time - now}")
                            else:
                                delete_info = contest.delete()
                                self.logger.info(f"Delete info contest: {delete_info}")
                                event_status = EventStatus.COMPLETED
                                result_fields["action"] = "delete"
                                continue
                        elif action == "url":
                            contest.url = args[0]
                            contest.save(update_fields=["url"])
                        elif action == "skip":
                            contest.parsed_time = now
                            contest.save(update_fields=["parsed_time"])

                stage = "postprocess"
                if rating_candidates:
                    transaction.on_commit(
                        partial(
                            self.schedule_rating_updates,
                            contest,
                            plugin,
                            rating_candidates,
                            rating_check_time,
                            contest_log_counter,
                        )
                    )
                if not contest.statistics_update_required and contest.pk:
                    if resource.rating_prediction and not without_calculate_rating_prediction and not specific_users:
                        self.logger.info(f"Calculate rating prediction for contest = {contest}")
                        call_command("calculate_rating_prediction", contest=contest.pk)
                        contest.refresh_from_db()
                        n_calculated_rating_prediction += 1

                    if (
                        resource.has_problem_rating
                        and contest.is_finalized()
                        and not without_calculate_problem_rating
                        and not specific_users
                    ):
                        self.logger.info(f"Calculate problem rating for contest = {contest}")
                        call_command("calculate_problem_rating", contest=contest.pk, force=force_problems)
                        contest.refresh_from_db()
                        n_calculated_problem_rating += 1

                    if contest.is_finalized():
                        related_contests = [contest]
                        for related in contest.related_set.select_related("resource", "related").all():
                            related_contests.append(related)
                        for orig_contest in related_contests:
                            related_contest = orig_contest.related
                            if not related_contest:
                                continue
                            if not orig_contest.resource.has_inherit_medals_to_related:
                                continue
                            if not orig_contest.is_finalized():
                                continue
                            if not orig_contest.with_medals or related_contest.with_medals:
                                continue
                            self.logger.info(
                                f"Inherit medals to related contest = {related_contest}, from contest = {orig_contest}"
                            )
                            if related_contest.inherit_medals(orig_contest):
                                n_inherited_medals += 1

                    if contest.is_finalized() and not without_set_coder_problems:
                        if specific_users:
                            users_qs = Account.objects.filter(resource=resource, key__in=specific_users)
                            users_coders = Coder.objects.filter(Exists(users_qs.filter(pk=OuterRef("account"))))
                            users_coders = users_coders.values_list("username", flat=True)
                            if users_coders:
                                self.logger.info(f"Set coder problems for contest = {contest}, coders = {users_coders}")
                                call_command("set_coder_problems", contest=contest.pk, coders=users_coders)
                        else:
                            self.logger.info(f"Set coder problems for contest = {contest}")
                            call_command("set_coder_problems", contest=contest.pk)

                if has_standings_result:
                    parse_result.count += 1
                parsed = has_standings_result
                event_status = EventStatus.COMPLETED
            except (ContestUpdatedDuringFetch, ExceptionParseStandings, InitModuleException, ProxyLimitReached) as e:
                event_status = EventStatus.WARNING
                parse_result.status = EventStatus.WARNING
                if with_reparse and isinstance(e, ExceptionParseStandings) and not e.preserve_reparse:
                    contest.statistics_update_done()
                exception_error = str(e)
                result_fields.update(stage=stage, error_type=type(e).__name__, http_status=parser_http_status(e))
                self.logger.warning(f"parse_statistic exception: {e}")
                progress_bar.set_postfix(exception=str(e), cid=str(contest.pk))
            except Exception as e:
                event_status = EventStatus.FAILED
                parse_result.status = EventStatus.WARNING
                if isinstance(e, FailOnGetResponse) and e.code in {403}:
                    event_status = EventStatus.WARNING
                exception_error = str(e)
                result_fields.update(stage=stage, error_type=type(e).__name__, http_status=parser_http_status(e))
                error_counter[str(e)] += 1
                self.logger.debug(colored_format_exc())
                self.logger.error(f"parse_statistic exception: {e}")
                has_error = True
                if stop_on_error:
                    print(colored_format_exc())
            finally:
                log_operation(
                    "Standings parse",
                    status=event_status,
                    **operation_context,
                    duration_ms=round((monotonic() - started) * 1000),
                    **result_fields,
                )

            if not specific_users:
                module = resource.module
                delay = module.max_delay_after_end
                if contest.statistics_update_required or contest.end_time < now or not module.long_contest_divider:
                    delay = min(delay, module.delay_on_success if parsed else module.delay_on_error)
                if now < contest.end_time and module.long_contest_divider:
                    delay = min(delay, contest.full_duration / module.long_contest_divider)
                if not parsed and contest.end_time < now < contest.end_time + module.shortly_after:
                    delay = min(delay, module.delay_shortly_after)
                if now < contest.end_time < now + delay:
                    delay = min(delay, contest.end_time + (module.min_delay_after_end or timedelta(minutes=7)) - now)

                timing_statistic_delta_seconds = contest.info.get("_timing_statistic_delta_seconds")
                if is_unlimited_statistics and timing_statistic_delta_seconds and parsed:
                    delay = timedelta(seconds=timing_statistic_delta_seconds)
                elif timing_statistic_delta_seconds:
                    delay = min(delay, timedelta(seconds=timing_statistic_delta_seconds))

                contest.statistic_timing = now + delay
                contest.save(update_fields=["statistic_timing"])
                self.logger.info(f"statistics delay = {delay} ({contest.statistic_timing})")

                if parsed and not no_update_results:
                    stages = Stage.objects.filter(
                        ~Q(pk__in=stages_ids),
                        contest__start_time__lte=contest.start_time,
                        contest__end_time__gte=contest.end_time,
                        contest__resource=resource,
                    )
                    for stage in stages:
                        if Contest.objects.filter(pk=contest.pk, **stage.filter_params).exists():
                            contest_log_counter["stage"] += 1
                            stages_ids.append(stage.pk)

            n_account_time_update += contest_log_counter.get("account_time_update", 0)
            messages = []
            if contest_log_counter:
                messages += [f"log_counter = {dict(contest_log_counter)}"]
            event_message = "\n\n".join(messages)
            if is_live_contest_event_log:
                parse_result.message = event_message or None
            event_log.update(status=event_status, message=event_message, error=exception_error)
            if specific_users and not is_live_contest_event_log:
                event_log.delete()
            self.logger.info(f"log_counter = {dict(contest_log_counter)}")
        sentry_sdk.get_isolation_scope().remove_tag("resource")
        if error_counter:
            self.logger.info(f"error_counter = {dict(error_counter)}")

        @cache
        def advanced_update_stage(stage):
            exclude_stages = stage.score_params.get("advances", {}).get("exclude_stages", [])
            ret = stage.pk in stages_ids
            if exclude_stages:
                for s in Stage.objects.filter(pk__in=exclude_stages):
                    if advanced_update_stage(s):
                        ret = True
            if ret:
                try:
                    event_log = EventLog.objects.create(
                        name="parse_statistic", related=stage, status=EventStatus.IN_PROGRESS
                    )
                    stage.contest.statistic_timing = now + stage_delay
                    stage.contest.save(update_fields=["statistic_timing"])
                    update_stage(stage)
                    event_log.update_status(EventStatus.COMPLETED)
                except Exception as e:
                    parse_result.status = EventStatus.WARNING
                    event_log.update_status(EventStatus.FAILED, message=str(e))
                    raise e
            return ret

        if stages_ids:
            for stage in tqdm(Stage.objects.filter(pk__in=stages_ids), total=len(stages_ids), desc="getting stages"):
                if without_stage:
                    self.logger.info(f"Skip stage: {stage}")
                else:
                    advanced_update_stage(stage)

        progress_bar.close()

        summary_message = f"Number of parsed contests: {parse_result.count} of {parse_result.total}"
        self.logger.info(summary_message)
        if live_event_log is None or live_event_log.related_is(Resource):
            parse_result.message = summary_message
        if n_calculated_problem_rating:
            self.logger.info(
                f"Number of calculate rating problem: {n_calculated_problem_rating} of {parse_result.total}"
            )
        if n_calculated_rating_prediction:
            self.logger.info(
                f"Number of calculate rating prediction: {n_calculated_rating_prediction} of {parse_result.total}"
            )
        if n_inherited_medals:
            self.logger.info(f"Number of inherited medals: {n_inherited_medals} of {parse_result.total}")
        self.logger.info(f"Number of updated account time: {n_account_time_update}")
        self.logger.info(f"Number of created statistics: {n_statistics_created} of {n_statistics_total}")

        if live_event_log is not None:
            live_event_log.update(status=parse_result.status, message=parse_result.message)
            if specific_users:
                live_event_log.delete()

        return parse_result

    @print_sql_decorator(count_only=True)
    @analyze_db_queries()
    def handle(self, *args, **options):
        self.stdout.write(str(options))
        args = AttrDict(options)

        if args.resources:
            resources = Resource.get(args.resources)
            contests = Contest.objects.filter(resource__module__resource__in=resources)
        else:
            has_module = Module.objects.filter(resource_id=OuterRef("resource__pk"))
            contests = Contest.objects.annotate(has_module=Exists(has_module)).filter(has_module=True)
        contests = contests.order_by("start_time")

        if args.only_new:
            has_statistics = Statistics.objects.filter(contest_id=OuterRef("pk"))
            contests = contests.annotate(has_statistics=Exists(has_statistics)).filter(has_statistics=False)
            contests = contests.filter(Q(n_problems__isnull=True) | Q(n_problems=0))
            contests = contests.filter(parsed_time__isnull=True)

        if args.year:
            contests = contests.filter(start_time__year=args.year)

        if args.after:
            contests = contests.filter(start_time__gte=args.after)

        if args.stage:
            contests = contests.filter(stage__isnull=False)

        if args.division:
            contests = contests.filter(info__problems__division__isnull=False)

        if args.with_problems:
            contests = contests.exclude(problem_set=None)

        if args.updated_before:
            contests = contests.filter(updated__lt=arrow.get(args.updated_before).datetime)

        if args.with_medals:
            contests = contests.filter(with_medals=True)

        if args.reparse:
            contests = contests.filter(statistics_update_required=True)

        parse_kwargs = {
            "contests": contests,
            "previous_days": args.days,
            "limit": args.limit,
            "limit_order": args.limit_order,
            "with_check": not args.no_check_timing and not args.reparse,
            "stop_on_error": args.stop_on_error,
            "random_order": args.random_order,
            "no_update_results": args.no_update_results,
            "freshness_days": args.freshness_days,
            "before_date": args.before_date,
            "after_date": args.after_date,
            "title_regex": args.event,
            "specific_users": args.users,
            "with_stats": not args.no_stats,
            "update_without_new_rating": args.update_without_new_rating,
            "force_problems": args.force_problems,
            "force_socket": args.force_socket,
            "without_n_statistics": args.without_n_statistics,
            "contest_id": args.contest_id,
            "query": args.query,
            "without_set_coder_problems": args.without_set_coder_problems,
            "without_calculate_problem_rating": args.without_calculate_problem_rating,
            "without_calculate_rating_prediction": args.without_calculate_rating_prediction,
            "without_stage": args.without_stage,
            "without_subscriptions": args.without_subscriptions,
            "no_update_problems": args.no_update_problems,
            "is_rated": args.is_rated,
            "for_account": args.for_account,
            "with_reparse": args.reparse,
            "enabled": not args.disabled,
            "without_delete_statistics": args.without_delete_statistics,
            "allow_delete_statistics": args.allow_delete_statistics,
            "clear_submissions_info": args.clear_submissions_info,
            "split_by_resource": args.split_by_resource,
        }
        live_event_log = self._create_live_event_log(args, contests, resources if args.resources else None)
        if live_event_log is None:
            self.parse_statistic(**parse_kwargs)
            return

        with LiveLogSession(live_event_log, self.logger) as live_session:
            live_session.add_logger(LOG)
            if live_event_log.status == EventStatus.NONE:
                live_event_log.update(status=EventStatus.IN_PROGRESS, message="")
            else:
                live_event_log.update(status=EventStatus.IN_PROGRESS)
            live_session.status(EventStatus.IN_PROGRESS)
            try:
                parse_result = self.parse_statistic(live_event_log=live_event_log, **parse_kwargs)
            except BaseException as e:
                live_event_log.update(status=EventStatus.FAILED, error=str(e))
                live_session.status(EventStatus.FAILED, str(e))
                raise
            else:
                live_session.status(parse_result.status, parse_result.message)

    def _create_live_event_log(self, args, contests, resources):
        if args.split_by_resource:
            return None

        related = None
        if args.contest_id and "," not in str(args.contest_id):
            related = contests.filter(pk=args.contest_id).select_related("resource").first()
        elif resources is not None and len(resources) == 1:
            related = resources[0]
        if related is None:
            return None

        if current_job := get_current_job():
            event_log = (
                EventLog.env_objects
                .filter(
                    job_id=current_job.id,
                    name="parse_statistic",
                    status=EventStatus.NONE,
                    is_live_stream=True,
                )
                .order_by("-created")
                .first()
            )
            if event_log is not None:
                return event_log

        return EventLog.objects.create(
            name="parse_statistic",
            related=related,
            status=EventStatus.IN_PROGRESS,
            is_live_stream=True,
        )
