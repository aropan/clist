#!/usr/bin/env python3

from collections import defaultdict
from datetime import timedelta
from logging import getLogger
from operator import attrgetter

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F, Func, Q, TextField, Value
from django.db.models.functions import Now
from sql_util.utils import Exists

from clist.models import Contest, ProblemVerdict, Resource
from clist.templatetags.extras import get_problem_solution, is_hidden, is_partial, is_reject, is_solved
from logify.live import register_live_logger, tqdm
from logify.models import EventLog, EventStatus
from ranking.models import Statistics
from true_coders.models import Coder, CoderProblem
from utils.attrdict import AttrDict
from utils.logger import suppress_db_logging_context
from utils.timetools import datetime_from_timestamp, parse_datetime

logger = getLogger("coders.set_coder_problems")

VERDICT_FIELDS = ("contest_id", "statistic_id", "problem_key", "verdict", "upsolving", "submission_time")
verdict_values = attrgetter(*VERDICT_FIELDS)
VERDICT_CHECKS = (
    (is_solved, ProblemVerdict.SOLVED),
    (is_reject, ProblemVerdict.REJECT),
    (is_partial, ProblemVerdict.PARTIAL),
    (is_hidden, ProblemVerdict.HIDDEN),
)


def get_coder_ids(args, resources):
    coders = Coder.objects.order_by("pk")
    if args.no_filled:
        coders = coders.filter(settings__need_set_coder_problems=True)
    if args.no_virtual:
        coders = coders.exclude(is_virtual=True)
    if args.coders:
        coders = coders.filter(username__in=args.coders)
    elif args.resources:
        on_resource = Exists("account", filter=Q(account__resource__in=resources))
        if not args.contest and not args.from_date:
            on_resource |= Exists("verdicts", filter=Q(problem__resource__in=resources))
        coders = coders.filter(on_resource)
    if args.contest:
        coders = coders.filter(Exists("account", filter=Q(account__statistics__contest=args.contest)))
    if args.limit:
        coders = coders[: args.limit]
    return coders.values_list("pk", flat=True)


def group_statistics(statistics, problems):
    contest_ids = {c.pk for problem in problems for c in problem.contests.all()}
    statistics = statistics.filter(contest_id__in=contest_ids).annotate(coder_id=F("account__coders"))
    by_coder = defaultdict(lambda: defaultdict(list))
    for stat in statistics.values_list("coder_id", "contest_id", "id", "addition", "recent", named=True):
        by_coder[stat.coder_id][stat.contest_id].append(stat)
    return by_coder


def get_verdict(coder_id, problem, statistics):
    solution = get_problem_solution(problem, statistics)
    result = solution.get("result")
    for matches, value in VERDICT_CHECKS:
        if matches(result, with_upsolving=True):
            verdict = value
            upsolving = not matches(result)
            break
    else:
        return None

    if upsolving:
        result = result["upsolving"]
    contest = solution["contest"]
    if "time_in_seconds" in result:
        submission_time = contest.start_time + timedelta(seconds=result["time_in_seconds"])
    elif "submission_time" in result:
        submission_time = datetime_from_timestamp(result["submission_time"])
    else:
        submission_time = contest.end_time

    return CoderProblem(
        coder_id=coder_id,
        problem_id=problem.pk,
        contest_id=contest.pk,
        statistic_id=solution["statistic"].id,
        problem_key=solution["key"],
        verdict=verdict,
        upsolving=upsolving,
        submission_time=submission_time,
    )


