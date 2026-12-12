import functools
import operator
from copy import deepcopy
from hashlib import sha256
from urllib.parse import urlparse
from uuid import uuid4

from django.apps import apps
from django.conf import settings
from django.contrib import admin
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import FieldError, ValidationError
from django.db import IntegrityError, OperationalError, connections, router, transaction
from django.db.models import Q
from django.db.models.deletion import Collector
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.urls import NoReverseMatch, reverse
from django.utils.timezone import now
from django.views.decorators.http import require_http_methods
from el_pagination.decorators import page_templates

from clist.templatetags.extras import allowed_redirect, is_yes, timestamp_to_datetime, url_transform
from pyclist.decorators import context_pagination, extra_context_without_pagination, superuser_required
from utils.chart import make_chart
from utils.db import get_order_by
from utils.timetools import parse_duration


@require_http_methods(["POST"])
def lightrope(request):
    value = request.POST.get("lightrope")
    if value not in {"on", "off", "disable"}:
        return HttpResponseBadRequest("Invalid lightrope preference")
    request.session["lightrope"] = value
    coder = getattr(request.user, "coder", None)
    if coder and coder.settings.get("lightrope") != value:
        coder.settings["lightrope"] = value
        coder.save(update_fields=["settings"])
    return HttpResponse("ok")


def create_field_to_select(**kwargs):
    ret = {
        "noajax": True,
        "nogroupby": True,
        "nourl": True,
        "nomultiply": True,
        "ajax_query": "charts-field-select",
        "ajax_params": ["source"],
        "icon": False,
    }
    if kwargs.pop("multiply", False):
        ret.pop("nomultiply")
    if kwargs.pop("ajax", False):
        ret.pop("noajax")
    if kwargs.pop("groupby", False):
        ret.pop("nogroupby")
    ret.update(kwargs)
    if "options" in ret:
        ret["options"] = deepcopy(ret["options"])
    return ret


