import json
import re
import zlib
from datetime import timedelta
from functools import partial

import zstandard as zstd
from django.conf import settings
from django.db import connection
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden
from django.middleware import csrf
from django.middleware.gzip import GZipMiddleware
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.utils.text import compress_string
from django_brotli.middleware import compress as compress_brotli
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


_MIN_COMPRESSION_BYTES = 200
_QUALITY_PARAMETER = re.compile(r"\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)\s*")

# Earlier encodings take precedence when the client gives them equal weight.
_COMPRESSORS = {
    "br": compress_brotli,
    "zstd": lambda body: zstd.ZstdCompressor().compress(body),
    "gzip": lambda body: compress_string(body, max_random_bytes=GZipMiddleware.max_random_bytes),
    "deflate": zlib.compress,
}


def _can_compress(response):
    if response.streaming:
        return False
    media_type = response.get("Content-Type", "").partition(";")[0].strip().lower()
    return (
        media_type.startswith("text/")
        or media_type.endswith(("+json", "+xml"))
        or media_type in {"application/json", "application/xml", "application/javascript"}
    )


def _parse_encoding_qualities(accept_encoding: str) -> dict[str, float]:
    qualities = {}
    for entry in accept_encoding.lower().split(","):
        encoding, separator, parameter = entry.partition(";")
        quality = 1.0
        if separator:
            match = _QUALITY_PARAMETER.fullmatch(parameter)
            quality = float(match[1]) if match else 0.0
        qualities[encoding.strip()] = quality
    return qualities


def _preferred_encoding(qualities: dict[str, float]) -> str | None:
    wildcard_quality = qualities.get("*", 0.0)
    best_encoding = None
    best_quality = 0.0
    for encoding in _COMPRESSORS:
        quality = qualities.get(encoding, wildcard_quality)
        if quality > best_quality:
            best_encoding = encoding
            best_quality = quality
    if qualities.get("identity", 0.0) > best_quality:
        return None
    return best_encoding


def _not_acceptable(response):
    response.status_code = 406
    if response.streaming:
        response.streaming_content = ()
    else:
        response.content = b""
    for header in ("Content-Type", "Content-Disposition", "Content-Range", "ETag", "Last-Modified"):
        del response[header]
    response["Content-Length"] = "0"
    return response


class CompressionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code < 200 or response.status_code in {204, 205, 304}:
            return response
        if "Content-Encoding" in response or (not response.streaming and not response.content):
            return response

        patch_vary_headers(response, ("Accept-Encoding",))
        qualities = _parse_encoding_qualities(request.headers.get("Accept-Encoding", ""))
        identity_allowed = qualities.get("identity", qualities.get("*", 1.0)) > 0
        encoding = _preferred_encoding(qualities) if _can_compress(response) else None
        if encoding is None:
            return response if identity_allowed else _not_acceptable(response)

        body = response.content
        if identity_allowed and len(body) < _MIN_COMPRESSION_BYTES:
            return response
        if request.method == "HEAD":
            # The original length may differ from the negotiated GET representation.
            del response["Content-Length"]
            return response
        compressed_body = _COMPRESSORS[encoding](body)
        if identity_allowed and len(compressed_body) >= len(body):
            return response

        response.content = compressed_body
        response["Content-Length"] = str(len(compressed_body))
        response["Content-Encoding"] = encoding
        if (etag := response.get("ETag", "")).startswith('"'):
            response["ETag"] = "W/" + etag
        return response
