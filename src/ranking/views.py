import bisect
import colorsys
import copy
import hashlib
import re
from collections import OrderedDict, defaultdict
from datetime import timedelta
from functools import reduce

import arrow
import yaml
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.db import connections, models
from django.db.models import Avg, Case, Count, Exists, F, OuterRef, Prefetch, Q, Subquery, Value, When
from django.db.models.expressions import RawSQL
from django.db.models.functions import Cast, window
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotFound,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views.decorators.clickjacking import xframe_options_exempt
from django_ratelimit.decorators import ratelimit
from el_pagination.decorators import page_template, page_templates
from guardian.shortcuts import get_objects_for_user
from sql_util.utils import Exists as SubqueryExists

from clist.models import Contest, ContestSeries, Resource
from clist.templatetags.extras import (
    allowed_redirect,
    as_number,
    format_time,
    get_cast_func,
    get_country_name,
    get_item,
    get_problem_short,
    get_problem_title,
    get_standings_divisions_order,
    has_update_statistics_permission,
    is_ip_field,
    is_optional_yes,
    is_private_field,
    is_reject,
    is_solved,
    is_yes,
    redirect_login,
    time_in_seconds,
    timestamp_to_datetime,
    toint,
    url_transform,
)
from clist.templatetags.extras import timezone as set_timezone
from clist.views import get_group_list, get_timeformat, get_timezone
from logify.access import (
    can_view_any_live_updates,
    can_view_live_related,
    get_active_live_event_logs,
    get_live_event_log_for_contest,
    get_live_event_log_for_job,
    serialize_live_event_log,
)
from pyclist.decorators import bookmarked, context_pagination, extra_context_without_pagination, inject_contest
from pyclist.middleware import RedirectException
from ranking.management.modules.excepts import ExceptionParseStandings, FailOnGetResponse, ProxyLimitReached
from ranking.models import Account, AccountRenaming, Finalist, Module, Stage, Statistics, StatisticsLog, VirtualStart
from ranking.utils import get_participation_contests
from tg.models import Chat
from true_coders.models import Coder, CoderList, ListGroup, Party
from true_coders.views import get_ratings_data
from utils.chart import make_bins, make_histogram
from utils.colors import get_n_colors
from utils.json_field import JSONF
from utils.mathutils import max_with_none, min_with_none
from utils.regex import get_iregex_filter
from utils.requester import ExternalRequestError
from utils.timetools import parse_datetime

STANDINGS_INITIAL_ROWS = 50


@page_template("standings_list_paging.html")
@extra_context_without_pagination("clist.view_full_table")
@context_pagination()
def standings_list(request, template="standings_list.html"):
    contests = (
        Contest.objects
        .for_viewer(request.user, published_stages=True)
        .annotate_favorite(request.user)
        .annotate_active_executions()
        .select_related("resource", "stage")
        .annotate(has_module=Exists(Module.objects.filter(resource=OuterRef("resource_id"))))
        .filter(Q(n_statistics__gt=0) | Q(end_time__lte=timezone.now()))
        .order_by("-end_time", "-id")
    )

    all_standings = False
    if request.user.is_authenticated:
        coder = request.user.coder
        all_standings = coder.settings.get("all_standings")
    else:
        coder = None

    switch = request.GET.get("switch")
    if (bool(all_standings) == bool(switch) and switch != "all") or switch == "parsed":
        contests = contests.filter(n_statistics__gt=0, has_module=True)
        if request.user.is_authenticated:
            contests = contests.filter(coder.get_contest_filter(["list"]))

    favorite_value = request.GET.get("favorite")
    if favorite_value == "on":
        contests = contests.filter(is_favorite=True)
    elif favorite_value == "off":
        contests = contests.filter(is_favorite=False)

    if participation := request.GET.get("participation"):
        participation_operator, participation_contests = get_participation_contests(request, participation)
        contests = getattr(contests, participation_operator)(pk__in=participation_contests)

    search = request.GET.get("search")
    if search is not None:
        contests = contests.filter(
            get_iregex_filter(
                search,
                "title",
                "url",
                "standings_url",
                "host",
                "resource__host",
                mapping={
                    "name": {"fields": ["title__iregex"]},
                    "slug": {"fields": ["slug"]},
                    "resource": {"fields": ["host", "resource__host"], "suff": "__iregex"},
                    "writer": {"fields": ["info__writers__contains"]},
                    "coder": {"fields": ["statistics__account__coders__username"]},
                    "account": {
                        "fields": ["statistics__account__key", "statistics__account__name"],
                        "suff": "__iregex",
                    },
                    "stage": {"fields": ["stage"], "suff": "__isnull", "func": lambda v: v not in settings.YES_},
                    "kind": {"fields": ["kind"], "suff": "__isnull", "func": lambda v: v not in settings.YES_},
                    "medal": {"fields": ["with_medals"], "func": lambda v: v in settings.YES_},
                    "related_set": {
                        "fields": ["related_set"],
                        "suff": "__isnull",
                        "func": lambda v: v not in settings.YES_,
                    },
                    "advance": {"fields": ["with_advance"], "func": lambda v: v in settings.YES_},
                    "year": {"fields": ["start_time__year", "end_time__year"]},
                    "invisible": {"fields": ["invisible"], "func": lambda v: v in settings.YES_},
                    "has_problems": {
                        "fields": ["n_problems"],
                        "suff": "__isnull",
                        "func": lambda v: v not in settings.YES_,
                    },
                    "start_time": {"fields": ["start_time"], "func": parse_datetime, "suff": "__gte"},
                    "end_time": {"fields": ["end_time"], "func": parse_datetime, "suff": "__gte"},
                    "n_problems": {"fields": ["n_problems"], "suff": ""},
                },
                logger=request.logger,
            )
        )

    with_submissions = is_yes(request.GET.get("with_submissions"))
    if with_submissions:
        contests = contests.filter(has_submissions=True)

    resources = request.get_resources()
    if resources:
        contests = contests.filter(resource__in=resources)

    more_fields = []
    if request.user.has_perm("clist.view_more_fields"):
        more_fields = [f for f in request.GET.getlist("more") if f]
        for field in more_fields:
            if "=" not in field:
                continue
            key, value = field.split("=")
            value = yaml.safe_load(value)
            contests = contests.filter(**{key: value})

    if request.user.is_authenticated:
        contests = contests.prefetch_related(
            Prefetch(
                "statistics_set",
                to_attr="stats",
                queryset=Statistics.objects.filter(account__coders=request.user.coder),
            )
        )

    active_stage_query = Q(stage__isnull=False, end_time__gt=timezone.now())
    stages = contests.filter(active_stage_query)
    contests = contests.exclude(active_stage_query)

    series = [s for s in request.GET.getlist("series") if s]
    if series:
        if "all" in series:
            series = list(ContestSeries.objects.all())
        else:
            series = list(ContestSeries.objects.filter(slug__in=series))
        link_series = request.GET.get("link_series") in settings.YES_
        link_series = link_series and request.user.has_perm("clist.change_contestseries")
        link_series = link_series and len(series) == 1
        if link_series:
            contests.update(series=series[0])
        stages = stages.filter(series_id__in={s.pk for s in series})
        contests = contests.filter(series_id__in={s.pk for s in series})

    with_medal_scores = len(series) == 1
    if with_medal_scores and is_yes(request.GET.get("with_medal_scores")):
        ordering = ("contest__start_time", "contest_id", "addition__medal")
        qs = Statistics.objects.distinct(*ordering)
        qs = qs.order_by(*ordering, "solving")
        qs = contests.prefetch_related(Prefetch("statistics_set", to_attr="medal_scores", queryset=qs))
        qs = qs.order_by("start_time")

        medal_scores_chart = {
            "field": "medal_scores",
            "type": "scatter",
            "show_line": True,
            "legend_position": "right",
            "x_type": "time",
            "mode": "x",
            "hover_mode": "x",
        }

        datas = medal_scores_chart.setdefault("datas", {})
        titles = medal_scores_chart.setdefault("titles", {})
        subtitles = medal_scores_chart.setdefault("subtitles", {})
        urls = medal_scores_chart.setdefault("urls", {})
        last_values = {}
        for contest in qs:
            full_score = contest.full_score
            contest_title = contest.start_time.strftime("%Y-%m-%d")
            if not full_score:
                continue
            for medal_score in contest.medal_scores:
                medal = medal_score.addition.get("medal")
                if not medal:
                    continue
                medal_datas = datas.setdefault(medal, {})
                medal_value = medal_score.solving / full_score
                medal_datas[contest.end_time.isoformat()] = medal_value
                titles.setdefault(medal, []).append(contest_title)
                urls.setdefault(medal, []).append(contest.actual_url)

                subtitle = f"Score: {medal_score.solving:.2f}"
                if medal in last_values:
                    delta = medal_value / last_values[medal] - 1
                    subtitle += f" ({delta:+.2%})"
                last_values[medal] = medal_value
                subtitles.setdefault(medal, []).append(subtitle)

        medal_fields = list(datas.keys())
        medal_names = ["bronze", "silver", "gold"]
        for rev_order in medal_names:
            if rev_order in medal_fields:
                medal_fields.remove(rev_order)
                medal_fields.insert(0, rev_order)
        medal_scores_chart["fields"] = medal_fields
        medal_scores_chart["hidden"] = {f for f in medal_fields if f not in medal_names}
    else:
        medal_scores_chart = None

    context = {
        "navbar_admin_model": Contest,
        "stages": stages,
        "contests": contests,
        "timezone": get_timezone(request),
        "timeformat": get_timeformat(request),
        "all_standings": all_standings,
        "switch": switch,
        "params": {
            "resources": resources,
            "series": series,
            "more_fields": more_fields,
            "with_medal_scores": with_medal_scores,
        },
        "medal_scores_chart": medal_scores_chart,
    }

    action = request.POST.get("action")
    if action == "reparse":
        if not request.user.has_perm("clist.change_contest"):
            return HttpResponseForbidden("Permission denied")
        n_updated = 0
        n_total = 0
        for contest in contests:
            n_updated += contest.require_statistics_update()
            n_total += 1
        return JsonResponse({"status": "ok", "message": f"Updated {n_updated} of {n_total} contests to reparse"})

    if get_group_list(request) and len(resources) != 1:
        running_contest_query = Q(end_time__gt=timezone.now())
        running_contests = contests.filter(running_contest_query)
        contests = contests.exclude(running_contest_query)

        running_contests_ = []
        grouped_running_contests = defaultdict(list)
        for contest in reversed(running_contests):
            if contest.resource not in grouped_running_contests:
                running_contests_.append(contest)
            grouped_running_contests[contest.resource].append(contest)
        for values in grouped_running_contests.values():
            values.reverse()
            values.pop(-1)
        running_contests = running_contests_

        context.update({
            "grouped_running_contests": grouped_running_contests,
            "running_contests": running_contests,
            "contests": contests,
        })

    return template, context


