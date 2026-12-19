import json
import re
from datetime import timedelta
from typing import ClassVar

import arrow
from django.conf import settings
from django.db.models import CharField, IntegerField, JSONField, Value
from django.db.models.expressions import F
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.urls import re_path, reverse
from django.utils.timezone import now
from tastypie import fields
from tastypie.exceptions import BadRequest
from tastypie.utils import trailing_slash

from clist.api.common import BaseModelResource as CommonBaseModelResource
from clist.api.common import DurationField, parse_boolean
from clist.api.paginator import EstimatedCountPaginator
from clist.api.serializers import ContestAtomSerializer, use_in_atom_format
from clist.models import Contest, Resource
from clist.templatetags.extras import filtered_statistic_fields, format_time, hr_timedelta, media_size
from clist.templatetags.extras import timezone as set_timezone
from pyclist.context_processors import coder_time_info
from ranking.models import Account, Statistics
from true_coders.models import Coder, Filter
from utils.db import get_order_by


class BaseModelResource(CommonBaseModelResource):
    response_options: ClassVar = ("total_count",)

    class Meta(CommonBaseModelResource.Meta):
        paginator_class = EstimatedCountPaginator

    def dehydrate(self, *args, **kwargs):
        bundle = super().dehydrate(*args, **kwargs)
        bundle.data.pop("total_count", None)
        return bundle

    def apply_sorting(self, *args, **kwargs):
        ret = super().apply_sorting(*args, **kwargs)
        ordering = getattr(ret.query, "order_by", None)
        if ordering:
            new_ordering = []
            has_id_field = False
            for field in ordering:
                if field[0] == "-":
                    order = "desc"
                    field = field[1:]
                else:
                    order = "asc"
                has_id_field |= field == "id"
                new_ordering.append(get_order_by(field, order))
            if not has_id_field:
                new_ordering.append("id")
            ret = ret.order_by(*new_ordering)
        return ret


class ResourceResource(BaseModelResource):
    name = fields.CharField("host")
    icon = fields.CharField("icon_file")
    short = fields.CharField("short_host", null=True)
    n_accounts = fields.IntegerField("n_accounts")
    n_contests = fields.IntegerField("n_contests")
    total_count = fields.BooleanField()
    url = fields.CharField("url", use_in=use_in_atom_format)

    class Meta(BaseModelResource.Meta):
        abstract = False
        queryset = Resource.objects.all()
        resource_name = "resource"
        excludes = ("total_count", "url")
        filtering: ClassVar = {
            "total_count": ["exact"],
            "id": ["exact", "in"],
            "name": ["exact", "in"],
            "short": ["exact", "in"],
            "n_accounts": ["exact", "gt", "lt", "gte", "lte"],
            "n_contests": ["exact", "gt", "lt", "gte", "lte"],
        }
        ordering: ClassVar = ["id", "name", "n_accounts", "n_contests"]

    def dehydrate(self, *args, **kwargs):
        bundle = super().dehydrate(*args, **kwargs)
        bundle.data["icon"] = media_size(bundle.data["icon"], 64)
        return bundle