def update_context_by_source(request, context, *, selection_only=False):
    source = context["source"]
    if not source:
        return None

    fields = []
    entities = None
    x_field_select = None
    x_axis = None
    selection_field_select = None
    sort_field_select = None
    groupby = None
    chart = None

    models = context["models"]
    entities = models[source]["model"].objects.all()

    fields = []
    for field, field_data in models[source]["fields"].items():
        field_type = field_data["type"]
        if field_type.endswith("Rel") or field_type in ["ManyToManyField", "GenericRelation"]:
            continue
        if field in fields:
            continue
        # COMMENT: ranking.Accounts works long
        # if field_type == 'ForeignKey':
        #     entities = entities.select_related(field)
        fields.append(field)

    significant_fields = ["id"]
    significant_fields.append(request.GET.get("x_axis"))
    significant_fields.append(request.GET.get("y_axis"))
    significant_fields.extend(request.GET.getlist("selection"))
    for field in significant_fields[::-1]:
        if field in fields:
            fields.remove(field)
            fields.insert(0, field)

    x_field_select = create_field_to_select(options=fields)
    x_axis = request.get_filtered_value("x_axis", x_field_select["options"])
    x_axis_field_type = models[source]["fields"][x_axis]["type"] if x_axis else None
    x_axis_date = x_axis_field_type in {"DateField", "DateTimeField"}
    x_range_options = ["15 minutes", "1 hour", "6 hours", "1 day", "7 days", "30 days", "90 days", "365 days"]
    x_range_select = create_field_to_select(field="x_range", options=x_range_options) if x_axis_date else None

    y_field_select = create_field_to_select(options=fields)
    y_axis = request.get_filtered_value("y_axis", y_field_select["options"])
    y_agg_select = create_field_to_select(options=["avg", "sum", "max", "min", "count", "percentile"], noempty=True)
    y_agg = request.get_filtered_value("y_agg", y_agg_select["options"], default_first=True)
    percentile = float(request.get_filtered_value("percentile") or 0.5)
    selection_field_values = request.get_filtered_list("selection", options=list(fields))
    selection_field_select = create_field_to_select(options=fields, values=selection_field_values, multiply=True)
    sort_field_select = create_field_to_select(options=fields, rev_order=True)

    selection_field_selects = []
    selections = request.get_filtered_list("selection", selection_field_select["options"])
    for selection in selections:
        field_type = models[source]["fields"][selection]["type"]
        if field_type in {"GenericForeignKey"}:
            continue
        values = request.get_filtered_list(selection)
        field_select = create_field_to_select(
            values=values, name=selection, multiply=True, ajax=True, groupby=bool(x_axis)
        )
        selection_field_selects.append(field_select)

    for selection in selection_field_selects:
        field = selection["name"]
        values = selection["values"]
        field_type = models[source]["fields"][field]["type"]
        if field_type == "BooleanField":
            values = [is_yes(v) for v in values]
        if values:
            field_op = request.get_filtered_value(f"{field}_op", options=["eq", "in"], default_first=True)
            if field_op == "eq":
                entity_filter = Q(**{f"{field}__in": values})
            elif field_op == "in":
                entity_filter = functools.reduce(operator.ior, (Q(**{f"{field}__contains": value}) for value in values))
            if "None" in values:
                entity_filter |= Q(**{f"{field}__isnull": True})
            entities = entities.filter(entity_filter)

    if x_axis:
        x_from = request.get_filtered_value("x_from")
        x_to = request.get_filtered_value("x_to")
        if x_range_select:
            x_range = request.get_filtered_value(x_range_select["field"], x_range_select["options"])
            if x_range:
                x_to = now()
                x_from = x_to - parse_duration(x_range)
                x_to = x_to.timestamp()
                x_from = x_from.timestamp()
        if x_from and x_to:
            x_from = float(x_from)
            x_to = float(x_to)
            if x_axis_date:
                x_from = timestamp_to_datetime(x_from)
                x_to = timestamp_to_datetime(x_to)
            entities = entities.filter(**{f"{x_axis}__gte": x_from}, **{f"{x_axis}__lte": x_to})

    if selection_only:
        return entities

    entity_first = models[source]["model"].objects.first()
    sort_field = request.get_filtered_value("sort", sort_field_select["options"])
    if sort_field:
        sort_order = request.get_filtered_value("sort_order", ["asc", "desc"])
        order_by = get_order_by(sort_field, sort_order)
    elif x_axis:
        order_by = get_order_by(x_axis, "desc")
    else:
        order_by = None
    if order_by:
        entities = entities.order_by(order_by, "id")

    if x_axis:
        groupby = request.get_filtered_value("groupby", fields, allow_empty=True)
        aggregations = {y_axis: {"op": y_agg, "percentile": percentile}} if y_axis else None
        chart = make_chart(entities, x_axis, groupby=groupby, aggregations=aggregations)
        if chart:
            if aggregations:
                chart["y_value"] = y_axis
            chart["name"] = "x"
            if "x_from" in chart and "x_to" in chart:
                chart["range_selection"] = {
                    "x_slider_id": "x-range",
                    "x_from": chart["x_from"],
                    "x_to": chart["x_to"],
                }

    entity_fields = []
    if entity_first is not None:
        for field in dir(entity_first):
            if field.startswith("_") or field in entity_fields:
                continue
            if callable(getattr(entity_first, field, None)):
                continue
            entity_fields.append(field)
    entity_fields_select = create_field_to_select(options=entity_fields, multiply=True)
    entity_fields = request.get_filtered_list("field", options=entity_fields_select["options"], separator="__")
    for field in entity_fields[::-1]:
        if field in fields:
            fields.remove(field)
        fields.insert(1, field)

    context.update({
        "x_field_select": x_field_select,
        "x_range_select": x_range_select,
        "y_field_select": y_field_select,
        "y_agg_select": y_agg_select,
        "sort_field_select": sort_field_select,
        "selection_field_select": selection_field_select,
        "selection_field_selects": selection_field_selects,
        "entity_fields_select": entity_fields_select,
        "per_page": 25,
        "per_page_more": 50,
        "entities": entities,
        "fields": fields,
        "entity_fields": entity_fields,
        "chart": chart,
        "groupby": groupby,
        "x_axis": x_axis,
        "y_axis": y_axis,
        "y_agg": y_agg,
        "percentile": percentile,
    })
    return context


def collect_chart_selection(request, context, using):
    entities = update_context_by_source(request, context, selection_only=True).using(using).order_by()
    if not entities.query.has_filters() or not entities.model.objects.using(using).exclude(pk__in=entities).exists():
        return None
    selected = list(entities)
    if not selected:
        return None

    collector = Collector(using=using, origin=entities, force_collection=True)
    collector.collect(selected)
    ids = sorted(str(obj.pk) for obj in selected)
    deleted = sorted(
        (model._meta.label, sorted(str(obj.pk) for obj in instances)) for model, instances in collector.data.items()
    )
    updated = sorted(
        (field.model._meta.label, field.name, str(value), sorted({str(obj.pk) for rows in groups for obj in rows}))
        for (field, value), groups in collector.field_updates.items()
    )
    return collector, ids, deleted, updated