def _standings_highlight(contest, statistics, options):
    contest_penalty_time = min((timezone.now() - contest.start_time).total_seconds(), contest.duration_in_secs) // 60

    ret = {}
    data_1st_u = options.get("1st_u")
    participants_info = {}
    # Keep annotations used by DISTINCT ON, including individual_account_id for mixed teams.
    distinct_fields = statistics.query.distinct_fields

    if data_1st_u:
        lasts = {}
        n_quota = {}
        n_highlight = 0
        last_hl = None
        more_last_hl = None
        quotas = data_1st_u.get("quotas", {})
        more = options.get("more")
        force_highlight = options.get("force_highlight")
        if more:
            more["n"] = 0
        field = f"addition__{data_1st_u['field']}" if "field" in data_1st_u else "account__key"
        rows = statistics.values_list("pk", "place_as_int", "solving", "addition__penalty", field, *distinct_fields)
        for pk, place, solving, penalty, string, *_ in rows:
            if place is None or string is None:
                continue
            match = re.search(data_1st_u["regex"], string)
            if not match:
                continue
            k = match.group("key").strip()

            quota = quotas.get(k, data_1st_u.get("default_quota", 1))
            if not quota:
                continue
            add_quota = k in quotas or "default_quota" in data_1st_u

            info = participants_info.setdefault(pk, {})
            info["search"] = rf"regex:^{k}"
            info["first_u_key"] = k
            info["first_u_quota"] = quota

            n_quota[k] = n_quota.get(k, 0) + 1
            if (n_quota[k] > quota or last_hl) and (not more or more["n"] >= more["n_highlight"] or more_last_hl):
                p_info = participants_info.get(lasts.get(k))
                if not p_info or (
                    last_hl and (-last_hl["solving"], last_hl["penalty"]) < (-p_info["solving"], p_info["penalty"])
                ):
                    p_info = last_hl
                if not p_info or (
                    more_last_hl
                    and (-more_last_hl["solving"], more_last_hl["penalty"]) > (-p_info["solving"], p_info["penalty"])
                ):
                    p_info = more_last_hl

                if n_quota[k] <= quota:
                    n_highlight += 1

                info.update({
                    "n": n_highlight,
                    "out_of_highlight": True,
                    "t_solving": p_info["solving"] - solving,
                    "t_penalty": (
                        p_info["penalty"] - penalty - round((p_info["solving"] - solving) * contest_penalty_time)
                        if penalty is not None
                        else None
                    ),
                })
            elif n_quota[k] <= quota:
                n_highlight += 1
                lasts[k] = pk
                info.update({"n": n_highlight, "solving": solving, "penalty": penalty})
                if "n_highlight_prefix" in options:
                    info["prefix"] = options["n_highlight_prefix"]
                if add_quota:
                    info["q"] = n_quota[k]
                if n_highlight == options.get("n_highlight"):
                    last_hl = info
            elif more and more["n"] < more["n_highlight"]:
                more["n"] += 1
                lasts[k] = pk
                info.update({
                    "n": more["n"],
                    "solving": solving,
                    "penalty": penalty,
                    "n_highlight": more["n_highlight"],
                })
                if "n_highlight_prefix" in more:
                    info["prefix"] = more["n_highlight_prefix"]
                if more["n"] == more["n_highlight"]:
                    more_last_hl = info

            if n_quota[k] <= quota and force_highlight and k in force_highlight:
                info["highlight"] = True
    elif "n_highlight" in options:
        if isinstance(options["n_highlight"], int):
            rows = statistics.values("pk", *distinct_fields)[: options["n_highlight"]]
            for idx, row in enumerate(rows, 1):
                participants_info[row["pk"]] = {"n": idx}
        else:
            n_highlight = copy.deepcopy(options["n_highlight"])
            stats = statistics
            if "order_by" in n_highlight:
                stats = stats.order_by(*n_highlight["order_by"])
            for pk, solving, addition, *_ in stats.values_list("pk", "solving", "addition", *distinct_fields):
                for param in n_highlight["params"]:
                    value = addition.get(param["field"])
                    if not value:
                        continue
                    if param.get("regex"):
                        match = re.search(param["regex"], value)
                        if not match:
                            continue
                        value = match.group("value")
                    values = param.setdefault("_values", {})
                    counter = values.setdefault(value, {})
                    counter["count"] = counter.get("count", 0) + 1
                    last_score = (solving, addition.get("penalty"))
                    if counter["count"] <= param["number"] or counter.get("_last") == last_score:
                        participants_info[pk] = {"highlight": True}
                        ret.setdefault("statistics_ids", set()).add(pk)
                        if param.get("all"):
                            counter["_last"] = last_score
    ret.update({
        "data_1st_u": data_1st_u,
        "participants_info": participants_info,
    })
    return ret


def _get_order_by(fields):
    order_by = []
    for field in fields:
        if field.startswith("-"):
            desc = True
            field = field[1:]
        else:
            desc = False
        order_field = models.F(field)
        order_field = order_field.desc() if desc else order_field.asc()
        order_by.append(order_field)
    return order_by


def _first_standings_page(statistics, size, *, standard_order):
    if not standard_order:
        return list(statistics[: size + 1])

    # Don't sort the entire tied upsolving group just to fetch LazyPaginator's extra row.
    rows = list(statistics.filter(place_as_int__isnull=False)[: size + 1])
    unplaced = statistics.filter(place_as_int__isnull=True).select_related(None)
    if len(rows) < size:
        rows.extend(unplaced[: size - len(rows) + 1])
    elif len(rows) == size and unplaced.exists():
        rows.append(None)  # LazyPaginator discards the extra item.
    return rows


def _find_standings_target(statistics, order, statistic_id, standard_order, *, pin_upsolving):
    """Return a ranked row or an upsolving result to pin outside the page."""
    if standard_order:
        target = statistics.filter(pk=statistic_id).first()
        if target is None:
            return None, None
        if target.place_as_int is not None:
            statistics = statistics.filter(place_as_int__isnull=False)
        elif pin_upsolving and target.skip_in_stats:
            problems = target.addition.get("problems") or {}
            if any(isinstance(p, dict) and "upsolving" in p for p in problems.values()):
                return None, target
    return _get_standings_row(statistics, order, statistic_id), None


def _get_standings_row(statistics, order, statistic_id):
    # Rank only scalar columns; large Statistics and Account JSON fields must stay outside the sort.
    if distinct_fields := statistics.query.distinct_fields:
        fields = list(dict.fromkeys(["pk", "place_as_int", *distinct_fields, *[f.lstrip("-") for f in order]]))
        grouped_query, sql_params = statistics.values(*fields).query.get_compiler(using=statistics.db).as_sql()
        quote_name = connections[statistics.db].ops.quote_name
        ordering = ", ".join(
            f"grouped_statistics.{quote_name(f.lstrip('-'))} {'DESC' if f.startswith('-') else 'ASC'}" for f in order
        )
        # DISTINCT ON must run before ROW_NUMBER, so each team occupies exactly one numbered row.
        sql_query = f"""
            SELECT grouped_statistics.*, ROW_NUMBER() OVER (ORDER BY {ordering}) AS row_number
            FROM ({grouped_query}) grouped_statistics
        """
        member_query, filter_params = (
            statistics
            .filter(pk=statistic_id)
            .order_by()
            .distinct()
            .values(*distinct_fields)
            .query.get_compiler(using=statistics.db)
            .as_sql()
        )
        matching = " AND ".join(
            f"ranked_statistics.{quote_name(f)} IS NOT DISTINCT FROM member_statistics.{quote_name(f)}"
            for f in distinct_fields
        )
        filter_sql = f"JOIN ({member_query}) member_statistics ON {matching}"
    else:
        ranked_statistics = statistics.values("pk", "place_as_int").annotate(
            row_number=models.Window(expression=window.RowNumber(), order_by=_get_order_by(order))
        )
        sql_query, sql_params = ranked_statistics.query.get_compiler(using=statistics.db).as_sql()
        # Keep the id predicate outside the window query, otherwise its row number is always one.
        filter_sql = 'WHERE ranked_statistics."pk" = %s'
        filter_params = [statistic_id]
    rows = Statistics.objects.raw(
        raw_query=f"""
        SELECT selected_statistics."id",
               selected_statistics."place_as_int",
               selected_statistics."solving",
               selected_statistics."addition",
               ranked_statistics."row_number"
        FROM ({sql_query}) ranked_statistics
        JOIN "ranking_statistics" selected_statistics ON selected_statistics."id" = ranked_statistics."pk"
        {filter_sql}
        """,
        params=[*sql_params, *filter_params],
        using=statistics.db,
    )
    row = next(iter(rows), None)
    if row is None:
        return None
    return {"pk": row.pk, "place_as_int": row.place_as_int, "row_number": row.row_number}


def standings_charts(request, context):
    default_n_bins = 20
    contest = context["contest"]
    problems = context["problems"]
    statistics = context["statistics"]
    timeline = context["contest_timeline"]
    contests_timelines = context["contests_timelines"]
    params = context["params"]

    statistics = statistics.prefetch_related(None)
    statistics = statistics.select_related(None)
    statistics = statistics.select_related("account")

    my_stat_pk = context.get("find_me") or params.get("find_me")

    charts = []

    mapping_fields_values = {
        "new_rating": "_ratings",
        "old_rating": "_ratings",
    }
    fields_values = defaultdict(list)
    fields_types = defaultdict(set)
    problems_values = defaultdict(list)
    problems_scores_values = defaultdict(list)
    problems_scoring_values = defaultdict(list)
    top_values = []
    scores_values = []
    int_scores = True
    my_values = {"problems": {}}
    is_stage = hasattr(contest, "stage") and contest.stage is not None
    # Filtering before DISTINCT ON could select a different team representative.
    if not is_stage and not statistics.query.distinct_fields:
        statistics = statistics.filter(skip_in_stats=False)
    is_scoring = contest.standings_kind in {"cf", "scoring"}

    full_scores = {}
    for problem in problems:
        if "full_score" not in problem:
            continue
        short = get_problem_short(problem)
        full_scores[short] = problem["full_score"]

    for stat in statistics:
        if not is_stage and stat.skip_in_stats:
            continue

        addition = stat.addition
        name = addition["name"] if context.get("name_instead_key") and addition.get("name") else stat.account.key

        is_my_stat = stat.pk == my_stat_pk
        if is_my_stat:
            my_values["__stat"] = stat
            my_values["__label"] = name

        if stat.solving is not None:
            int_scores = int_scores and abs(round(stat.solving) - stat.solving) < 1e-9
            scores_values.append(stat.solving)
            if is_my_stat:
                my_values["score"] = stat.solving

        for field, value in addition.items():
            if field == "rating_change":
                value = toint(value)
            if value is None:
                continue
            if field in mapping_fields_values:
                fields_values[mapping_fields_values[field]].append(value)
            fields_types[field].add(type(value))
            fields_values[field].append(value)
            if is_my_stat and field not in ["score", "problems"]:
                my_values[field] = value

        stat_timeline = contests_timelines.get(stat.contest_id, timeline)
        is_top = len(top_values) < 5 or is_my_stat

        scores_info = {"name": name, "place": stat.place_as_int, "key": stat.account.key, "times": [], "scores": []}
        for key, info in addition.get("problems", {}).items():
            result = info.get("result")
            if not is_solved(result):
                continue

            is_binary = info.get("binary") or str(result).startswith("+")
            if is_binary:
                result = full_scores.get(key, 1)
            result = as_number(result)
            problems_scores_values[key].append(result)

            if "time_in_seconds" in info:
                time = info["time_in_seconds"]
            else:
                time = info.get("time")
                if time is None:
                    continue
                time = time_in_seconds(stat_timeline, time)

            rel_time = time
            if context.get("relative_problem_time") and "absolute_time" in info:
                rel_time = time_in_seconds(stat_timeline, info["absolute_time"])
            problems_scoring_values[key].append((time, result))

            if is_top:
                scores_info["times"].append(rel_time)
                scores_info["scores"].append(result)

            if info.get("partial"):
                continue

            problems_values[key].append(time)
            if is_my_stat:
                my_values["problems"][key] = time

        if is_top and scores_info["times"]:
            top_values.append(scores_info)

    if scores_values:
        if int_scores:
            scores_values = [round(x) for x in scores_values]
        hist, bins = make_histogram(scores_values, n_bins=default_n_bins)
        scores_chart = {
            "field": "scores",
            "bins": bins,
            "shift_my_value": int_scores and bins[-1] - bins[0] == len(bins) - 1,
            "data": [{"bin": b, "value": v} for v, b in zip(hist, bins)],
            "my_value": my_values.get("score"),
        }
        charts.append(scores_chart)

    if context.get("relative_problem_time"):
        total_problem_time = max([max(v) for v in problems_values.values()], default=0) + 1
    else:
        total_problem_time = contest.current_duration

    if top_values:
        top_bins = make_bins(0, contest.current_duration, n_bins=default_n_bins)
        top_chart = {
            "field": "top_scores",
            "type": "scatter",
            "fields": [],
            "labels": {},
            "bins": top_bins,
            "datas": {},
            "cubic_interpolation": True,
            "point_radius": 2,
            "border_width": 2,
            "show_line": True,
            "legend_position": "right",
            "x_ticks_time_rounding": timeline.get("penalty_rounding", "floor-minute"),
        }
        for scores_info in top_values:
            field = scores_info["key"]
            datas = top_chart["datas"].setdefault(field, {0: 0})
            val = 0
            for t, d in sorted(zip(scores_info["times"], scores_info["scores"])):
                val += d
                datas[t] = val
            top_chart["fields"].append(field)
            top_chart["labels"][field] = f"{scores_info['place'] or '-'}. {scores_info['name']}"
        charts.append(top_chart)

    def timeline_format(t):
        rounding = timeline.get("penalty_rounding", "floor-minute")
        if rounding == "floor-minute":
            t = int(t / 60)
            ret = f"{t // 60}:{t % 60:02d}"
        else:
            if rounding == "floor-second":
                t = int(t)
            ret = f"{t // 60 // 60}:{t // 60 % 60:02d}:{t % 60:02d}"
        return ret

    problems_bins = make_bins(0, total_problem_time, n_bins=default_n_bins)
    problems_chart = {
        "field": "solved_problems",
        "type": "line",
        "accumulate": True,
        "fields": [],
        "labels": {},
        "bins": problems_bins,
        "data": [{"bin": timeline_format(b)} for b in problems_bins[:-1]],
        "cubic_interpolation": True,
        "point_radius": 0,
        "border_width": 2,
        "legend_position": "right",
    }
    total_values = []
    my_data = []
    for problem in problems:
        short = get_problem_short(problem)
        values = problems_values.get(short, [])
        total_values.extend(values)
        hist, _ = make_histogram(values=values, bins=problems_bins)
        for val, d in zip(hist, problems_chart["data"]):
            d[short] = val
        problems_chart["fields"].append(short)
        problems_chart["labels"][short] = get_problem_title(problem)

        if short in my_values["problems"]:
            idx = bisect.bisect(problems_bins, my_values["problems"][short]) - 1
            if idx < len(problems_chart["data"]):
                my_data.append({"x": problems_bins[idx], "y": problems_chart["data"][idx][short], "field": short})
    if my_data:
        my_data.sort(key=lambda d: (d["x"], -d["y"]))
        for d in my_data:
            d["x"] = timeline_format(d["x"])
        problems_chart["my_dataset"] = {
            "data": my_data,
            "point_radius": 4,
            "point_hover_radius": 8,
            "label": my_values["__label"],
        }
    if problems_values:
        charts.append(problems_chart)

    total_scoring_values = []
    if is_scoring and problems_scoring_values:
        problems_scoring_chart = copy.deepcopy(problems_chart)
        problems_scoring_chart.update({
            "field": "scoring_problems",
            "my_dataset": None,
        })

        for problem in problems:
            short = get_problem_short(problem)
            values = problems_scoring_values.get(short, [])
            total_scoring_values.extend(values)

            deltas = [v[1] for v in values]
            values = [v[0] for v in values]
            hist, _ = make_histogram(values=values, deltas=deltas, bins=problems_bins)
            for val, d in zip(hist, problems_scoring_chart["data"]):
                d[short] = val

        charts.append(problems_scoring_chart)

    total_solved_chart = copy.deepcopy(problems_chart)
    total_solved_chart.update({
        "field": "total_solved",
        "fields": False,
        "labels": False,
        "my_dataset": None,
        "accumulate": False,
    })
    hist, _ = make_histogram(values=total_values, bins=problems_bins)
    for val, d in zip(hist, total_solved_chart["data"]):
        d["value"] = val
    if total_values:
        charts.append(total_solved_chart)

    if is_scoring and total_scoring_values:
        total_scoring_chart = copy.deepcopy(problems_chart)
        total_scoring_chart.update({
            "field": "total_scoring",
            "fields": False,
            "labels": False,
            "my_dataset": None,
        })
        values = [v[0] for v in total_scoring_values]
        deltas = [v[1] for v in total_scoring_values]
        hist, _ = make_histogram(values=values, deltas=deltas, bins=problems_bins)
        for val, d in zip(hist, total_scoring_chart["data"]):
            d["value"] = val
        charts.append(total_scoring_chart)

    if is_scoring and problems_scores_values:
        total_scores_values = []
        for values in problems_scores_values.values():
            total_scores_values.extend(values)

        _, problems_scores_bins = make_histogram(values=total_scores_values, n_bins=default_n_bins)
        problems_scores_chart = copy.deepcopy(problems_chart)
        problems_scores_chart.update({
            "field": "problems_scores",
            "type": "line",
            "bins": problems_scores_bins,
            "data": [{"bin": b} for b in problems_scores_bins[:-1]],
            "my_dataset": None,
        })
        for problem in problems:
            short = get_problem_short(problem)
            values = problems_scores_values.get(short, [])
            hist, _ = make_histogram(values, bins=problems_scores_bins)
            for val, d in zip(hist, problems_scores_chart["data"]):
                d[short] = val
        charts.append(problems_scores_chart)

    for field in contest.info.get("fields", []):
        types = fields_types.get(field)
        if field.startswith("_") or not types or not fields_values[field]:
            continue
        if not all(t in [int, float] for t in types):
            continue
        field_type = float if float in types else int
        field_values = [field_type(v) for v in fields_values[field]]

        if field in mapping_fields_values:
            values = fields_values[mapping_fields_values[field]]
            bins = make_bins(min(values), max(values), n_bins=default_n_bins)
            hist, bins = make_histogram(field_values, bins=bins)
        else:
            hist, bins = make_histogram(field_values, n_bins=default_n_bins)

        chart = {
            "field": field,
            "bins": bins,
            "shift_my_value": field_type is int and bins[-1] - bins[0] == len(bins) - 1,
            "data": [{"bin": b, "value": v} for v, b in zip(hist, bins)],
            "my_value": my_values.get(field),
        }

        field_types = context["fields_types"].get(field, [])
        if "timestamp" in field_types:
            for d in chart["data"]:
                t = timestamp_to_datetime(d["bin"])
                t = set_timezone(t, context["timezone"])
                t = format_time(t, context["timeformat"])
                d["bin"] = t

        charts.append(chart)

    context["charts"] = charts