class ContestResource(BaseModelResource):
    resource = fields.CharField("resource__host")
    resource_id = fields.IntegerField("resource_id")
    host = fields.CharField("host")
    event = fields.CharField("title")
    start = fields.DateTimeField("start_time")
    end = fields.DateTimeField("end_time")
    n_statistics = fields.IntegerField("n_statistics", null=True)
    n_problems = fields.IntegerField("n_problems", null=True)
    parsed_at = fields.DateTimeField("parsed_time", null=True)
    upcoming = fields.BooleanField(help_text="Boolean data (default true if format is atom). Filter upcoming contests")
    format_time = fields.BooleanField(
        help_text="Boolean data (default true if format is atom). Convert time to user timezone and timeformat"
    )
    duration = DurationField("duration_in_secs")
    href = fields.CharField("url")
    filtered = fields.BooleanField(help_text="Use user filters")
    category = fields.CharField(help_text=f"Category to filter (default: api, allowed {Filter.CATEGORIES})")
    problems = fields.CharField("problems", null=True, help_text="Dict or List data")
    with_problems = fields.BooleanField()
    total_count = fields.BooleanField()
    releated_resource = fields.ForeignKey(ResourceResource, "resource", use_in=use_in_atom_format, full=True)
    updated = fields.DateTimeField("updated", use_in=use_in_atom_format)
    start_time = fields.DateTimeField("start_time", use_in=use_in_atom_format)
    start_time__during = DurationField(
        help_text='Time delta: Ex: "864000" or "10 days" (default "1 day" if format is atom)'
    )
    end_time__during = DurationField()

    class Meta(BaseModelResource.Meta):
        abstract = False
        queryset = Contest.visible.all()
        resource_name = "contest"
        excludes = (
            "filtered",
            "category",
            "total_count",
            "with_problems",
            "upcoming",
            "format_time",
            "releated_resource",
            "updated",
            "start_time",
            "start_time__during",
            "end_time__during",
        )
        filtering: ClassVar = {
            "total_count": ["exact"],
            "with_problems": ["exact"],
            "upcoming": ["exact"],
            "format_time": ["exact"],
            "start_time__during": ["exact"],
            "end_time__during": ["exact"],
            "id": ["exact", "in"],
            "resource_id": ["exact", "in"],
            "resource": ["exact", "iregex", "regex", "in"],
            "host": ["exact", "iregex", "regex"],
            "event": ["exact", "iregex", "regex"],
            "start": ["exact", "gt", "lt", "gte", "lte", "week_day"],
            "end": ["exact", "gt", "lt", "gte", "lte", "week_day"],
            "parsed_at": ["exact", "gt", "lt", "gte", "lte"],
            "duration": ["exact", "gt", "lt", "gte", "lte"],
            "n_statistics": ["exact", "gt", "lt", "gte", "lte"],
            "n_problems": ["exact", "gt", "lt", "gte", "lte"],
            "filtered": ["exact"],
            "category": ["exact"],
        }
        ordering: ClassVar = ["id", "event", "start", "end", "resource_id", "duration", "parsed_at"]
        serializer = ContestAtomSerializer()

    def dehydrate(self, *args, **kwargs):
        bundle = super().dehydrate(*args, **kwargs)
        bundle.data.pop("filtered")
        bundle.data.pop("category")

        bundle.data.pop("with_problems", None)
        problems = bundle.data.pop("problems")
        if problems:
            problems = json.loads(problems)
        bundle.data["problems"] = problems

        bundle.data.pop("upcoming", None)
        bundle.data.pop("format_time", None)
        bundle.data.pop("start_time__during", None)
        bundle.data.pop("end_time__during", None)

        format_time_info = getattr(bundle.obj, "format_time_info", None)
        if format_time_info:
            start = set_timezone(arrow.get(bundle.data["start"]), format_time_info["timezone"])
            bundle.data["start"] = format_time(start, format_time_info["timeformat"])
            end = set_timezone(arrow.get(bundle.data["end"]), format_time_info["timezone"])
            bundle.data["end"] = format_time(end, format_time_info["timeformat"])
            bundle.data["duration"] = hr_timedelta(bundle.data["duration"])

        return bundle

    def apply_filters(self, request, applicable_filters):
        is_atom = request.GET.get("format") in ["atom", "rss"]
        filtered = applicable_filters.pop("filtered", None)
        category = applicable_filters.pop("category", "api")
        upcoming = applicable_filters.pop("upcoming", True if is_atom else None)
        with_problems = applicable_filters.pop("with_problems", None)
        format_time = applicable_filters.pop("format_time", is_atom)

        start_during = applicable_filters.pop("start_time__during", now() + timedelta(days=1) if is_atom else None)
        end_during = applicable_filters.pop("end_time__during", None)

        qs = super().apply_filters(request, applicable_filters)
        qs = qs.select_related("resource")
        if start_during is not None:
            qs = qs.filter(start_time__lt=start_during)
        if end_during is not None:
            qs = qs.filter(end_time__lt=end_during)

        if filtered is not None:
            coder = getattr(request.user, "coder", None)
            if coder is None:
                raise BadRequest("A coder profile is required for filtered contests")
            filter_ = coder.get_contest_filter([category])
            if not filtered:
                filter_ = ~filter_
            qs = qs.filter(filter_)

        if with_problems:
            qs = qs.annotate(problems=Cast(KeyTextTransform("problems", "info"), CharField()))

        if format_time:
            time_info = coder_time_info(request)
            qs = qs.annotate(format_time_info=Value(time_info, JSONField()))

        if upcoming is not None:
            query = "end_time__gt" if upcoming else "end_time__lte"
            qs = qs.filter(**{query: now()})

        return qs


