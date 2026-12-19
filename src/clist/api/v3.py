#!/usr/bin/env python3


from typing import ClassVar

from tastypie import fields

# Keep these resource classes available through the v3 API module.
from clist.api.v2 import (
    AccountResource,
    BaseCoderResource,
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


class CoderResource(BaseCoderResource):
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

    def dehydrate_display_name(self, bundle):
        return self.fields["display_name"].convert(bundle.obj.settings.get("display_name"))