def chart_delete(request, context):
    preview = request.method == "GET"
    source = context["source"]
    model = context["model"]

    def reject(message):
        if preview:
            return JsonResponse({"message": message}, status=400)
        return HttpResponseBadRequest(message)

    if not model or not model["can_delete"]:
        return reject("Deletion is unavailable for this model.")

    signer = signing.TimestampSigner(salt="charts.delete")
    token = request.POST.get("confirmation", "")
    max_age = 300
    using = router.db_for_write(model["model"])
    changed = "The selection has changed. Preview the deletion again."
    try:
        confirmation = None if preview else signer.unsign_object(token, max_age=max_age)
        with transaction.atomic(using=using):
            # Keep the filter and cascade reads on the same snapshot as the delete.
            with connections[using].cursor() as cursor:
                if preview:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                else:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            if not (collected := collect_chart_selection(request, context, using)):
                return reject("Select a nonempty subset of rows and preview the deletion again.")
            collector, ids, deleted, updated = collected
            fingerprint = sha256(repr((ids, deleted, updated)).encode()).hexdigest()
            selection = [request.user.pk, request.session.session_key, source, fingerprint]
            if preview:
                summary = [f"{source} IDs: {', '.join(ids)}"]
                summary.extend(f"Delete {label}: {len(pks)}" for label, pks in deleted)
                summary.extend(f"Update {label}.{field}: {len(pks)}" for label, field, _, pks in updated)
                return JsonResponse(
                    {"data": "\n".join(summary), "confirmation": signer.sign_object([*selection, uuid4().hex])},
                    headers={"Cache-Control": "no-store"},
                )
            if confirmation[:-1] != selection:
                return reject(changed)
            key = "charts.delete:" + sha256(token.encode()).hexdigest()
            if not cache.add(key, True, timeout=max_age):
                return reject("This confirmation cannot be used. Preview the deletion again.")
            deleted_info = collector.delete()
    except signing.BadSignature:
        return reject("Preview the deletion again before confirming.")
    except FieldError, ValidationError, ValueError, OverflowError:
        return reject("Invalid chart selection.")
    except IntegrityError:
        return reject("Related rows prevent deletion. Preview the deletion again.")
    except OperationalError as exc:
        if getattr(exc.__cause__, "sqlstate", None) != "40001":
            raise
        return reject(changed)
    request.logger.info(f"Deleted: {deleted_info}")
    return allowed_redirect(url_transform(request, action=None, with_remove=True))


@superuser_required
@require_http_methods(["GET", "HEAD", "POST"])
@page_templates((("charts_paging.html", "entities_paging"),))
@extra_context_without_pagination("clist.view_full_table")
@context_pagination()
def charts(request, template="charts.html"):
    models = {}
    app_models = apps.get_models()
    for model in app_models:
        app_label = model._meta.app_label
        model_name = model.__name__
        source = f"{app_label}.{model_name}"
        try:
            admin_url = reverse(f"admin:{app_label}_{model_name.lower()}_changelist")
        except NoReverseMatch:
            admin_url = None

        model_fields = models.setdefault(
            source,
            {
                "name": source,
                "model": model,
                "admin_url": admin_url,
                "fields": {},
            },
        )
        for field in model._meta.get_fields():
            model_fields["fields"][field.name] = {
                "name": field.name,
                "type": type(field).__name__,
            }

    source = request.get_filtered_value("source", models)
    source_field_select = create_field_to_select(options=list(models.keys()))
    model_data = models[source] if source else None
    if model_data:
        model = model_data["model"]
        model_data["can_delete"] = (
            model._meta.managed
            and not model._meta.proxy
            and admin.site.is_registered(model)
            and admin.site.get_model_admin(model).has_delete_permission(request)
        )

    context = {
        "source": source,
        "models": models,
        "model": model_data,
        "source_field_select": source_field_select,
    }

    if request.method == "POST" or (request.method == "GET" and request.GET.get("action") == "pre-delete"):
        return chart_delete(request, context)

    update_context_by_source(request, context)
    return template, context


@superuser_required
def change_environment(request):
    referer_url = request.META.get("HTTP_REFERER")
    if not referer_url:
        return HttpResponseBadRequest("No referer")
    parse_result = urlparse(referer_url)
    domain = parse_result.netloc
    if domain not in settings.CHANING_HOSTS_:
        return HttpResponseBadRequest("Not allowed")
    index = settings.CHANING_HOSTS_.index(domain)
    index = (index + 1) % len(settings.CHANING_HOSTS_)
    new_domain = settings.CHANING_HOSTS_[index]
    new_url = parse_result._replace(netloc=new_domain).geturl()
    return HttpResponseRedirect(new_url)


@superuser_required
def change_debug_toolbar(request):
    referer_url = request.META.get("HTTP_REFERER")
    if not referer_url:
        return HttpResponseBadRequest("No referer")
    redirect_response = allowed_redirect(referer_url)
    if redirect_response.status_code != 302:
        return redirect_response
    debug_toolbar_status = bool(request.session.get("debug_toolbar"))
    request.session["debug_toolbar"] = not debug_toolbar_status
    return redirect_response
