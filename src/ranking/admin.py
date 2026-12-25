from typing import ClassVar

from django.contrib import admin
from django.utils.html import format_html
from django.utils.timezone import now
from sql_util.utils import Exists

from clist.models import Contest, Resource
from pyclist.admin import BaseModelAdmin, admin_register
from ranking.management.commands.parse_statistic import Command as parse_stat
from ranking.models import (
    Account,
    AccountMatching,
    AccountRenaming,
    AccountVerification,
    AutoRating,
    CountryAccount,
    Finalist,
    FinalistResourceInfo,
    Module,
    ParseStatistics,
    Rating,
    Stage,
    StageContest,
    Statistics,
    StatisticsLog,
    VerifiedAccount,
    VirtualStart,
)
from ranking.standings import delete_accounts


class HasCoders(admin.SimpleListFilter):
    title = "has coders"
    parameter_name = "has_coders"

    def lookups(self, request, model_admin):
        return (
            ("yes", "Yes"),
            ("no", "No"),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == "yes":
            return queryset.filter(has_coder=True)
        if value == "no":
            return queryset.filter(has_coder=False)
        return queryset


class HasInfo(admin.SimpleListFilter):
    title = "has info"
    parameter_name = "has_info"

    def lookups(self, request, model_admin):
        return (
            ("yes", "Yes"),
            ("no", "No"),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == "yes":
            return queryset.filter(updated__gte=now())
        if value == "no":
            return queryset.filter(updated__lte=now())
        return queryset


@admin_register(Account)
class AccountAdmin(BaseModelAdmin):
    list_display: ClassVar = ["resource", "key", "name", "country", "_has_coder", "deleted", "updated"]
    search_fields: ClassVar = ["=key", "=name"]
    list_filter: ClassVar = [HasCoders, HasInfo, "deleted", "resource__host", "account_type"]

    def _has_coder(self, obj):
        return obj.has_coder

    _has_coder.boolean = True

    def get_readonly_fields(self, request, obj=None):
        return [
            "updated",
            "n_contests",
            "n_writers",
            "n_subscribers",
            "n_listvalues",
            "last_activity",
            "last_submission",
            "last_rating_activity",
            "rating_update_time",
            "account_type",
            *super().get_readonly_fields(request, obj),
        ]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(has_coder=Exists("coders"))

    def get_object(self, request, object_id, from_field=None):
        account = super().get_object(request, object_id, from_field)
        if account is None or request.method != "POST":
            return account
        if getattr(request.resolver_match, "url_name", None) == "ranking_account_delete":
            # delete_model locks the whole cascade together.
            return account
        # Django wraps POSTs to the change and delete views in a transaction.
        try:
            Account.lock_resource(account.resource_id, using=account._state.db)
        except Resource.DoesNotExist:
            return None
        return super().get_object(request, object_id, from_field)

    def delete_model(self, request, obj):
        self.delete_queryset(request, Account.objects.using(obj._state.db).filter(pk=obj.pk))

    def delete_queryset(self, request, queryset):
        delete_accounts(queryset)


@admin_register(AccountRenaming)
class AccountRenamingAdmin(BaseModelAdmin):
    list_display: ClassVar = ["pk", "resource", "old_key", "new_key", "created"]
    search_fields: ClassVar = ["old_key", "new_key"]
    list_filter: ClassVar = ["resource"]


@admin_register(AccountVerification)
class AccountVerificationAdmin(BaseModelAdmin):
    list_display: ClassVar = ["coder", "account", "resource"]
    search_fields: ClassVar = ["=coder__username", "=account__key"]
    list_filter: ClassVar = ["account__resource__host"]

    def resource(self, obj):
        return obj.account.resource.host


@admin_register(VerifiedAccount)
class VerifiedAccountAdmin(BaseModelAdmin):
    list_display: ClassVar = ["coder", "account", "resource"]
    search_fields: ClassVar = ["=coder__username", "=account__key"]
    list_filter: ClassVar = ["account__resource__host"]

    def resource(self, obj):
        return obj.account.resource.host


@admin_register(Rating)
class RatingAdmin(BaseModelAdmin):
    list_display: ClassVar = ["contest", "party"]
    search_fields: ClassVar = ["contest__title", "party__name"]
    list_filter: ClassVar = ["party__name", "contest__host"]

    def parse_statistic(self, request, queryset):
        ids = queryset.values_list("contest", flat=True).distinct()
        contests = Contest.objects.filter(id__in=ids)
        result = parse_stat().parse_statistic(contests=contests, with_check=False)
        self.message_user(request, f"{result.count:d} of {result.total:d} parsed.")

    parse_statistic.short_description = "Parse statistic"

    actions: ClassVar = [parse_statistic]


@admin_register(AutoRating)
class AutoRatingAdmin(BaseModelAdmin):
    list_display: ClassVar = ["party", "deadline", "info"]
    search_fields: ClassVar = ["party__name"]
    list_filter: ClassVar = ["party"]


@admin_register(Statistics)
class StatisticsAdmin(BaseModelAdmin):
    list_display: ClassVar = ["account", "contest", "place", "solving", "upsolving", "_skip", "_adv"]
    search_fields: ClassVar = ["=account__key"]
    list_filter: ClassVar = ["skip_in_stats"]

    def get_readonly_fields(self, *args, **kwargs):
        return ["last_activity", *super().get_readonly_fields(*args, **kwargs)]

    def _skip(self, obj):
        return obj.skip_in_stats

    _skip.boolean = True
    _skip.short_description = "Skip"

    def _adv(self, obj):
        return obj.advanced

    _adv.boolean = True
    _adv.short_description = "Adv"


@admin_register(StatisticsLog)
class StatistcsLogAdmin(BaseModelAdmin):
    list_display: ClassVar = ["pk", "time", "contest", "log_type", "log_id"]
    search_fields: ClassVar = ["=account__key"]
    list_filter = (
        ("resource", admin.RelatedOnlyFieldListFilter),
        "log_type",
    )


@admin_register(Stage)
class StageAdmin(BaseModelAdmin):
    list_display: ClassVar = ["contest", "filter_params"]
    search_fields: ClassVar = ["contest__title", "contest__resource__host", "filter_params", "score_params"]
    list_filter: ClassVar = ["contest__host"]
    ordering: ClassVar = ["-contest__start_time"]

    class StageContestInline(admin.TabularInline):
        model = StageContest
        raw_id_fields: ClassVar = ["contest"]
        ordering: ClassVar = ["-contest__start_time"]

        def has_add_permission(self, request, obj=None):
            return False

        def has_change_permission(self, request, obj=None):
            return False

    inlines: ClassVar = [StageContestInline]


@admin_register(Module)
class ModuleAdmin(BaseModelAdmin):
    list_display: ClassVar = [
        "resource",
        "enable",
        "min_delay_after_end",
        "max_delay_after_end",
        "delay_on_error",
        "delay_on_success",
        "long_contest_idle",
        "long_contest_divider",
        "path",
    ]
    search_fields: ClassVar = ["resource__host"]
    list_filter: ClassVar = ["enable"]


@admin_register(VirtualStart)
class VirtualStartAdmin(BaseModelAdmin):
    list_display: ClassVar = ["id", "coder", "entity", "start_time"]
    date_hierarchy = "created"
    search_fields: ClassVar = ["coder__username"]


@admin_register(StageContest)
class StageContestAdmin(BaseModelAdmin):
    list_display: ClassVar = ["stage", "contest", "created", "modified"]
    list_filter: ClassVar = ["contest__resource"]


@admin_register(CountryAccount)
class CountryAccountAdmin(BaseModelAdmin):
    list_display: ClassVar = [
        "resource",
        "country",
        "n_accounts",
        "n_rating_accounts",
        "rating",
        "resource_rank",
        "raw_rating",
        "n_win",
        "n_gold",
        "n_silver",
        "n_bronze",
        "n_medals",
        "n_other_medals",
        "n_first_places",
        "n_second_places",
        "n_third_places",
        "n_top_ten_places",
    ]
    search_fields: ClassVar = ["country"]
    list_filter: ClassVar = [
        ("resource__has_country_rating", admin.BooleanFieldListFilter),
        ("resource__has_country_medal", admin.BooleanFieldListFilter),
        ("resource", admin.RelatedOnlyFieldListFilter),
    ]


@admin_register(AccountMatching)
class AccountMatchingAdmin(BaseModelAdmin):
    list_display: ClassVar = [
        "name",
        "status",
        "coder",
        "_n_found_accounts",
        "_n_found_coders",
        "_n_different_coders",
        "modified",
        "statistic",
    ]
    search_fields: ClassVar = ["name", "account__key", "contest__title", "resource__host", "coder__username"]
    list_filter: ClassVar = [
        "status",
        ("contest", admin.RelatedOnlyFieldListFilter),
    ]

    def _n_found_accounts(self, obj):
        return obj.n_found_accounts

    _n_found_accounts.admin_order_field = "n_found_accounts"
    _n_found_accounts.short_description = "NA"

    def _n_found_coders(self, obj):
        return obj.n_found_coders

    _n_found_coders.admin_order_field = "n_found_coders"
    _n_found_coders.short_description = "NC"

    def _n_different_coders(self, obj):
        return obj.n_different_coders

    _n_different_coders.admin_order_field = "n_different_coders"
    _n_different_coders.short_description = "NDC"


@admin_register(ParseStatistics)
class ParseStatisticsAdmin(BaseModelAdmin):
    list_display: ClassVar = ["enable", "delay", "contest__start_time", "contest", "created", "modified"]
    search_fields: ClassVar = ["contest__title", "contest__host", "contest__resource__host"]
    list_filter: ClassVar = ["contest__resource"]

    def get_readonly_fields(self, *args, **kwargs):
        return ["parse_time", *super().get_readonly_fields(*args, **kwargs)]


@admin_register(Finalist)
class FinalistAdmin(BaseModelAdmin):
    list_display: ClassVar = ["contest", "name", "get_accounts", "modified"]
    search_fields: ClassVar = ["contest__title", "name"]
    list_filter: ClassVar = [("contest", admin.RelatedOnlyFieldListFilter)]

    def get_accounts(self, obj):
        return format_html(
            "".join(
                format_html('<div><a href="{}">{}</a></div>', account.admin_change_url(), account.key)
                for account in obj.accounts.all()
            )
        )

    get_accounts.short_description = "Accounts"

    def get_readonly_fields(self, *args, **kwargs):
        return ["achievement_updated", "achievement_hash", *super().get_readonly_fields(*args, **kwargs)]


@admin_register(FinalistResourceInfo)
class FinalistResourceInfoAdmin(BaseModelAdmin):
    list_display: ClassVar = ["finalist", "resource", "rating", "updated"]
    search_fields: ClassVar = ["finalist__name", "resource__host"]
    list_filter: ClassVar = [
        ("resource", admin.RelatedOnlyFieldListFilter),
        ("finalist__contest", admin.RelatedOnlyFieldListFilter),
    ]

    def get_readonly_fields(self, *args, **kwargs):
        return ["updated", *super().get_readonly_fields(*args, **kwargs)]