class StatisticsResource(BaseModelResource):
    account_id = fields.IntegerField("account_id")
    handle = fields.CharField("account__key")
    contest_id = fields.IntegerField("contest_id")
    event = fields.CharField("contest__title")
    date = fields.DateTimeField("contest__end_time")
    coder_id = fields.IntegerField()
    place = fields.IntegerField("place_as_int", null=True)
    score = fields.FloatField("solving")
    new_rating = fields.IntegerField("new_rating", null=True)
    old_rating = fields.IntegerField("old_rating", null=True)
    rating_change = fields.IntegerField("rating_change", null=True)
    problems = fields.DictField("problems", null=True)
    more_fields = fields.DictField("more_fields", null=True)
    with_problems = fields.BooleanField()
    with_more_fields = fields.BooleanField()
    total_count = fields.BooleanField()

    class Meta(BaseModelResource.Meta):
        abstract = False
        queryset = Statistics.objects.filter(contest__invisible=False)
        resource_name = "statistics"
        excludes = ("total_count", "with_problems", "with_more_fields", "coder_id")
        filtering: ClassVar = {
            "total_count": ["exact"],
            "with_problems": ["exact"],
            "with_more_fields": ["exact"],
            "contest_id": ["exact", "in"],
            "account_id": ["exact", "in"],
            "coder_id": ["exact"],
            "place": ["exact", "gt", "lt", "gte", "lte", "isnull"],
            "new_rating": ["isnull"],
            "rating_change": ["isnull"],
        }
        ordering: ClassVar = ["id", "score", "place", "new_rating", "rating_change", "date"]
        detail_allowed_methods: ClassVar = []

    def apply_filters(self, request, applicable_filters):
        one_of = ["contest_id__exact", "contest_id__in", "account_id__exact", "account_id__in", "coder_id"]
        if not any(applicable_filters.get(key) is not None for key in one_of):
            raise BadRequest("One of contest_id, account_id or coder_id is required.")

        rating_change_isnull = applicable_filters.pop("rating_change__isnull", None)
        new_rating_isnull = applicable_filters.pop("new_rating__isnull", None)
        coder_id = applicable_filters.pop("coder_id", None)
        with_problems = applicable_filters.pop("with_problems", None)
        with_more_fields = applicable_filters.pop("with_more_fields", None)

        qs = super().apply_filters(request, applicable_filters)
        qs = qs.select_related("account", "contest")

        if rating_change_isnull is not None:
            qs = qs.filter(addition__rating_change__isnull=rating_change_isnull)
        if new_rating_isnull is not None:
            qs = qs.filter(addition__new_rating__isnull=new_rating_isnull)
        if coder_id is not None:
            qs = qs.filter(account__coders=coder_id)

        qs = (
            qs
            .annotate(new_rating=Cast(KeyTextTransform("new_rating", "addition"), IntegerField()))
            .annotate(old_rating=Cast(KeyTextTransform("old_rating", "addition"), IntegerField()))
            .annotate(rating_change=Cast(KeyTextTransform("rating_change", "addition"), IntegerField()))
        )

        if with_problems:
            qs = qs.annotate(problems=Cast(KeyTextTransform("problems", "addition"), JSONField()))

        if with_more_fields:
            qs = qs.annotate(more_fields=Cast(F("addition"), JSONField()))

        return qs

    def dehydrate(self, *args, **kwargs):
        bundle = super().dehydrate(*args, **kwargs)
        bundle.data.pop("coder_id", None)
        bundle.data.pop("with_problems", None)
        bundle.data.pop("with_more_fields", None)

        problems = bundle.data["problems"]
        more_fields = bundle.data["more_fields"]
        if problems or more_fields:
            excluded = settings.PROBLEM_API_IGNORE_FIELDS
            if not bundle.obj.contest.is_over():
                excluded = excluded | {"url"}
            if problems:
                bundle.data["problems"] = {
                    key: filtered_statistic_fields(problem, excluded, hide_private=True)
                    for key, problem in problems.items()
                }
            if more_fields:
                more_fields = {
                    key: value
                    for key, value in more_fields.items()
                    if key not in bundle.data and key not in {"problems", "solved"}
                }
                bundle.data["more_fields"] = filtered_statistic_fields(more_fields, excluded, hide_private=True)
        return bundle


