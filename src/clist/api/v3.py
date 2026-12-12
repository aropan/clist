#!/usr/bin/env python3


from typing import ClassVar

from django.urls import re_path
from tastypie import fields
from tastypie.utils import trailing_slash

# Keep these resource classes available through the v3 API module.
from clist.api.v2 import (
    AccountResource,
    BaseModelResource,
    ContestResource,  # ruff: ignore[unused-import]
    ResourceResource,  # ruff: ignore[unused-import]
    StatisticsResource,  # ruff: ignore[unused-import]
    use_in_detail_only,
    use_in_me_only,
)
from true_coders.models import Coder


def use_for_is_real(bundle, *args, **kwargs):
    return not bundle.data["is_virtual"]


def use_for_is_virtual(bundle, *args, **kwargs):
    return bundle.data["is_virtual"]


class CoderResource(BaseModelResource):
    handle = fields.CharField("username")
    is_virtual = fields.BooleanField("is_virtual")
    first_name = fields.CharField(
        "user__first_name",
        null=True,
        use_in=use_for_is_real,
        help_text='Unicode string data. Ex: "Hello World". Field is available only if coder is real',
    )
    last_name = fields.CharField(
        "user__last_name",
        null=True,
        use_in=use_for_is_real,
        help_text='Unicode string data. Ex: "Hello World". Field is available only if coder is real',
    )
    country = fields.CharField("country", null=True)
    timezone = fields.CharField("timezone", use_in=use_in_me_only)
    email = fields.CharField("user__email", use_in=use_in_me_only, null=True)
    n_accounts = fields.IntegerField("n_accounts", use_in="list")
    display_name = fields.CharField(
        null=True,
        use_in=use_for_is_virtual,
        help_text='Unicode string data. Ex: "Hello World". Field is available only if coder is virtual',
    )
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
            "handle": ["exact", "in"],
            "is_virtual": ["exact"],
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

    def me(self, request, *args, **kwargs):
        kwargs["me"] = True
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

    def dehydrate_display_name(self, bundle):
        return self.fields["display_name"].convert(bundle.obj.settings.get("display_name"))

    def build_filters(self, filters=None, *args, **kwargs):
        filters = filters or {}
        me = filters.pop("me", None)
        filters.pop("with_accounts", None)
        filters = super().build_filters(filters, *args, **kwargs)
        filters["me"] = me
        return filters

    def apply_filters(self, request, applicable_filters):
        me = applicable_filters.pop("me", None)
        qs = super().apply_filters(request, applicable_filters)
        if me:
            qs = qs.filter(user=request.user) if request.user.is_authenticated else qs.none()
        qs = qs.select_related("user")

        fake_bundle = type("obj", (object,), {"request": request})
        if use_in_detail_only(fake_bundle):
            qs = qs.prefetch_related("account_set__resource")
        return qs
