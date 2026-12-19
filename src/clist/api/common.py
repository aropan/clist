import logging
from typing import ClassVar

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import models
from django.db.models.constants import LOOKUP_SEP
from django.http import HttpResponse
from django.utils.timezone import now
from tastypie import fields, http
from tastypie.authentication import MultiAuthentication, SessionAuthentication
from tastypie.exceptions import BadRequest, InvalidFilterError
from tastypie.resources import NamespacedModelResource as ModelResource

from clist.api.authentication import ApiKeyAuthentication, OAuth2ScopedAuthentication
from clist.api.throttle import CustomCacheThrottle
from utils.regex import validate_query_regex
from utils.timetools import parse_duration

logger = logging.getLogger(__name__)


class DurationField(fields.DateTimeField):
    help_text = 'Time delta: Ex: "864000" or "10 days"'


class IdListField(fields.ListField):
    """A list of positive 32-bit IDs."""

    @staticmethod
    def parse_id(parameter, value):
        value = value.strip()
        if value.isdecimal() and len(value) <= 10:
            number = int(value)
            if 1 <= number < 2**31:
                return number
        raise BadRequest(f"Invalid {parameter}. Use positive IDs from 1 to 2147483647, e.g. 1,2.")


def is_true_value(value):
    return value and value.lower() in settings.YES_


def parse_integer(parameter, value):
    try:
        return int(value)
    except ValueError:
        raise BadRequest(f"Invalid {parameter}. Expected an integer.") from None


def parse_list_filter(parameter, field, parts):
    values = []
    for part in parts:
        if isinstance(field, fields.ListField):
            # Array filters also accept PostgreSQL literals. Braces in text filters are literal.
            part = part.strip()
            if part.startswith("{") and part.endswith("}"):
                part = part[1:-1].strip()
                if not part:
                    continue
                for item in part.split(","):
                    item = item.strip()
                    if item.startswith('"') and item.endswith('"'):
                        item = item[1:-1]
                    values.append(item)
                continue
        values.extend(part.split(","))
    if isinstance(field, IdListField):
        return [field.parse_id(parameter, item) for item in values]
    if isinstance(field, fields.IntegerField):
        return [parse_integer(parameter, item) for item in values]
    return values


def parse_boolean(parameter, value):
    if value is None:
        return None
    if is_true_value(value):
        return True
    if value.lower() in {"false", "0", "no", "n", "f", "off"}:
        return False
    raise BadRequest(f"Invalid {parameter}. Expected true or false.")


def parse_duration_filter(parameter, value):
    try:
        duration = parse_duration(value)
        if parameter.endswith("__during"):
            return now() + duration
        return duration.total_seconds()
    except TypeError, ValueError, OverflowError:
        raise BadRequest(f"Invalid {parameter}. Expected seconds or a duration such as 1 day.") from None


def build_content_type(format, encoding="utf-8"):
    """
    Appends character encoding to the provided format if not already present.
    """
    if "charset" in format:
        return format
    return f"{format}; charset={encoding}"


class BaseModelResource(ModelResource):
    id = fields.IntegerField("id")
    response_options: ClassVar = ()

    def get_list(self, request, **kwargs):
        for parameter in ("limit", "offset"):
            if parameter in request.GET and not 0 <= parse_integer(parameter, request.GET[parameter]) < 2**63:
                raise BadRequest(f"Invalid {parameter}. Expected a non-negative 64-bit integer.")
        parameter = "order_by" if "order_by" in request.GET else "sort_by"
        for value in request.GET.getlist(parameter):
            field = value.removeprefix("-")
            if field not in self._meta.ordering or field not in self.fields:
                allowed = ", ".join(name for name in self._meta.ordering if name in self.fields)
                raise BadRequest(f"Invalid {parameter}. Choose a field from {allowed}.")
        return super().get_list(request, **kwargs)

    def build_filters(self, filters=None, ignore_bad_filters=False):
        filters = filters.copy() if filters else {}
        for option in self.response_options:
            filters.pop(option, None)

        custom = {}
        for expr, value in list(filters.items()):
            # Query-only fields can have names containing "__", e.g. start_time__during.
            field = self.fields.get(expr)
            if field is not None and field.attribute is None and "exact" in self._meta.filtering.get(expr, ()):
                custom[expr] = self.filter_value_to_python(value, expr, filters, expr, "exact")
                filters.pop(expr)
                continue

            name, *bits = expr.split(LOOKUP_SEP)
            if name not in self.fields:
                continue
            try:
                self._meta.object_class._meta.get_field(self.fields[name].attribute)
                continue  # Let Tastypie handle model fields and relations.
            except FieldDoesNotExist:
                pass

            # Annotations and attributes spanning relations have no direct model field.
            lookup = bits.pop() if bits else "exact"
            try:
                path = self.check_filtering(name, lookup, bits)
            except InvalidFilterError:
                if not ignore_bad_filters:
                    raise
            else:
                key = LOOKUP_SEP.join([*path, lookup])
                custom[key] = self.filter_value_to_python(value, name, filters, expr, lookup)
            filters.pop(expr)
        return super().build_filters(filters, ignore_bad_filters=ignore_bad_filters) | custom

    def filter_value_to_python(self, value, field_name, filters, filter_expr, filter_type):
        field = self.fields[field_name]
        parts = filters.getlist(filter_expr) if hasattr(filters, "getlist") else [value]
        if any(isinstance(part, str) and "\x00" in part for part in parts):
            raise BadRequest(f"Invalid {filter_expr}. Remove null characters.")
        if filter_type in ("regex", "iregex"):
            try:
                return validate_query_regex(value)
            except ValidationError:
                raise BadRequest(f"Invalid {filter_expr}. Expected a valid regular expression.") from None
        if filter_type == "isnull":
            return parse_boolean(filter_expr, value)
        if field.attribute is None and isinstance(field, fields.CharField):
            return value
        if field.attribute is not None and filter_type == "exact" and value in ("nil", "none", "None"):
            return None
        if filter_type == "in" or isinstance(field, fields.ListField):
            return parse_list_filter(filter_expr, field, parts)
        if isinstance(field, DurationField):
            return parse_duration_filter(filter_expr, value)
        if filter_type == "week_day":
            day = parse_integer(filter_expr, value)
            if not 1 <= day <= 7:
                raise BadRequest(f"Invalid {filter_expr}. Expected a weekday from 1 to 7.")
            return day
        if isinstance(field, fields.IntegerField):
            return parse_integer(filter_expr, value)
        if isinstance(field, fields.BooleanField):
            return parse_boolean(filter_expr, value)
        if isinstance(field, fields.DateTimeField):
            try:
                return models.DateTimeField().to_python(value)
            except ValidationError, ValueError, OverflowError:
                raise BadRequest(f"Invalid {filter_expr}. Expected YYYY-MM-DD or an ISO 8601 date and time.") from None
        return super().filter_value_to_python(value, field_name, filters, filter_expr, filter_type)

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
