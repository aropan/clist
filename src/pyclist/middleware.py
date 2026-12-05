import json
import zlib
from datetime import timedelta
from functools import partial

import zstandard as zstd
from django.conf import settings
from django.db import connection
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden
from django.middleware import csrf
from django.shortcuts import redirect
from django.utils import timezone
from el_pagination.decorators import PAGE_LABEL, QS_KEY

from clist.templatetags.extras import redirect_login
from true_coders.models import Coder
from utils.custom_request import CustomRequest


def LocalhostCookieMiddleware(get_response):
    def middleware(request):
        response = get_response(request)
        hostname = request.get_host().partition(":")[0]
        if hostname in {"localhost", "127.0.0.1"}:
            for cookie in response.cookies.values():
                cookie["domain"] = ""
                cookie["secure"] = False
        return response

    return middleware


def ForbidPostPaginationMiddleware(get_response):
    def middleware(request):
        if request.method == "POST" and (QS_KEY in request.POST or PAGE_LABEL in request.POST):
            return HttpResponseForbidden()
        return get_response(request)

    return middleware


def DebugPermissionOnlyMiddleware(get_response):
    def middleware(request):
        first_path = request.path.split("/")[1]
        if first_path not in settings.DEBUG_PERMISSION_EXCLUDE_PATHS:
            if not request.user.is_authenticated:
                if first_path not in ("login", "signup", "oauth", "calendar", "telegram", "form"):
                    return redirect_login(request)
            elif not request.user.has_perm("auth.view_debug"):
                return HttpResponseForbidden()

        response = get_response(request)
        if response.status_code >= 400 and (
            not request.user.is_authenticated or not request.user.has_perm("auth.view_debug")
        ):
            return HttpResponseForbidden()

        return response

    return middleware


def CustomRequestMiddleware(get_response):
    def middleware(request):
        request = CustomRequest(request)
        response = get_response(request)
        return response

    return middleware


def RequestIsAjaxFunction(get_response):
    def is_ajax(request):
        return request.META.get("HTTP_X_REQUESTED_WITH") == "XMLHttpRequest"

    def middleware(request):
        request.is_ajax = partial(is_ajax, request)
        response = get_response(request)
        return response

    return middleware


def SetUpCSRFToken(get_response):
    def middleware(request):
        if not request.path_info.startswith("/service_auth/") and not request.COOKIES.get(settings.CSRF_COOKIE_NAME):
            csrf.get_token(request)
        response = get_response(request)
        return response

    return middleware


def Lightrope(get_response):
    def middleware(request):
        lightrope = request.POST.get("lightrope")
        if lightrope in ["on", "off", "disable"]:
            request.session["lightrope"] = lightrope
            if request.user.is_authenticated:
                coder = request.user.coder
                if coder.settings.get("lightrope") != lightrope:
                    coder.settings["lightrope"] = lightrope
                    coder.save()
            return HttpResponse("ok")

        response = get_response(request)
        return response

    return middleware


def SetAsCoder(get_response):
    def middleware(request):
        if request.GET.get("as_coder") and request.user.has_perm("true_coders.as_coder"):
            as_coder_str = request.GET["as_coder"]
            coder_filter = Q(user__username=as_coder_str)
            if as_coder_str.isdigit():
                coder_filter |= Q(pk=as_coder_str)
            as_coder = Coder.objects.get(coder_filter)
        else:
            as_coder = None
        request.as_coder = as_coder
        response = get_response(request)
        return response

    return middleware


def UpdateCoderLastActivity(get_response):
    def middleware(request):
        response = get_response(request)
        if request.user.is_authenticated:
            now = timezone.now()
            Coder.objects.filter(
                Q(last_activity__isnull=True) | Q(last_activity__lte=now - timedelta(minutes=1)),
                user_id=request.user.pk,
            ).update(last_activity=now, modified=now)
        return response

    return middleware


class RedirectException(Exception):
    def __init__(self, target=None):
        if isinstance(target, str):
            target = redirect(target)
        self.redirect = target


class RedirectMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request, *args, **kwargs):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if isinstance(exception, RedirectException) and exception.redirect is not None:
            return exception.redirect
        return None


def StatementTimeoutMiddleware(get_response):
    def middleware(request):
        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout TO '30s'")
        return get_response(request)

    return middleware


def NonHtmlDebugToolbarMiddleware(get_response):
    def middleware(request):
        response = get_response(request)
        if "debug_dtb" in request.GET and "application/json" in response["Content-Type"]:
            content = json.dumps(json.loads(response.content), sort_keys=True, indent=2)
            response = HttpResponse(f"<html><body><pre>{content}</pre></body></html>")
        return response

    return middleware


class CompressionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        if not response.streaming and "Content-Encoding" not in response:
            encodings = request.META.get("HTTP_ACCEPT_ENCODING", "")
            if "zstd" in encodings:
                zstd_compressor = zstd.ZstdCompressor()
                response.content = zstd_compressor.compress(response.content)
                response["Content-Encoding"] = "zstd"
            elif "deflate" in encodings:
                response.content = zlib.compress(response.content)
                response["Content-Encoding"] = "deflate"
            response["Content-Length"] = str(len(response.content))

        return response