def render_standings_paging(contest, statistics, with_detail=True):
    contest_fields = contest.info.get("fields", [])

    n_total = None
    if isinstance(statistics, list):
        per_page = contest.standings_per_page
        if per_page > len(statistics):
            n_total = len(statistics)
            statistics = statistics[:per_page]
        statistics = contest.statistics_set.filter(pk__in=statistics)

    order = contest.get_statistics_order()
    statistics = statistics.order_by(*order)

    inplace_division = "_division_addition" in contest_fields
    divisions_order = get_standings_divisions_order(contest)
    division = divisions_order[0] if divisions_order else None
    if division:
        if inplace_division:
            field = f"addition___division_addition__{division}"
            statistics = statistics.filter(**{f"{field}__isnull": False})
        else:
            statistics = statistics.filter(addition__division=division)

    problems = get_standings_problems(contest, division)

    fields = get_standings_fields(contest, division=division, with_detail=with_detail)

    statistics = statistics.prefetch_related("account")

    mod_penalty = get_standings_mod_penalty(contest, division, problems, statistics)
    colored_by_group_score = contest.info.get("standings", {}).get("colored_by_group_score")

    has_country = (
        "country" in contest_fields
        or "_countries" in contest_fields
        or statistics.filter(account__country__isnull=False).exists()
    )

    context = {
        "request": HttpRequest(),
        "contest": contest,
        "division": division,
        "statistics": statistics,
        "problems": problems,
        "fields": fields,
        "without_pagination": True,
        "my_statistics": [],
        "contest_timeline": contest.get_timeline_info(),
        "has_country": has_country,
        "with_detail": with_detail,
        "standings_country_codes": {},
        "standings_scoreformat_cache": {},
        "find_me": None,
        "per_page": contest.standings_per_page,
        "per_page_more": 0,
        "mod_penalty": mod_penalty,
        "colored_by_group_score": mod_penalty or colored_by_group_score,
        "virtual_start": None,
        "virtual_start_statistics": None,
        "with_virtual_start": False,
        "unspecified_place": settings.STANDINGS_UNSPECIFIED_PLACE,
    }

    options = contest.info.get("standings", {})
    data_1st_u = options.get("1st_u")
    if data_1st_u:
        n_highlight_context = _standings_highlight(contest, contest.statistics_set.order_by(*order), options)
        context.update(n_highlight_context)

    return {
        "page": get_template("standings_paging.html").render(context),
        "total": n_total or statistics.count(),
    }


def update_standings_socket(contest, statistics):
    # Shared updates must render without any viewer-specific solution access.
    rendered = render_standings_paging(contest, statistics)
    channel_layer = get_channel_layer()
    context = {
        "type": "standings",
        "rows": rendered["page"],
        "n_total": rendered["total"],
        "time_percentage": contest.time_percentage,
    }
    async_to_sync(channel_layer.group_send)(contest.channel_group_name, context)


def get_standings_mod_penalty(contest, division, problems, statistics, first=None):
    for p in problems:
        if "full_score" in p and isinstance(p["full_score"], (int, float)) and abs(p["full_score"] - 1) > 1e-9:
            return None
    contest_fields = contest.info.get("fields", [])
    if contest.duration_in_secs and all("time" not in k for k in contest_fields):
        if division and division != "any":
            statistics = statistics.filter(addition__division=division)
            first = None
        if first is None:
            first = statistics.values("addition", "solving", *statistics.query.distinct_fields).first()
        if first:
            addition = first["addition"]
            penalty = addition.get("penalty")
            if penalty and isinstance(penalty, int) and "solved" not in addition:
                return {"solving": first["solving"], "penalty": penalty}
    return None


def get_standings_problems(contest, division):
    divisions_order = get_standings_divisions_order(contest)
    problems = contest.info.get("problems", {})
    if "division" in problems:
        if division == "any":
            problems_ = OrderedDict()
            for div in reversed(divisions_order):
                for p in problems["division"].get(div, []):
                    k = get_problem_short(p)
                    if k not in problems_:
                        problems_[k] = p
                    else:
                        problem_ = problems_[k]
                        for f in "n_accepted", "n_teams", "n_partial", "n_total":
                            if f in p:
                                problem_[f] = problem_.get(f, 0) + p[f]

                        if "first_ac" in p:
                            in_seconds = p["first_ac"]["in_seconds"]
                            if "first_ac" not in problem_ or in_seconds + 1e-9 < problem_["first_ac"]["in_seconds"]:
                                problem_["first_ac"] = copy.deepcopy(p["first_ac"])
                            elif "first_ac" in problem_ and in_seconds - 1e-9 < problem_["first_ac"]["in_seconds"]:
                                problem_["first_ac"]["accounts"].extend(p["first_ac"]["accounts"])

                        if "full_score" in p:
                            fs = str(problem_.get("full_score", ""))
                            if fs:
                                fs += " "
                            fs += str(p["full_score"])
                            problem_["full_score"] = fs
            problems = list(problems_.values())
        else:
            problems = problems["division"][division]
    if division:
        problems = [p for p in problems if division not in p.get("skip_for_divisions", [])]
    problems = [p for p in problems if not p.get("skip_in_standings")]
    return problems


def get_standings_account_type(contest, value):
    if not contest.standings_with_account_type():
        return None, None

    account_type = Account.get_type(value) or contest.resource.default_account_type
    return account_type, Account.get_type_value(account_type)


def get_standings_fields(
    contest,
    division,
    with_detail,
    hidden_fields=None,
    hidden_fields_values=None,
    view_private_fields=None,
    account_type=None,
):
    contest_fields = contest.info.get("fields", [])
    fields_values = contest.info.get("fields_values", {})
    options = contest.info.get("standings", {})
    account_type_fields = get_item(options, ("account_type_fields", account_type), default={}) if account_type else {}
    divisions_order = get_standings_divisions_order(contest)
    division_addition = get_item(contest.info, ("divisions_addition", division), default={})
    inplace_division = "_division_addition" in contest_fields

    fixed_fields = (
        "penalty",
        ("total_time", "Time"),
        ("advanced", "Adv"),
    )
    fixed_fields += tuple(options.get("fixed_fields", []))
    if not with_detail:
        fixed_fields += ("rating_change",)
    if division == "any":
        fixed_fields += ("division",)
    fixed_fields += tuple(account_type_fields.get("fixed_fields", []))

    fields = OrderedDict()
    for k in fixed_fields:
        if isinstance(k, str):
            v = k
        else:
            k, v = k
        if k in contest_fields and (view_private_fields or not is_private_field(k)):
            fields[k] = v

    division_addition_fields = inplace_division and divisions_order and division != divisions_order[0]
    addition_fields = division_addition.get("fields", contest_fields) if division_addition_fields else contest_fields
    addition_fields = list(addition_fields)

    def get_fixed_field_names(fields):
        return {field if isinstance(field, str) else field[0] for field in fields}

    common_fixed_fields = get_fixed_field_names(options.get("fixed_fields", []))
    selected_account_type_fields = get_fixed_field_names(account_type_fields.get("fixed_fields", []))
    scoped_account_type_fields = set()
    for account_type_options in options.get("account_type_fields", {}).values():
        scoped_account_type_fields.update(get_fixed_field_names(account_type_options.get("fixed_fields", [])))
    excluded_account_type_fields = scoped_account_type_fields - common_fixed_fields - selected_account_type_fields

    special_fields = ["team_id", "participant_type", "division", "medal", "raw_rating", "medal_percentage"]
    special_fields.extend(settings.ADDITION_HIDE_FIELDS_)
    if hidden_fields is None:
        hidden_fields = list(contest.info.get("hidden_fields", []))
    hidden_fields_values = hidden_fields_values or []

    predicted_fields = ["predicted_rating_change", "predicted_new_rating", "predicted_rating_perf"]
    rating_calculation = contest.info.get("_rating_calculation") or {}
    rating_prediction_config = rating_calculation.get("config") or {}
    rating_account_type = rating_prediction_config.get("account_type")
    if rating_account_type:
        rating_account_type = Account.get_type_value(Account.get_type(rating_account_type))
    show_rating_prediction = not rating_account_type or rating_account_type == account_type
    if contest.rating_prediction_hash and show_rating_prediction:
        addition_fields = addition_fields + predicted_fields
        hidden_fields.extend(predicted_fields)
    elif contest.rating_prediction_hash:
        excluded_account_type_fields.update(predicted_fields)

    addition_fields.extend(settings.STANDINGS_STATISTIC_FIELDS)
    hidden_fields.extend(settings.STANDINGS_STATISTIC_FIELDS)

    for k in hidden_fields_values + addition_fields:
        is_private_k = k.startswith("_")
        if (
            k in fields
            or k in excluded_account_type_fields
            or k in special_fields
            or (not is_private_k and "country" in k and k not in hidden_fields_values)
            or (k in ["name", "place", "solving"] and k not in hidden_fields_values)
            or (is_private_k and not view_private_fields)
            or (k in hidden_fields and k not in hidden_fields_values and k not in fields_values)
        ):
            continue
        if (not is_private_k and with_detail) or k in hidden_fields_values or k in fields_values:
            fields[k] = k
        if k not in hidden_fields:
            hidden_fields.append(k)

    if (
        contest.has_rating_prediction
        and with_detail
        and show_rating_prediction
        and not rating_prediction_config.get("save_rating")
    ):
        for field in predicted_fields:
            if field not in fields and "rating_change" not in field:
                fields[field] = field

    for k, field in fields.items():
        if k != field:
            continue
        field = " ".join(k.split("_"))
        if field and not field[0].isupper():
            field = field.title()
        fields[k] = field
    return fields


