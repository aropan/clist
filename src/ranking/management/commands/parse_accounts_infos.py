#!/usr/bin/env python

from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from logging import getLogger
from time import monotonic

import arrow
import django_rq
import sentry_sdk
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Case, F, IntegerField, Min, Q, Value, When
from django.utils import timezone
from django_print_sql import print_sql_decorator
from tailslide import Percentile

from clist.models import Resource
from logify.live import LiveLogSession, tqdm
from logify.models import EventLog, EventStatus
from logify.rq import fail_live_event_logs, interrupt_live_event_logs, interrupt_stale_event_logs
from notification.models import Subscription
from notification.utils import compose_message_by_submissions, send_messages
from pyclist.decorators import analyze_db_queries
from pyclist.sentry import log_operation, parser_http_status
from ranking.management.modules.common import LOG
from ranking.management.modules.excepts import ExceptionParseAccounts, ProxyLimitReached
from ranking.models import Account
from ranking.standings import lock_account_resources
from ranking.utils import account_update_contest_additions, rename_account, reschedule_accounts
from true_coders.models import Coder, CoderList
from utils.attrdict import AttrDict
from utils.countrier import Countrier
from utils.mathutils import min_with_none
from utils.rq import get_resource_job_id, is_job_active
from utils.strings import sanitize_data, sanitize_text
from utils.traceback_with_vars import colored_format_exc


def add_dict_to_dict(src, dst):
    for k, v in src.items():
        if k not in dst:
            dst[k] = v
        elif isinstance(v, set):
            dst[k] |= v
        elif isinstance(v, dict):
            dst[k].update(v)
        else:
            dst[k] += v


def rating_snapshot(account):
    return account.rating, account.rating_update_time


def may_rename_from_history(account, data):
    params = data.get("contest_addition_update_params") or {}
    if not params.get("try_renaming_check") or (account and account.try_renaming_check_time is not None):
        return False
    history = data.get("contest_addition_update", params.get("update")) or {}
    if len(history) < 3:
        return False

    # renaming_check needs at least three unresolved keys. Only discount definite
    # matches here. The actual rename still validates its cascade under the locks.
    remaining = set(history)
    if account is not None:
        by = data.get("contest_addition_update_by", params.get("by")) or "key"
        fields = [by] if isinstance(by, str) else by
        columns = [f"contest__{field}" for field in fields]
        rows = account.statistics_set.filter(skip_in_stats=False).values_list(*columns)
        for row in rows.iterator():
            remaining.difference_update(row)
            if len(remaining) < 3:
                return False
    return any("_rank" in history[key] for key in remaining)


def get_subscriptions_with_upsolving(resource, account):
    query = Q()
    if account.n_subscribers:
        query |= Q(accounts=account)
    if account.has_coders:
        query |= Q(coders__in=account.coders.filter(n_subscribers__gt=0))
    if not query:
        return None
    qs = Subscription.for_upsolving
    qs = qs.filter(Q(resource__isnull=True) | Q(resource=resource))
    qs = qs.filter(query)
    return qs


def get_coderlist_value(account, func, field):
    query = Q()
    if account.n_listvalues:
        query |= Q(values__account=account)
    if account.has_coders:
        query |= Q(values__coder__in=account.coders.filter(n_listvalues__gt=0))
    if not query:
        return None
    qs = CoderList.objects.filter(**{f"{field}__isnull": False})
    qs = qs.filter(query)
    aggregation = qs.aggregate(field_value=func(field))
    return aggregation["field_value"]


@dataclass
class ParseAccountsInfosResult:
    status: EventStatus = EventStatus.COMPLETED
    message: str | None = None
    error: str | None = None

    def update_event_log(self, event_log):
        event_log.update(status=self.status, message=self.message, error=self.error)