class Command(BaseCommand):
    help = "Set coder problems using linked accounts"

    def add_arguments(self, parser):
        parser.add_argument("-r", "--resources", metavar="HOST", nargs="*", help="resources hosts")
        parser.add_argument("-c", "--coders", metavar="CODER", nargs="*", help="coder usernames")
        parser.add_argument("-cid", "--contest", metavar="CONTEST", help="contest id")
        parser.add_argument("-nv", "--no-virtual", action="store_true", help="exclude virtual coders")
        parser.add_argument("-nf", "--no-filled", action="store_true", help="exclude filled coders")
        parser.add_argument("-n", "--limit", type=int, help="number of coders")
        parser.add_argument("--from-date", type=parse_datetime, help="statistics modified date")

    def handle(self, *_, **options):
        self.stdout.write(str(options))
        args = AttrDict(options)
        register_live_logger(logger)

        resources = Resource.objects.order_by("pk")
        if args.resources:
            resources = resources.filter(Q(host__in=args.resources) | Q(short_host__in=args.resources))

        coder_ids = get_coder_ids(args, resources)
        self.n_created = self.n_deleted = self.n_total = 0
        event_log = None
        with suppress_db_logging_context():
            if args.contest:
                contest = Contest.objects.get(pk=args.contest)
                event_log = EventLog.objects.create(
                    name="set_coder_problems", related=contest, status=EventStatus.IN_PROGRESS
                )
                with transaction.atomic():
                    self.refresh_problems(contest, list(coder_ids), args.from_date)
            else:
                for coder_id in tqdm(coder_ids, desc="coders"):
                    self.refresh_coder(coder_id, resources, args)

        message = f"n_created = {self.n_created}, n_deleted = {self.n_deleted}, n_total = {self.n_total}"
        if event_log:
            event_log.update(status=EventStatus.COMPLETED, message=message)
        logger.info(message)

    @transaction.atomic
    def refresh_coder(self, coder_id, resources, args):
        # Claim the pending refresh before reading results. A failure restores the flag.
        if args.no_filled and not (args.coders or args.resources or args.from_date):
            Coder.objects.filter(pk=coder_id, settings__need_set_coder_problems=True).update(
                settings=F("settings") - Value("need_set_coder_problems"), modified=Now()
            )

        # After unlinking, an explicit refresh must wait for a concurrent first verdict.
        if args.from_date or not (args.coders and args.resources):
            resource_filter = Exists("account", filter=Q(coders=coder_id))
            if not args.from_date:
                resource_filter |= Exists("problem", filter=Q(verdicts__coder_id=coder_id))
            resources = resources.filter(resource_filter)
        for resource in tqdm(resources, desc="resources", leave=False):
            self.refresh_problems(resource, [coder_id], args.from_date)

    def refresh_problems(self, source: Contest | Resource, coder_ids, from_date):
        if not coder_ids:
            return

        # Contest and profile refreshes must lock the same resource before reading verdicts.
        is_contest = isinstance(source, Contest)
        resource_id = source.resource_id if is_contest else source.pk
        lock = Func(F("pk"), function="pg_advisory_xact_lock", output_field=TextField())
        Resource.objects.values_list(lock).get(pk=resource_id)

        # The cutoff selects problems, but an older result can still be the best.
        recent = Q(modified__gte=from_date) if from_date else Value(True)
        statistics = Statistics.objects.filter(account__coders__in=coder_ids).annotate(recent=recent)
        problems = source.problem_set.order_by("pk").only("key").prefetch_related("contests")
        existing = CoderProblem.objects.filter(coder_id__in=coder_ids)
        if is_contest:
            logger.info(f"contest problems = {len(problems)}, coders = {len(coder_ids)}")
            coder_ids = tqdm(coder_ids, desc="coders")
        else:
            played = statistics.filter(recent=True).values("contest_id")
            problems = problems.filter(contests__in=played).distinct()

        if is_contest or from_date:
            existing = existing.filter(problem_id__in=[problem.pk for problem in problems])
        else:
            # Include verdicts from accounts that have been unlinked.
            existing = existing.filter(problem__resource=source)

        stale = {(row.coder_id, row.problem_id): row for row in existing}
        by_coder = group_statistics(statistics, problems)
        # A contest batch shares one problem list across all participants.
        check_recent = is_contest and from_date
        changed = []
        for coder_id in coder_ids:
            coder_stats = by_coder[coder_id]
            for problem in problems:
                key = (coder_id, problem.pk)
                if check_recent and not any(
                    stat.recent for c in problem.contests.all() for stat in coder_stats.get(c.pk, ())
                ):
                    stale.pop(key, None)
                    continue

                row = get_verdict(coder_id, problem, coder_stats)
                if row is None:
                    continue
                previous = stale.pop(key, None)
                self.n_total += 1
                self.n_created += previous is None
                if previous is None or verdict_values(row) != verdict_values(previous):
                    changed.append(row)

        self.save_verdicts(changed, stale)

    def save_verdicts(self, changed, stale):
        if changed:
            CoderProblem.objects.bulk_create(
                changed,
                batch_size=1000,
                update_conflicts=True,
                unique_fields=["coder", "problem"],
                update_fields=[*VERDICT_FIELDS, "modified"],
            )
        if stale:
            self.n_deleted += len(stale)
            CoderProblem.objects.filter(pk__in=[row.pk for row in stale.values()]).delete()
