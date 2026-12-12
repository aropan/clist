import logging
from typing import ClassVar

from django.conf import settings
from django.http import HttpResponse
from tastypie import fields, http
from tastypie.authentication import MultiAuthentication, SessionAuthentication
from tastypie.resources import NamespacedModelResource as ModelResource

from clist.api.authentication import ApiKeyAuthentication, OAuth2ScopedAuthentication
from clist.api.throttle import CustomCacheThrottle
from utils.regex import validate_query_regex

logger = logging.getLogger(__name__)


def is_true_value(value):
    return value and value.lower() in settings.YES_


def build_content_type(format, encoding="utf-8"):
    """
    Appends character encoding to the provided format if not already present.
    """
    if "charset" in format:
        return format
    return f"{format}; charset={encoding}"


class BaseModelResource(ModelResource):
    id = fields.IntegerField("id")

    def apply_filters(self, request, applicable_filters):
        for lookup, pattern in applicable_filters.items():
            if lookup.endswith(("__regex", "__iregex")):
                validate_query_regex(pattern)
        return super().apply_filters(request, applicable_filters)

    def create_response(self, request, data, response_class=HttpResponse, **response_kwargs):
        """
        Extracts the common 'which-format/serialize/return-response' cycle.
        Mostly a useful shortcut/hook.
        """
        desired_format = self.determine_format(request)
        serialized = self.serialize(request, data, desired_format)
        return response_class(content=serialized, content_type=build_content_type(desired_format), **response_kwargs)

    class Meta:
        abstract = True
        limit = 100
        include_resource_uri = False
        include_absolute_url = False
        allowed_methods: ClassVar = ["get"]
        fields: ClassVar = ["id"]

        throttle = CustomCacheThrottle(throttle_at=settings.DEFAULT_API_THROTTLE_AT_, timeframe=60)

        authentication = MultiAuthentication(
            ApiKeyAuthentication(),
            SessionAuthentication(),
            OAuth2ScopedAuthentication(
                post=("read write",),
                get=("read",),
                put=("read", "write"),
            ),
        )

    def _handle_500(self, request, exception):
        logger.error("REST API request failed", exc_info=exception)
        data = {"error_message": str(exception) if settings.DEBUG else "Internal server error"}
        return self.error_response(request, data, response_class=http.HttpApplicationError)