class Command(BaseCommand):
    help = "Parsing accounts infos"

    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        self.logger = getLogger("ranking.parse.account")

    def add_arguments(self, parser):
        parser.add_argument("-r", "--resources", metavar="HOST", nargs="*", help="host name for update")
        parser.add_argument("-q", "--query", default=None, nargs="+", help="account key or name")
        parser.add_argument("-rq", "--regex-query", action="store_true", help="regex for account key or name")
        parser.add_argument("-f", "--force", action="store_true", help="get accounts with min updated time")
        parser.add_argument(
            "-l", "--limit", default=None, type=int, help="limit users for one resource (default is 1000)"
        )
        parser.add_argument("-a", "--all", action="store_true", help="get all accounts and create if needed")
        parser.add_argument("-t", "--top", action="store_true", help="top accounts priority")
        parser.add_argument("-cid", "--contest-id", default=None, type=int, help="accounts from contest")
        parser.add_argument("--update-new-year", action="store_true", help="force update new year accounts")
        parser.add_argument("--min-rating", default=None, type=int, help="minimum rating")
        parser.add_argument("--min-n-contests", default=None, type=int, help="minimum number of contests")
        parser.add_argument("--without-new", action="store_true", help="only parsed account")
        parser.add_argument("--with-field", default=None, type=str, help="only parsed account which have field")
        parser.add_argument("--reset-upsolving", action="store_true", help="reset upsolving")
        parser.add_argument("--with-coders", action="store_true", help="with coders")
        parser.add_argument("--coder-list", type=str, help="account from coder list")
        parser.add_argument("--split-by-resource", action="store_true", help="Separately for each resource")

    @print_sql_decorator(count_only=True)
    @analyze_db_queries()
    def handle(self, *args, **options):
        self.stdout.write(str(options))
        args = AttrDict(options)

        if args.resources:
            resources = Resource.get(args.resources)
            args.split_by_resource = False
        else:
            resources = Resource.available_for_update_objects
            resources = resources.filter(has_accounts_infos_update=True)

        live_event_log = self._create_live_event_log(args, resources)
        if live_event_log is None:
            self._parse_accounts_infos(args, resources)
            return

        with LiveLogSession(live_event_log, self.logger) as live_session:
            live_session.add_logger(LOG)
            live_session.status(EventStatus.IN_PROGRESS)
            try:
                parse_result = self._parse_accounts_infos(args, resources, live_event_log=live_event_log)
            except BaseException as e:
                live_event_log.update(status=EventStatus.FAILED, error=str(e))
                live_session.status(EventStatus.FAILED, str(e))
                raise
            else:
                parse_result.update_event_log(live_event_log)
                live_session.status(parse_result.status, parse_result.message)

    @sentry_sdk.isolation_scope()
    def _parse_accounts_infos(self, args, resources, live_event_log=None):
        sentry_sdk.set_tag("command", "parse_accounts_infos")
        parse_result = ParseAccountsInfosResult()
        has_custom_params = args.query or args.limit or args.all
        regular_update = not has_custom_params
        countrier = Countrier()

        now = timezone.now()
        n_total_counter = defaultdict(int)
        n_resource = 0
        active_resources = []
        for resource in resources:
            sentry_sdk.set_tag("resource", resource.host)
            resource_info = resource.info.get("accounts", {})
            if resource_info.get("skip"):
                continue

            if args.all:
                accounts = []
                total = 0
            else:
                accounts = resource.account_set

                if args.query:
                    condition = Q()
                    query_suffix = "__regex" if args.regex_query else ""
                    for query in args.query:
                        for field in ("key", "name"):
                            field_name = f"{field}{query_suffix}"
                            condition |= Q(**{field_name: query})
                    accounts = accounts.filter(condition)
                elif not args.force:
                    condition = Q(updated__isnull=False, updated__lte=now)
                    if resource_info.get("force_on_new_year") or args.update_new_year:
                        days = abs(now - now.replace(month=1, day=1)).days
                        days = min(364 - days, days)
                        if days <= 14 or args.update_new_year:
                            new_year_condition = Q(coders__isnull=False)

                            rated = accounts.filter(rating__isnull=False)
                            rating95 = rated.aggregate(rating95=Percentile("rating", 0.95))["rating95"]
                            if rating95 is not None:
                                new_year_condition |= Q(rating__gt=rating95)

                            if args.update_new_year:
                                update = accounts.filter(new_year_condition).exclude(condition).update(updated=now)
                                parse_result.message = f"update new year = {update}"
                                self.logger.info(parse_result.message)
                                return parse_result

                            condition |= new_year_condition & Q(modified__lt=now - timedelta(days=1))

                    accounts = accounts.filter(condition)

                if args.min_rating:
                    accounts = accounts.filter(rating__gte=args.min_rating)
                if args.min_n_contests:
                    accounts = accounts.filter(n_contests__gte=args.min_n_contests)
                if args.without_new:
                    accounts = accounts.exclude(info__exact={})
                if args.with_field:
                    accounts = accounts.filter(**{f"info__{args.with_field}__isnull": False})
                if args.contest_id:
                    accounts = accounts.filter(statistics__contest_id=args.contest_id)
                if args.with_coders:
                    accounts = accounts.filter(coders__isnull=False)
                if args.coder_list:
                    accounts_filter = CoderList.accounts_filter(uuids=[args.coder_list])
                    accounts = accounts.filter(accounts_filter)

            if args.split_by_resource:
                if args.all or accounts.exists():
                    active_resources.append(resource)
                continue

            if not args.all:
                total = accounts.count() if regular_update else resource.n_accounts
                if not total:
                    continue

                accounts = accounts.annotate(
                    has_coders=Case(
                        When(coders__isnull=False, then=Value(1)),
                        default=Value(0),
                        output_field=IntegerField(),
                    )
                )
                order = ["-has_coders", "updated"]
                if args.top:
                    order_field = "rating" if resource.has_rating_history else "n_contests"
                    order = [F(order_field).desc(nulls_last=True), *order]
                elif args.contest_id:
                    order = ["statistics__place_as_int", *order]
                elif args.limit:
                    order = ["updated"]
                accounts = accounts.order_by(*order)

                if args.limit or not resource_info.get("nolimit", False) or resource_info.get("limit"):
                    limit = args.limit or resource_info.get("limit") or 1000
                    accounts = accounts[:limit]
                accounts = list(accounts)

                if not accounts:
                    continue

            event_log = self._get_resource_event_log(
                live_event_log,
                resource,
                message=f"{len(accounts)} of {total} accounts",
            )
            count = 0
            n_counter = defaultdict(int)
            update_submissions_info = {}
            account = None
            exception_error = None
            event_status = EventStatus.COMPLETED
            started = monotonic()
            error_fields = {}
            pending = {a.pk: (a.key, a.updated) for a in accounts} if regular_update else {}
            n_accounts_to_update = total
            try:
                with tqdm(total=len(accounts), desc=f"getting {resource.host} (total = {total})") as pbar:
                    prior_ratings = {a.pk: rating_snapshot(a) for a in accounts}
                    infos = resource.plugin.Statistic.get_users_infos(
                        users=[a.key for a in accounts],
                        resource=resource,
                        accounts=accounts,
                        pbar=pbar,
                    )

                    if args.all:

                        def inf_none():
                            while True:
                                yield None

                        accounts = inf_none()

                    for account, data in zip(accounts, infos):
                        with transaction.atomic():
                            # Match parse_statistic before writing history or account counters.
                            # Reload after any wait so the final save includes standings changes.
                            include_related = "rename" in data or may_rename_from_history(account, data)
                            locked_resources = lock_account_resources(resource.pk, include_related=include_related)
                            n_accounts_to_update -= 1
                            concurrent_rating = False
                            if args.all:
                                member = data.pop("member")
                                account, _created = Account.objects.get_or_create(key=member, resource=resource)
                            else:
                                try:
                                    # A related account can be renamed in place while the
                                    # response for its old key waits for the resource lock.
                                    account.refresh_from_db(from_queryset=Account.objects.filter(key=account.key))
                                    concurrent_rating = prior_ratings[account.pk] != rating_snapshot(account)
                                except Account.DoesNotExist:
                                    # A concurrent rename or deletion invalidated this profile.
                                    pending.pop(account.pk, None)
                                    n_counter["skip"] += 1
                                    continue

                            if "delta" in data or "delta" in (data.get("info") or {}):
                                n_counter["deferred"] += 1
                            if data.get("skip"):  # skip to update after
                                delta = data.get("delta") or timedelta(days=100)
                                n_counter["skip"] += 1
                                account.updated = now + delta
                                account.save(update_fields=["updated"])
                                pending.pop(account.pk, None)
                                continue

                            if (deleted := data.get("delete", False)) != account.deleted:
                                account.deleted = deleted
                                account.save(update_fields=["deleted"])
                            if account.deleted:
                                if "coder" in data:
                                    account.coders.filter(username=data["coder"]).delete()
                                n_counter["deleted"] += 1
                                account.updated = now + timedelta(days=365)
                                account.save(update_fields=["deleted", "updated"])
                                if not resource.accountrenaming_set.filter(old_key=account.key).exists():
                                    deleted_count, _ = resource.accountrenaming_set.filter(new_key=account.key).delete()
                                    if deleted_count:
                                        n_counter["deleted_renaming"] += deleted_count
                                pending.pop(account.pk, None)
                                continue

                            count += 1

                            params = data.pop("contest_addition_update_params", {})
                            contest_addition_update = data.pop("contest_addition_update", params.pop("update", {}))
                            contest_addition_update_by = data.pop("contest_addition_update_by", params.pop("by", None))
                            if concurrent_rating and contest_addition_update:
                                # The response may even request clearing the freshly committed
                                # standings rating. Fetch the history again on the next run.
                                n_counter["deferred_history"] += 1
                            elif contest_addition_update:
                                bounded_refresh = (
                                    account.info and regular_update and not params.get("clear_rating_change")
                                )
                                account_update_contest_additions(
                                    account,
                                    contest_addition_update,
                                    timedelta_limit=timedelta(days=31) if bounded_refresh else None,
                                    by=contest_addition_update_by,
                                    locked_resources=locked_resources,
                                    **params,
                                )

                            if "rename" in data:
                                other, _ = Account.objects.get_or_create(resource=account.resource, key=data["rename"])
                                target_unchanged = prior_ratings.get(other.pk) == rating_snapshot(other)
                                n_counter["rename"] += 1
                                pbar.set_postfix(rename=f"{n_counter['rename']}: Rename {account} to {other}")
                                pending.pop(account.pk, None)
                                account = rename_account(account, other, locked_resources=locked_resources)
                                # An in-flight target profile also covers the source's
                                # inherited history, even if the target kept its own rating.
                                if concurrent_rating:
                                    prior_ratings[account.pk] = None
                                elif target_unchanged:
                                    prior_ratings[account.pk] = rating_snapshot(account)
                                account.updated = now
                                account.save(update_fields=["updated"])
                                pending.pop(account.pk, None)
                                continue

                            if coder_keys := data.pop("coders", []):
                                coders = Coder.objects.filter(account__resource=resource, account__key__in=coder_keys)
                                new_coders = coders.exclude(account=account).values_list("pk", flat=True)
                                if new_coders:
                                    account.coders.add(*new_coders)
                                    account.has_coders = True

                            upsolving_subscriptions = False
                            do_upsolve = resource.has_upsolving and (
                                (account.has_coders and not account.info.get("is_team"))
                                or (upsolving_subscriptions := get_subscriptions_with_upsolving(resource, account))
                            )
                            upsolve_delay = None
                            if do_upsolve:
                                pagination_size = None
                                if account.last_submission:
                                    pagination_size = (now - account.last_submission).days * 20
                                if args.reset_upsolving:
                                    account.info.pop("submissions_", None)
                                    account.submissions_info = {}
                                    pagination_size = None

                                updated_info = resource.plugin.Statistic.update_submissions(
                                    account=account,
                                    resource=resource,
                                    with_submissions=upsolving_subscriptions,
                                    pagination_size=pagination_size,
                                )
                                account.refresh_from_db()
                                upsolve_delay = updated_info.pop("delay", None)

                                if upsolving_subscriptions and (submissions := updated_info.pop("submissions", [])):
                                    already_sent = set()
                                    for subscription in upsolving_subscriptions:
                                        if subscription.notification_key in already_sent:
                                            continue
                                        already_sent.add(subscription.notification_key)

                                        message = compose_message_by_submissions(
                                            resource, account, submissions, subscription=subscription
                                        )
                                        if not message:
                                            continue
                                        subscription.send(message=message)
                                        updated_info["n_subscriptions"] += 1

                                add_dict_to_dict(updated_info, update_submissions_info)

                                if updated_info.get("n_updated") and (
                                    coders := list(account.coders.values_list("username", flat=True))
                                ):
                                    call_command(
                                        "set_coder_problems",
                                        coders=coders,
                                        resources=[resource.host],
                                        from_date=(now - timedelta(days=1)).isoformat(),
                                    )

                            info = data["info"]
                            if info.get("country"):
                                account.country = countrier.get(info["country"])
                            if "name" in info:
                                name = sanitize_text(info["name"])
                                account.name = name if name and name != account.key else None
                            delta = timedelta(**resource_info.get("delta", {"days": 365}))
                            delta = info.pop("delta", delta)
                            delta = min_with_none(delta, upsolve_delay)
                            updated_ceil = "day"

                            extra = info.pop("extra", {})
                            if isinstance(extra, dict):
                                for k, v in extra.items():
                                    if k not in info and not Account.is_special_info_field(k):
                                        info[k] = v

                            if concurrent_rating:
                                # Keep the rating paired with the new standings timestamp.
                                # The normal special-field merge below copies the current value.
                                info.pop("rating", None)
                            outdated = account.info.pop("outdated_", {})
                            special_info_fields = data.get("special_info_fields") or set()
                            for k, v in account.info.items():
                                if args.all or (
                                    k not in info and (Account.is_special_info_field(k) or k in special_info_fields)
                                ):
                                    info[k] = v
                                elif k not in info:
                                    outdated[k] = v
                                elif info[k] == outdated.get(k):
                                    outdated.pop(k, None)
                            info["outdated_"] = outdated

                            account.info = sanitize_data(info)

                            if do_upsolve and account.last_submission is not None:
                                elapsed = now - account.last_submission
                                delta_multiplier = 2
                                upsolving_delta = delta_multiplier * elapsed
                                if elapsed < timedelta(days=1) < upsolving_delta:
                                    upsolving_delta = timedelta(days=1) - elapsed
                                upsolving_delta = max(upsolving_delta, timedelta(hours=2))
                                delta = min(delta, upsolving_delta)

                            if update_delay := get_coderlist_value(account, Min, "account_update_delay"):
                                delta = min(delta, update_delay)
                                updated_ceil = "hour"

                            account.updated = (
                                now if concurrent_rating else arrow.get(now + delta).ceil(updated_ceil).datetime
                            )
                            account.save()
                            pending.pop(account.pk, None)
            except (ExceptionParseAccounts, ProxyLimitReached) as e:
                event_status = EventStatus.WARNING
                exception_error = str(e)
                error_fields.update(error_type=type(e).__name__, http_status=parser_http_status(e))
            except Exception as e:
                event_status = EventStatus.FAILED
                exception_error = str(e)
                error_fields.update(error_type=type(e).__name__, http_status=parser_http_status(e))
                self.logger.debug(colored_format_exc())
                self.logger.warning(f"resource = {resource}")
                self.logger.error(f"Parse accounts infos: {e}")

            if regular_update and n_accounts_to_update != resource.n_accounts_to_update:
                resource.n_accounts_to_update = n_accounts_to_update
                resource.save(update_fields=["n_accounts_to_update"])

            summary_status = event_status
            if pending:
                try:
                    updated = arrow.get(now + timedelta(days=1)).ceil("day").datetime
                    n_counter["reupdated"] = reschedule_accounts(resource.pk, pending, updated)
                except Exception as e:
                    error_fields["reschedule_error_type"] = type(e).__name__
                    if summary_status == EventStatus.COMPLETED:
                        summary_status = EventStatus.WARNING
                    self.logger.debug(colored_format_exc())
                    self.logger.error(f"Parse accounts infos changing update time: {e}")

            message = f"{count} of {total} accounts, {dict(n_counter)}"
            resource_result = ParseAccountsInfosResult(
                status=event_status,
                message=message,
                error=exception_error,
            )
            if event_log.is_live_stream:
                parse_result = resource_result
            else:
                resource_result.update_event_log(event_log)

            self.logger.info(f"Parsed accounts infos (resource = {resource}): {message}")
            log_operation(
                "Accounts parse",
                status=summary_status,
                resource=resource.host,
                contest_id=args.contest_id,
                event_log_id=event_log.pk,
                job_id=event_log.job_id,
                received=total - n_accounts_to_update,
                skipped=n_counter.get("skip", 0),
                deleted=n_counter.get("deleted", 0),
                duration_ms=round((monotonic() - started) * 1000),
                **error_fields,
            )
            if update_submissions_info:
                self.logger.info(f"Update submissions info: {update_submissions_info}")
                n_counter["update_submissions_info"] = update_submissions_info
            n_resource += 1
            n_counter["resource"] += 1
            add_dict_to_dict(n_counter, n_total_counter)

            if update_submissions_info.get("n_subscriptions"):
                send_messages()

        sentry_sdk.get_isolation_scope().remove_tag("resource")
        if args.split_by_resource:
            queue = django_rq.get_queue("parse_accounts")
            for resource in active_resources:
                job_id = get_resource_job_id("parse_accounts", resource.host)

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
                        "parse_accounts_infos",
                        **kwargs,
                        job_id=job_id,
                        on_failure=fail_live_event_logs,
                        on_stopped=interrupt_live_event_logs,
                    )
                    self.logger.info(f"Added {resource} parse_accounts job to queue: job = {job}")
                else:
                    self.logger.info(f"{resource} parse_accounts job is active: job = {job or job_id}")
            return parse_result

        total_update_submissions_info = n_total_counter.pop("update_submissions_info", {})
        self.logger.info(f"Total: {dict(n_total_counter)}")
        if total_update_submissions_info:
            self.logger.info(f"Total update submissions info: {total_update_submissions_info}")
        return parse_result

    @staticmethod
    def _create_live_event_log(args, resources):
        if args.split_by_resource or len(resources) != 1:
            return None
        return EventLog.objects.create(
            name="parse_accounts_infos",
            related=resources[0],
            status=EventStatus.IN_PROGRESS,
            is_live_stream=True,
        )

    @staticmethod
    def _get_resource_event_log(live_event_log, resource, message):
        if live_event_log is not None:
            live_event_log.update_message(message)
            return live_event_log
        return EventLog.objects.create(
            name="parse_accounts_infos",
            related=resource,
            status=EventStatus.IN_PROGRESS,
            message=message,
        )