def get_advancing_contests(contest):
    ret = set()

    def rec(contest):
        if contest in ret:
            return
        ret.add(contest)

        stage = getattr(contest, "stage", None)
        if not stage:
            return
        exclude_stages = stage.score_params.get("advances", {}).get("exclude_stages", [])
        for s in Stage.objects.filter(pk__in=exclude_stages):
            rec(s.contest)

    rec(contest)
    return ret


@ratelimit(key="user_or_ip", rate="300/h")
@page_templates((
    ("standings_paging.html", "standings_paging"),
    ("standings_groupby_paging.html", "groupby_paging"),
))
@inject_contest()
def standings(request, contest, other_contests=None, template="standings.html", extra_context=None):
    context = {}
    full_page = template == "standings.html"
    contests_timelines = {}
    contests_ids = {}
    contests = [contest, *(other_contests or [])]
    if other_contests is not None:
        for i, c in enumerate(contests, start=1):
            contests_ids[c.pk] = i
            contests_timelines[c.pk] = c.get_timeline_info()

    groupby = request.GET.get("groupby")
    if groupby == "none":
        groupby = None

    orderby = request.GET.getlist("orderby")
    if orderby:
        if "--" in orderby:
            updated_orderby = []
        else:
            orderby_set = set()
            unique_orderby = reversed([
                f
                for k, f in [(f.lstrip("-"), f) for f in reversed(orderby)]
                if k not in orderby_set and not orderby_set.add(k)
            ])
            updated_orderby = [f for f in unique_orderby if not f.startswith("--")]

        if updated_orderby != orderby:
            query = request.GET.copy()
            query.setlist("orderby", updated_orderby)
            return allowed_redirect(f"{request.path}?{query.urlencode()}")

    find_me = request.GET.get("find_me")
    if find_me:
        if not find_me.isdigit():
            request.logger.error(f"find_me param should be number, found {find_me}")
            find_me = False
        else:
            find_me = int(find_me)

    with_detail = is_optional_yes(request.GET.get("detail"))
    with_solution = is_optional_yes(request.GET.get("solution"))
    with_autoreload = is_optional_yes(request.GET.get("autoreload"))
    if request.user.is_authenticated:
        coder = request.user.coder
        if with_detail is None:
            with_detail = coder.settings.get("standings_with_detail")
        if with_solution is None:
            with_solution = coder.settings.get("standings_with_solution")
        if with_autoreload is None:
            with_autoreload = coder.settings.get("standings_with_autoreload")
    else:
        coder = None
    with_detail = with_detail if with_detail is not None else settings.STANDINGS_WITH_DETAIL_DEFAULT
    with_solution = with_solution if with_solution is not None else settings.STANDINGS_WITH_SOLUTION_DEFAULT
    with_autoreload = with_autoreload if with_autoreload is not None else settings.STANDINGS_WITH_AUTORELOAD_DEFAULT

    always_show_fields = get_item(coder, "settings.always_show_fields.standings", {})

    with_row_num = False

    contest_fields = contest.info.get("fields", []).copy()
    fields_types = contest.info.get("fields_types", {}).copy()
    hidden_fields = list(contest.info.get("hidden_fields", []))
    hidden_fields_values = [v for v in request.GET.getlist("field") if v]
    inplace_division = "_division_addition" in contest_fields

    if contests_ids:
        statistics = Statistics.objects.filter(contest_id__in=contests_ids)
    else:
        statistics = Statistics.objects.filter(contest=contest)

    options = copy.deepcopy(contest.info.get("standings", {}))
    account_type, account_type_value = get_standings_account_type(contest, request.GET.get("account_type"))

    per_page = 50 if contests_ids else contest.standings_per_page
    per_page_more = per_page if find_me else 200
    full_table = is_yes(request.GET.get("fulltable")) and request.user.has_perm("clist.view_full_table")
    if full_table:
        per_page = contest.n_statistics
        per_page_more = contest.n_statistics

    order = contest.get_statistics_order()

    statistics = statistics.select_related("account").prefetch_related("account__resource")

    has_country = (
        "country" in contest_fields
        or "_countries" in contest_fields
        or statistics.filter(account__country__isnull=False).exists()
    )

    division = request.GET.get("division")
    divisions_order = get_standings_divisions_order(contest)

    if division != "any" and divisions_order and division not in divisions_order:
        if find_me:
            values = statistics.filter(pk=find_me).values("addition__division")
        elif coder:
            values = statistics.filter(account__coders=coder).values("addition__division")
        else:
            values = None
        if values:
            values = [v["addition__division"] for v in values if v["addition__division"] in divisions_order]
        if values:
            division = values[0]
        if division not in divisions_order:
            division = divisions_order[0]
        if not values and values is not None and not inplace_division:
            division = "any"
    if division == "any" or contests_ids:
        with_row_num = True
        if "penalty" in contest_fields:
            order.append("addition__penalty")
        if "place_as_int" in order:
            order.remove("place_as_int")
            order.append("place_as_int")

    division_addition = get_item(contest.info, ("divisions_addition", division), default={})

    # FIXME extra per_page
    if (
        contest.n_statistics
        and (
            (contest.n_statistics <= settings.STANDINGS_SMALL_N_STATISTICS and "team_id" in contest_fields)
            or contest.info.get("grouped_team")
        )
        and not groupby
    ):
        if "team_id" in contest_fields:
            order.extend(["addition__team_id", "individual_account_id"])
            statistics = statistics.annotate(
                individual_account_id=Case(When(addition__team_id__isnull=True, then=F("account_id")))
            )
        else:
            order.append("addition__name")
        statistics = statistics.distinct(*[f.lstrip("-") for f in order])

    if inplace_division and division != divisions_order[0]:
        fields_types = division_addition.get("fields_types", fields_types)
        statistics = statistics.annotate(addition_replacement=JSONF(f"addition___division_addition__{division}"))
        statistics = statistics.filter(addition_replacement__isnull=False)
        for src, dst in (
            ("place_as_int", f"addition___division_addition__{division}__place"),
            ("solving", f"addition___division_addition__{division}__solving"),
        ):
            for prefix in "", "-":
                psrc = f"{prefix}{src}"
                dsrc = f"{prefix}{dst}"
                if psrc in order:
                    order[order.index(psrc)] = dsrc

    view_private_fields = all(request.has_contest_perm("view_private_fields", c) for c in contests)
    if not view_private_fields:
        hidden_fields_values = [field for field in hidden_fields_values if not is_private_field(field)]

    fields = get_standings_fields(
        contest,
        division=division,
        with_detail=with_detail,
        hidden_fields=hidden_fields,
        hidden_fields_values=hidden_fields_values,
        view_private_fields=view_private_fields,
        account_type=account_type_value,
    )
    if "global_rating" in hidden_fields_values:
        fields["new_global_rating"] = "new_global_rating"
        fields["global_rating_change"] = "global_rating_change"
        hidden_fields.append("global_rating")
        hidden_fields_values.remove("global_rating")
    if request.user.has_perm("view_hidden_fields", contest.resource):
        for v in hidden_fields_values:
            if v not in hidden_fields and v not in fields:
                fields[v] = v
                hidden_fields.append(v)

    sort_by_fields = request.has_contest_perm("sort_by_fields", contest)
    sort_options = list(fields)
    if sort_by_fields and (sort_fields := request.get_filtered_list("sort_fields", options=sort_options)):
        order = [f"addition__{sort_field}" for sort_field in sort_fields]
        order = _get_order_by(order)

    order.append("pk")
    statistics = statistics.order_by(*order)

    if (
        (n_advanced := request.GET.get("n_advanced"))
        and n_advanced.isdigit()
        and int(n_advanced)
        and "n_highlight" in options
    ):
        options["n_highlight"] = int(n_advanced)
    n_highlight_context = _standings_highlight(contest, statistics, options) if not contests_ids else {}

    # field to select
    fields_to_select_defaults = {
        "rating": {"options": ["rated", "unrated"], "noajax": True, "nomultiply": True, "nourl": True},
        "advanced": {
            "options": ["true", "false"],
            "noajax": True,
            "nomultiply": True,
            "extra_url": url_transform(request, advanced_accounts="true"),
        },
        "ghost": {"options": ["true", "false"], "noajax": True, "nomultiply": True},
        "highlight": {"options": ["true", "false"], "noajax": True, "nomultiply": True},
        "sort_fields": {"options": sort_options, "noajax": True, "nogroupby": True, "nofilter": True, "icon": "sort"},
    }

    fields_to_select = OrderedDict()
    map_fields_to_select = {"rating_change": "rating"}

    def add_field_to_select(f):
        f = map_fields_to_select.get(f, f)
        field_to_select = fields_to_select.setdefault(f, {})
        field_to_select["values"] = request.get_filtered_list(f)
        if is_ip_field(f):
            field_to_select["icon"] = "secret"
        field_to_select.update(fields_to_select_defaults.get(f, {}))

    for f in sorted(contest_fields):
        is_hidden_field = f.startswith("_")
        f = f.strip("_")
        fk = f.lower()
        if (
            (is_hidden_field and fk in ["languages", "verdicts"])
            or fk
            in [
                "institution",
                "room",
                "affiliation",
                "city",
                "school",
                "class",
                "job",
                "region",
                "location",
                "rating_change",
                "advanced",
                "company",
                "language",
                "league",
                "mode",
                "onsite",
                "degree",
                "university",
                "list",
                "group",
                "group_ex",
                "college",
                "ghost",
                "badge",
            ]
            or (view_private_fields and is_private_field(fk) and is_hidden_field and f"_{fk}" in fields)
        ):
            add_field_to_select(f)

    if contest.with_advance and "advanced" not in fields_to_select:
        add_field_to_select("advanced")

    if n_highlight_context.get("statistics_ids"):
        add_field_to_select("highlight")

    chats = coder.chats.all() if coder and (full_page or request.GET.getlist("chat")) else None
    if chats:
        options_values = {c.chat_id: c.title for c in chats}
        fields_to_select["chat"] = {
            "values": [v for v in request.GET.getlist("chat") if v and v in options_values],
            "options": options_values,
            "noajax": True,
            "nogroupby": True,
            "nourl": True,
        }
    chat_options = fields_to_select.get("chat", {}).get("options", {})
    for c in request.GET.getlist("chat"):
        if c and c not in chat_options:
            request.logger.warning(f"You are not a member of chat = {c}")

    list_uuids = [v for v in request.GET.getlist("list") if v]
    coder_lists = []
    if full_page or list_uuids or is_yes(request.GET.get("add_to_list")):
        coder_lists, list_uuids = CoderList.filter_for_coder_and_uuids(
            coder=coder, uuids=list_uuids, logger=request.logger
        )
    add_to_list = bool(is_yes(request.GET.get("add_to_list")) and coder_lists)
    if coder_lists:
        options_values = {str(v.uuid): v.name for v in coder_lists}
        list_uuids = [uuid for uuid in list_uuids if uuid in options_values]
        fields_to_select["list"] = {
            "values": list_uuids,
            "options": options_values,
            "noajax": True,
            "nogroupby": True,
            "nourl": True,
        }

    if contest.is_rated and "global_rating" not in hidden_fields and settings.ENABLE_GLOBAL_RATING_:
        hidden_fields.append("global_rating")
    if hidden_fields:
        fields_to_select["field"] = {
            "values": hidden_fields_values,
            "options": hidden_fields,
            "noajax": True,
            "nogroupby": True,
            "nourl": True,
            "nofilter": True,
        }

    if sort_by_fields and (sort_fields or always_show_fields.get("sort_fields")):
        add_field_to_select("sort_fields")

    enable_timeline = False
    timeline = None
    first_statistic = None
    if contest.duration_in_secs:
        first_statistic = statistics.values("addition", "solving", *statistics.query.distinct_fields).first() or {}
        if first_statistic:
            first_problems = list(first_statistic["addition"].get("problems", {}).values())
            enable_timeline = all(not is_reject(p) for p in first_problems) or any("time" in p for p in first_problems)
    contest_timeline = contest.get_timeline_info()
    enable_timeline = (enable_timeline and contest_timeline) or contest.is_stage()
    if enable_timeline and "timeline" in request.GET:
        timeline = request.GET.get("timeline") or "show"
        if timeline and re.match(r"^(show|unfreezing|play|[01]|[01]?(?:\.[0-9]+)?|[0-9]+(?::[0-9]+){2})$", timeline):
            if ":" in timeline:
                val = reduce(lambda x, y: x * 60 + int(y), timeline.split(":"), 0)
                timeline = f"{val / contest.duration_in_secs:.6f}" if contest.duration_in_secs else None
        else:
            timeline = None

    problems = get_standings_problems(contest, division)
    mod_penalty = get_standings_mod_penalty(contest, division, problems, statistics, first_statistic)
    freeze_duration_factor = options.get("freeze_duration_factor", settings.STANDINGS_FREEZE_DURATION_FACTOR_DEFAULT)
    freeze_duration_factor = request.GET.get("t_freeze", freeze_duration_factor)
    freeze_duration = (mod_penalty or "t_freeze" in request.GET) and freeze_duration_factor
    if freeze_duration and contest.is_over():
        t_freeze = str(freeze_duration_factor)
        if ":" in str(freeze_duration_factor):
            val = reduce(lambda x, y: x * 60 + int(y), str(freeze_duration_factor).split(":"), 0)
            freeze_duration_factor = val / contest.duration_in_secs
        else:
            freeze_duration_factor = as_number(freeze_duration_factor)
        freeze_duration = contest.duration_in_secs * freeze_duration_factor
    else:
        t_freeze = None
        freeze_duration = None

    last = None
    merge_problems = False
    for p in problems:
        if (
            last
            and (last.get("full_score") or last.get("subname"))
            and (
                ("name" in last and last.get("name") == p.get("name"))
                or ("group" in last and last.get("group") == p.get("group"))
            )
        ):
            merge_problems = True
            last["colspan"] = last.get("colspan", 1) + 1
            p["skip"] = True
        else:
            last = p
            last["colspan"] = 1

    params = {}

    if account_type is not None:
        params["account_type"] = account_type_value

    # filter by division
    if divisions_order:
        params["division"] = division
        if not inplace_division:
            divisions_order.append("any")
        if divisions_order and division != "any":
            if inplace_division:
                field = f"addition___division_addition__{division}"
                statistics = statistics.filter(**{f"{field}__isnull": False})
            else:
                statistics = statistics.filter(addition__division=division)

    # filter by search
    search = request.GET.get("search")
    if search:
        with_row_num = True
        if search.startswith("party:"):
            _, party_slug = search.split(":")
            party = get_object_or_404(Party.objects.for_user(request.user), slug=party_slug)
            statistics = statistics.filter(
                Q(account__coders__in=party.coders.all())
                | Q(account__coders__in=party.admins.all())
                | Q(account__coders=party.author)
            )
        elif search.startswith("score:"):
            _, score = search.split(":")
            statistics = statistics.filter(solving=score)
        else:
            if search.startswith("regex:"):
                search = search[search.index(":") + 1 :]
                suffix = "__regex"
            else:
                suffix = "__icontains"

            cond = get_iregex_filter(
                search, "account__key", "account__name", suffix=suffix, logger=request.logger
            )  # FIXME: add addition__name
            statistics = statistics.filter(cond)

    # filter by account type
    if account_type is not None:
        statistics = statistics.filter(account__account_type=account_type)

    # filter by country
    countries = request.GET.getlist("country")
    countries = {c for c in countries if c}
    if has_country and countries:
        with_row_num = True
        cond = Q(account__country__in=countries)
        if "None" in countries:
            cond |= Q(account__country__isnull=True)
        for code in countries:
            name = get_country_name(code)
            if not name:
                continue
            if "_countries" in contest_fields:
                cond |= Q(addition___countries__icontains=name)
            if "country" in contest_fields:
                cond |= Q(addition__country__icontains=name)
        statistics = statistics.filter(cond)
        params["countries"] = countries

    # add resource accounts info
    resources = request.get_resources()
    if resources:
        params["resources"] = resources
        resource_coders = Coder.objects.prefetch_related(
            Prefetch(
                "account_set",
                to_attr="resource_accounts",
                queryset=Account.objects.filter(resource__in=resources),
            )
        )
        statistics = statistics.prefetch_related(
            Prefetch(
                "account__coders",
                to_attr="resource_coders",
                queryset=resource_coders,
            )
        )

    # filter by field to select
    for field, field_to_select in fields_to_select.items():
        values = field_to_select.get("values")
        if not values or field_to_select.get("nofilter"):
            continue
        with_row_num = True
        filt = Q()
        if field == "languages":
            for lang in values:
                if lang == "any":
                    filt = Q(**{"addition___languages__isnull": False})
                    break
                filt |= Q(**{"addition___languages__contains": [lang]})
        elif field == "verdicts":
            for verdict in values:
                if verdict == "any":
                    filt = Q(**{"addition___verdicts__isnull": False})
                    break
                filt |= Q(**{"addition___verdicts__contains": [verdict]})
        elif field == "badge":
            if "badge" not in fields:
                fields["badge"] = "Badge"
            for badge in values:
                if badge == "any":
                    filt = Q(**{"addition__badge__isnull": False})
                    break
                if badge == "None":
                    filt |= Q(**{"addition__badge__isnull": True})
                else:
                    filt |= Q(**{"addition__badge__title": badge})
        elif is_ip_field(field):
            field = "_" + field
            types = fields_types.get(field)
            for value in values:
                key = f"addition__{field}"
                if "list" in types:
                    key += "__contains"
                if "int" in types or "float" in types:
                    value = as_number(value)
                filt |= Q(**{key: value})
        elif field == "rating":
            for q in values:
                if q not in field_to_select["options"]:
                    continue
                q = q == "unrated"
                if q:
                    filt |= Q(addition__rating_change__isnull=True) & Q(addition__new_rating__isnull=True)
                else:
                    filt |= Q(addition__rating_change__isnull=False) | Q(addition__new_rating__isnull=False)
        elif field == "advanced":
            for q in values:
                if q not in field_to_select["options"]:
                    continue
                filt |= Q(advanced=q == "true")
        elif field == "highlight":
            for q in values:
                if q not in field_to_select["options"]:
                    continue
                filt = Q(pk__in=n_highlight_context.get("statistics_ids", {}))
                if q == "false":
                    filt = ~filt
        elif field == "chat":
            for q in values:
                if q not in field_to_select["options"]:
                    continue
                chat = Chat.objects.filter(chat_id=q, is_group=True).first()
                if chat:
                    filt |= Q(account__coders__in=chat.coders.all()) | Q(account__in=chat.accounts.all())
            # subquery = Chat.objects.filter(coder=OuterRef('account__coders'), is_group=False).values('name')[:1]
            # statistics = statistics.annotate(chat_name=Subquery(subquery))
        elif field == "list":
            if add_to_list:
                continue
            if values:
                groups = ListGroup.objects.filter(
                    coder_list__uuid__in=values, coder_list__custom_names=True, name__isnull=False
                )
                groups = groups.filter(
                    Q(values__account=OuterRef("account")) | Q(values__coder__account=OuterRef("account"))
                )
                statistics = statistics.annotate(value_instead_key=Subquery(groups.values("name")[:1]))
            coders, accounts = CoderList.coders_and_accounts_ids(uuids=values, coder=coder)
            filt |= Q(account__coders__in=coders) | Q(account__in=accounts)
        else:
            query_field = f"addition__{field}"
            statistics = statistics.annotate(**{f"{query_field}_str": JSONF(query_field)})
            for q in values:
                if q == "None":
                    filt |= Q(**{f"{query_field}__isnull": True})
                else:
                    filt |= Q(**{f"{query_field}_str": q})
        statistics = statistics.filter(filt)

    # versus statistics
    has_versus = contest.info.get("_has_versus", {}).get("enable")
    versus = request.GET.get("versus")
    versus_data = None
    versus_statistic_id = toint(request.GET.get("versus_id"))
    if has_versus and versus == "statistics" and versus_statistic_id is not None:
        plugin = contest.resource.plugin.Statistic(contest=contest)
        statistic = get_object_or_404(
            Statistics.objects.prefetch_related("account"), contest=contest, pk=versus_statistic_id
        )
        versus_status, versus_data = plugin.get_versus(statistic)
        if versus_status:
            statistics = statistics.filter(
                account__resource=contest.resource, account__key__in=versus_data["stats"].keys()
            )
            with_row_num = True
        else:
            request.logger.warning(versus_data)
            versus_data = None

    # groupby
    if groupby == "country" or groupby in fields_to_select:
        statistics = statistics.order_by("pk")

        participants_info = n_highlight_context.get("participants_info")
        n_highlight = options.get("n_highlight")
        advanced_by_participants_info = participants_info and n_highlight

        fields = OrderedDict()
        fields["groupby"] = groupby.title()
        fields["n_accounts"] = "Num"
        fields["avg_score"] = "Avg"
        medals = {m["name"]: m for m in options.get("medals", [])}
        if "medal" in contest_fields:
            for medal in settings.ORDERED_MEDALS_:
                fields[f"n_{medal}"] = medals.get(medal, {}).get("value", medal[0].upper())
        if contest.with_advance or advanced_by_participants_info:
            fields["n_advanced"] = "Adv"

        default_orderby = not orderby
        orderby = [f for f in orderby if f.lstrip("-") in fields] or ["-n_accounts", "-avg_score"]
        field = groupby
        if is_private_field(field):
            field = f"_{field}"
        types = fields_types.get(field, [])

        if groupby == "rating":
            statistics = statistics.annotate(
                groupby=Case(
                    When(addition__rating_change__isnull=False, then=Value("Rated")),
                    default=Value("Unrated"),
                    output_field=models.TextField(),
                )
            )
        elif groupby == "country":
            if "_countries" in contest_fields:
                raw_sql = """json_array_elements((("addition" ->> '_countries'))::json)::jsonb"""
                statistics = statistics.annotate(country=RawSQL(raw_sql, []))
                field = "country"
            else:
                field = "account__country"
            statistics = statistics.annotate(groupby=F(field))
        elif groupby == "ip_groups":
            # Returning to the same IP and tasks still counts as one participant in this group.
            group = RawSQL("""unnest(ARRAY(SELECT DISTINCT jsonb_array_elements_text(addition -> '_ip_groups')))""", [])
            statistics = statistics.annotate(groupby=group)
        elif is_ip_field(groupby) and "list" in types:
            raw_sql = f"""json_array_elements((("addition" ->> '_{groupby}'))::json)"""
            raw_sql += """ #>>'{}' """  # trim double quotes
            field = groupby
            statistics = statistics.annotate(**{field: RawSQL(raw_sql, [])}).annotate(groupby=F(field))
        elif groupby == "languages":
            raw_sql = """json_array_elements((("addition" ->> '_languages'))::json)"""
            raw_sql += """ #>>'{}' """  # trim double quotes
            field = "language"
            statistics = statistics.annotate(language=RawSQL(raw_sql, [])).annotate(groupby=F(field))
        elif groupby == "verdicts":
            raw_sql = """json_array_elements((("addition" ->> '_verdicts'))::json)"""
            raw_sql += """ #>>'{}' """  # trim double quotes
            field = "verdict"
            statistics = statistics.annotate(verdict=RawSQL(raw_sql, [])).annotate(groupby=F(field))
        elif groupby == "badge":
            statistics = statistics.annotate(groupby=JSONF("addition__badge__title"))
        elif groupby == "advanced":
            statistics = statistics.annotate(groupby=Cast(F("advanced"), models.TextField()))
        else:
            field = f"addition__{field}"
            value = JSONF(field)
            if "int" in types:
                value = Cast(value, models.IntegerField())
            elif "float" in types:
                value = Cast(value, models.FloatField())
            statistics = statistics.annotate(groupby=value)

        statistics = statistics.order_by("groupby")
        statistics = statistics.values("groupby")
        statistics = statistics.annotate(n_accounts=Count("id"))
        statistics = statistics.annotate(avg_score=Avg("solving"))

        if "medal" in contest_fields:
            for medal in settings.ORDERED_MEDALS_:
                n_medal = f"n_{medal}"
                statistics = statistics.annotate(**{
                    f"{n_medal}": Count(Case(When(addition__medal__iexact=medal, then=1)))
                })

        if contest.with_advance:
            statistics = statistics.annotate(n_advanced=Count(Case(When(advanced=True, then=1))))
        elif advanced_by_participants_info:
            pks = []
            for pk, info in participants_info.items():
                if "n" not in info or info["n"] > info.get("n_highlight", n_highlight):
                    continue
                pks.append(pk)
            statistics = statistics.annotate(n_advanced=Count(Case(When(pk__in=set(pks), then=1))))

        if default_orderby and groupby == "league" and "leagues" in contest.info:
            league_mapping = {league: idx for idx, league in enumerate(contest.info["leagues"])}
            statistics = statistics.annotate(
                league_order=Case(
                    *[When(groupby=k, then=Value(v)) for k, v in league_mapping.items()],
                    default=Value(len(league_mapping)),
                    output_field=models.IntegerField(),
                )
            )
            orderby = ["league_order", *orderby]
        statistics = statistics.order_by(*orderby)

        problems = []
        labels_groupby = {
            "n_accounts": "Number of participants",
            "avg_score": "Average score",
            "n_advanced": "Number of advanced",
        }
        for medal in settings.ORDERED_MEDALS_:
            labels_groupby[f"n_{medal}"] = "Number of " + medals.get(medal, {}).get("value", medal)
        statistics = list(statistics)
        if full_page:
            context["pie_limit_rows_groupby"] = 50
            context["num_rows_groupby"] = len(statistics)
            context["map_colors_groupby"] = {s["groupby"]: idx for idx, s in enumerate(statistics)}
    else:
        groupby = "none"
        labels_groupby = None

    virtual_start = VirtualStart.objects.filter(contest=contest, coder=coder).first() if coder else None
    with_virtual_start = bool(virtual_start and virtual_start.is_active() and enable_timeline)
    if with_virtual_start:
        timeline = None

    is_charts = is_yes(request.GET.get("charts"))
    standard_order = (
        groupby == "none"
        and not contests_ids
        and not inplace_division
        and not statistics.query.distinct_fields
        and order in (["place_as_int", "-solving", "pk"], ["place_as_int", "-solving", "penalty", "pk"])
    )
    paging_free = "querystring_key" not in request.GET and "standings_paging" not in request.GET
    force_both_scroll = False
    find_me_stat = None
    pinned = None
    if find_me and groupby == "none" and (paging_free or statistics.query.distinct_fields):
        find_me_stat, pinned = _find_standings_target(
            statistics, order, find_me, standard_order, pin_upsolving=not (timeline or with_virtual_start)
        )
        if find_me_stat is not None:
            find_me = find_me_stat["pk"]
            row_number = find_me_stat["row_number"]
            if paging_free and row_number > per_page:
                paging = (row_number - per_page - 1) // per_page_more + 2
                old_mutable = request.GET._mutable
                request.GET._mutable = True
                request.GET["querystring_key"] = "standings_paging"
                request.GET["standings_paging"] = str(paging)
                request.GET._mutable = old_mutable
                force_both_scroll = True
        elif pinned is None:
            request.logger.warning(f"Not found statistic = {find_me}")

    my_statistics = []
    my_stat = None
    if groupby == "none" and coder:
        statistics = statistics.annotate(my_stat=SubqueryExists("account__coders", filter=Q(coder=coder)))
        my_statistics = statistics.filter(account__coders=coder).extra(select={"floating": True})
        if my_statistics:
            my_stat = next(iter(my_statistics))
            params["find_me"] = my_stat.pk
            if (
                full_page
                and my_stat.place_as_int
                and find_me_stat
                and (not find_me_stat["place_as_int"] or find_me_stat["place_as_int"] > my_stat.place_as_int)
            ):
                context["my_statistics_rev"] = True
                context["row_offset"] = -len(my_statistics)

    # field_instead_key
    field_instead_key = request.GET.get("field_instead_key")
    if field_instead_key in contest_fields and (view_private_fields or not is_private_field(field_instead_key)):
        context["field_instead_key"] = field_instead_key

    relative_problem_time = contest.resource.info.get("standings", {}).get("relative_problem_time")
    relative_problem_time = contest.info.get("standings", {}).get("relative_problem_time", relative_problem_time)
    context["relative_problem_time"] = relative_problem_time

    name_instead_key = contest.resource.info.get("standings", {}).get("name_instead_key")
    name_instead_key = contest.info.get("standings", {}).get("name_instead_key", name_instead_key)
    context["name_instead_key"] = name_instead_key

    page_number, _, first_page_hash = request.GET.get("standings_paging", "").partition("_")
    remainder = template == "standings_paging.html" and page_number == "remainder"
    small_table = (
        groupby == "none"
        and not (is_charts or find_me or full_table or timeline or with_virtual_start or contests_ids)
        and contest.is_over()
        and not contest.has_hidden_results
        and contest.n_statistics == per_page
        and STANDINGS_INITIAL_ROWS < per_page <= 500
    )
    split_page = (
        small_table
        and (paging_free or remainder)
        and not request.GET.get("scroll_up")
        and "__cf_chk__" not in request.GET  # Avoid retrying a challenged request on every reload.
    )
    if remainder and not split_page:
        # The contest changed between requests. Never append page one a second time.
        return HttpResponse(status=204)

    if split_page and not remainder:
        per_page = STANDINGS_INITIAL_ROWS

    page_rows = None
    if split_page or (standard_order and not is_charts and page_number in ("", "1")):
        page_rows = _first_standings_page(statistics, per_page, standard_order=standard_order)
        if pinned and pinned not in page_rows[:per_page]:
            context["pinned_upsolving"] = True
            if pinned not in my_statistics:
                pinned.floating = True
                context["pinned_statistics"] = [pinned]

    if split_page and (remainder or len(page_rows) > per_page):
        # The next rows must match both the header and the participants already shown.
        first_ids = [row.pk for row in page_rows[:STANDINGS_INITIAL_ROWS]]
        columns = (
            bool(n_highlight_context.get("data_1st_u")),
            versus_data.get("fields", []) if versus_data else None,
            bool(mod_penalty),
            list(fields),
            [(get_problem_short(p), p.get("full_score"), p.get("time_in_seconds")) for p in problems],
            [p.get("first_ac") for p in problems] if division == "any" else None,
        )
        page_hash = hashlib.sha256(str((first_ids, columns)).encode()).hexdigest()
        if not remainder:
            context["remainder_page"] = f"remainder_{page_hash}"
        elif page_hash != first_page_hash:
            return HttpResponse(status=204)
        else:
            page_rows = page_rows[STANDINGS_INITIAL_ROWS:]
            per_page -= STANDINGS_INITIAL_ROWS
            context["row_offset"] = STANDINGS_INITIAL_ROWS

    inner_scroll = not request.user_agent.is_mobile and not is_yes(request.GET.get("force_default_scroll"))
    with_table_inner_scroll = (
        inner_scroll
        and (not groupby or groupby == "none")
        and not is_charts
        and not contest.elimination_tournament_info
    )

    hide_problems = set()
    if my_stat and contest.hide_unsolved_standings_problems and not contest.is_over():
        my_stat_problems = my_stat.addition.get("problems", {})
        for problem in problems:
            short = get_problem_short(problem)
            if not is_solved(my_stat_problems.get(short)):
                hide_problems.add(short)

    context.update({
        "has_versus": has_versus,
        "versus_data": versus_data,
        "versus_statistic_id": versus_statistic_id,
        "standings_options": options,
        "standings_country_codes": {},
        "standings_scoreformat_cache": {},
        "has_alternative_result": with_detail and options.get("alternative_result_field"),
        "mod_penalty": mod_penalty,
        "freeze_duration": freeze_duration,
        "t_freeze": t_freeze,
        "colored_by_group_score": mod_penalty or options.get("colored_by_group_score"),
        "contest": contest,
        "division": division,
        "contests_ids": contests_ids,
        "other_contests": other_contests,
        "contests_by_id": {c.pk: c for c in contests} if other_contests else {},
        "contests_timelines": contests_timelines,
        "statistics": statistics,
        "page_rows": page_rows,
        "my_statistics": my_statistics if full_page else [],
        "virtual_start": virtual_start,
        "virtual_start_statistics": virtual_start.statistics() if with_virtual_start else None,
        "with_virtual_start": with_virtual_start,
        "problems": problems,
        "hide_problems": hide_problems,
        "params": params,
        "settings_standings_fields": settings.STANDINGS_FIELDS_,
        "problem_user_solution_size_limit": settings.PROBLEM_USER_SOLUTION_SIZE_LIMIT,
        "fields": fields,
        "fields_types": fields_types,
        "hidden_fields": hidden_fields,
        "divisions_order": divisions_order,
        "has_country": has_country,
        "per_page": per_page,
        "per_page_more": per_page_more,
        "paginate_on_scroll": not (small_table or find_me_stat or pinned),
        "force_both_scroll": force_both_scroll,
        "with_row_num": with_row_num,
        "merge_problems": merge_problems,
        "default_rowspan": mark_safe(' rowspan="2"') if merge_problems else "",
        "fields_to_select": fields_to_select,
        "add_to_list": add_to_list,
        "truncatechars_name_problem": 10 * (2 if merge_problems else 1),
        "with_detail": with_detail,
        "with_solution": with_solution,
        "with_autoreload": with_autoreload,
        "find_me": find_me,
        "groupby": groupby,
        "labels_groupby": labels_groupby,
        "advance": contest.info.get("advance"),
        "timezone": get_timezone(request),
        "timeformat": get_timeformat(request),
        "with_neighbors": request.GET.get("neighbors") == "on",
        "without_neighbors_aligment": not inner_scroll or "safari" in request.user_agent.browser.family.lower(),
        "with_table_inner_scroll": with_table_inner_scroll,
        "enable_timeline": enable_timeline,
        "contest_timeline": contest_timeline,
        "timeline": timeline,
        "timeline_durations": [("100", "100 ms"), ("500", "500 ms"), ("2000", "2 sec"), ("4000", "4 sec")],
        "timeline_steps": [("0.001", "0.1%"), ("0.01", "1%"), ("0.05", "5%"), ("0.1", "10%"), ("0.2", "20%")],
        "timeline_delays": [("500", "500 ms"), ("1000", "1 sec"), ("2000", "2 sec"), ("4000", "4 sec")],
        "timeline_freeze": [("0", "0%"), ("0.2", "20%"), ("01:00:00", "1h"), ("0.5", "50%"), ("1.0", "100%")],
        "timeline_follow": [("1", "1 sec"), ("10", "10 sec"), ("60", "1 min"), ("300", "5 min"), ("0", "disable")],
        "groupby_data": statistics,
        "groupby_fields": fields,
        "always_show_fields": always_show_fields,
    })

    context.update(n_highlight_context)
    if full_page:
        rows = statistics if groupby != "none" else page_rows
        context["has_statistics"] = bool(rows) if rows is not None else statistics.distinct().exists
        context["can_view_contest_live_log"] = can_view_live_related(request.user, contest)
        context["can_update_statistics"] = has_update_statistics_permission(request.user, contest)

    if extra_context is not None:
        context.update(extra_context)

    if groupby == "none" and is_charts:
        standings_charts(request, context)
        context["disable_switches"] = True
        if "field" in fields_to_select:
            fields_to_select["field"]["disabled"] = True

    return render(request, template, context)