class AccountResource(BaseModelResource):
    resource = fields.CharField("resource__host")
    resource_id = fields.IntegerField("resource_id")
    handle = fields.CharField("key")
    name = fields.CharField("name", null=True)
    rating = fields.IntegerField("rating", null=True)
    overall_rank = fields.IntegerField("resource_rank", null=True)
    n_contests = fields.IntegerField("n_contests")
    total_count = fields.BooleanField()

    class Meta(BaseModelResource.Meta):
        abstract = False
        queryset = Account.objects.all()
        resource_name = "account"
        excludes = ("total_count",)
        filtering: ClassVar = {
            "total_count": ["exact"],
            "id": ["exact", "in"],
            "resource_id": ["exact", "in"],
            "resource": ["exact", "iregex", "regex", "in"],
            "handle": ["exact", "in"],
            "rating": ["exact", "gt", "lt", "gte", "lte", "isnull"],
            "overall_rank": ["exact", "gt", "lt", "gte", "lte", "isnull"],
        }
        ordering: ClassVar = ["id", "handle", "rating", "overall_rank", "n_contests"]

    def apply_filters(self, request, applicable_filters):
        qs = super().apply_filters(request, applicable_filters)
        qs = qs.select_related("resource")
        return qs


def get_api_version(bundle):
    parts = bundle.request.path.split("/")
    for part in parts:
        if re.match(r"^v[0-9]+$", part):
            return part
    return None


def use_in_me_only(bundle, *args, **kwargs):
    api_version = get_api_version(bundle)
    url = reverse(
        f"clist:api:{api_version}:api_dispatch_me", kwargs={"api_name": api_version, "resource_name": "coder"}
    )
    return url == bundle.request.path


def use_in_detail_only(bundle, *args, **kwargs):
    with_accounts = parse_boolean("with_accounts", bundle.request.GET.get("with_accounts"))
    query_by_id = bool(bundle.request.GET.get("id") or bundle.request.GET.get("username"))
    api_version = get_api_version(bundle)
    url = reverse(
        f"clist:api:{api_version}:api_dispatch_list", kwargs={"api_name": api_version, "resource_name": "coder"}
    )
    return with_accounts or query_by_id or not (url == bundle.request.path or use_in_me_only(bundle, *args, **kwargs))


class BaseCoderResource(BaseModelResource):
    response_options: ClassVar = (*BaseModelResource.response_options, "with_accounts")

    class Meta(BaseModelResource.Meta):
        abstract = True

    def me(self, request, *args, **kwargs):
        return self.dispatch("detail", request, **kwargs)

    def prepend_urls(self):
        return [
            re_path(
                rf"^(?P<resource_name>{self._meta.resource_name})/me{trailing_slash}$",
                self.wrap_view("me"),
                name="api_dispatch_me",
            )
        ]

    def dehydrate(self, *args, **kwargs):
        bundle = super().dehydrate(*args, **kwargs)
        for k in self.fields:
            if k in bundle.data and not bundle.data[k] and isinstance(bundle.data[k], str):
                bundle.data[k] = None
        bundle.data.pop("with_accounts", None)
        return bundle

    def apply_filters(self, request, applicable_filters):
        bundle = self.build_bundle(request=request)
        qs = super().apply_filters(request, applicable_filters)
        if use_in_me_only(bundle) or "me" in request.GET:
            qs = qs.filter(user=request.user) if request.user.is_authenticated else qs.none()
        qs = qs.select_related("user")

        if use_in_detail_only(bundle):
            qs = qs.prefetch_related("account_set__resource")
        return qs


class CoderResource(BaseCoderResource):
    username = fields.CharField("username")
    first_name = fields.CharField("user__first_name", null=True)
    last_name = fields.CharField("user__last_name", null=True)
    country = fields.CharField("country", null=True)
    timezone = fields.CharField("timezone", use_in=use_in_me_only)
    email = fields.CharField("user__email", use_in=use_in_me_only)
    n_accounts = fields.IntegerField("n_accounts", use_in="list")
    accounts = fields.ManyToManyField(AccountResource, "account_set", use_in=use_in_detail_only, full=True)
    with_accounts = fields.BooleanField()
    total_count = fields.BooleanField()

    class Meta(BaseModelResource.Meta):
        abstract = False
        object_class = Coder
        queryset = Coder.objects.all()
        resource_name = "coder"
        excludes = ("total_count", "with_accounts")
        filtering: ClassVar = {
            "total_count": ["exact"],
            "with_accounts": ["exact"],
            "country": ["exact"],
            "id": ["exact", "in"],
            "username": ["exact", "in"],
        }
        extra_actions: ClassVar = [
            {
                "name": "me",
                "summary": "Retrieve your coder",
                "resource_type": "list",
                "responseClass": "coder",
            }
        ]
        ordering: ClassVar = ["id", "n_accounts"]
