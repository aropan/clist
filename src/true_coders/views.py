import collections
import functools
import json
import logging
import operator
import re
from collections import Counter
from datetime import timedelta
from uuid import uuid4

import django_rq
import humanize
import pytz
from django.apps import apps
from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import router, transaction
from django.db.models import (
    BigIntegerField,
    BooleanField,
    Case,
    Count,
    F,
    FloatField,
    Func,
    IntegerField,
    JSONField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.deletion import Collector
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.views.decorators.http import require_http_methods
from django_countries import countries
from django_ratelimit.core import get_usage
from django_super_deduper.merge import MergedModelInstance
from el_pagination.decorators import page_template, page_templates
from guardian.shortcuts import get_objects_for_user
from sql_util.utils import Exists, SubqueryCount, SubqueryMax, SubquerySum
from tastypie.models import ApiKey

from clist.models import Contest, ContestSeries, ProblemTag, Promotion, Resource
from clist.templatetags.extras import (
    ROUND_STANDINGS_URL_PATTERN,
    accounts_split,
    allowed_redirect,
    as_number,
    asfloat,
    format_time,
    get_division_problems,
    get_item,
    get_problem_short,
    get_timezones,
    has_update_statistics_permission,
    is_private_field,
    is_rating_prediction_field,
    is_yes,
    query_transform,
    quote_url,
    relative_url,
    url_transform,
)
from clist.templatetags.extras import slug as slugify
from clist.utils import update_accounts_by_coders
from clist.views import get_timeformat, get_timezone, main
from events.models import Team, TeamStatus
from favorites.models import Activity
from logify.access import can_view_live_related
from logify.models import EventLog, EventStatus
from logify.rq import fail_live_event_logs, interrupt_live_event_logs
from my_oauth.models import Service
from notes.models import Note
from notification.forms import Notification, NotificationForm
from notification.models import Calendar, NotificationMessage, Subscription
from notification.rendering import format_inbox_link
from notification.utils import compose_message_by_problems, compose_message_by_submissions, send_messages
from pyclist.decorators import context_pagination
from pyclist.middleware import RedirectException
from ranking.models import (
    Account,
    AccountRenaming,
    AccountVerification,
    Rating,
    Statistics,
    VerifiedAccount,
    VirtualStart,
)
from ranking.standings import AccountResourcesChanged, lock_account_resources
from ranking.utils import rename_account
from tg.bot import Bot
from tg.models import Chat
from true_coders.models import AccessLevel, Coder, CoderList, Filter, ListGroup, ListValue, Organization, Party
from true_coders.utils import add_query_to_chat, get_or_set_upsolving_filter
from utils.chart import make_chart
from utils.db import get_order_by
from utils.json_field import JSONF, IntegerJSONF, JsonJSONF
from utils.regex import get_icontains_filter, get_iregex_filter

logger = logging.getLogger(__name__)

PROFILE_CONTESTS_PAGING_TEMPLATE = "profile_contests_paging.html"
PROFILE_WRITERS_PAGING_TEMPLATE = "profile_writers_paging.html"
PROFILE_PAGING_TEMPLATES = frozenset({PROFILE_CONTESTS_PAGING_TEMPLATE, PROFILE_WRITERS_PAGING_TEMPLATE})
MAX_ACCOUNTS_TO_RENAME = 100


def get_medals_for_profile_context(statistics):
    qs = (
        statistics
        .select_related("contest")
        .filter(addition__medal__isnull=False)
        .order_by("-contest__end_time", "-contest_id")
    )
    resource_medals = {}
    account_medals = {}
    for stat in qs:
        if not stat.contest.related_id:
            resource_medals.setdefault(stat.contest.resource_id, []).append(stat)
        account_medals.setdefault(stat.account_id, []).append(stat)

    def group_medals(medals_dict, n_fixed=3):
        ret = {}
        for k, medals in medals_dict.items():
            grouped_medals = medals[:n_fixed]
            medals = [(stat.addition["medal"].lower(), stat) for stat in medals[n_fixed:]]
            while medals:
                next_medal, _ = medals[0]
                filtered = [stat for (medal, stat) in medals if next_medal == medal]
                if len(filtered) == 1:
                    grouped_medals.append(filtered[0])
                else:
                    grouped_medals.append({"medal": next_medal, "medals": filtered})
                medals = [(medal, stat) for (medal, stat) in medals if next_medal != medal]
            ret[k] = grouped_medals
        return ret

    return {
        "resource_medals": group_medals(resource_medals),
        "account_medals": group_medals(account_medals),
    }


def get_profile_context(request, statistics, writers, resources, template):
    visible_contests = Contest.objects.for_viewer(request.user, published_stages=True)
    statistics = statistics.filter(contest__in=visible_contests)
    writers = writers.filter(pk__in=visible_contests)
    skip_aggregates = template in PROFILE_PAGING_TEMPLATES
    with_writers = template != PROFILE_CONTESTS_PAGING_TEMPLATE
    context = {}
    if not skip_aggregates:
        context.update(get_medals_for_profile_context(statistics))
    context_params = context.setdefault("params", {})

    statistics = statistics.select_related("contest", "contest__resource", "account").order_by(
        "-contest__end_time", "-contest__id"
    )

    search = request.GET.get("search")
    filters = {}
    if search:
        filt = get_iregex_filter(
            search,
            "contest__title",
            "contest__resource__host",
            mapping={
                "writer": {"fields": ["contest__info__writers__contains"]},
                "contest": {"fields": ["contest__title__iregex"]},
                "resource": {"fields": ["contest__resource__host"]},
                "account": {"fields": ["account__key"]},
                "type": {"fields": ["contest__kind"]},
                "medal": {
                    "fields": ["addition__medal"],
                    "func": lambda v: False if not v or v == "any" else v,
                    "suff": lambda v: "__isnull" if v is False else "",
                },
                "stage": {"fields": ["contest__stage"], "suff": "__isnull", "func": lambda v: not is_yes(v)},
                "place": {
                    "fields": ["place_as_int"],
                    "func": lambda v: [4, 5, 6, 7, 8, 9, 10] if v == "T10" else int(v),
                    "suff": lambda v: "__in" if isinstance(v, list) else "",
                    "allowed_suff": ["", "in", "gte", "lte"],
                },
                "cid": {"fields": ["contest_id"], "func": lambda v: int(v)},
                "rid": {"fields": ["contest__resource_id"], "func": lambda v: int(v)},
            },
            values=filters,
            logger=request.logger,
        )
        statistics = statistics.filter(filt)

        filter_resources = filters.pop("resource", [])
        if not filter_resources:
            field = "contest__resource__host"
            filter_resources = list(statistics.order_by(field).distinct(field).values_list(field, flat=True))

        if filter_resources:
            conditions = [Q(host=host) for host in filter_resources]
            resources = resources.filter(functools.reduce(operator.ior, conditions))

    query_resources = request.get_filtered_list("resource")
    if query_resources:
        statistics = statistics.filter(contest__resource_id__in=query_resources)
        resources = resources.filter(pk__in=query_resources)
        context_params["resources"] = list(Resource.objects.filter(pk__in=query_resources))

    upsolving_filter = get_or_set_upsolving_filter(request)
    if not upsolving_filter:
        statistics = statistics.filter(Q(skip_in_stats=False) | Q(contest__stage__isnull=False))
    context_params["upsolving"] = upsolving_filter

    history_resources = []
    if not skip_aggregates:
        rated_stats = (
            statistics
            .filter(
                Q(addition__new_rating__isnull=False)
                | Q(addition__rating_change__isnull=False)
                | Q(addition___rating_data__isnull=False)
            )
            .order_by()
            .distinct("contest__resource__host", "contest__kind", "account_id")
        )

        external_ratings = (
            statistics
            .filter(
                contest__resource__has_rating_history=True,
                contest__resource__info__ratings__external=True,
                account__info___rating_data__isnull=False,
            )
            .order_by()
            .distinct("contest__resource__host", "account_id")
        )

        kinds_resources = collections.defaultdict(dict)
        major_kind = None
        for stat in rated_stats.union(external_ratings):
            account_id = stat.account_id
            resource = stat.contest.resource
            kind = stat.contest.kind
            kind = major_kind if resource.is_major_kind(kind) or get_item(resource, "info.ratings.external") else kind
            kind_resource_key = (kind, account_id)
            kinds_resources[resource.pk][kind_resource_key] = {
                "host": resource.host,
                "pk": resource.pk,
                "icon": resource.icon_file.name,
                "kind": kind,
                "account_pk": account_id,
                "account_name": stat.account.short_display(resource=resource, name=stat.addition.get("name")),
            }
        for resource in resources.filter(has_rating_history=True):
            values = list(kinds_resources[resource.pk].values())
            values.sort(key=lambda x: (x["kind"] != major_kind, x["kind"], x["account_pk"]))
            history_resources.extend(values)

    resources = list(resources)
    search_resource = resources[0] if len(resources) == 1 else None

    if with_writers:
        if search_resource:
            writers = writers.filter(resource=search_resource)
        writers = writers.order_by("-end_time", "-id")
        writers = writers.annotate(has_statistics=Exists("statistics"))
    else:
        writers = writers.none()

    if not search_resource:
        statistics = statistics.filter(contest__invisible=False)

    # custom fields
    statistics_fields = None
    has_rating_prediction_field = False
    if search_resource:
        view_all_statistics_fields = request.user.has_perm("ranking.view_statistics_fields")
        fields_types = search_resource.statistics_fields.get("types", {})
        options = sorted(fields_types.keys())
        options += django_settings.STANDINGS_STATISTIC_FIELDS
        fields = request.GET.getlist("field")
        if view_all_statistics_fields:
            for field in fields:
                if field and field not in options:
                    options.append(field)
        statistics_fields = {
            "values": [v for v in fields if v and v in options],
            "types": fields_types,
            "options": options,
            "noajax": True,
            "nogroupby": True,
            "nourl": True,
            "allow_new": view_all_statistics_fields,
        }
        has_rating_prediction_field = any(is_rating_prediction_field(v) for v in statistics_fields["values"])

    if not resources:
        writers = writers.none()
        statistics = statistics.none()

    context.update({
        "statistics": statistics,
        "writers": writers,
        "resources": list(resources),
        "two_columns": len(resources) > 1,
        "history_resources": history_resources,
        "has_combined_history": len({hr["pk"] for hr in history_resources}) > 1,
        "show_history_ratings": not skip_aggregates and not filters,
        "search_resource": search_resource,
        "timezone": get_timezone(request),
        "timeformat": get_timeformat(request),
        "statistics_fields": statistics_fields,
        "has_rating_prediction_field": has_rating_prediction_field,
    })

    if not skip_aggregates:
        qs = statistics.annotate(date=F("contest__start_time"))
        qs = qs.filter(place__isnull=False).order_by()
        qs = qs.filter(contest__resource__skip_for_contests_chart=False)
        context["contests_chart"] = make_chart(qs, field="date", n_bins=21, norm_value=timedelta(days=1))

    return context


@login_required
def my_profile(request):
    url = reverse("coder:profile", args=[request.user.coder.username])
    query = query_transform(request)
    if query:
        url += "?" + query
    return HttpResponseRedirect(url)


@page_template("coders_paging.html")
@context_pagination()
def coders(request, template="coders.html"):
    coders = Coder.objects.select_related("user")
    params = {}

    search = request.GET.get("search")
    if search:
        filt = get_iregex_filter(
            search,
            "username",
            "first_name_native",
            "last_name_native",
            "middle_name_native",
            "user__first_name",
            "user__last_name",
            logger=request.logger,
        )
        coders = coders.filter(filt)

    countries = request.GET.getlist("country")
    countries = {c for c in countries if c}
    if countries:
        coders = coders.annotate(filter_country=Exists("account", filter=Q(account__country__in=countries)))
        coders = coders.filter(Q(country__in=countries) | Q(filter_country=True))
        params["countries"] = countries

    if coder_kind := request.GET.get("coder_kind"):
        coders = Coder.apply_coder_kind(coders, coder_kind, logger=request.logger)
        params["coder_kind"] = coder_kind

    chat_fields = None
    view_coder_chat = None
    if request.user.is_authenticated:
        coder = request.user.coder
        chats = coder.chats.all()
        if chats:
            options_values = {c.chat_id: c.title for c in chats}
            chat_fields = {
                "values": [v for v in request.GET.getlist("chat") if v and v in options_values],
                "options": options_values,
                "noajax": True,
                "nogroupby": True,
                "nourl": True,
            }

            filt = Q()
            for value in chat_fields["values"]:
                chat = Chat.objects.filter(chat_id=value, is_group=True).first()
                filt |= Q(pk__in=chat.coders.all())
            coders = coders.filter(filt)

            if request.user.has_perm("true_coders.view_coder_chat") and chat_fields["values"]:
                view_coder_chat = True
                coders = coders.prefetch_related(
                    Prefetch(
                        "chat_set",
                        queryset=Chat.objects.filter(is_group=False),
                        to_attr="non_group_chats",
                    )
                )
    else:
        coder = None

    list_uuids = [v for v in request.GET.getlist("list") if v]
    if list_uuids:
        coder_filter = CoderList.coders_filter(list_uuids, coder=coder, logger=request.logger)
        coders = coders.filter(coder_filter)

    resources = request.get_resources()
    if resources:
        for r in resources:
            field = get_item(r.info, "ratings.chartjs.coloring_field")
            if field:
                field = Cast(KeyTextTransform(field, "account__info"), IntegerField())
                coders = coders.annotate(**{f"{r.pk}_coloring_rating": SubqueryMax(field, filter=Q(resource=r))})
            coders = coders.annotate(**{f"{r.pk}_rating": SubqueryMax("account__rating", filter=Q(resource=r))})
            coders = coders.annotate(**{f"{r.pk}_n_contests": SubquerySum("account__n_contests", filter=Q(resource=r))})
        params["resources"] = resources

    filtered_stats = filter_contests_with_advanced_to_stats(request, params)
    if filtered_stats:
        coders = coders.annotate(
            has_contest_account=Exists(filtered_stats["accounts"].filter(coders=OuterRef("id")))
        ).filter(has_contest_account=True)

    custom_fields = None
    if len(resources) == 1:
        resource = resources[0]
        options = list(resource.accounts_fields_types.keys())
        custom_fields = {
            "values": [v for v in request.GET.getlist("field") if v and v in options],
            "options": options,
            "noajax": True,
            "nogroupby": True,
            "nourl": True,
        }
        coders = coders.prefetch_related(
            Prefetch(
                "account_set",
                queryset=resource.account_set.order_by("-n_contests"),
                to_attr="resource_account",
            )
        )

    # ordering
    orderby = request.GET.get("sort_column") or []
    order = request.GET.get("sort_order") if orderby else None
    if orderby in ["username", "global_rating", "created", "n_accounts", "n_contests"]:
        pass
    elif orderby and orderby.startswith("resource_"):
        _, pk = orderby.split("_")
        if pk.isdigit() and int(pk) in [r.pk for r in params.get("resources", [])]:
            orderby = [f"{pk}_rating", f"{pk}_n_contests"]
        else:
            orderby = []
    elif orderby:
        request.logger.error(f"Not found `{orderby}` column for sorting")
        orderby = []
    orderby = orderby if not orderby or isinstance(orderby, list) else [orderby]

    context = {}
    if orderby:
        context["row_number_field"] = orderby[0]
        context["row_number_operator"] = "__gt" if order == "desc" else "__lt"

    if order in ["asc", "desc"]:
        orderby = [get_order_by(o, order) for o in orderby]
    elif order:
        request.logger.error(f"Not found `{order}` order for sorting")
    main_field = "global_rating" if django_settings.ENABLE_GLOBAL_RATING_ else "n_contests"
    orderby = orderby or [F(main_field).desc(nulls_last=True), "-created"]
    coders = coders.order_by(*orderby)

    context.update({
        "navbar_admin_model": Coder,
        "coders": coders,
        "primary_coder": coder,
        "params": params,
        "chat_fields": chat_fields,
        "custom_fields": custom_fields,
        "view_coder_chat": view_coder_chat,
        "with_table_inner_scroll": not request.user_agent.is_mobile,
    })
    return template, context


@page_templates((
    (PROFILE_CONTESTS_PAGING_TEMPLATE, "contest_page"),
    (PROFILE_WRITERS_PAGING_TEMPLATE, "writers_page"),
))
def profile(request, username, template="profile_coder.html", extra_context=None):
    coder = get_object_or_404(Coder.objects.select_related("user"), username=username)
    data = _get_data_mixed_profile(request, [username])
    context = get_profile_context(
        request,
        data["statistics"],
        data["writers"],
        data["resources"],
        template=template,
    )
    context["coder"] = coder
    if context["show_history_ratings"] and coder.has_global_rating and len(context["resources"]) > 1:
        context["history_resources"].insert(0, dict(django_settings.CLIST_RESOURCE_DICT_))

    if request.user.is_authenticated and request.user.coder == coder:
        context["without_findme"] = True
        context["this_is_me"] = True

    if extra_context is not None:
        context.update(extra_context)

    return render(request, template, context)


def account_context(request, key, host):
    accounts = Account.objects.select_related("resource").prefetch_related("coders")
    resource = get_object_or_404(Resource, host=host)
    account = accounts.filter(resource=resource, key=key).first()
    if account is None:
        renaming = get_object_or_404(AccountRenaming, resource=resource, old_key=key)
        url = reverse("coder:account", kwargs={"host": resource.host, "key": renaming.new_key})
        request.logger.info(f"Redirect to {renaming.new_key} account")
        raise RedirectException(redirect(url))

    context = {
        "account": account,
        "without_accounts": True,
    }

    add_account_button = False
    verified_accounts = account.verified_accounts.filter(coder__in=account.coders.all())
    verified = verified_accounts.first()
    need_verify = True
    set_variables = None
    if request.user.is_authenticated:
        coder = request.user.coder
        need_verify = not verified_accounts.filter(coder=coder).exists()
        if not need_verify:
            set_variables = resource.accounts_fields.get("variables")
        coder_account = coder.account_set.filter(resource=account.resource).first()
        if need_verify and not account.resource.with_multi_account() and coder_account and account != coder_account:
            need_verify = False
        if account.resource.with_multi_account() or not coder_account:
            add_account_button = True
    else:
        coder = None
        add_account_button = True
    context["add_account_button"] = add_account_button
    context["verified_account"] = verified
    context["need_verify"] = need_verify
    context["set_variables"] = set_variables

    wait_rating = account.resource.info.get("statistics", {}).get("wait_rating", {})
    wait_rating_days = timedelta(days=wait_rating.get("days", 7))
    context["show_add_account_message"] = (
        wait_rating.get("has_coder")
        and account.resource.has_rating_history
        and not account.coders.all()
        and (
            account.last_activity is None
            or account.rating_update_time is None
            or account.last_activity - account.rating_update_time > wait_rating_days
        )
    )

    if request.user.is_authenticated and coder in account.coders.all():
        context["without_findme"] = True
        context["this_is_me"] = True
        context["add_account_button"] = False
    return context


@page_templates((
    (PROFILE_CONTESTS_PAGING_TEMPLATE, "contest_page"),
    (PROFILE_WRITERS_PAGING_TEMPLATE, "writers_page"),
))
def account(request, key, host, template="profile_account.html", extra_context=None):
    context = account_context(request, key, host)
    account = context["account"]

    data = _get_data_mixed_profile(request, [account.resource.host + ":" + account.key])
    profile_context = get_profile_context(
        request,
        data["statistics"],
        data["writers"],
        data["resources"],
        template=template,
    )
    context.update(profile_context)

    if extra_context is not None:
        context.update(extra_context)

    return render(request, template, context)


def _account_verification_error(account, coder):
    resource = account.resource
    if not resource.has_account_verification:
        return f"Account verification is not supported for {resource.host} resource"
    if (
        resource.with_single_account(account)
        and coder.account_set.filter(resource=resource).exclude(pk=account.pk).exists()
    ):
        return f"Allow only one account for {resource.host} resource"
    return None


def _clear_detached_verification(account, coder):
    # Older detached accounts may still have a proof and its reusable challenge.
    if account.coders.filter(pk=coder.pk).exists():
        return
    revoked, _ = account.verified_accounts.filter(coder=coder).delete()
    if not revoked:
        return
    account.accountverification_set.filter(coder=coder).delete()
    if account.resource.has_account_verification and not account.need_verification:
        account.need_verification = True
        account.save(update_fields=["need_verification"])


@login_required
def account_verification(request, key, host, template="account_verification.html"):
    context = account_context(request, key, host)
    account = context["account"]
    coder = request.user.coder
    force_verification = request.user.has_perm("true_coders.force_account_verification")
    if not force_verification:
        if error := _account_verification_error(account, coder):
            return HttpResponseBadRequest(error)
        if not context.get("need_verify"):
            return HttpResponseBadRequest("Account already verified")
    with transaction.atomic():
        account = coder.lock_account_for_binding(account)
        _clear_detached_verification(account, coder)
        verification, _ = AccountVerification.objects.get_or_create(coder=coder, account=account)
    context["verification"] = verification
    context["account_url"] = reverse("coder:account", kwargs={"key": key, "host": host})

    action = request.POST.get("action")
    if action == "verify":
        usage = get_usage(request, group="verify-account", key="user", rate="1/m", increment=True)
        if usage["should_limit"]:
            delta = timedelta(seconds=usage["time_left"])
            return HttpResponseBadRequest(f"Try again in {humanize.naturaldelta(delta)}", status=429)
        try:
            info = account.resource.plugin.Statistic.get_account_fields(account)
            verification_text = verification.text()
            if not any(isinstance(value, str) and verification_text in value for value in info.values()):
                return HttpResponseBadRequest("Verification text not found")
            with transaction.atomic():
                account = coder.lock_account_for_binding(account)
                if not AccountVerification.objects.filter(
                    pk=verification.pk, code=verification.code, account=account, coder=coder
                ).exists():
                    return HttpResponseBadRequest("Verification expired. Request a new code.")
                if not force_verification and (error := _account_verification_error(account, coder)):
                    return HttpResponseBadRequest(error)
                if account.resource.with_single_account(account) or not account.coders.filter(pk=coder.pk).exists():
                    coder.add_account(account)
                VerifiedAccount.objects.get_or_create(coder=coder, account=account)
            return HttpResponse("ok")
        except Exception as e:
            logger.error(f"Error while verification: {e}")
            return HttpResponseBadRequest("Unknown error while verification")

    return render(request, template, context)


def _get_data_mixed_profile(request, query, is_team=False):
    statistics_filter = Q()
    writers_filter = Q()
    accounts_filter = Q()
    profiles = []
    profile_references = []

    if not isinstance(query, (list, tuple)):
        query = accounts_split(query)

    if len(query) > 20:
        query = query[:20]
        request.logger.warning("The query is truncated to the first 20 records")

    if response := add_query_to_list(request, uuid=request.POST.get("list"), query=",".join(query)):
        raise RedirectException(response)

    n_accounts = 0
    for v in query:
        n_accounts += ":" in v

    account_prefilter = Q()
    team_accounts = Account.objects.all()
    n_coder = 0
    primary_coder = None
    for v in query:
        if ":" in v:
            if is_team:
                request.logger.warning(f"Account {v} was skipped: team profile does not support accounts")
                continue
            host, key = v.split(":", 1)
            resource = Resource.objects.filter(Q(host=host) | Q(short_host=host)).first()
            if not resource:
                continue
            account_prefilter |= Q(resource=resource, key=key)
            profile_references.append((resource.pk, key))
        elif n_coder and not is_team:
            request.logger.warning(f"Coder {v} was skipped: only the first one is used")
        else:
            coder = Coder.objects.filter(username=v).first()
            if not coder:
                request.logger.warning(f"Coder {v} was skipped: not found")
                continue
            primary_coder = coder
            if is_team:
                team_accounts = team_accounts.filter(coders=coder)
            elif n_accounts == 0:
                statistics_filter |= Q(account__coders=coder)
                writers_filter |= Q(writers__coders=coder)
                accounts_filter |= Q(coders=coder)
            else:
                accounts = list(coder.account_set.all())
                statistics_filter |= Q(account__in=accounts)
                writers_filter |= Q(writers__in=accounts)
                accounts_filter |= Q(pk__in={a.pk for a in accounts})
            profile_references.append(coder)
            n_coder += 1

    accounts_by_key = {}
    if account_prefilter:
        accounts = Account.objects.select_related("resource").filter(account_prefilter)
        accounts_by_key = {(account.resource_id, account.key): account for account in accounts}

    account_ids = set()
    for profile_reference in profile_references:
        if isinstance(profile_reference, tuple):
            profile = accounts_by_key.get(profile_reference)
            if profile is None:
                continue
        else:
            profile = profile_reference
        if not isinstance(profile, Account):
            profiles.append(profile)
            continue
        if profile.pk in account_ids:
            continue
        account_ids.add(profile.pk)
        statistics_filter |= Q(account=profile)
        writers_filter |= Q(writers=profile)
        accounts_filter |= Q(pk=profile.pk)
        profiles.append(profile)

    if chat_id := request.POST.get("chat"):
        add_query_to_chat(request, chat_id=chat_id, profiles=profiles)

    if is_team and n_coder:
        accounts = list(team_accounts)
        statistics_filter = Q(account__in=accounts)
        writers_filter = Q(writers__in=accounts)
        accounts_filter = Q(pk__in={a.pk for a in accounts})

    if not profiles:
        statistics = Statistics.objects.none()
        writers = Contest.objects.none()
        resources = Resource.objects.none()
    else:
        statistics = Statistics.objects.filter(statistics_filter)
        writers = Contest.objects.filter(writers_filter).select_related("resource").order_by("-end_time", "-id")
        accounts = Account.priority_objects.filter(accounts_filter)
        if n_coder:
            coders = profiles if is_team else [primary_coder]
            accounts = accounts.annotate(verified=Exists("verified_accounts", filter=Q(coder__in=coders)))

        resources = (
            Resource.objects
            .prefetch_related(
                Prefetch(
                    "account_set",
                    queryset=accounts,
                    to_attr="coder_accounts",
                )
            )
            .select_related("module")
            .annotate(num_contests=SubquerySum("account__n_contests", filter=accounts_filter))
            .annotate(num_accounts=SubqueryCount("account", filter=accounts_filter))
            .filter(num_accounts__gt=0)
            .order_by("-num_contests")
        )

    return {
        "statistics": statistics,
        "writers": writers,
        "resources": resources,
        "profiles": profiles,
    }


@page_templates((
    (PROFILE_CONTESTS_PAGING_TEMPLATE, "contest_page"),
    (PROFILE_WRITERS_PAGING_TEMPLATE, "writers_page"),
))
@context_pagination()
def profiles(request, query, template="profile_mixed.html"):
    data = _get_data_mixed_profile(request, query)
    context = get_profile_context(
        request,
        data["statistics"],
        data["writers"],
        data["resources"],
        template=template,
    )
    context["profiles"] = data["profiles"]
    context["query"] = query
    return template, context


@page_templates(((PROFILE_CONTESTS_PAGING_TEMPLATE, "contest_page"),))
@context_pagination()
def team(request, query, template="profile_team.html"):
    data = _get_data_mixed_profile(request, query, is_team=True)
    context = get_profile_context(
        request,
        data["statistics"],
        data["writers"],
        data["resources"],
        template=template,
    )
    context["two_columns"] = False
    context["history_resources"] = False
    context["coders"] = data["profiles"]
    context["query"] = query
    return template, context


def get_ratings_data(
    request,
    username=None,
    key=None,
    host=None,
    statistics=None,
    date_from=None,
    date_to=None,
    with_global=False,
    split_by_account=True,
):
    if statistics is None:
        if username is not None:
            coder = get_object_or_404(Coder, username=username)
            statistics = Statistics.objects.filter(account__coders=coder)
            with_global = django_settings.ENABLE_GLOBAL_RATING_
        else:
            resource = get_object_or_404(Resource, host=host)
            account = get_object_or_404(Account, key=key, resource=resource)
            statistics = Statistics.objects.filter(account=account)
        resource = request.GET.get("resource")
        if resource:
            statistics = statistics.filter(contest__resource__host=resource)

    statistics = statistics.filter(contest__in=Contest.objects.for_viewer(request.user, published_stages=True))
    resources = {r.pk: r for r in Resource.objects.select_related("module").filter(has_rating_history=True)}

    base_qs = (
        statistics
        .annotate(date=F("contest__end_time"))
        .annotate(name=F("contest__title"))
        .annotate(key=F("contest__key"))
        .annotate(kind=F("contest__kind"))
        .annotate(score=F("solving"))
        .annotate(solved=IntegerJSONF("addition__solved__solving"))
        .annotate(division=KeyTextTransform("division", "addition"))
        .annotate(n_problems=F("contest__n_problems"))
        .annotate(division_n_problems=JsonJSONF("contest__info__problems__n_problems"))
        .annotate(cid=F("contest_id"))
        .annotate(sid=F("pk"))
        .annotate(account_type=F("account__account_type"))
        .filter(contest__is_rated=True)
        .order_by("date")
    )

    qs = (
        base_qs
        .annotate(rating_change=Cast(KeyTextTransform("rating_change", "addition"), IntegerField()))
        .annotate(new_rating=Cast(KeyTextTransform("new_rating", "addition"), IntegerField()))
        .annotate(old_rating=Cast(KeyTextTransform("old_rating", "addition"), IntegerField()))
        .annotate(is_unrated=Cast(KeyTextTransform("is_unrated", "contest__info"), IntegerField()))
    )

    qs_values = (
        "resource",
        "cid",
        "sid",
        "account_id",
        "account_type",
        "name",
        "key",
        "kind",
        "date",
        "new_rating",
        "old_rating",
        "rating_change",
        "is_unrated",
        "place",
        "score",
    )
    if not is_yes(request.GET.get("minimal")):
        qs_values += (
            "division",
            "solved",
            "n_problems",
            "division_n_problems",
            "addition___rating_data",
            "addition",
        )

    qs = qs.values(*qs_values)

    ratings = {
        "status": "ok",
        "data": {},
    }

    ratings["data"]["resources"] = {}

    def dict_to_float_values(data):
        ret = {}
        for k, v in data.items():
            if k.startswith("_") or k in django_settings.ADDITION_HIDE_FIELDS_ or isinstance(v, (list, tuple)):
                continue
            if isinstance(v, dict):
                d = dict_to_float_values(v)
                for subk, subv in d.items():
                    ret[f"{k}__{subk}"] = subv
                continue
            if isinstance(v, str):
                v = asfloat(v)
            if v is None:
                continue
            ret[k] = v
        return ret

    def get_non_default_account_type(resource, account_type):
        if resource is None or account_type == resource.default_account_type:
            return None
        return Account.get_type_value(account_type)

    qs = [
        stat
        for stat in qs
        if (
            stat["resource"] in resources
            and (stat["new_rating"] or stat.get("addition___rating_data"))
            and not stat["is_unrated"]
        )
    ]
    n_resources = len({stat["resource"] for stat in qs})

    if with_global:
        global_qs = (
            base_qs
            .annotate(rating_change=F("global_rating_change"))
            .annotate(new_rating=F("new_global_rating"))
            .annotate(old_rating=Value(None, IntegerField(null=True)))
            .annotate(is_unrated=Value(0, IntegerField()))
            .filter(new_rating__isnull=False)
        )
        global_qs = list(global_qs.values(*qs_values))
        for stat in global_qs:
            stat["resource"] = 0
        qs.extend(global_qs)

    for stat in qs:
        if stat.get("addition___rating_data") and n_resources > 1:
            continue

        account_type = stat.pop("account_type", None)
        addition = stat.pop("addition", {})
        for field, out in (("solved", "n_solved"), ("place", "place"), ("score", "score")):
            if field in stat:
                addition[out] = stat[field]
        stat["values"] = dict_to_float_values(addition)

        if stat["resource"] == 0:  # global rating
            resource = None
            default_info = dict(django_settings.CLIST_RESOURCE_DICT_)
            resource_key = default_info["host"]
        else:
            resource = resources[stat["resource"]]
            is_major_kind = resource.is_major_kind(stat["kind"])
            default_info = dict(resource.info.get("ratings", {}).get("chartjs", {}))
            default_info["pk"] = stat["resource"]
            default_info["kind"] = None if is_major_kind else stat["kind"]
            default_info["host"] = resource.host
            default_info["colors"] = resource.ratings
            default_info["icon"] = resource.icon_file.name
            resource_key = resource.host
            if split_by_account:
                default_info["account_pk"] = stat["account_id"]
                resource_key += f" #{stat['account_id']}"
            if not is_major_kind:
                resource_key += f" ({stat['kind']})"
        account_type_value = get_non_default_account_type(resource, account_type)
        default_info["fields"] = set()

        resource_info = ratings["data"]["resources"].setdefault(resource_key, default_info)
        resource_info.setdefault("data", [])
        resource_info["fields"] |= set(stat["values"].keys())

        if stat.get("addition___rating_data"):
            data = resource.plugin.Statistic.get_rating_history(
                stat["addition___rating_data"], stat, resource, date_from=date_from, date_to=date_to
            )
            if data:
                resource_info["data"].extend(data)
        else:
            stat.pop("addition___rating_data", None)
            stat["slug"] = slugify(stat["name"])
            if account_type_value:
                stat["account_type"] = account_type_value

            if "division" in stat:
                division = stat["division"]
                division_n_problems = stat.pop("division_n_problems")
                if division and division_n_problems and division in division_n_problems:
                    stat["n_problems"] = division_n_problems[division]

            if stat["rating_change"] is not None and stat["old_rating"] is None:
                stat["old_rating"] = stat["new_rating"] - stat["rating_change"]

            resource_info["data"].append(stat)

    if n_resources <= 1:
        qs = statistics.filter(
            contest__resource__has_rating_history=True,
            contest__resource__info__ratings__external=True,
            account__info___rating_data__isnull=False,
        )
        resources_list = qs.distinct("contest__resource__host").values_list("contest__resource__pk", flat=True)
        for pk in resources_list:
            resource = resources[pk]
            for stat in qs.filter(contest__resource__pk=pk).distinct("account__key"):
                default_info = dict(resource.info.get("ratings", {}).get("chartjs", {}))
                default_info["pk"] = pk
                default_info["host"] = resource.host
                default_info["colors"] = resource.ratings
                default_info["icon"] = resource.icon_file.name
                resource_key = resource.host
                if split_by_account:
                    default_info["account_pk"] = stat.account_id
                    resource_key += f" #{stat.account_id}"
                resource_info = ratings["data"]["resources"].setdefault(resource_key, default_info)
                resource_info.setdefault("data", [])
                data = resource.plugin.Statistic.get_rating_history(
                    stat.account.info["_rating_data"], stat, resource, date_from=date_from, date_to=date_to
                )
                if data:
                    resource_info["data"].extend(data)

    resources_to_remove = [k for k, v in ratings["data"]["resources"].items() if not v["data"]]
    for k in resources_to_remove:
        ratings["data"]["resources"].pop(k)

    account_resources = [
        resource_info for resource_info in ratings["data"]["resources"].values() if "account_pk" in resource_info
    ]
    accounts_ids = {resource_info["account_pk"] for resource_info in account_resources}
    accounts_names = {
        a.pk: a.short_display() for a in Account.objects.select_related("resource").filter(pk__in=accounts_ids)
    }
    for resource_info in account_resources:
        account_pk = resource_info["account_pk"]
        resource_info["account_name"] = accounts_names[account_pk]

    dates = []
    for resource_info in ratings["data"]["resources"].values():
        for stat in resource_info["data"]:
            date = stat["date"]
            dates.append(date)
            if stat["new_rating"] > resource_info.get("highest", {}).get("value", 0):
                resource_info["highest"] = {
                    "value": stat["new_rating"],
                    "timestamp": int(date.timestamp()),
                }
            if request.user.is_authenticated and request.user.coder:
                date = timezone.localtime(date, pytz.timezone(request.user.coder.timezone))
            date_format = stat.pop("date_format", "%b %-d, %Y")
            stat["when"] = date.strftime(date_format)
        resource_info["min"] = min(stat["new_rating"] for stat in resource_info["data"])
        resource_info["max"] = max(stat["new_rating"] for stat in resource_info["data"])
        resource_info["data"] = [resource_info["data"]]
        resource_info["fields"] = sorted(resource_info.get("fields", []))

    ratings["data"]["dates"] = sorted(set(dates))
    return ratings


def ratings(request, username=None, key=None, host=None, query=None):
    if query:
        data = _get_data_mixed_profile(request, query)
        ratings_data = get_ratings_data(request=request, statistics=data["statistics"])
    else:
        ratings_data = get_ratings_data(
            request=request,
            username=username,
            key=key,
            host=host,
        )
    return JsonResponse(ratings_data)


@login_required
def settings(request, tab=None):
    is_notification_action = request.method == "POST" and request.POST.get("action") == "notification"
    tab = "notifications" if is_notification_action else tab or "preferences"
    coder = request.as_coder or request.user.coder
    if is_notification_action:
        pk = request.POST.get("pk")
        with transaction.atomic():
            try:
                instance = get_object_or_404(coder.notification_set.select_for_update(), pk=pk) if pk else None
            except ValueError:
                raise Http404 from None
            notification_form = NotificationForm(coder, request.POST, instance=instance)
            if notification_form.is_valid():
                notification = notification_form.save(commit=False)
                if notification.method == django_settings.NOTIFICATION_CONF.TELEGRAM and not coder.chat:
                    return HttpResponseRedirect(django_settings.HTTPS_HOST_URL_ + reverse("telegram:me"))
                if instance is None:
                    notification.coder = coder
                else:
                    notification.last_time = timezone.now()
                notification.save()
                request.logger.success(f"{'Updated' if instance else 'Created'} notification")
                return HttpResponseRedirect(reverse("coder:settings", kwargs={"tab": "notifications"}))
    else:
        notification_form = NotificationForm(coder)

    resources = coder.get_ordered_resources()
    coder.filter_set.filter(resources=[], contest__isnull=True, party__isnull=True).delete()

    services = Service.objects.all()
    if not request.user.has_perm("my_oauth.view_disabled_services"):
        services = services.filter(Q(disable=False) | Q(pk__in=coder.token_set.values("service_id")))
    services = services.annotate(n_tokens=Count("token")).order_by("-n_tokens")
    tokens = {token.service_id: token for token in coder.token_set.all()}
    n_enabled_linked_services = sum(service.pk in tokens and not service.disable for service in services)

    selected_resource = request.get_resource()
    selected_account = request.GET.get("account") if selected_resource else None

    categories = coder.get_categories()
    custom_categories = {chat.get_notification_method(): chat.title for chat in coder.chat_set.filter(is_group=True)}

    my_lists = CoderList.filter_for_manager(coder)
    my_lists = my_lists.annotate(n_records=SubqueryCount("values"))
    my_lists = my_lists.prefetch_related("shared_with_coders")

    owned_chats = coder.chat_set.order_by("-modified")
    owned_chats = owned_chats.annotate(n_coders=SubqueryCount("coders"))
    owned_chats = owned_chats.annotate(n_accounts=SubqueryCount("accounts"))
    joined_chats = coder.chats.order_by("-modified")
    joined_chats = joined_chats.annotate(n_coders=SubqueryCount("coders"))
    joined_chats = joined_chats.annotate(n_accounts=SubqueryCount("accounts"))

    subscriptions = coder.subscription_set.order_by("-modified")
    subscriptions = subscriptions.prefetch_related("coders__user", "accounts__resource")
    subscriptions = subscriptions.select_related(
        "resource",
        "contest__resource",
        "exclude_contest__resource",
        "coder_list",
        "coder_chat",
    )

    return render(
        request,
        "settings.html",
        {
            "resources": resources,
            "selected_resource": selected_resource,
            "selected_account": selected_account,
            "coder": coder,
            "tokens": tokens,
            "n_enabled_linked_services": n_enabled_linked_services,
            "services": services,
            "my_lists": my_lists,
            "chats": {
                "owned": owned_chats,
                "joined": joined_chats,
                "fields": ["chat_id", "title", "name", "n_coders", "n_accounts"],
            },
            "categories": categories,
            "calendars": coder.calendar_set.order_by("-modified"),
            "subscriptions": subscriptions,
            "event_description": Calendar.EventDescription,
            "custom_categories": custom_categories,
            "coder_notifications": coder.notification_set.order_by("method"),
            "notifications": coder.get_notifications(),
            "notification_form": notification_form,
            "ace_calendars": django_settings.ACE_CALENDARS_,
            "custom_countries": django_settings.CUSTOM_COUNTRIES_,
            "past_calendar_actions": django_settings.PAST_CALENDAR_ACTIONS_,
            "access_levels": AccessLevel,
            "tab": tab,
        },
    )


@django_rq.job("default", on_failure=fail_live_event_logs, on_stopped=interrupt_live_event_logs)
def call_command_parse_statistics(**kwargs):
    return call_command("parse_statistic", **kwargs)


@require_http_methods(["POST"])
def change(request):
    name = request.POST.get("name", None)
    value = request.POST.get("value", None)

    if value in ["true", "false"]:
        value = "1" if value == "true" else "0"

    user = request.user

    if not user.is_authenticated:
        referer_url = relative_url(request.META.get("HTTP_REFERER") or "/")
        auth_url = reverse("auth:login")
        url = f"{auth_url}?next={quote_url(referer_url)}"
        if request.is_ajax():
            return JsonResponse({"redirect": url, "message": "redirect"}, status=HttpResponseForbidden.status_code)
        return redirect(url)

    coder = user.coder

    try:
        coder_id = int(request.POST.get("pk", -1))
    except TypeError, ValueError:
        return HttpResponseBadRequest("invalid pk")
    if coder.id != coder_id:
        return HttpResponseBadRequest("invalid pk")

    if name == "theme":
        if value not in django_settings.THEMES_:
            return HttpResponseBadRequest("invalid theme name")
        if value == "default":
            coder.settings.pop("theme")
        else:
            coder.settings["theme"] = value
        coder.save()
    elif name == "highlight":
        if value not in django_settings.HIGHLIGHT_STYLES:
            return HttpResponseBadRequest("invalid highlight name")
        if value == "default":
            coder.settings.pop("highlight")
        else:
            coder.settings["highlight"] = value
        coder.save()
    elif name == "timezone":
        if value not in (tz["name"] for tz in get_timezones()):
            return HttpResponseBadRequest("invalid timezone name")
        coder.timezone = value
        coder.save()
    elif name == "check-timezone":
        if value not in ["0", "1"]:
            return HttpResponseBadRequest("invalid check timezone value")
        coder.settings["check_timezone"] = int(value)
        coder.save()
    elif name == "show-tags":
        if value not in ["0", "1"]:
            return HttpResponseBadRequest("invalid show tags value")
        coder.settings["show_tags"] = int(value)
        coder.save()
    elif name == "time-format":
        try:
            format_time(timezone.now(), value)
        except Exception:
            return HttpResponseBadRequest("invalid time format")
        coder.settings["time_format"] = value
        if value == "":
            coder.settings.pop("time_format")
        coder.save()
    elif name == "calendar-time-format":
        if value not in ["auto", "12h", "24h"]:
            return HttpResponseBadRequest("invalid calendar-time-format value")
        coder.settings["calendar_time_format"] = value
        coder.save()
    elif name == "add-to-calendar":
        if value not in django_settings.ACE_CALENDARS_:
            return HttpResponseBadRequest("invalid add-to-calendar value")
        coder.settings["add_to_calendar"] = value
        coder.save()
    elif name == "past-action-in-calendar":
        value = request.POST.get("value", None)
        if value not in django_settings.PAST_CALENDAR_ACTIONS_:
            return HttpResponseBadRequest("invalid past-action-in-calendar value")
        coder.settings["past_action_in_calendar"] = value
        coder.save()
    elif name == "event-limit-calendar":
        value = request.POST.get("value", None)
        if value not in ["true", "false"] and (
            not value.isdigit() or len(value) > 2 or int(value) < 1 or int(value) >= 20
        ):
            return HttpResponseBadRequest("invalid event-limit-calendar value")
        coder.settings["event_limit_calendar"] = value
        coder.save()
    elif name == "calendar-event-max-stack":
        value = request.POST.get("value", None)
        if value not in [str(limit) for limit in range(8)]:
            return HttpResponseBadRequest("invalid calendar-event-max-stack value")
        coder.settings["calendar_event_max_stack"] = int(value)
        coder.save()
    elif name in ["calendar-days-before", "calendar-days-after"]:
        value = request.POST.get("value", None)
        if value not in [str(days) for days in range(11)]:
            return HttpResponseBadRequest(f"invalid {name} value")
        coder.settings[name.replace("-", "_")] = int(value)
        coder.save()
    elif name == "share-to-category":
        categories = [k for k, v in coder.get_notifications()]
        if value != "disable" and value not in categories:
            return HttpResponseBadRequest("invalid share-to-category value")
        coder.settings["share_to_category"] = value
        coder.save()
    elif name == "view-mode":
        if value in ["0", "1"]:
            value = "list" if value == "1" else "calendar"
        if value not in [
            "list",
            "calendar",
        ]:
            return HttpResponseBadRequest("invalid view mode")
        coder.settings["view_mode"] = value
        coder.save()
    elif name in [
        "hide-contest",
        "all-standings",
        "open-new-tab",
        "group-in-list",
        "calendar-filter-long",
        "favorite-contests",
        "favorite-problems",
    ]:
        if value not in [
            "0",
            "1",
        ]:
            return HttpResponseBadRequest(f"invalid {name} value")
        key = name.replace("-", "_")
        coder.settings[key] = int(value)
        coder.save()
    elif name == "email":
        if value not in (token.email for token in coder.token_set.all()):
            return HttpResponseBadRequest("invalid email")
        user.email = value
        user.save()
    elif name == "country":
        coder.auto_detect_country = False
        coder.country = value
        coder.save()
    elif name == "custom-countries":
        country = request.POST.get("country", None)
        if country not in django_settings.CUSTOM_COUNTRIES_:
            return HttpResponseBadRequest(f"invalid custom country = '{escape(country)}'")
        if value not in django_settings.CUSTOM_COUNTRIES_[country]:
            return HttpResponseBadRequest(f"invalid custom value '{escape(value)}' for country '{escape(country)}'")

        with transaction.atomic():
            coder.settings.setdefault("custom_countries", {})[country] = value
            coder.save()
            update_accounts_by_coders(coder.account_set)
    elif name == "filter":
        try:
            field = "Filter id"
            id_ = int(request.POST.get("value[id]", -1))
            filter_ = Filter.objects.get(pk=id_, coder=coder)

            filter_.name = request.POST.get("value[name]", "").strip().replace("'", "") or None

            for duration_field, label in (
                ("duration", "Participation duration"),
                ("window_duration", "Participation window"),
            ):
                field = label
                duration_from = request.POST.get(f"value[{duration_field}][from]")
                duration_from = int(duration_from) if duration_from and duration_from != "NaN" else None
                duration_to = request.POST.get(f"value[{duration_field}][to]")
                duration_to = int(duration_to) if duration_to and duration_to != "NaN" else None

                for bound in (duration_from, duration_to):
                    if bound is not None and not 0 <= bound <= 2139062143:
                        raise ValueError("duration should be between 0 and 2139062143 minutes")
                if duration_from is not None and duration_to is not None and duration_from > duration_to:
                    raise ValueError("{from} should be less or equal {to}")

                setattr(filter_, f"{duration_field}_from", duration_from)
                setattr(filter_, f"{duration_field}_to", duration_to)

            field = "Start time"
            start_time_from = request.POST.get("value[start_time][from]", None)
            filter_.start_time_from = float(start_time_from) if start_time_from and start_time_from != "NaN" else None

            start_time_to = request.POST.get("value[start_time][to]", None)
            filter_.start_time_to = float(start_time_to) if start_time_to and start_time_to != "NaN" else None

            if filter_.start_time_from and filter_.start_time_to and filter_.start_time_from > filter_.start_time_to:
                raise Exception("{from} should be less or equal {to}")

            field = "Regex"
            regex = request.POST.get("value[regex]", None)
            if regex:
                re.compile(regex)
                Contest.objects.filter(title__regex=regex).first()
            filter_.regex = regex if regex else None

            field = "Inverse regex"
            filter_.inverse_regex = request.POST.get("value[inverse_regex]", "false") == "true"

            if filter_.inverse_regex and not filter_.regex:
                raise Exception("inverse set but regex is empty")

            field = "To show"
            filter_.to_show = request.POST.get("value[to_show]", "false") == "true"

            field = "Resources"
            filter_.resources = list(map(int, request.POST.getlist("value[resources][]", [])))
            if Resource.objects.filter(pk__in=filter_.resources).count() != len(filter_.resources):
                raise Exception("invalid resources")

            field = "Host"
            host = request.POST.get("value[host]", None)
            filter_.host = host if host else None

            field = "Contest"
            contest_id = request.POST.get("value[contest]", None)
            if contest_id:
                filter_.contest = Contest.objects.get(pk=contest_id)
            else:
                filter_.contest = None

            field = "Party"
            party_id = request.POST.get("value[party]", None)
            if party_id:
                filter_.party = Party.objects.get(pk=party_id)
            else:
                filter_.party = None

            field = "Resources and contest and party"
            if not filter_.resources and not filter_.contest and not filter_.party:
                raise Exception("empty")

            categories = [c["id"] for c in coder.get_categories()]
            field = "Categories"
            filter_.categories = request.POST.getlist("value[categories][]", [])
            if not all(c in categories for c in filter_.categories):
                raise Exception("invalid value(s)")
            if len(filter_.categories) == 0:
                raise Exception("empty")
            if filter_.categories != Filter.CATEGORIES:
                filter_.categories.sort()

            field = "Week days"
            filter_.week_days = [int(d) for d in request.POST.getlist("value[week_days][]", [])]
            if len(filter_.week_days) != len(set(filter_.week_days)):
                raise Exception("Duplicate week days")
            allow_days = set(range(1, 8))
            if any(d not in allow_days for d in filter_.week_days):
                raise Exception(f"Week days should be in {allow_days}")
            filter_.week_days.sort()

            filter_.save()
        except Exception as e:
            logger.error(f"Error while updating filter (field = {field}): {e}")
            return HttpResponseBadRequest("Something went wrong")
    elif name == "add-filter":
        if coder.filter_set.filter(contest__isnull=True).count() >= 50:
            return HttpResponseBadRequest("reached the limit number of filters")
        filter_ = Filter.objects.create(coder=coder)
        return HttpResponse(json.dumps(filter_.dict()), content_type="application/json")
    elif name == "delete-filter":
        try:
            id_ = int(request.POST.get("id", -1))
            filter_ = Filter.objects.get(pk=id_, coder=coder)
            filter_.delete()
        except Exception:
            return HttpResponseBadRequest("invalid filter id")
    elif name in ("enable-filter", "disable-filter"):
        try:
            with transaction.atomic():
                enabled = name == "enable-filter"
                id_ = int(request.POST.get("id", -1))
                filter_ = Filter.objects.get(pk=id_, coder=coder, enabled=not enabled)
                filter_.enabled = enabled
                for category in filter_.categories:
                    Notification.objects.filter(coder=coder, method__endswith=category).update(last_time=None)
                filter_.save(update_fields=["enabled"])
        except Exception:
            return HttpResponseBadRequest("invalid filter id")
    elif name == "add-list" or name == "edit-list":
        try:
            if not value:
                return HttpResponseBadRequest("empty list name")

            if name == "add-list":
                if coder.my_list_set.count() >= 50:
                    return HttpResponseBadRequest("reached the limit number of lists")
                if coder.my_list_set.filter(name=value):
                    return HttpResponseBadRequest("duplicate list name")
                coder_list = CoderList.objects.create(owner=coder, name=value)
            elif name == "edit-list":
                pk = int(request.POST.get("id"))
                if coder.my_list_set.filter(name=value).exclude(pk=pk).exists():
                    return HttpResponseBadRequest("duplicate list name")
                coder_list = CoderList.objects.get(pk=pk, owner=coder)
            coder_list.name = value
            access_level = request.POST.get("access_level")
            coder_list.access_level = access_level
            if access_level == AccessLevel.RESTRICTED:
                shared_with = [int(x) for x in request.POST.getlist("shared_with[]", []) if x]
                if len(shared_with) > 50:
                    return HttpResponseBadRequest("reached the limit number of shared with")
                coder_list.shared_with_coders.set(shared_with)
            coder_list.custom_names = is_yes(request.POST.get("custom_names"))
            coder_list.save()
        except Exception as e:
            logger.error(f"Error while adding/editing list: {e}")
            return HttpResponseBadRequest("Something went wrong")
        return HttpResponse(json.dumps({"id": coder_list.pk, "name": coder_list.name}), content_type="application/json")
    elif name == "delete-list":
        try:
            pk = int(request.POST.get("id", -1))
            coder_list = CoderList.objects.get(pk=pk, owner=coder)
            coder_list.delete()
        except Exception:
            return HttpResponseBadRequest("invalid list id")
    elif name == "group-name":
        group_id = request.POST.get("group_id")
        group = get_object_or_404(ListGroup, pk=group_id)
        if not group.coder_list.can_manage(coder, user=user):
            return HttpResponseForbidden("You have no permission to change name")
        group.name = value or None
        group.save(update_fields=["name"])
    elif name in ["add-calendar", "edit-calendar"]:
        try:
            pk = int(request.POST.get("id") or -1)

            if not value:
                return HttpResponseBadRequest("empty calendar name")
            if name == "add-calendar" and coder.calendar_set.count() >= 50:
                return HttpResponseBadRequest("reached the limit number of calendars")
            if coder.calendar_set.filter(name=value).exclude(pk=pk):
                return HttpResponseBadRequest("duplicate calendar name")

            category = request.POST.get("category") or None
            if category:
                categories = [c["id"] for c in coder.get_categories()]
                if category not in categories:
                    return HttpResponseBadRequest("not found calendar filter")

            resources = [int(x) for x in request.POST.getlist("resources[]", []) if x]
            if resources and Resource.objects.filter(pk__in=resources).count() != len(resources):
                return HttpResponseBadRequest("invalid resources")

            descriptions = [int(x) for x in request.POST.getlist("descriptions[]", []) if x]
            if len(set(descriptions)) != len(descriptions):
                return HttpResponseBadRequest("duplicate description elements")

            if name == "add-calendar":
                calendar = Calendar.objects.create(
                    coder=coder, name=value, category=category, resources=resources, descriptions=descriptions
                )
            elif name == "edit-calendar":
                calendar = Calendar.objects.get(pk=pk, coder=coder)
                calendar.name = value
                calendar.category = category
                calendar.resources = resources
                calendar.descriptions = descriptions
                calendar.save()
        except Exception as e:
            logger.error(f"Error while adding/editing calendar: {e}")
            return HttpResponseBadRequest("Something went wrong")
        return HttpResponse(
            json.dumps({"id": calendar.pk, "name": calendar.name, "filter": calendar.category}),
            content_type="application/json",
        )
    elif name == "delete-calendar":
        try:
            pk = int(request.POST.get("id", -1))
            calendar = Calendar.objects.get(pk=pk, coder=coder)
            calendar.delete()
        except Exception:
            return HttpResponseBadRequest("invalid calendar id")
    elif name in (
        "delete-notification",
        "reset-notification",
    ):
        try:
            id_ = int(request.POST.get("id", -1))
            n = Notification.objects.get(pk=id_, coder=coder)
            if name == "delete-notification":
                n.delete()
            elif name == "reset-notification":
                n.last_time = timezone.now()
                n.save()
        except Exception:
            return HttpResponseBadRequest("invalid notification id")
    elif name == "add-subscription" or name == "edit-subscription":
        n_subscriptions_limit = coder.n_subscriptions_limit
        if name == "edit-subscription":
            n_subscriptions_limit += 1
        if coder.subscription_set.count() >= n_subscriptions_limit:
            return HttpResponseBadRequest(f"reached the limit number of subscriptions ({n_subscriptions_limit})")

        resource_id = request.POST.get("resource") or None
        contest_id = request.POST.get("contest") or None
        exclude_contest_id = request.POST.get("exclude_contest") or None
        coder_list_id = request.POST.get("coder_list") or None
        coder_chat_id = request.POST.get("coder_chat") or None
        with_first_accepted = is_yes(request.POST.get("with_first_accepted"))
        top_n = as_number(request.POST.get("top_n"), force=True) or None

        accounts_limit = coder.subscription_n_limit
        account_ids = request.POST.getlist("accounts[]")
        if len(account_ids) > accounts_limit:
            return HttpResponseBadRequest(f"reached the limit number of accounts ({accounts_limit})")
        accounts = Account.objects.filter(pk__in=account_ids).values_list("pk", flat=True)
        if resource_id:
            accounts = accounts.filter(resource_id=resource_id)
        elif contest_id:
            accounts = accounts.filter(statistics__contest_id=contest_id)
        else:
            with_first_accepted = False
            top_n = None
        accounts = list(accounts)

        coders_limit = coder.subscription_n_limit
        coder_ids = request.POST.getlist("coders[]")
        if len(coder_ids) > coders_limit:
            return HttpResponseBadRequest(f"reached the limit number of coders ({coders_limit})")
        coders = Coder.objects.filter(pk__in=coder_ids).values_list("pk", flat=True)
        coders = list(coders)

        if top_n and not 1 <= top_n <= coder.subscription_top_n_limit:
            return HttpResponseBadRequest(f"top n should be in [1, {coder.subscription_top_n_limit}]")

        n_choosen = bool(accounts or coders) + bool(coder_list_id) + bool(coder_chat_id)
        if n_choosen > 1:
            return HttpResponseBadRequest("choose only one of accounts/coders or coder list or coder chat")
        n_addition = bool(with_first_accepted or top_n)
        if n_choosen + n_addition < 1:
            return HttpResponseBadRequest(
                "choose at least one of accounts/coders or coder list or coder chat or first accepted/top n"
            )
        if coder_list_id:
            coder_list = get_object_or_404(coder.my_list_set, pk=coder_list_id)
            coders, accounts = CoderList.coders_and_accounts_ids([coder_list.uuid], coder=coder)
        if coder_chat_id:
            coder_chat = get_object_or_404(coder.chat_set, pk=coder_chat_id)
            coders, accounts = coder_chat.coders.all(), coder_chat.accounts.all()

        method = request.POST.get("method")
        categories = [k for k, v in coder.get_notifications()]
        if method not in categories:
            return HttpResponseBadRequest("invalid method value")

        if name == "add-subscription":
            subscription = Subscription.objects.create(
                resource_id=resource_id,
                contest_id=contest_id,
                exclude_contest_id=exclude_contest_id,
                with_first_accepted=with_first_accepted,
                top_n=top_n,
                coder_list_id=coder_list_id,
                coder_chat_id=coder_chat_id,
                coder=coder,
                method=method,
                with_statistics=True,
            )
        elif name == "edit-subscription":
            pk = int(request.POST.get("id"))
            subscription = Subscription.objects.get(pk=pk, coder=coder)
            subscription.resource_id = resource_id
            subscription.contest_id = contest_id
            subscription.exclude_contest_id = exclude_contest_id
            subscription.with_first_accepted = with_first_accepted
            subscription.top_n = top_n
            subscription.coder_list_id = coder_list_id
            subscription.coder_chat_id = coder_chat_id
            subscription.method = method
            subscription.save()
        else:
            return HttpResponseBadRequest("invalid name")

        subscription.accounts.set(accounts)
        subscription.coders.set(coders)
    elif name == "disable-subscription" or name == "enable-subscription":
        subscription = get_object_or_404(coder.subscription_set, pk=request.POST.get("id"))
        subscription.enable = name == "enable-subscription"
        subscription.save(update_fields=["enable"])
    elif name == "delete-subscription":
        pk = int(request.POST.get("id", -1))
        Subscription.objects.get(pk=pk, coder=coder).delete()
    elif name == "view-subscription":
        pk = int(request.POST.get("id", -1))
        subscription = Subscription.objects.annotate(locale=F("coder_list__locale")).get(pk=pk, coder=coder)

        if subscription.contest:
            contest = subscription.contest
        elif subscription.resource:
            contest = subscription.resource.latest_parsed_contest()
        else:
            contest = None

        sent_statistics = set()

        if django_settings.DEBUG:
            bot = Bot()

        def messaging(message, contest):
            if django_settings.DEBUG:
                if (chat := coder.chat) is None:
                    return HttpResponseBadRequest("Coder has no chat")
                bot.send_message(message, chat_id=chat.chat_id)
            else:
                subscription.send(message=message, contest=contest)
            return None

        def view_statistic_by_filter(query):
            statistics = Statistics.objects.filter(query, skip_in_stats=False)
            if contest:
                statistics = statistics.filter(contest=contest).order_by("place_as_int")
            else:
                statistics = statistics.order_by("-contest__end_time")[:1]
            for statistic in statistics:
                if statistic.pk in sent_statistics:
                    continue
                sent_statistics.add(statistic.pk)

                if subscription.with_statistics:
                    message = compose_message_by_problems(
                        problem_shorts="all",
                        statistic=statistic,
                        previous_addition={},
                        contest_or_problems=statistic.contest,
                        subscription=subscription,
                    )
                    messaging(message, statistic.contest)
                if subscription.with_upsolving:
                    upsolving_submissions = []
                    problems = statistic.addition.get("problems", {})
                    for problem in get_division_problems(statistic.contest, statistic.addition):
                        short = get_problem_short(problem)
                        if not (upsolving_info := get_item(problems, (short, "upsolving"))):
                            continue
                        upsolving_submissions.append({
                            "contest": statistic.contest,
                            "problem": problem,
                            "info": upsolving_info,
                        })
                    if upsolving_submissions:
                        message = compose_message_by_submissions(
                            resource=statistic.contest.resource,
                            account=statistic.account,
                            submissions=upsolving_submissions,
                            subscription=subscription,
                        )
                        messaging(message, statistic.contest)

        if subscription.top_n:
            view_statistic_by_filter(Statistics.top_n_filter(subscription.top_n))
        if subscription.with_first_accepted:
            view_statistic_by_filter(Statistics.first_ac_filter())
        for subscription_account in subscription.accounts.all():
            view_statistic_by_filter(Q(account=subscription_account))
        for subscription_coder in subscription.coders.all():
            view_statistic_by_filter(Q(account__coders=subscription_coder))

        if sent_statistics:
            send_messages(coders=[coder.username])
    elif name == "first-name":
        user.first_name = value
        user.save(update_fields=["first_name"])
    elif name == "last-name":
        user.last_name = value
        user.save(update_fields=["last_name"])
    elif name == "first-name-native":
        coder.first_name_native = value
        coder.save(update_fields=["first_name_native"])
    elif name == "last-name-native":
        coder.last_name_native = value
        coder.save(update_fields=["last_name_native"])
    elif name == "add-account":

        def account_message(message, level="warning", status=400):
            return HttpResponseBadRequest(message, status=status, headers={"X-Message-Level": level})

        resource_id = None
        account_id = None
        try:
            if "resource" in request.POST:
                resource_id = int(request.POST.get("resource"))
            else:
                account_id = int(request.POST.get("id"))
        except TypeError, ValueError:
            return account_message("Select a resource and enter an account handle.")

        try:
            if resource_id is not None:
                resource = Resource.objects.filter(pk=resource_id).first()
                if resource is None:
                    return account_message("Resource not found. Please select another.")
                if not value:
                    return account_message("Enter an account handle.")
                account = Account.objects.filter(resource=resource, key=value).first()
                can_discover = (
                    resource.has_accounts_infos_update
                    and resource.has_account_verification
                    and getattr(resource, "module", None)
                )
                discovery_failed = False
                if account is None and can_discover and not resource.account_set.filter(key__iexact=value).exists():
                    if resource.with_single_account() and coder.account_set.filter(resource=resource).exists():
                        return account_message(f"Only one account on {resource.host} is allowed.")
                    usage = get_usage(request, group="discover-account", key="user", rate="10/h", increment=True)
                    if usage["should_limit"]:
                        delta = timedelta(seconds=usage["time_left"])
                        return account_message(
                            f"Too many attempts. Try again in {humanize.naturaldelta(delta)}.", status=429
                        )
                    try:
                        infos = resource.plugin.Statistic.get_users_infos(
                            users=[value], resource=resource, accounts=[Account(resource=resource, key=value)]
                        )
                        data = next(iter(infos), {})
                    except Exception as e:
                        logger.warning(f"Error while discovering account: {e}")
                        discovery_failed = True
                        data = {}
                    if isinstance(data, dict) and data.get("skip"):
                        discovery_failed = True
                    if (
                        isinstance(data, dict)
                        and isinstance(data.get("info"), dict)
                        and data["info"]
                        and not data.get("skip")
                        and not data.get("delete")
                    ):
                        key = data.get("rename", data.get("canonical_key"))
                        if isinstance(key, str) and key and len(key) <= Account._meta.get_field("key").max_length:
                            account, _created = Account.objects.get_or_create(
                                resource=resource,
                                key=key,
                                defaults={
                                    "need_verification": True,
                                    "info": {
                                        field: data["info"][field]
                                        for field in Account.INITIAL_INFO_FIELDS
                                        if field in data["info"]
                                    },
                                },
                            )
                if account is None:
                    accounts = resource.account_set.filter(
                        Q(key__istartswith=value)
                        | Q(key__iexact=value)
                        | Q(name__istartswith=value)
                        | Q(name__iexact=value)
                    )
                    n_limit = 5
                    accounts = list(accounts[: n_limit + 1])
                    if len(accounts) == 0:
                        if discovery_failed:
                            return account_message("Could not check account. Please try again later.", level="danger")
                        if can_discover:
                            return account_message("Account not found. Check the handle.")
                        return account_message("Account not found. Try again after your contest results are processed.")
                    if len(accounts) > n_limit:
                        return account_message("Too many matches. Enter the full handle.")
                    response = {
                        "message": "suggest",
                        "accounts": [a.dict() for a in accounts],
                    }
                    return JsonResponse(response)
            else:
                account = Account.objects.filter(pk=account_id).first()
                if account is None:
                    return account_message("Account not found. Search for it again.")
                resource = account.resource

            with transaction.atomic():
                account = coder.lock_account_for_binding(account)
                resource = account.resource
                if account.coders.filter(pk=coder.pk).exists():
                    return account_message("This account is already linked to your profile.")

                need_verification = account.need_verification or (
                    resource.has_account_verification
                    and (account.coders.exists() or account.verified_accounts.exists())
                )

                if resource.with_single_account(account):
                    if coder.account_set.filter(resource=resource).exists():
                        return account_message(f"Only one account on {resource.host} is allowed.")
                    if account.coders.filter(is_virtual=False).exists() and not need_verification:
                        return account_message("This account is already linked to another profile.")

                if need_verification:
                    url = reverse("coder:account_verification", kwargs={"key": account.key, "host": resource.host})
                    return JsonResponse({"url": url, "message": "redirect"}, status=HttpResponseRedirect.status_code)

                # Do not reactivate any obsolete proof when linking without verification.
                account.verified_accounts.filter(coder=coder).delete()
                account.accountverification_set.filter(coder=coder).delete()
                coder.add_account(account)
                response = {"message": "add", "account": account.dict()}
                return JsonResponse(response)
        except Exception as e:
            logger.error(f"Error while adding account: {e}")
            return account_message("Could not add account. Please try again later.", level="danger")
    elif name == "delete-account":
        pk = request.POST.get("id")
        if not pk and not value:
            return HttpResponseBadRequest("empty account value")
        try:
            lookup = {"pk": int(pk)} if pk else {"resource__host": request.POST.get("resource"), "key": value}
            with transaction.atomic():
                account = coder.lock_account_for_binding(coder.account_set.get(**lookup))
                if not Account.coders.through.objects.select_for_update().filter(account=account, coder=coder).exists():
                    return HttpResponseBadRequest("Account not found")
                account.coders.remove(coder)
                account.verified_accounts.filter(coder=coder).delete()
                account.accountverification_set.filter(coder=coder).delete()
                account.need_verification = account.need_verification or account.resource.has_account_verification
                account.updated = timezone.now()
                account.save(update_fields=["updated", "need_verification"])
        except Account.DoesNotExist, ValueError:
            return HttpResponseBadRequest("Account not found")
    elif name == "update-account":
        try:
            pk = request.POST.get("id")
            if request.user.has_perm("ranking.update_account"):
                account = Account.objects.get(pk=int(pk))
            else:
                account = Account.objects.get(pk=int(pk), coders=coder)
        except Exception:
            return HttpResponseBadRequest("Account not found")

        if not account.resource.has_accounts_infos_update:
            return HttpResponseBadRequest(f"Update not supported for {account.resource.host} resource")
        now = timezone.now()
        if account.updated and account.updated <= now:
            return HttpResponseBadRequest("Update in progress")

        usage = get_usage(request, group="update-account", key="user", rate="10/h", increment=True)
        if usage["should_limit"]:
            delta = timedelta(seconds=usage["time_left"])
            return HttpResponseBadRequest(f"Try again in {humanize.naturaldelta(delta)}", status=429)
        account.updated = now
        account.save(update_fields=["updated"])
    elif name == "update-statistics":
        usage = get_usage(request, group="update-statistics", key="user", rate="20/h", increment=True)
        if usage["should_limit"]:
            delta = timedelta(seconds=usage["time_left"])
            return HttpResponseBadRequest(f"Try again in {humanize.naturaldelta(delta)}", status=429)

        pk = request.POST.get("id")
        contest = get_object_or_404(Contest, pk=pk)
        if not has_update_statistics_permission(user, contest):
            return HttpResponseBadRequest("You have no permission to update statistics for this contest")

        job_id = str(uuid4())
        event_log = EventLog.objects.create(
            name="parse_statistic",
            related=contest,
            status=EventStatus.NONE,
            message="Update queued. Waiting for the worker to start...",
            job_id=job_id,
            is_live_stream=True,
        )
        try:
            call_command_parse_statistics.delay(contest_id=pk, job_id=job_id)
        except Exception as e:
            event_log.update(status=EventStatus.FAILED, message="", error=str(e))
            raise
        return JsonResponse({
            "status": "ok",
            "job_id": job_id,
            "can_view_live_log": can_view_live_related(user, contest),
            "live_logs_data_url": reverse("ranking:live_logs_data"),
        })
    elif name == "pre-delete-user":
        collector = Collector(using=router.db_for_write(type(user), instance=user))
        collector.collect([user])
        delete_counts = Counter({model._meta.label: len(objects) for model, objects in collector.data.items()})
        fast_delete_pks = {}
        for queryset in collector.fast_deletes:
            model = queryset.model
            if collected := collector.data.get(model):
                queryset = queryset.exclude(pk__in=[obj.pk for obj in collected])
            pks = queryset.order_by().values_list("pk", flat=True)
            # A relation can be reached through multiple cascade paths; count each row once.
            fast_delete_pks[model] = fast_delete_pks[model].union(pks) if model in fast_delete_pks else pks
        for model, pks in fast_delete_pks.items():
            delete_counts[model._meta.label] += pks.count()
        delete_info = sorted(((k, v) for k, v in delete_counts.items() if v), key=lambda d: d[1], reverse=True)
        delete_info = "\n".join(f"{k}: {v}" for k, v in delete_info)
        return JsonResponse({"status": "ok", "data": delete_info})
    elif name == "delete-user":
        username = request.POST.get("username")
        if username != user.username:
            return HttpResponseBadRequest(
                f"invalid username: found '{escape(username)}', expected '{escape(user.username)}'"
            )
        with transaction.atomic():
            user.delete()
    elif name == "activity":
        if value not in ["1", "0"]:
            return HttpResponseBadRequest("invalid value")
        value = int(value)
        content_type = request.POST.get("content_type")
        object_id = request.POST.get("object_id")
        activity_type = request.POST.get("activity_type")
        if content_type == "problem":
            content_type = ContentType.objects.get(app_label="clist", model="problem")
        elif activity_type in [Activity.Type.TODO, Activity.Type.SOLVED, Activity.Type.REJECT]:
            return HttpResponseBadRequest("invalid activity type")
        elif content_type == "contest":
            content_type = ContentType.objects.get(app_label="clist", model="contest")
        else:
            return HttpResponseBadRequest("invalid content type")

        kwargs = {
            "coder": coder,
            "content_type": content_type,
            "object_id": object_id,
            "activity_type": activity_type,
        }
        if value:
            Activity.objects.get_or_create(**kwargs)

            excluding_content_types_groups = [
                {Activity.Type.SOLVED, Activity.Type.REJECT, Activity.Type.TODO},
            ]
            for group in excluding_content_types_groups:
                if activity_type in group:
                    for other_activity_type in group:
                        if activity_type == other_activity_type:
                            continue
                        kwargs["activity_type"] = other_activity_type
                        Activity.objects.filter(**kwargs).delete()
        else:
            Activity.objects.filter(**kwargs).delete()

        return JsonResponse({"status": "ok", "state": value})
    elif name == "note":
        content_type = request.POST.get("content_type")
        object_id = request.POST.get("object_id")
        if content_type == "problem":
            content_type = ContentType.objects.get(app_label="clist", model="problem")

        kwargs = {
            "coder": coder,
            "content_type": content_type,
            "object_id": object_id,
        }

        action = request.POST.get("action")

        if action == "change":
            if not value:
                return HttpResponseBadRequest("empty value")
            if len(value) > 1000:
                return HttpResponseBadRequest("too long value")
            note, _created = Note.objects.get_or_create(**kwargs)
            note.text = value
            note.save(update_fields=["text"])
        elif action == "delete":
            Note.objects.filter(**kwargs).delete()
            value = ""
        else:
            return HttpResponseBadRequest(f"unknown action = {escape(action)}")

        return JsonResponse({"status": "ok", "state": value})
    elif name == "delete-virtual-start":
        pk = int(request.POST.get("id", -1))
        virtual_start = get_object_or_404(VirtualStart, pk=pk, coder=coder)
        virtual_start.delete()
    elif name == "finish-virtual-start":
        pk = int(request.POST.get("id", -1))
        virtual_start = get_object_or_404(VirtualStart, pk=pk, coder=coder, finish_time__isnull=True)
        virtual_start.finish_time = timezone.now()
        virtual_start.save(update_fields=["finish_time"])
    elif name == "reset-virtual-start" and request.user.has_perm("ranking.change_virtualstart"):
        pk = int(request.POST.get("id", -1))
        virtual_start = get_object_or_404(VirtualStart, pk=pk, coder=coder)
        virtual_start.start_time = timezone.now()
        virtual_start.finish_time = None
        virtual_start.addition = {}
        virtual_start.save(update_fields=["start_time", "finish_time", "addition"])
    elif name == "update-virtual-start-statistic":
        pk = int(request.POST.get("id", -1))
        virtual_start = get_object_or_404(VirtualStart, pk=pk, coder=coder)
        contest = virtual_start.contest.first()
        if not contest:
            return HttpResponseBadRequest("contest not found")

        problem_short = request.POST.get("problem")
        for problem in contest.problems_list:
            if get_problem_short(problem) == problem_short:
                break
        else:
            return HttpResponseBadRequest(f"unknown problem = {escape(problem_short)}")

        addition = virtual_start.addition
        problems = addition.setdefault("problems", {})

        def get_field(name):
            if name not in request.POST:
                return None
            val = request.POST.get(name)
            if not re.match(r"^[-+?:.,0-9]{0,50}$", val):
                raise ValueError(f"invalid {name} value = {val}")
            return val

        try:
            result = get_field("result")
            time = get_field("time")
            penalty = get_field("penalty")
            solving = get_field("solving")
        except ValueError as e:
            logger.error(f"Error while updating virtual start statistic: {e}")
            return HttpResponseBadRequest("invalid value")

        if not result and not time:
            problems.pop(problem_short, None)
            message = "result was deleted"
        else:
            if result[0].isdigit():
                result = as_number(result)
            message = "result was updated" if problem_short in problems else "result was added"
            problems[problem_short] = {"result": result, "time": time}
        if penalty is not None:
            addition["penalty"] = penalty
        if solving is not None:
            addition["solving"] = solving
        virtual_start.save(update_fields=["addition"])
        message = f"{problem_short}: {message}"
        return JsonResponse({"status": "success", "message": message})
    elif name == "standings-upload-solution":
        statistic_id = request.POST.get("statistic-id")
        if not statistic_id:
            return HttpResponseBadRequest("empty statistic id")
        with transaction.atomic():
            statistic = get_object_or_404(
                Statistics.objects.select_related("account").select_for_update(of=("self", "account")), pk=statistic_id
            )
            account = statistic.account
            if not VerifiedAccount.objects.filter(coder=coder, account=account, account__coders=coder).exists():
                return HttpResponseBadRequest("account is not verified")
            problem_short = request.POST.get("problem-short")
            if not problem_short:
                return HttpResponseBadRequest("empty problem short")
            problems = statistic.addition.get("problems", {})
            if problem_short not in problems:
                return HttpResponseBadRequest("problem not found")
            uploaded_file = request.FILES.get("file")
            if uploaded_file is None:
                return HttpResponseBadRequest("empty solution file")
            if uploaded_file.size > django_settings.PROBLEM_USER_SOLUTION_SIZE_LIMIT:
                return HttpResponseBadRequest("file is too large")
            try:
                file_content = uploaded_file.read().decode("utf-8")
            except UnicodeDecodeError:
                return HttpResponseBadRequest("file is not utf-8")
            if not re.match(r"^[\x00-\x7F]*$", file_content):
                return HttpResponseBadRequest("file is not text")
            problems[problem_short]["user_solution"] = file_content
            statistic.save(update_fields=["addition"])
            return JsonResponse({"status": "success", "message": "Solution was uploaded"})
    elif name in {"standings-detail", "standings-solution", "standings-auto-reload"}:
        field = {
            "standings-detail": "standings_with_detail",
            "standings-solution": "standings_with_solution",
            "standings-auto-reload": "standings_with_autoreload",
        }[name]
        if value is None:
            return HttpResponseBadRequest("Empty preference value")
        coder.update_or_get_setting(field, is_yes(value))
    elif name == "bookmark":
        action = request.POST.get("action")
        path = request.POST.get("path")
        if not path:
            return HttpResponseBadRequest("empty path")
        query = request.POST.get("query")
        if not query:
            return HttpResponseBadRequest("empty query")
        if action == "add":
            coder.bookmarks[path] = query
        elif action == "remove":
            coder.bookmarks.pop(path, None)
        else:
            return HttpResponseBadRequest(f"unknown action = {escape(action)}")
        if len(coder.bookmarks) > django_settings.MAX_BOOKMARKS_COUNT:
            return HttpResponseBadRequest("too many bookmarks")
        coder.save(update_fields=["bookmarks"])
    else:
        return HttpResponseBadRequest(f"unknown name = {escape(name)}")

    return HttpResponse("accepted")


def search(request, **kwargs):
    try:
        return _search(request, **kwargs)
    except ValidationError as error:
        return HttpResponseBadRequest("; ".join(error.messages))


def _matching_field_options(values, text, *, is_live):
    seen = set()
    term = (text or "").casefold()
    for value in values:
        if is_live and isinstance(value, (dict, list)):
            continue
        key = json.dumps(value, sort_keys=True, ensure_ascii=False)
        searchable = value if isinstance(value, str) else key
        if key in seen or (term and term not in searchable.casefold()):
            continue
        seen.add(key)
        yield value


def _live_standings_field_options(rows, lookup, text, page):
    # Treat a missing key and a JSON null as one suggestion.
    rows = rows.annotate(option=Coalesce(F(lookup), Cast(Value("null"), JSONField()))).alias(
        option_type=Func(F("option"), function="jsonb_typeof", output_field=TextField())
    )
    # Arbitrary JSON objects and arrays are not selectable during an ongoing contest.
    rows = rows.filter(option_type__in=("string", "number", "boolean", "null"))
    if text:
        option_text = Func(F("option"), template="(%(expressions)s #>> '{}')", output_field=TextField())
        rows = rows.alias(option_text=Coalesce(option_text, Value("null"), output_field=TextField()))
        rows = rows.filter(option_text__icontains=text)
    return rows.order_by("option").values_list("option", flat=True).distinct()[page]


def _standings_field_options(contest, field, text, page, *, is_live, view_private_fields):
    field = {"badge": "badges", "league": "leagues"}.get(field, field)
    if field in {"languages", "verdicts", "badges", "leagues"}:
        values = list(_matching_field_options(contest.info.get(field, []), text, is_live=is_live))
        if field != "leagues":
            values.insert(0, "any")
        return values[page]
    if field == "rating":
        return ["rated", "unrated"][page]

    private_key = f"_{field}"
    if private_key in contest.info:
        if not view_private_fields:
            raise ValidationError("You have no permission to view this field")
        options = _matching_field_options(contest.info[private_key], text, is_live=is_live)
        return list(options)[page]
    if is_private_field(field) and private_key in contest.info.get("fields", []):
        rows = contest.statistics_set.order_by().values_list(f"addition__{private_key}", flat=True).distinct()
        values = (v for row in rows.iterator() if row is not None for v in (row if isinstance(row, list) else [row]))
        return sorted(_matching_field_options(values, text, is_live=is_live))[page]
    if field not in contest.info.get("fields", []):
        raise ValidationError("Invalid field")

    lookup = f"addition__{field}"
    rows = contest.statistics_set.all()
    if is_live:
        if field == "url":
            rows = rows.filter(addition__url__regex=rf"^{ROUND_STANDINGS_URL_PATTERN}$")
        return _live_standings_field_options(rows, lookup, text, page)
    if text:
        rows = rows.filter(**{f"{lookup}__icontains": text})
    return rows.order_by(lookup).values_list(lookup, flat=True).distinct(lookup)[page]


def _search(request, **kwargs):
    query = request.GET.get("query", None)
    if not query or not isinstance(query, str):
        return HttpResponseBadRequest("invalid query")

    try:
        count = int(request.GET.get("count", django_settings.DEFAULT_COUNT_QUERY_))
        page = int(request.GET.get("page", 1))
    except TypeError, ValueError:
        return HttpResponseBadRequest("count and page must be positive integers")
    if count < 1 or page < 1:
        return HttpResponseBadRequest("count and page must be positive integers")
    count = min(count, django_settings.DEFAULT_COUNT_LIMIT_)
    text = request.GET.get("text", "")

    if query == "themes":
        ret = {}
        for t in django_settings.THEMES_:
            ret[t] = t.title()
        return JsonResponse(ret)
    if query == "timezones":
        ret = {}
        for tz in get_timezones():
            ret[tz["name"]] = f"{tz['name']} {tz['repr']}"
        return JsonResponse(ret)
    if query == "highlights":
        ret = {}
        for h in django_settings.HIGHLIGHT_STYLES:
            ret[h] = h
        return JsonResponse(ret)
    if query == "resources":
        qs = Resource.priority_objects.all()
        if is_yes(request.GET.get("has_statistics_logs")):
            qs = get_objects_for_user(request.user, "view_statistics_logs", qs)
        order = list(qs.query.order_by)
        if text:
            qs = qs.filter(Q(host__icontains=text) | Q(short_host__icontains=text))
            qs = qs.annotate(
                is_short=Case(
                    When(short_host=text, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
            order = ["-is_short", *order]
        qs = qs.order_by(*order)
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": r.id, "host": r.host, "text": r.host, "icon": r.icon_file.name} for r in qs]
    elif query == "contests":
        qs = Contest.objects.for_viewer(request.user).select_related("resource")
        if text:
            qs = qs.filter(title__icontains=text)
        if is_yes(request.GET.get("has_problems")):
            qs = qs.filter(info__problems__isnull=False, stage__isnull=True).exclude(info__problems__exact=[])
        if is_yes(request.GET.get("has_submissions")):
            qs = qs.filter(has_submissions=True)
        if is_yes(request.GET.get("has_statistics")):
            qs = qs.filter(n_statistics__gt=0)
        if is_yes(request.GET.get("has_started")):
            qs = qs.filter(start_time__lt=timezone.now())
        if is_yes(request.GET.get("has_virtual_start")):
            if request.user.is_authenticated:
                qs = qs.annotate(disabled=VirtualStart.contests_filter(request.user.coder))
            qs = qs.filter(start_time__lt=timezone.now(), stage__isnull=True, invisible=False)
        if is_yes(request.GET.get("has_statistics_logs")):
            qs = get_objects_for_user(request.user, "view_statistics_logs", qs)
        if resources := [r for r in request.GET.getlist("resources[]") if r]:
            qs = qs.filter(resource_id__in=resources)
        if resource_id := request.GET.get("resource"):
            qs = qs.filter(resource_id=resource_id)
        if no_stage := request.GET.get("no_stage"):
            qs = qs.filter(stage__isnull=is_yes(no_stage))
        qs = qs.order_by("-end_time", "-id")
        qs = qs[(page - 1) * count : page * count]
        ret = [
            {
                "id": r.id,
                "text": r.title,
                "icon": r.resource.icon_file.name,
                "title": r.title,
                "disabled": getattr(r, "disabled", False),
            }
            for r in qs
        ]
    elif query == "show-filter":
        coder = request.user.coder
        filter_ = Filter.objects.get(pk=request.GET.get("id"), coder=coder)
        contest_filter = coder.get_contest_filter(filters=[filter_])
        if not filter_.to_show:
            contest_filter = ~contest_filter
        qs = Contest.visible.select_related("resource").filter(contest_filter)
        qs = qs.order_by("-end_time", "-id")
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": r.id, "text": r.title, "icon": r.resource.icon_file.name, "url": r.actual_url} for r in qs]
    elif query == "series":
        qs = ContestSeries.objects.all()
        qs = qs.annotate(n_contests=SubqueryCount("contest"))
        if text:
            qs = qs.filter(get_icontains_filter(text, "name", "short"))
        qs = qs.order_by("-n_contests", "-pk")
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": r.id, "slug": r.slug, "text": r.text, "short": r.short, "name": r.name} for r in qs]
    elif query == "tags":
        qs = ProblemTag.objects.all()
        if text:
            qs = qs.filter(name__icontains=text)
        resources = request.get_filtered_list("resources[]")
        if resources:
            qs = qs.annotate(has_resource=Exists("problems", filter=Q(problem__resource_id__in=resources)))
            qs = qs.filter(has_resource=True)

        qs = qs.order_by("name")

        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": r.id, "text": r.name} for r in qs]
    elif query == "resources-for-add-account" and request.user.is_authenticated:
        coder = request.user.coder
        coder_accounts = coder.account_set.filter(resource=OuterRef("pk"))

        qs = (
            Resource.objects
            .annotate(has_coder_account=Exists(coder_accounts))
            .annotate(has_multi=F("has_multi_account"))
            .annotate(
                disabled=Case(
                    When(module__isnull=True, then=Value(True)),
                    When(has_coder_account=True, has_multi=False, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
        )
        if text:
            qs = qs.filter(host__icontains=text)
        qs = qs.order_by("disabled", "pk")

        qs = qs[(page - 1) * count : page * count]
        ret = [
            {
                "id": r.id,
                "text": r.host,
                "disabled": r.disabled,
                "icon": r.icon_file.name,
            }
            for r in qs
        ]
    elif query == "organization":
        qs = Organization.objects.all()

        name = request.GET.get("name")
        if name:
            qs = qs.filter(Q(name__icontains=name) | Q(name_ru__icontains=name) | Q(abbreviation__icontains=name))

        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": o.name, "text": o.name} for o in qs]
    elif query == "team":
        qs = Team.objects.all()

        name = request.GET.get("name")
        if name:
            qs = qs.filter(name__icontains=name)

        event = kwargs.get("event")
        if event:
            qs = qs.filter(event=event)
        qs = qs.annotate(
            disabled=Case(
                When(status=TeamStatus.NEW, then=Value(False)), default=Value(True), output_field=BooleanField()
            )
        ).order_by("disabled", "-modified", "pk")

        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": r.id, "text": r.name, "disabled": r.disabled} for r in qs]
    elif query == "country":
        qs = list(countries)
        name = request.GET.get("name")
        if name:
            name = name.lower()
            qs = [(c, n) for c, n in countries if name in n.lower()]
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": c, "text": n} for c, n in qs]
    elif query == "notpast":
        qs = Contest.objects.for_viewer(request.user).filter(end_time__gte=timezone.now())
        if text:
            qs = qs.filter(title__icontains=text)
        qs = qs.order_by("-end_time", "-id")
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": c.id, "text": c.title} for c in qs]
    elif query == "party":
        qs = Party.objects.for_user(request.user)
        if text:
            qs = qs.filter(name__icontains=text)
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": c.id, "text": c.name} for c in qs]
    elif query == "field-to-select":
        contest = get_object_or_404(
            Contest.objects.for_viewer(request.user, published_stages=True), pk=request.GET.get("cid")
        )
        field = request.GET.get("field")
        if not field or "__" in field:
            return HttpResponseBadRequest("Invalid field")
        is_live = not contest.is_over()
        if is_live and field in (django_settings.PROBLEM_API_IGNORE_FIELDS | {"problems", "_division_addition"}):
            return HttpResponseBadRequest("Invalid field")

        view_private_fields = request.has_contest_perm("view_private_fields", contest)
        if (field.startswith("_") or is_private_field(field)) and not view_private_fields:
            return HttpResponseBadRequest("You have no permission to view this field")

        values = _standings_field_options(
            contest,
            field,
            text,
            slice((page - 1) * count, page * count),
            is_live=is_live,
            view_private_fields=view_private_fields,
        )
        ret = [{"id": value, "text": value} for value in values]
    elif query == "problem-field-to-select":
        resource = get_object_or_404(Resource, pk=request.GET.get("resource"))
        field = request.GET.get("field")
        if not field or field not in resource.problems_fields_types or "__" in field:
            return HttpResponseBadRequest("Invalid field")
        field = f"info__{field}"
        qs = resource.problem_set.filter(visible=True)
        if text:
            qs = qs.filter(**{f"{field}__icontains": text})
        qs = qs.distinct(field).values_list(field, flat=True)
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": str(f) if f is not None else "none", "text": str(f)} for f in qs]
    elif query == "charts-field-select":
        if not request.user.is_superuser:
            return HttpResponseBadRequest("You have no permission")
        app_label, model_name = request.GET.get("source").split(".")
        model = apps.get_model(app_label, model_name)
        field_name = request.GET.get("field")
        field = model._meta.get_field(field_name)

        qs = model.objects.distinct(field_name)
        if text:
            if field.related_model:
                preset_related_fields = {"auth.user": "username"}
                related_source = f"{field.related_model._meta.app_label}.{field.related_model._meta.model_name}"
                if related_source in preset_related_fields:
                    related_field = preset_related_fields[related_source]
                else:
                    related_field = "pk"
                    for f in field.related_model._meta.get_fields():
                        t = type(f).__name__
                        if t in {"TextField", "CharField"}:
                            related_field = f.name
                            break
                qs_field = f"{field_name}__{related_field}"
            else:
                qs_field = field_name
            qs = qs.filter(**{f"{qs_field}__icontains": text})

        qs = qs[(page - 1) * count : page * count]
        attr = field.get_attname()
        ret = []
        for f in qs:
            f_id = str(getattr(f, attr))
            f_text = str(getattr(f, field_name))
            ret.append({"id": f_id, "text": f_text})
    elif query == "coders":
        qs = Coder.objects.select_related("user")

        if contest_id := request.GET.get("contest"):
            contests = Contest.objects.for_viewer(request.user, published_stages=True).filter(pk=contest_id)
            qs = qs.annotate(has_contest=Exists("account", filter=Q(account__statistics__contest__in=contests)))
            qs = qs.filter(has_contest=True)
        if resource_id := request.GET.get("resource"):
            qs = qs.annotate(has_resource=Exists("account", filter=Q(account__resource_id=resource_id)))
            qs = qs.filter(has_resource=True)

        order = []
        if search := request.GET.get("search"):
            qs = qs.filter(
                Q(username__icontains=search)
                | Q(user__first_name__icontains=search)
                | Q(user__last_name__icontains=search)
            )
            qs = qs.annotate(
                search_weight=Case(
                    When(username__iexact=search, then=Value(0)),
                    When(user__first_name__iexact=search, then=Value(1)),
                    When(user__last_name__iexact=search, then=Value(1)),
                    default=Value(2),
                    output_field=IntegerField(),
                )
            )
            order.append("search_weight")
        if request.user.is_authenticated:
            qs = qs.annotate(
                my_weight=Case(
                    When(pk=request.user.coder.pk, then=Value(0)), default=Value(1), output_field=IntegerField()
                )
            )
            order.append("my_weight")
        qs = qs.order_by(*order, "-n_contests", "pk")

        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": coder.id, "text": coder.detailed_name} for coder in qs]
    elif query == "accounts":
        qs = Account.objects
        if contests := (request.get_filtered_list("contest") or request.get_filtered_list("contests[]")):
            contests = Contest.objects.for_viewer(request.user, published_stages=True).filter(pk__in=contests)
            qs = qs.filter(statistics__contest__in=contests)
            order = ["statistics__place_as_int", "-statistics__solving"]
            with_resource = False
        elif resources := (request.get_filtered_list("resource") or request.get_filtered_list("resources[]")):
            qs = qs.filter(resource_id__in=resources)
            order = ["resource_rank"]
            with_resource = False
        else:
            order = ["-n_contests", "pk"]
            with_resource = True
            qs = qs.select_related("resource")

        if search := request.GET.get("search"):
            qs = qs.filter(get_iregex_filter(search, "key", "name", suffix="__icontains"))
            qs = qs.annotate(
                search_match=Case(
                    When(Q(key__iexact=search) | Q(name__iexact=search), then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
            order = ["-search_match", *order]
        qs = qs.order_by(*order, "pk")

        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": account.id, "text": account.display(with_resource=with_resource)} for account in qs]
    elif query == "coder_lists" and request.user.is_authenticated:
        qs = request.user.coder.my_list_set.all()
        if search := request.GET.get("search"):
            qs = qs.filter(name__icontains=search)
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": coder_list.id, "text": coder_list.name} for coder_list in qs]
    elif query == "coder_chats" and request.user.is_authenticated:
        qs = request.user.coder.chats.all()
        if search := request.GET.get("search"):
            qs = qs.filter(title__icontains=search)
        qs = qs[(page - 1) * count : page * count]
        ret = [{"id": coder_chat.id, "text": coder_chat.title} for coder_chat in qs]
    else:
        return HttpResponseBadRequest(f"invalid query = {escape(query)}")

    result = {
        "items": ret,
        "more": len(ret) and len(ret) == count,
    }

    return HttpResponse(json.dumps(result, ensure_ascii=False), content_type="application/json")


@login_required
@require_http_methods(["POST"])
def get_api_key(request):
    if hasattr(request.user, "api_key") and request.user.api_key is not None:
        api_key = request.user.api_key
    else:
        api_key = ApiKey.objects.create(user=request.user)
    return HttpResponse(api_key.key)


@login_required
@require_http_methods(["DELETE"])
def remove_api_key(request):
    ret = ApiKey.objects.filter(user=request.user).delete()
    return HttpResponse(str(ret))


def unsubscribe(request):
    pk = request.GET.get("pk")
    secret = request.GET.get("secret")
    notification = get_object_or_404(Notification, pk=pk, secret=secret)
    if "unsubscribe" in request.POST:
        if request.POST.get("unsubscribe"):
            notification.delete()
        return HttpResponse("ok")
    return render(request, "unsubscribe.html", context={"notification": notification})


@login_required
@require_http_methods(["GET", "POST"])
def party_action(request, secret_key, action):
    party = get_object_or_404(Party, secret_key=secret_key)
    if request.method == "GET":
        return render(request, "party_action.html", {"party": party, "action": action})
    coder = request.user.coder
    if coder.party_set.filter(pk=party.id).exists():
        if action == "join":
            messages.warning(request, f"You are already in {party.name}.")
        elif action == "leave":
            coder.party_set.remove(party)
            messages.success(request, f"You leave party {party.name}.")
    else:
        if action == "join":
            party.coders.add(coder)
            messages.success(request, f"You join to {party.name}.")
        elif action == "leave":
            messages.warning(request, f"You are not there in {party.name}.")
    return HttpResponseRedirect(reverse("coder:party", args=[party.slug]))


def party(request, slug, tab="ranking"):
    party = get_object_or_404(Party.objects.for_user(request.user), slug=slug)

    party_contests = (
        Contest.objects
        .filter(ratings__party=party)
        .annotate(has_statistics=Exists("statistics"))
        .order_by("-end_time", "-id")
    )

    filt = Q(ratings__party=party, statistics__account__coders=OuterRef("pk"))
    coders = (
        party.coders
        .annotate(n_participations=SubqueryCount("account__resource__contest", filter=filt))
        .order_by("-n_participations")
        .select_related("user")
    )
    set_coders = set(coders)

    if request.user.is_authenticated:
        ignore_filters = request.user.coder.filter_set.filter(categories__contains=["calendar"]).order_by("created")
        ignore_filters = list(ignore_filters.values("id", "name"))
    else:
        ignore_filters = []
    ignore_filters.append({"id": 0, "name": "disable long"})

    results = []
    total = {}

    contests = Contest.objects.filter(ratings__party=party).select_related("resource")
    future = contests.filter(end_time__gt=timezone.now()).order_by("start_time")

    statistics = (
        Statistics.objects
        .filter(
            account__coders__in=party.coders.all(),
            contest__in=party_contests.filter(start_time__lt=timezone.now()),
            contest__end_time__lt=timezone.now(),
        )
        .order_by("-contest__end_time", "-contest__id")
        .select_related("contest", "account", "contest__resource")
        .prefetch_related("account__coders", "account__coders__user")
    )

    contests_standings = collections.OrderedDict(
        (c, {}) for c in contests.filter(end_time__lt=timezone.now()).order_by("-end_time", "-id")
    )
    for statistic in statistics:
        contest = statistic.contest
        for coder in statistic.account.coders.all():
            if coder in set_coders:
                standings = contests_standings[contest].setdefault(statistic.addition.get("division", "__none__"), [])
                standings.append({
                    "solving": statistic.solving,
                    "upsolving": statistic.upsolving or 0,
                    "stat": statistic,
                    "coder": coder,
                })

    for contest, divisions in contests_standings.items():
        standings = []
        fields = collections.OrderedDict()
        if len(divisions) > 1 or "__none__" not in divisions:
            fields["division"] = ("Div", "division", "Division")
        for _division, statistics in divisions.items():
            if statistics:
                max_solving = max(s["solving"] for s in statistics) or 1
                max_total = max(s["solving"] + s["upsolving"] for s in statistics) or 1

                for s in statistics:
                    solving = s["solving"]
                    upsolving = s["upsolving"]
                    s["score"] = 4.0 * (solving + upsolving) / max_total + 1.0 * solving / max_solving
                    s["interpretation"] = f"4 * ({solving} + {upsolving}) / {max_total} + {solving} / {max_solving}"
                    s["division"] = s["stat"].addition.get("division", "").replace("_", " ")

                max_score = max(s["score"] for s in statistics) or 1
                for s in statistics:
                    s["score"] = 100.0 * s["score"] / max_score
                    s["interpretation"] = [f"100 * ({s['interpretation']}) / {max_score}"]

                for s in statistics:
                    coder = s["coder"]
                    d = total.setdefault(coder.id, {})
                    d["score"] = s["score"] + d.get("score", 0)
                    d["coder"] = coder
                    d["num"] = d.setdefault("num", 0) + 1
                    d["avg"] = f"{(d['score'] / d['num']):.2f}"

                    d, s = d.setdefault("stat", {}), s["stat"]

                    solved = s.addition.get("solved", {})
                    d["solving"] = solved.get("solving", s.solving) + d.get("solving", 0)
                    d["upsolving"] = solved.get("upsolving", s.upsolving or 0) + d.get("upsolving", 0)

                standings.extend(statistics)

        standings.sort(key=lambda s: s["score"], reverse=True)

        results.append({
            "contest": contest,
            "standings": standings,
            "fields": list(fields.values()),
        })

    total = sorted(total.values(), key=lambda d: d["score"], reverse=True)
    results.insert(
        0,
        {
            "standings": total,
            "fields": [("Num", "num", "Number contests"), ("Avg", "avg", "Average score")],
        },
    )

    for result in results:
        place = 0
        prev = None
        for i, s in enumerate(result["standings"]):
            if prev != s["score"]:
                prev = s["score"]
                place = i + 1
            s["place"] = place

    admins = party.admins.all()

    return render(
        request,
        "party.html",
        {
            "ignore_filters": [],
            "fixed_ignore_filters": ignore_filters,
            "timezone": get_timezone(request),
            "future": future,
            "party": party,
            "party_contests": party_contests,
            "results": results,
            "coders": coders,
            "admins": admins,
            "tab": "ranking" if tab is None else tab,
        },
    )


def parties(request):
    parties = Party.objects.for_user(request.user).order_by("-created")
    parties = parties.prefetch_related("coders", "rating_set")
    return render(request, "parties.html", {"parties": parties})


def party_contests(request, slug):
    party = get_object_or_404(Party.objects.for_user(request.user), slug=slug)

    action = request.POST.get("action")
    if action is not None:
        if (
            action == "party-contest-toggle"
            and request.user.is_authenticated
            and party.has_permission_toggle_contests(request.user.coder)
        ):
            contest = get_object_or_404(Contest, pk=request.POST.get("pk"))
            rating, created = Rating.objects.get_or_create(contest=contest, party=party)
            if not created:
                rating.delete()
                return HttpResponse("deleted")
            return HttpResponse("created")
        return HttpResponseBadRequest("fail")

    return main(request, party=party)


def add_query_to_list(request, uuid, query):
    if request.method == "POST" and request.user.is_authenticated and uuid and query:
        get_object_or_404(CoderList, owner=request.user.coder, uuid=uuid)
        return view_list(request, uuid, raw_query=query)
    return None


def view_list(request, uuid, *, raw_query=None):
    coder = request.user.coder if request.user.is_authenticated else None
    if raw_query is None:
        coder = request.as_coder or coder
    qs = CoderList.filter_for_coder(coder=coder)
    qs = qs.prefetch_related("values__account__resource")
    qs = qs.prefetch_related("values__coder")
    coder_list = get_object_or_404(qs, uuid=uuid)
    can_modify = coder_list.can_manage(coder)

    request_post = {"raw": raw_query} if raw_query is not None else request.POST
    if request_post:
        if not can_modify:
            return HttpResponseBadRequest("Only the owner can change the list")
        if "uuid" in request_post and request_post["uuid"] != uuid:
            return HttpResponseBadRequest("Wrong uuid value")
        group_id, group = request_post.get("group_id"), None
        existing_groups = set()

        def reset_group_id():
            nonlocal group_id, group, existing_groups
            if group is not None and not group.values.exists():
                group.delete()
            group_id, group = None, None
            existing_groups = set()

        def get_group_id():
            nonlocal group_id, group
            if group is None:
                if group_id is None:
                    group = coder_list.groups.create()
                else:
                    group = get_object_or_404(coder_list.groups, pk=group_id)
                group_id = group.pk
            return group_id

        def add_coder(c, log_value=None):
            log_value = log_value or c.username
            if coder_list.values.count() >= django_settings.CODER_LIST_N_VALUES_LIMIT_:
                request.logger.warning(f"Limit reached. Coder {log_value} not added")
                return
            if qs := coder_list.groups.filter(values__coder=c):
                existing_groups.update(qs)
                request.logger.warning(f"Coder {log_value} has already been added")
                return
            ListValue.objects.create(coder_list=coder_list, coder=c, group_id=get_group_id())
            group.touch()
            request.logger.success(f"Added {log_value} coder to list")

        def add_account(a, log_value=None):
            log_value = log_value or a.key
            if coder_list.values.count() >= django_settings.CODER_LIST_N_VALUES_LIMIT_:
                request.logger.warning(f"Limit reached. Account {log_value} not added")
                return
            if qs := coder_list.groups.filter(Q(values__account=a) | Q(values__coder__account=a)):
                existing_groups.update(qs)
                request.logger.warning(f"Account {log_value} has already been added")
                return
            ListValue.objects.create(coder_list=coder_list, account=a, group_id=get_group_id())
            group.touch()
            request.logger.success(f"Added {log_value} account to list")

        if request_post.get("coder"):
            c = get_object_or_404(Coder, pk=request_post.get("coder"))
            add_coder(c)
        elif request_post.get("account"):
            a = get_object_or_404(Account, pk=request_post.get("account"))
            add_account(a)
        elif delete_group_id := request_post.get("delete_group_id"):
            deleted, *_ = coder_list.groups.filter(pk=delete_group_id).delete()
            if deleted:
                request.logger.success("Deleted from list")
            else:
                request.logger.warning("Nothing has been deleted")
        elif request_post.get("raw"):
            raw = request_post.get("raw")
            lines = raw.strip().splitlines()

            if group_id and len(lines) > 1:
                request.logger.warning(f"Ignore {len(lines) - 1} line(s)")
                lines = lines[:1]

            for index, line in enumerate(lines):
                if index:
                    reset_group_id()
                values = accounts_split(line.strip())
                n_coders = 0
                n_accounts = 0
                group_name = None
                for value in values:
                    try:
                        if ":" not in value:
                            if n_coders:
                                request.logger.warning(f'Coder must be one, value = "{value}"')
                                continue
                            coders = list(Coder.objects.filter(username=value))
                            if not coders:
                                request.logger.warning(f'Not found coder, value = "{value}"')
                                continue
                            if len(coders) > 1:
                                request.logger.warning(f'Too many coders found = "{coders}", value = "{value}"')
                                continue
                            add_coder(coders[0], log_value=value)
                            n_coders += 1
                        else:
                            host, account = value.split(":", 1)
                            if host == "NAME":
                                group_name = account
                                if qs := coder_list.groups.filter(name=group_name):
                                    existing_groups.update(qs)
                                continue
                            resources = list(Resource.objects.filter(Q(host=host) | Q(short_host=host)))
                            if not resources:
                                request.logger.warning(f'Not found host = "{host}", value = "{value}"')
                                continue
                            if len(resources) > 1:
                                request.logger.warning(f'Too many resources found = "{resources}", value = "{value}"')
                                continue
                            resource = resources[0]
                            renamings = resource.accountrenaming_set
                            for suffix in "__exact", "__iexact":
                                last_account = account
                                while next_renaming := renamings.filter(**{f"old_key{suffix}": last_account}).first():
                                    last_account = next_renaming.new_key
                                accounts = list(resource.account_set.filter(**{f"key{suffix}": last_account}))
                                if accounts:
                                    break
                            if not accounts:
                                request.logger.warning(f'Not found account = "{account}", value = "{value}"')
                                continue
                            if len(accounts) > 1:
                                request.logger.warning(f'Too many accounts found = "{accounts}", value = "{value}"')
                                continue
                            add_account(accounts[0], log_value=value)
                            n_accounts += 1
                    except Exception as e:
                        logger.error(f"Error while adding raw to coder list: {e}")
                        request.logger.error(f'Some problem with value = "{value}"')

                if group_id:
                    get_group_id()
                if not group and existing_groups:
                    group = existing_groups.pop()
                if group and existing_groups:
                    group = MergedModelInstance.create(group, existing_groups)
                    for g in existing_groups:
                        g.delete()
                    request.logger.info(f"Merged {len(existing_groups) + 1} groups")
                if group and group_name:
                    group.name = group_name
                    group.save(update_fields=["name"])
        elif value_id := request_post.get("delete_value_id"):
            list_value = get_object_or_404(coder_list.values, pk=value_id)
            list_group = list_value.group
            list_group.touch()
            deleted, *_ = list_value.delete()
            if deleted:
                if not list_group.values.exists():
                    deleted, *_ = list_group.delete()
                    if deleted:
                        request.logger.success("Deleted group from list")
                    else:
                        request.logger.error("Group has not been deleted")
                request.logger.success("Deleted from list")
            else:
                request.logger.warning("Nothing has been deleted")
        else:
            request.logger.warning("No action specified")
        if raw_query is None and request.is_ajax():
            response_messages = [{"level": m.level_tag, "message": m.message} for m in messages.get_messages(request)]
            return JsonResponse({"status": "ok", "messages": response_messages})
        reset_group_id()
        url = reverse("coder:list", args=(uuid,)) if raw_query is not None else request.get_full_path()
        return allowed_redirect(url)

    coder_list_groups = coder_list.related_groups
    request_method = "GET" if can_modify else "EMPTY"

    sort_fields = ["created", "modified", "name"]
    if sort_field := request.get_sort_field(options=sort_fields, method=request_method):
        coder_list_groups = coder_list_groups.order_by(sort_field)
    sort_field_select = {"options": sort_fields}

    custom_fields = ["modified", "created"]
    custom_field_select = {"options": custom_fields}
    custom_field_select["values"] = request.get_filtered_list("field", options=custom_fields, method=request_method)

    context = {
        "coder_list": coder_list,
        "coder_list_groups": coder_list_groups,
        "sort_field_select": sort_field_select,
        "custom_field_select": custom_field_select,
        "can_modify": can_modify,
        "coder": coder,
    }

    if len(coder_list_groups) > 1:
        context["versus"] = "/vs/".join([group.profile_str() for group in coder_list_groups])

    return render(request, "coder_list.html", context)


def filter_contests_with_advanced_to_stats(request, params):
    contests_ids = request.GET.getlist("contest")
    contests_ids = list(dict.fromkeys(r for r in contests_ids if r))
    if not contests_ids:
        return None

    contests = Contest.objects.for_viewer(request.user, published_stages=True).filter(pk__in=contests_ids)
    params["contests"] = contests
    contests_ids = [contest.pk for contest in contests]

    contest_filter = Q(contest__in=contests_ids)
    contest_filter &= Q(addition___no_update_n_contests__isnull=True) | Q(addition___no_update_n_contests=False)
    account_statistics_filter = Q(statistics__contest__in=contests_ids)
    account_statistics_filter &= Q(statistics__addition___no_update_n_contests__isnull=True) | Q(
        statistics__addition___no_update_n_contests=False
    )
    stats = Statistics.objects.filter(contest_filter)

    adv_filter = Q()
    account_adv_filter = Q()
    if contests.filter(with_advance=True).exists():
        adv_options = (
            stats
            .filter(addition___advance__next__isnull=False)
            .order_by()
            .values_list("addition___advance__next", flat=True)
            .distinct()
        )
        advanced = request.GET.getlist("advanced")
        params["advanced_filter"] = {
            "values": advanced,
            "options": ["true", "false", *adv_options],
            "noajax": True,
            "nomultiply": True,
            "nogroupby": True,
        }

        for adv in advanced:
            if adv not in params["advanced_filter"]["options"]:
                continue
            if adv in ["true", "false"]:
                adv_filter |= Q(advanced=adv == "true")
                account_adv_filter |= Q(statistics__advanced=adv == "true")
            else:
                adv_filter |= Q(addition___advance__next=adv, advanced=True)
                account_adv_filter |= Q(statistics__addition___advance__next=adv, statistics__advanced=True)
            params["advanced_filter"]["value"] = bool(advanced)
    stats = stats.filter(adv_filter)
    account_statistics_filter &= account_adv_filter

    accounts = Account.objects.annotate(has_contest_stat=Exists(stats.filter(account_id=OuterRef("id")))).filter(
        has_contest_stat=True
    )

    return {
        "contest_filter": contest_filter,
        "adv_filter": adv_filter,
        "statistics": stats,
        "accounts": accounts,
        "account_statistics_filter": account_statistics_filter,
        "single_contest": len(contests_ids) == 1,
    }


def can_rename_accounts(user):
    return (
        user.is_authenticated and user.is_active and (user.is_staff or user.has_perm("ranking.change_accountrenaming"))
    )


@require_http_methods(["POST"])
def rename_accounts(request):
    if not can_rename_accounts(request.user):
        return JsonResponse({"message": "You do not have permission to rename accounts."}, status=403)

    selected_ids = request.POST.getlist("accounts")
    if not 2 <= len(selected_ids) <= MAX_ACCOUNTS_TO_RENAME:
        return JsonResponse({"message": f"Select between 2 and {MAX_ACCOUNTS_TO_RENAME} accounts."}, status=400)
    try:
        account_ids = {int(pk) for pk in selected_ids}
        target_id = int(request.POST.get("target", ""))
    except ValueError:
        return JsonResponse({"message": "Invalid account selection."}, status=400)
    if len(account_ids) < 2 or any(pk <= 0 or pk > 2**63 - 1 for pk in account_ids):
        return JsonResponse({"message": "Select at least two different accounts."}, status=400)
    if target_id not in account_ids:
        return JsonResponse({"message": "Choose an account to keep from the selected accounts."}, status=400)

    with transaction.atomic():
        # Match the standings lock order before merging results and updating resource counters.
        resource_id = Account.objects.filter(pk=target_id).values_list("resource_id", flat=True).first()
        if resource_id is None:
            return JsonResponse(
                {"message": "Some selected accounts no longer exist. Refresh your selection."}, status=400
            )
        locked_resources = lock_account_resources(resource_id, include_related=True)
        accounts = list(
            Account.objects
            .select_related("resource")
            .select_for_update(of=("self",))
            .filter(pk__in=account_ids)
            .order_by("pk")
        )
        if len(accounts) != len(account_ids):
            return JsonResponse(
                {"message": "Some selected accounts no longer exist. Refresh your selection."}, status=400
            )
        if any(account.resource_id != resource_id for account in accounts):
            return JsonResponse({"message": "Selected accounts must belong to the same resource."}, status=400)
        target = next(account for account in accounts if account.pk == target_id)
        if target.deleted:
            return JsonResponse(
                {"message": "Choose an account that is not deleted as the account to keep."}, status=400
            )

        sources = [account for account in accounts if account.pk != target_id]
        source_keys = [account.key for account in sources]
        try:
            for account in sources:
                target = rename_account(account, target, locked_resources=locked_resources)
        except AccountResourcesChanged:
            transaction.set_rollback(True)
            return JsonResponse({"message": "Related accounts changed. Refresh your selection."}, status=409)
        LogEntry.objects.log_actions(
            user_id=request.user.pk,
            queryset=[target],
            action_flag=CHANGE,
            change_message=f"Merged accounts into {target.key} on {target.resource.host}: {', '.join(source_keys)}",
        )

    return JsonResponse({"message": f"Renamed {len(sources)} account(s) into {target.key}.", "target": target.pk})


@page_template("accounts_paging.html")
@context_pagination()
def accounts(request, template="accounts.html"):
    accounts = Account.objects.select_related("resource")
    accounts = accounts.annotate(has_coders=Exists("coders"))
    if request.user.is_authenticated:
        coder = request.as_coder or request.user.coder
        accounts = accounts.annotate(my_account=Exists("coders", filter=Q(coder=coder)))
    else:
        coder = None
    params = {}

    action = request.POST.get("action")
    if action == "link":
        if not request.user.has_perm("ranking.link_account"):
            return HttpResponseForbidden("You have no permission to link accounts")
        link_accounts = request.POST.getlist("accounts")
        if link_accounts and (link_coder_id := request.POST.get("coder")):
            link_coder = get_object_or_404(Coder, pk=link_coder_id)
            linked_accounts = list(Account.objects.filter(pk__in=link_accounts).exclude(coders__pk=link_coder.pk))
            link_coder.account_set.add(*linked_accounts)
            coder_url = reverse("coder:profile", args=[coder.username])
            message = format_inbox_link("Added by", coder.display_name, coder_url)
            NotificationMessage.link_accounts(link_coder, linked_accounts, message=message, sender=coder)
            request.logger.success(f"Linked {len(linked_accounts)} account(s) to {link_coder.username}")
        return allowed_redirect(url_transform(request, with_remove=True, accounts=None, action=None))
    if action == "add_to_list":
        to_list_accounts = Account.objects.filter(pk__in=request.POST.getlist("to_list_accounts"))
        query = "\n".join(f"{a.resource.host}:{a.key}" for a in to_list_accounts)
        if response := add_query_to_list(request, uuid=request.POST.get("to_list"), query=query):
            return response
        return allowed_redirect(url_transform(request, with_remove=True, to_list_accounts=None, action=None))

    if request.user.has_perm("ranking.link_account"):
        link_coder = request.GET.get("coder")
        if link_coder:
            link_coder = Coder.objects.get(pk=link_coder)
            params["link_coders"] = [link_coder]
        link_accounts = request.GET.getlist("accounts")
        if link_accounts:
            params["link_accounts"] = set(link_accounts)

    search = request.GET.get("search")
    if search:
        filt = get_iregex_filter(
            search,
            "name",
            "key",
            suffix="__contains",
            mapping={
                "key": {"fields": ["key"]},
                "name": {"fields": ["name"]},
                "with_coder": {
                    "fields": ["coders"],
                    "suff": "__isnull",
                    "func": lambda v: v not in django_settings.YES_,
                },
            },
            logger=request.logger,
        )
        accounts = accounts.filter(filt)
        if request.user.has_perm("ranking.link_account"):
            coders_counter = Counter(accounts.filter(has_coders=True).values_list("coders__pk", flat=True))
            most_coder = coders_counter.most_common()
            if most_coder:
                link_coder, _ = most_coder[0]
                link_coder = Coder.objects.get(pk=link_coder)
                params["link_coders"] = [link_coder]

    countries = request.GET.getlist("country")
    countries = {c for c in countries if c}
    if countries:
        accounts = accounts.filter(country__in=countries)
        params["countries"] = countries

    resources = request.get_resources()
    if resources:
        accounts = accounts.filter(resource__in=resources)
        params["resources"] = resources

    list_uuids = [v for v in request.GET.getlist("list") if v]
    if list_uuids:
        accounts_filter = CoderList.accounts_filter(list_uuids, coder=coder, logger=request.logger)
        accounts = accounts.filter(accounts_filter)
        accounts_annotate = CoderList.accounts_annotate(list_uuids, coder=coder)
        accounts = accounts.annotate(value_instead_key=accounts_annotate)

    # qualifiers
    filtered_stats = filter_contests_with_advanced_to_stats(request, params)
    if filtered_stats:
        stats = filtered_stats["statistics"]
        prefetch_stats = stats.select_related("contest").order_by("contest_id")

        accounts = accounts.prefetch_related(Prefetch("statistics_set", prefetch_stats, to_attr="selected_stats"))
        if filtered_stats["single_contest"]:
            # Statistics is unique by (account, contest), so this join cannot duplicate accounts and PostgreSQL can
            # choose the best side to scan first for the requested ordering.
            accounts = accounts.filter(filtered_stats["account_statistics_filter"])
            accounts = accounts.annotate(selected_time=F("statistics__contest__start_time"))
            accounts = accounts.annotate(selected_contest=F("statistics__contest_id"))
            accounts = accounts.annotate(selected_place=F("statistics__place_as_int"))
        else:
            statistics_filter = filtered_stats["contest_filter"] & filtered_stats["adv_filter"]
            accounts = accounts.alias(has_statistic=Exists("statistics", filter=statistics_filter)).filter(
                has_statistic=True
            )
            subquery = stats.filter(account=OuterRef("pk"))
            subquery = subquery.order_by("contest__start_time", "contest_id", "place_as_int")
            subquery = subquery[:1]
            accounts = accounts.annotate(selected_time=Subquery(subquery.values("contest__start_time")))
            accounts = accounts.annotate(selected_contest=Subquery(subquery.values("contest_id")))
            accounts = accounts.annotate(selected_place=Subquery(subquery.values("place_as_int")))

    if account_type := Account.get_type(account_type_value := request.GET.get("account_type")):
        accounts = accounts.filter(account_type=account_type)
        params["account_type"] = account_type_value

    if coder_kind := request.GET.get("coder_kind"):
        accounts = Account.apply_coder_kind(accounts, coder_kind, logger=request.logger)
        params["coder_kind"] = coder_kind

    to_list = request.GET.get("to_list")
    if to_list:
        to_list_accounts_filter = CoderList.accounts_filter([to_list], coder=coder, logger=request.logger)
        to_list_accounts = Account.objects.filter(to_list_accounts_filter)
        accounts = accounts.annotate(to_list=Exists(to_list_accounts.filter(pk=OuterRef("pk"))))
        params["to_list"] = to_list

    context = {
        "navbar_admin_model": Account,
        "params": params,
        "can_rename_accounts": can_rename_accounts(request.user),
        "max_accounts_to_rename": MAX_ACCOUNTS_TO_RENAME,
    }
    addition_table_fields = [
        "n_writers",
        "modified",
        "updated",
        "created",
        "name",
        "key",
        "account_type",
        "last_rating_activity",
        "last_submission",
    ]
    addition_table_fields += django_settings.ACCOUNT_STATISTIC_FIELDS
    fixed_fields = ["rating", "resource_rank", "n_contests", "last_activity"]
    table_fields = fixed_fields + addition_table_fields

    chart_field = request.GET.get("chart_column")
    groupby = request.get_filtered_value("groupby", ["country", "resource"])
    fields = request.GET.getlist("field")

    # custom fields
    custom_fields = set()
    fields_types = {}
    for resource in resources:
        for k, v in resource.accounts_fields_types.items():
            if k in table_fields:
                continue
            v = set(v)
            field_type = None
            if v <= {"bool", "int"}:
                field_type = "int"
            elif v <= {"int", "bool", "float"}:
                field_type = "float"
            elif v <= {"str"}:
                field_type = "str"
            else:
                continue
            fields_types[k] = field_type
            custom_fields.add(k)
    custom_fields = sorted(custom_fields)
    if chart_field and chart_field not in table_fields:
        if chart_field not in custom_fields:
            chart_field = None
        elif chart_field not in fields:
            fields.append(chart_field)

    # chart
    if chart_field:
        if chart_field in table_fields:
            field = chart_field
            cast = None
        else:
            field = f"info__{chart_field}"
            cast = fields_types[chart_field]
        context["chart"] = make_chart(accounts, field=field, groupby=groupby, cast=cast, logger=request.logger)
        context["groupby"] = groupby
    else:
        context["chart"] = False

    # custom fields
    custom_options = custom_fields + list(addition_table_fields)
    custom_values = [v for v in fields if v and v in custom_options]
    context["custom_fields"] = {
        "values": custom_values,
        "options": custom_options,
        "noajax": True,
        "nogroupby": True,
        "nourl": True,
    }
    context["fields_types"] = fields_types

    # sort select
    sort_options = ["account", *fixed_fields, *custom_values]
    orderby = request.get_filtered_list("sort_column", options=sort_options)
    order = request.GET.get("sort_order") if orderby else None
    sort_select = {"options": sort_options, "rev_order": True, "nomultiply": len(orderby) <= 1}
    context["sort_select"] = sort_select

    skip_actions_columns = set()
    for field in list(custom_fields):
        if is_rating_prediction_field(field):
            custom_fields.remove(field)
            skip_actions_columns.add(field)
    context["skip_actions_columns"] = skip_actions_columns

    for field in context["custom_fields"]["values"]:
        if field not in custom_fields:
            continue
        k = f"info__{field}"
        if field in orderby or field == chart_field:
            types = fields_types[field]
            if types == "int":
                accounts = accounts.annotate(**{k: Cast(JSONF(k), BigIntegerField())})
            elif types == "float":
                accounts = accounts.annotate(**{k: Cast(JSONF(k), FloatField())})
        else:
            accounts = accounts.annotate(**{k: JSONF(k)})

    # ordering
    order_fields = []
    for order_field in orderby:
        if order_field == "account":
            order_fields.append("key")
        elif order_field in table_fields:
            order_fields.append(order_field)
        elif order_field in custom_fields:
            order_fields.append(f"info__{order_field}")
        elif order_field:
            request.logger.error(f"Not found `{order_field}` column for sorting")
    if filtered_stats and not order_fields:
        if filtered_stats["single_contest"]:
            order_fields.append("selected_place")
        else:
            order_fields.extend(["selected_time", "selected_contest", "selected_place"])
    orderby = order_fields if not order_fields or isinstance(order_fields, list) else [order_fields]

    if orderby:
        context["row_number_field"] = ",".join(orderby)
        context["row_number_operator"] = "__gt" if order == "desc" else "__lt"

    if order in ["asc", "desc"]:
        orderby = [get_order_by(o, order) for o in orderby]
    elif order:
        request.logger.warning(f"Not found `{order}` order for sorting")
    orderby = orderby or ["-created"]
    accounts = accounts.order_by(*orderby)

    context["accounts"] = accounts
    context["resources_custom_fields"] = custom_fields
    context["with_account_ratings"] = not resources or any(r.ratings for r in resources)
    context["with_table_inner_scroll"] = not request.user_agent.is_mobile

    if coder and len(resources) == 1:
        context["primary_account"] = coder.primary_account(accounts=accounts)

    # field_instead_key
    if field_instead_key := request.GET.get("field_instead_key"):
        if field_instead_key in custom_fields:
            field_instead_key = f"info__{field_instead_key}"
        elif field_instead_key not in table_fields:
            field_instead_key = None
        context["field_instead_key"] = field_instead_key

    return template, context


@require_http_methods(["POST"])
def skip_promotion(request):
    promotion_id = request.POST.get("id")
    if not promotion_id:
        return HttpResponseBadRequest("No promotion id")
    promotion = get_object_or_404(Promotion, pk=promotion_id)
    if request.user.is_authenticated and (coder := request.user.coder):
        coder.settings["skip_promotion_id"] = promotion.id
        coder.save(update_fields=["settings"])
    response = HttpResponse("ok")
    request.set_security_cookie(response, "_skip_promotion_id", promotion.id)
    return response


def service_auth(request, service):
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    permission = "auth.view_debug" if service == "dev" else f"true_coders.can_{service}_auth"
    if not request.user.has_perm(permission):
        return HttpResponse(status=403)
    response = HttpResponse(status=200)
    response["Remote-User"] = request.user.username
    response["Remote-Email"] = request.user.email
    return response