@login_required
@ratelimit(key="user", rate="20/m")
def solutions(request, sid, problem_key):
    is_modal = request.is_ajax()
    if not request.user.is_authenticated:
        if is_modal:
            return HttpResponseForbidden()
        return redirect_login(request)
    statistic = get_object_or_404(
        Statistics.objects.select_related("account", "contest", "contest__resource"),
        pk=sid,
        contest__in=Contest.objects.for_viewer(request.user, published_stages=True),
    )
    if (
        not statistic.contest.is_over()
        and not request.user.is_superuser
        and not statistic.account.coders.filter(user=request.user).exists()
    ):
        return HttpResponseForbidden()
    problems = statistic.addition.get("problems", {})
    if problem_key not in problems:
        return HttpResponseNotFound()

    contest_problems = statistic.contest.info["problems"]
    if "division" in contest_problems:
        contest_problems = contest_problems["division"][statistic.addition["division"]]
    for problem in contest_problems:
        if get_problem_short(problem) == problem_key:
            break
    else:
        problem = None

    stat = problems[problem_key]

    if "solution" not in stat:
        resource = statistic.contest.resource
        if stat.get("external_solution") or resource.info.get("standings", {}).get("external_solution"):
            try:
                source_code = resource.plugin.Statistic.get_source_code(statistic.contest, stat)
                stat.update(source_code)
            except NotImplementedError:
                return HttpResponseBadRequest("Not implemented")
            except ExceptionParseStandings, FailOnGetResponse, ExternalRequestError:
                return HttpResponseNotFound("Unable to obtain a solution")
            except ProxyLimitReached:
                return HttpResponseNotFound("Proxy limit reached")
            except RedirectException:
                pass
        elif not stat.get("url"):
            return HttpResponseNotFound()

    return render(
        request,
        "solution-source.html" if is_modal else "solution.html",
        {
            "is_modal": is_modal,
            "statistic": statistic,
            "account": statistic.account,
            "contest": statistic.contest,
            "problem": problem,
            "stat": stat,
            "fields": ["time", "status", "language"],
        },
    )


@ratelimit(key="user", rate="20/m")
def score_history(request, statistic_id):
    is_modal = request.is_ajax()
    qs = Statistics.objects.select_related("account__resource", "contest")
    qs = qs.filter(
        contest__in=Contest.objects.for_viewer(request.user, published_stages=True),
        addition___score_history__isnull=False,
    )
    statistic = get_object_or_404(qs, pk=statistic_id)

    score_history = statistic.addition["_score_history"]
    resource = statistic.account.resource
    resource_score_history = get_item(resource, "info.ratings.score_history", {})
    vertical_lines = []
    for hist in score_history:
        hist["date"] = arrow.get(hist["timestamp"]).isoformat()
        hist["timestamp"] *= 1000
        if hist.get("updated"):
            vertical_lines.append(hist["timestamp"])
    base_chart = {
        "data": score_history,
        "vertical_lines": vertical_lines,
    }
    if resource_stages := resource_score_history.get("stages"):
        field = resource_stages["field"]
        prev = score_history[0][field]
        strips = [{"name": prev, "start": score_history[0]["timestamp"]}]
        for hist in score_history[1:]:
            stage = hist[field]
            if stage != prev:
                strips[-1]["end"] = hist["timestamp"]
                strips.append({"name": stage, "start": hist["timestamp"]})
            prev = stage
        strips[-1]["end"] = score_history[-1]["timestamp"]
        if resource_colors := resource_stages.get("colors"):
            for strip in strips:
                strip["color"] = resource_colors.get(strip["name"])
        base_chart["strips"] = strips

        field_values = request.GET.getlist(field)
        for strip in strips:
            if strip["name"] in field_values:
                if "x_min" not in base_chart:
                    base_chart["x_min"] = strip["start"]
                base_chart["x_max"] = strip["end"]

    template_name = "score-history-modal.html" if is_modal else "score-history.html"
    context = {
        "is_modal": is_modal,
        "charts": resource_score_history["charts"],
        "base_chart": base_chart,
        "statistic": statistic,
        "account": statistic.account,
        "contest": statistic.contest,
        "resource": resource,
    }
    return render(request, template_name, context)


@ratelimit(key="user", rate="5/m")
def score_histories(request, statistic_ids):
    statistic_ids = statistic_ids.split(",")
    is_modal = request.is_ajax()
    qs = Statistics.objects.select_related("account__resource", "contest")
    qs = qs.filter(
        contest__in=Contest.objects.for_viewer(request.user, published_stages=True),
        addition___score_history__isnull=False,
    )
    statistics = qs.filter(pk__in=statistic_ids)

    statistic = statistics.first()
    if not statistic:
        return HttpResponseNotFound()
    contest = statistic.contest
    resource = statistic.account.resource
    resource_score_history = get_item(resource, "info.ratings.score_history", {})

    order = contest.get_statistics_order()
    statistics = statistics.order_by(*order)
    statistics = statistics[:10]

    field_values = None
    if resource_stages := resource_score_history.get("stages"):
        field = resource_stages["field"]
        field_values = request.GET.getlist(field)

    base_chart = {"datas": {}, "fields": []}
    for statistic in statistics:
        name = statistic.account.short_display(resource=resource)
        if statistic.place:
            name = f"{statistic.place}. {name}"
        score_history = statistic.addition["_score_history"]
        for hist in score_history:
            hist["date"] = arrow.get(hist["timestamp"]).isoformat()
            hist["timestamp"] *= 1000
        if field_values:
            score_history = [hist for hist in score_history if hist[field] in field_values]
        base_chart["datas"][name] = score_history
        base_chart["fields"].append(name)

    template_name = "score-history-modal.html" if is_modal else "score-history.html"
    context = {
        "is_modal": is_modal,
        "charts": resource_score_history["charts"],
        "base_chart": base_chart,
        "resource": resource,
        "contest": contest,
        "statistics": statistics,
    }
    return render(request, template_name, context)


@login_required
@xframe_options_exempt
def standings_action(request):
    user = request.user
    message = None
    status, error = 200, None
    try:
        action = request.POST["action"]
        if action == "reset_contest_statistic_timing":
            contest_id = request.POST["cid"]
            contest = Contest.objects.get(pk=contest_id)
            if has_update_statistics_permission(user, contest):
                message = f"Reset statistic timing for {contest}"
                contest.statistic_timing = None
                contest.save()
            else:
                status, error = 403, "Permission denied"
        else:
            status, error = 400, "Unknown action"
    except Exception:
        status, error = 500, "Internal error"
    ret = {"status": "error", "message": error} if error else {"status": "success", "message": message}
    return JsonResponse(ret, status=status)


def get_versus_data(request, query, fields_to_select):
    opponents = [whos.split(",") for whos in query.split("/vs/")]

    base_filter = Q()
    rating = fields_to_select["rating"]["values"]
    if rating:
        for q in rating:
            if q not in fields_to_select["rating"]["options"]:
                continue
            q = q == "unrated"
            if q:
                base_filter &= Q(addition__rating_change__isnull=True) & Q(addition__new_rating__isnull=True)
            else:
                base_filter &= Q(addition__rating_change__isnull=False) | Q(addition__new_rating__isnull=False)

    daterange = request.GET.get("daterange")
    if daterange:
        date_from, date_to = [arrow.get(x).datetime for x in daterange.split(" - ")]
        date_filter = Q(contest__start_time__gte=date_from, contest__end_time__lte=date_to)
        date_filter |= Q(contest__info__fields__contains="_rating_data")
        base_filter &= date_filter
    else:
        date_from, date_to = None, None

    resources = request.get_resources()
    if resources:
        base_filter &= Q(contest__resource__in=resources)

    filters = []
    urls = []
    display_names = []
    new_query = []
    redirect_new_query = False
    for whos in opponents:
        filt = Q()
        us = []
        ds = []

        n_accounts = 0
        for who in whos:
            n_accounts += ":" in who

        new_whos = []
        for who in whos:
            url = None
            display_name = who
            if ":" in who:
                host, key = who.split(":", 1)
                resource_q = Q(resource__host=host) | Q(resource__short_host=host)
                account = Account.objects.filter(resource_q, key=key).first()
                if not account:
                    renaming = AccountRenaming.objects.filter(resource_q, old_key=key).first()
                    if renaming:
                        account = Account.objects.filter(resource_q, key=renaming.new_key).first()
                    if account:
                        request.logger.warning(f"Replace {who} account to {account.key}")
                        redirect_new_query = True
                if not account:
                    request.logger.warning(f"Not found account {who}")
                else:
                    filt |= Q(account=account)
                    url = reverse("coder:account", kwargs={"key": account.key, "host": account.resource.host})
                    new_whos.append(f"{host}:{account.key}")
                    display_name = f"{host}:"
                    if get_item(account.resource.info, "standings.name_instead_key"):
                        display_name += account.name or account.key
                    else:
                        display_name += account.key
            else:
                coder = Coder.objects.filter(username=who).first()
                if not coder:
                    request.logger.warning(f"Not found coder {who}")
                else:
                    new_whos.append(who)
                    if n_accounts == 0:
                        filt |= Q(account__coders=coder)
                    else:
                        accounts = list(coder.account_set.all())
                        filt |= Q(account__in=accounts)
                    url = reverse("coder:profile", args=[coder.username])
                    display_name = coder.display_name
            ds.append(display_name)
            us.append(url)
        if not filt:
            filt = Q(pk=-1)
        display_names.append(ds)
        urls.append(us)
        filters.append(base_filter & filt)
        if new_whos:
            new_query.append(",".join(new_whos))

    if redirect_new_query and len(new_query) > 1:
        new_query = "/vs/".join(new_query)
        url = reverse("ranking:versus", args=(new_query,))
        request.logger.info("Redirect to fixed versus url")
        raise RedirectException(redirect(url))

    infos = []
    medal_contests_ids = set()
    for filt in filters:
        qs = Statistics.objects.filter(filt, place__isnull=False)

        ratings_data = get_ratings_data(
            request=request,
            statistics=qs,
            date_from=date_from,
            date_to=date_to,
            split_by_account=False,
        )

        infos.append({
            "score": 0,
            "contests": {s.contest_id: s for s in qs},
            "divisions": {(s.contest_id, s.addition.get("division")) for s in qs},
            "ratings": ratings_data,
        })
        for s in qs:
            if s.addition.get("medal"):
                medal_contests_ids.add(s.contest_id)

    intersection = set.intersection(*[info["divisions"] for info in infos])
    contests_ids = {cid for cid, div in intersection}

    return {
        "infos": infos,
        "opponents": opponents,
        "display_names": display_names,
        "urls": urls,
        "filters": filters,
        "contests_ids": contests_ids,
        "medal_contests_ids": medal_contests_ids,
    }


def versus(request, query):
    if request.GET.get("coder"):
        coder = get_object_or_404(Coder, pk=request.GET.get("coder"))
        return allowed_redirect(f"{request.path}vs/{coder.username}")

    if request.GET.get("remove"):
        idx = toint(request.GET.get("remove"))
        if idx is None:
            return HttpResponseBadRequest("invalid remove index")
        parts = query.split("/vs/")
        if 0 <= idx < len(parts):
            parts = parts[:idx] + parts[idx + 1 :]
        query = "/vs/".join(parts)
        return redirect(reverse("ranking:versus", args=[query]))

    # filtration data
    params = {}

    fields_to_select = {}

    for data in [
        {"field": "rating", "options": ["rated", "unrated"]},
        {"field": "score_in_row", "options": ["show", "hide"], "title": "score"},
        {"field": "medal", "options": ["yes", "no"]},
    ]:
        field = data.pop("field")
        fields_to_select[field] = {
            "noajax": True,
            "nomultiply": True,
            "nourl": True,
            "nogroupby": True,
            "values": [v for v in request.GET.getlist(field) if v],
        }
        fields_to_select[field].update(data)

    versus_data = get_versus_data(request, query, fields_to_select)

    # filter contests
    contests = Contest.significant.filter(pk__in=versus_data["contests_ids"]).order_by("-end_time", "-id")
    contests = contests.select_related("resource")

    search = request.GET.get("search")
    if search is not None:
        with_medal = False

        def set_medal(v):
            nonlocal with_medal
            with_medal = True
            return True

        contests_filter = get_iregex_filter(
            search,
            "title",
            "host",
            "resource__host",
            mapping={
                "contest": {"fields": ["title__iregex"]},
                "resource": {"fields": ["host__iregex"]},
                "slug": {"fields": ["slug"]},
                "writer": {"fields": ["info__writers__contains"]},
                "medal": {"fields": ["with_medals"], "func": set_medal},
            },
            logger=request.logger,
        )
        if with_medal:
            contests_filter |= Q(pk__in=versus_data["medal_contests_ids"])
        contests = contests.filter(contests_filter)

    medal = request.GET.get("medal")
    if medal:
        contests_filter = Q(with_medals=True)
        contests_filter |= Q(pk__in=versus_data["medal_contests_ids"])
        if medal == "no":
            contests_filter = ~contests_filter
        contests = contests.filter(contests_filter)

    daterange = request.GET.get("daterange")
    if daterange:
        date_from, date_to = [arrow.get(x).datetime for x in daterange.split(" - ")]
        contests = contests.filter(start_time__gte=date_from, end_time__lte=date_to)

    resources = request.get_resources()
    if resources:
        params["resources"] = resources
        contests = contests.filter(resource__in=resources)

    # scoring by contests
    def cmp(a: tuple, b: tuple) -> bool:
        for x, y in zip(a, b):
            if x is not None and y is not None:
                return x < y
        return False

    scores = versus_data.setdefault("scores", {})
    for contest in reversed(contests):
        best = None
        indices = []
        for idx, info in enumerate(versus_data["infos"]):
            stat = info["contests"][contest.pk]
            score = (stat.place_as_int, -stat.solving, stat.addition.get("penalty"))
            if best is None or cmp(score, best):
                best = score
                indices = [idx]
            elif not cmp(best, score):
                indices.append(idx)
        for idx in indices:
            info = versus_data["infos"][idx]
            info["score"] += 1
            info["contests"][contest.pk].scored_ = True
        scores[contest.pk] = {
            "score": [info["score"] for info in versus_data["infos"]],
            "indices": indices,
        }

    ratings_resources = None
    for info in versus_data["infos"]:
        rdata = info["ratings"]["data"]
        rdata_resources = {k: sum(len(d) for d in v["data"]) for k, v in rdata["resources"].items()}
        if ratings_resources is None:
            ratings_resources = rdata_resources
        else:
            ratings_resources = {
                k: v + ratings_resources[k] for k, v in rdata_resources.items() if k in ratings_resources
            }
    ratings_resources = sorted([(v, k) for k, v in ratings_resources.items()], reverse=True)

    ratings_data = {"resources": {}}
    ratings_dates = []

    ignore_colors = {}
    rdata = versus_data["infos"][0]["ratings"]["data"]
    for _, resource in ratings_resources:
        rinfo = rdata["resources"][resource]
        for color in rinfo["colors"]:
            H, S, L = color["hsl"]
            rgb = colorsys.hls_to_rgb(H, L, S)
            ignore_colors[color["hex_rgb"]] = rgb
    ignore_colors = list(ignore_colors.values())

    datasets_colors = get_n_colors(n=len(versus_data["infos"]), ignore_colors=ignore_colors)
    for info in versus_data["infos"]:
        rdata = info["ratings"]["data"]
        for _, resource in ratings_resources:
            rinfo = rdata["resources"][resource]
            rinfo.pop("highest", None)
            resource_info = ratings_data["resources"].setdefault(
                resource,
                {
                    "data": [],
                    "colors": rinfo.pop("colors"),
                    "min": rinfo["min"],
                    "max": rinfo["max"],
                    "point_radius": 0,
                    "point_hit_radius": 5,
                    "border_width": 1,
                    "outline": True,
                    "tooltip_mode": "nearest",
                    "datasets": {
                        "colors": datasets_colors,
                        "labels": [[",".join(whos)] for whos in versus_data["opponents"]],
                    },
                    "x_axes_unit": rinfo.pop("x_axes_unit", None),
                },
            )
            rinfo_data = rinfo.pop("data")
            resource_info["data"].extend(rinfo_data)
            resource_info["min"] = min(resource_info["min"], rinfo.pop("min"))
            resource_info["max"] = max(resource_info["max"], rinfo.pop("max"))
            for data in rinfo_data:
                for stat in data:
                    stat["date"] = str(stat["date"])
                    ratings_dates.append(stat["date"])
            resource_info.update(rinfo)

    ratings_data["dates"] = sorted(set(ratings_dates))
    versus_data["ratings"] = ratings_data

    context = {
        "contests": contests,
        "versus_data": versus_data,
        "params": params,
        "fields_to_select": fields_to_select,
        "rated": "rated" in fields_to_select["rating"]["values"],
        "scored": "show" in fields_to_select["score_in_row"]["values"],
    }
    return render(request, "versus.html", context)


def make_versus(request):
    n_versus = 0
    n_versus_mapping = {}
    opponents = OrderedDict()
    for key in request.GET:
        if not key.startswith("coder") and not key.startswith("account"):
            continue

        values = [v for v in request.GET.getlist(key) if v]
        if not values:
            continue
        values = list(map(int, values))
        if key.startswith("coder"):
            values = Coder.objects.filter(pk__in=values)
        else:
            values = Account.objects.filter(pk__in=values).select_related("resource")

        values = list(values)
        if not values:
            continue

        if key not in n_versus_mapping:
            n_versus_mapping[key] = n_versus
            n_versus += 1
        versus_idx = n_versus_mapping[key]

        if "_" in key:
            key, *_ = key.split("_")
        key = f"{key}_{versus_idx}"

        opponents[key] = values

    whos = []
    for key, values in opponents.items():
        if key.startswith("coder"):
            who = ",".join([c.username for c in values])
        elif key.startswith("account"):
            who = ",".join([f"{a.resource.short_host or a.resource.host}:{a.key}" for a in values])
        else:
            request.logger.warning(f"Unknown opponents type {key}")
            continue
        whos.append(who)

    url = reverse("ranking:versus", args=["/vs/".join(whos)]) if len(whos) > 1 else None
    if url and request.GET.get("redirect") in settings.YES_:
        return redirect(url)

    context = {
        "url": url,
        "opponents": opponents,
    }
    return render(request, "make_versus.html", context)


@login_required
@page_template("virtual_start_paging.html")
@context_pagination()
def virtual_start(request, template="virtual_start.html"):
    coder = request.as_coder or request.user.coder
    context = {"navbar_admin_model": VirtualStart}
    params = context.setdefault("params", {})
    resource = request.POST.get("resource", request.GET.get("resource"))
    virtual_starts = VirtualStart.filter_by_content_type(Contest).filter(coder=coder).order_by("-start_time")
    if resource:
        resource = Resource.get_object(resource)
        params["resources"] = [resource]
        virtual_starts = virtual_starts.filter(contest__resource=resource)
    contest = request.POST.get("contest", request.GET.get("contest"))
    starting = request.POST.get("action") == "start"
    started_contests = Contest.visible.filter(start_time__lt=timezone.now()).annotate(
        disabled=VirtualStart.contests_filter(coder)
    )
    if not contest or contest == "auto":
        if starting:
            return HttpResponseBadRequest("Select a contest to start")
        contest = started_contests.filter(resource=resource).order_by("-start_time").first() if resource else None
    elif contest.isdigit():
        contest = get_object_or_404(started_contests, pk=contest)
        if resource and contest.resource_id != resource.id:
            return allowed_redirect(url_transform(request, contest=None, with_remove=True))
    else:
        return HttpResponseBadRequest("Invalid contest")
    if contest and not contest.disabled:
        params["contests"] = [contest]

    if starting:
        if request.as_coder:
            return HttpResponseForbidden("You cannot start virtual participation as another coder")
        return_redirect = allowed_redirect(url_transform(request, action=None, with_remove=True))
        if contest.disabled:
            request.logger.error("This contest is no longer available for virtual participation")
            return return_redirect
        _, created = VirtualStart.objects.get_or_create(
            coder=coder,
            content_type=ContentType.objects.get_for_model(contest),
            object_id=contest.pk,
            defaults={"start_time": timezone.now()},
        )
        if not created:
            request.logger.error("Already started")
            return return_redirect
        return redirect(contest.url)

    context["virtual_starts"] = virtual_starts
    return template, context


def finalists_timeline_ticks(min_date, max_date, count=4):
    """Build a few evenly spaced date marks for the achievements timeline header.

    Orientation matches the trophy dots: newest date at 0% (left), oldest at 100% (right).
    The label format adapts to the covered span so the axis stays uncluttered.
    """
    if not max_date:
        return []
    total = (max_date - min_date).total_seconds()
    if total <= 0:
        return [{"percent": 0, "label": max_date.strftime("%b %-d, %Y")}]

    days = total / 86400
    if days > 730:
        fmt = "%Y"
    elif days > 90:
        fmt = "%b %Y"
    else:
        fmt = "%b %-d"

    ticks = []
    prev_label = None
    for i in range(count):
        frac = i / (count - 1)
        label = (max_date - timedelta(seconds=frac * total)).strftime(fmt)
        if label == prev_label:
            continue
        ticks.append({"percent": frac * 100, "label": label})
        prev_label = label
    return ticks


@inject_contest()
def finalists(request, contest, template="finalists.html"):
    finalists_order_by = contest.finalists_info.get("order_by") or ["created"]
    finalists = contest.finalist_set.order_by(*finalists_order_by)
    finalist_resources = Resource.get(contest.finalists_info["resources"])
    resources = request.get_resources()
    resource_fields = finalist_resources
    force = "force" in request.GET and request.user.is_superuser
    with_update = timezone.now() < contest.end_time

    finalists = finalists.prefetch_related("finalistresourceinfo_set")

    achievement_statistics = Statistics.objects
    achievement_statistics = achievement_statistics.select_related("contest__resource", "resource", "account")
    achievement_statistics = achievement_statistics.order_by("-contest__end_time", "place_as_int")
    if resources:
        achievement_statistics = achievement_statistics.filter(resource__in=resources)
    finalists = finalists.prefetch_related(Prefetch("achievement_statistics", queryset=achievement_statistics))

    accounts_queryset = Account.objects.select_related("resource")
    countries = request.get_filtered_list("country")
    if countries:
        accounts_queryset = accounts_queryset.filter(country__in=countries)
        finalists = finalists.filter(accounts__country__in=countries)
    accounts_prefetch = Prefetch("accounts", queryset=accounts_queryset, to_attr="filtered_accounts")
    finalists = finalists.prefetch_related(accounts_prefetch)

    finalists = finalists.prefetch_related("accounts__coders")
    for finalist in finalists:
        accounts = finalist.accounts.all()
        coders = [coder for account in accounts for coder in account.coders.all()]

        accounts_filter = Q(pk__in={a.pk for a in accounts})
        accounts_filter |= Q(coders__in=coders)

        resource_infos = {}
        for resource_info in finalist.finalistresourceinfo_set.all():
            resource_infos[resource_info.resource_id] = resource_info
        finalist.resource_infos = resource_infos

        n_contests = [a.n_contests for a in accounts] + [c.n_contests for c in coders]
        n_contests = tuple(sorted(n_contests))
        achievement_hash = hashlib.md5(str(n_contests).encode()).hexdigest()
        if force or (with_update and finalist.achievement_hash != achievement_hash):
            account_filter = Q(account__coders__in=coders) | Q(account__in=accounts)
            statistics = Statistics.objects.filter(account_filter)
            statistics = statistics.filter(medal__isnull=False)
            statistics = statistics.filter(contest__series__isnull=False, contest__end_time__lt=contest.start_time)
            statistics = statistics.order_by("-contest__end_time", "place_as_int")
            finalist.achievement_statistics.set(statistics)
            finalist.achievement_hash = achievement_hash
            finalist.achievement_updated = timezone.now()
            finalist.save(update_fields=["achievement_hash", "achievement_updated"])

    ach_max_date, ach_min_date = None, None
    for finalist in finalists:
        for statistic in finalist.achievement_statistics.all():
            ach_max_date = max_with_none(ach_max_date, statistic.contest.end_time)
            ach_min_date = min_with_none(ach_min_date, statistic.contest.end_time)

    context = {
        "navbar_admin_model": Finalist,
        "contest": contest,
        "has_name": contest.finalists_info.get("has_name"),
        "finalists": finalists,
        "finalist_resources": finalist_resources,
        "resource_fields": resource_fields,
        "ach_max_date": ach_max_date,
        "ach_min_date": ach_min_date,
        "ach_timeline_ticks": finalists_timeline_ticks(ach_min_date, ach_max_date),
        "params": {
            "resources": resources,
            "countries": countries,
        },
        "with_achievements": bool(ach_max_date),
        "with_fixed_width": contest.finalists_info.get("max_accounts_size") == 1,
        "has_country": contest.finalists_info.get("has_country"),
    }
    return render(request, template, context)


@login_required
@bookmarked
@page_template("statistics_logs_paging.html")
@context_pagination()
def statistics_logs(request, template="statistics_logs.html"):
    logs = StatisticsLog.objects.all()
    logs = logs.select_related("contest", "resource", "account", "statistic")

    if contests := request.get_contests():
        contests = get_objects_for_user(request.user, "view_statistics_logs", contests)
    if resources := request.get_resources():
        resources = get_objects_for_user(request.user, "view_statistics_logs", resources)

    if contests:
        logs = logs.filter(Q(contest__in=contests))
    elif resources:
        logs = logs.filter(Q(resource__in=resources))
    else:
        logs = logs.none()

    if accounts := request.get_filtered_list("account"):
        accounts = Account.objects.filter(pk__in=accounts).select_related("resource")
        logs = logs.filter(Q(account__in=accounts))

    log_type_options = StatisticsLog.LogType.values
    addition_fields_types = {}
    if log_type := request.get_filtered_value("log_type", options=log_type_options):
        logs = logs.filter(log_type=log_type)
        if resources and log_type == StatisticsLog.LogType.SUBMISSION:
            for resource in resources:
                addition_fields_types.update(resource.statistics_fields.get("submissions_statistics_types", {}))
    addition_fields = list(addition_fields_types.keys())

    fields = request.get_filtered_list("field", options=addition_fields)
    for field in fields:
        values = request.get_filtered_list(field)
        if values:
            field_type = addition_fields_types[field][0]
            cast_func = get_cast_func(field_type)
            values = [cast_func(value) for value in values]
            logs = logs.filter(Q(**{f"data__{field}__in": values}))

    logs = logs.order_by("-updated", "-time")

    context = {
        "logs": logs,
        "per_page": 50,
        "per_page_more": 200,
        "params": {
            "resources": resources,
            "contests": contests,
        },
        "accounts": accounts,
        "addition_fields_types": addition_fields_types,
        "addition_fields": addition_fields,
        "fields": fields,
        "log_type_options": log_type_options,
    }
    return template, context


@login_required
def live_logs(request):
    if not can_view_any_live_updates(request.user):
        return HttpResponseForbidden()
    return render(request, "live_logs.html")


@login_required
def live_logs_data(request):
    if not can_view_any_live_updates(request.user):
        return HttpResponseForbidden()
    if job_id := request.GET.get("job_id"):
        event_log = get_live_event_log_for_job(request.user, job_id)
        event_logs = [event_log] if event_log is not None else []
    elif "contest_id" in request.GET:
        contest_id = request.GET.get("contest_id", "")
        contest = (
            Contest.objects.select_related("resource").filter(pk=contest_id).first() if contest_id.isdigit() else None
        )
        event_log = get_live_event_log_for_contest(request.user, contest) if contest is not None else None
        event_logs = [event_log] if event_log is not None else []
    else:
        event_logs = get_active_live_event_logs(request.user)
    return JsonResponse({"event_logs": [serialize_live_event_log(event_log) for event_log in event_logs]})
