import json
import re
import secrets
import string
from copy import deepcopy
from datetime import timedelta
from io import StringIO
from urllib.parse import quote

import requests
from django.conf import settings
from django.contrib import auth, messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.models import User
from django.core.management.commands import dumpdata
from django.db import transaction
from django.db.models import Count, Q
from django.forms.models import model_to_dict
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from flatten_dict import flatten
from guardian.decorators import permission_required_or_403

from clist.templatetags.extras import allowed_redirect
from my_oauth.models import Credential, Form, Service, Token
from my_oauth.utils import access_token_from_response, refresh_acccess_token
from true_coders.models import Coder
from utils.chart import make_chart

LAST_OAUTH_PROVIDER_COOKIE = "last_oauth_provider"


def generate_state(size=20, chars=string.ascii_uppercase + string.digits):
    return "".join(secrets.choice(chars) for _ in range(size))


def _clear_token_context(request):
    for field in (
        "token_url",
        "token_id_field",
        "token_timestamp_field",
        "token_code_args",
        "token_service_id",
        "state",
    ):
        request.session.pop(field, None)


def _token_context_error(request, service):
    if request.session.get("token_service_id", service.pk) != service.pk:
        return HttpResponseBadRequest("Unexpected OAuth service")
    if request.session.get("token_id_field") == "form_token_id":
        form = Form.objects.filter(pk=request.session.get("form_id"), service=service).first()
        if form is None or not form.is_open():
            return HttpResponseBadRequest("Form is not open")
    return None


def query(request, name):
    service = get_object_or_404(Service.active_objects, name=name)
    redirect_url = request.GET.get("next")
    if redirect_url:
        _clear_token_context(request)
        request.session["next"] = redirect_url
    if error := _token_context_error(request, service):
        return error

    args = model_to_dict(service)
    args["redirect_uri"] = settings.HTTPS_HOST_URL_ + reverse("auth:response", args=(name,))
    args["state"] = generate_state()
    if service.code_args:
        args.update(json.loads(service.code_args % args))
    if code_args := request.session.pop("token_code_args", None):
        args.update(json.loads(code_args % args))
    request.session["state"] = args["state"]
    url = re.sub(r"[\n\r]", "", service.code_uri % args)
    return redirect(url)


@login_required
@require_POST
def unlink(request, name):
    with transaction.atomic():
        coder = Coder.objects.select_for_update().get(user=request.user)
        if coder.token_set.filter(service__disable=False).exclude(service__name=name).exists():
            coder.token_set.filter(service__name=name).delete()
        else:
            messages.error(request, "Keep at least one enabled sign-in provider.")
    return allowed_redirect(reverse("coder:settings", kwargs={"tab": "social"}))


@login_required
@require_POST
def refresh(request, name):
    token = get_object_or_404(
        request.user.coder.token_set.select_related("service"),
        service__name=name,
        service__disable=False,
        service__refresh_token_uri__isnull=False,
    )
    _clear_token_context(request)
    access_token = refresh_acccess_token(token)
    request.session["token_url"] = reverse("coder:settings", kwargs={"tab": "social"})
    ret = process_access_token(request, token.service, access_token)
    if ret.status_code == 302:
        request.logger.success(f"{token.service.title} token refreshed")
    return ret


def process_data(request, service, access_token, data):
    if error := _token_context_error(request, service):
        return error
    if not Service.active_objects.filter(pk=service.pk).exists():
        return HttpResponseBadRequest("OAuth service is disabled")

    d = deepcopy(data)
    d.update(access_token)
    d = flatten(d, reducer="underscore")

    user_id = d.get(service.user_id_field, None)
    email = d.get(service.email_field, None)
    redirect_url = request.session.pop("token_url", None)
    if not user_id:
        raise Exception("User ID not found.")
    if service.email_field and not email and not redirect_url:
        raise Exception("Email not found.")

    token, _ = Token.objects.get_or_create(service=service, user_id=user_id)
    token.access_token = access_token
    token.data = data
    token.email = email
    token.update_expires_at(d.get("expires_in"))
    token.save()

    if redirect_url:
        request.session.pop("token_service_id", None)
        if token_id_field := request.session.pop("token_id_field", None):
            request.session[token_id_field] = token.id
        if token_timestamp_field := request.session.pop("token_timestamp_field", None):
            request.session[token_timestamp_field] = timezone.now().timestamp()
        return allowed_redirect(redirect_url)

    request.session["token_id"] = token.id
    return redirect("auth:signup")


def process_access_token(request, service, access_token):
    if error := _token_context_error(request, service):
        return error
    if not Service.active_objects.filter(pk=service.pk).exists():
        return HttpResponseBadRequest("OAuth service is disabled")
    if service.data_header:
        args = model_to_dict(service)
        args.update(access_token)
        headers = json.loads(service.data_header % args)
    else:
        headers = None

    data = {}
    for data_uri in service.data_uri.split():
        data_field = None
        url = data_uri % access_token
        if match := re.search(r"\[([^\]]+?)\]$", url):
            data_field = match.group(1)
            url = url[: match.start()]
        response = requests.get(url, headers=headers)

        if response.status_code != requests.codes.ok:
            raise Exception("Response status code not equal ok.")

        response = json.loads(response.text)
        response = response[data_field] if data_field else response
        while isinstance(response, list) or (isinstance(response, dict) and len(response) == 1):
            array = response if isinstance(response, list) else list(response.values())
            response = array[0]
            for d in array[1:]:
                if not isinstance(response, dict):
                    break
                if not isinstance(d, dict):
                    continue
                if d.get("primary") and not response.get("primary"):
                    response = d

        data.update(response)

    return process_data(request, service, access_token, data)


def response(request, name):
    service = get_object_or_404(Service.active_objects, name=name)
    if error := _token_context_error(request, service):
        return error
    state = request.session.get(service.state_field, None)
    try:
        if state is None:
            raise KeyError("Not found state")
        if state != request.GET.get("state"):
            states = request.GET.getlist("state")
            raise KeyError(f"State not equal. Received {state}, expected {request.GET.get('state')}, states {states}")
        del request.session["state"]
        args = model_to_dict(service)
        get_args = list(request.GET.items())
        args.update(dict(get_args))
        args["redirect_uri"] = settings.HTTPS_HOST_URL_ + reverse("auth:response", args=(name,))
        if "code" not in args:
            raise ValueError(f"Not found code. Received {get_args}")

        if service.token_post:
            post = json.loads(service.token_post % args)
            response = requests.post(service.token_uri, data=post)
        else:
            url = re.sub(r"[\n\r]", "", service.token_uri % args)
            response = requests.get(url)
        access_token = access_token_from_response(service, response)
        return process_access_token(request, service, access_token)
    except Exception as e:
        messages.error(request, "ERROR: {}".format(str(e).strip("'")))
        return signup(request)


def login(request):
    _clear_token_context(request)

    redirect_url = request.GET.get("next")
    if request.user.is_authenticated:
        return allowed_redirect(redirect_url)

    session_durations = settings.SESSION_DURATIONS_
    session_duration = request.POST.get("session_duration")
    if session_duration in session_durations:
        request.session.set_expiry(session_durations[session_duration]["value"])

    services = Service.active_objects.annotate(n_tokens=Count("token")).order_by("-n_tokens")
    if not services:
        action = request.POST.get("action")
        username = request.POST.get("username")
        password = request.POST.get("password")
        if action == "login":
            user = auth.authenticate(request, username=username, password=password)
            if user is None:
                return HttpResponseBadRequest("Authentication failed")
            auth.login(request, user)
            return allowed_redirect(redirect_url)

    if redirect_url:
        request.session["next"] = redirect_url
    service = request.POST.get("service")
    if service:
        return query(request, service)

    last_provider = request.COOKIES.get(LAST_OAUTH_PROVIDER_COOKIE)
    last_provider = next((service.name for service in services if service.name == last_provider), None)
    return render(
        request,
        "login.html",
        {
            "services": services,
            "session_durations": session_durations,
            "last_oauth_provider": last_provider,
        },
    )


USERNAME_EMPTY_ERROR = "Username can not be empty."
USERNAME_LONG_ERROR = "30 characters or fewer."
USERNAME_WRONG_ERROR = "Username may contain alphanumeric, _, @, +, . and - characters."
USERNAME_EXIST_ERROR = "User already exist."


def username_error(username):
    if not username:
        return USERNAME_EMPTY_ERROR
    if len(username) > 30:
        return USERNAME_LONG_ERROR
    if not re.match(r"^[\-A-Za-z0-9_@\+\.]{1,30}$", username):
        return USERNAME_WRONG_ERROR
    if User.objects.filter(username__iexact=username).exists():
        return USERNAME_EXIST_ERROR
    return False


def signup(request, action=None):
    context = {}
    token_id = request.session.pop("token_id", None)
    if token_id:
        try:
            token = Token.objects.select_related("service").get(id=token_id, service__disable=False)
        except Token.DoesNotExist:
            return signup(request)

        user = None
        if token.coder:
            user = token.coder.user
        elif request.user.is_authenticated:
            # Matching email addresses are only hints; linking requires an authenticated owner.
            token.coder = request.user.coder
            token.save()
            return signup(request)
        elif not token.email:
            request.logger.error("Token has no coder or email. Use another service and then connect this one.")
            return signup(request)

        if user and user.is_active:
            was_anonymous = request.user.is_anonymous
            user.backend = "django.contrib.auth.backends.ModelBackend"
            auth.login(request, user)
            response = signup(request)
            if was_anonymous:
                request.set_security_cookie(
                    response,
                    LAST_OAUTH_PROVIDER_COOKIE,
                    token.service.name,
                    max_age=timedelta(days=365),
                    path=reverse("auth:login"),
                    samesite="Lax",
                )
            return response

        request.session["token_id"] = token_id
        q_token = Q(email=token.email, email__isnull=False)

        if request.POST and "signup" in request.POST:
            username = request.POST.get("username", None)
            error = username_error(username)
            if error:
                context["error"] = error
                if error == USERNAME_EXIST_ERROR:
                    q_token = q_token | Q(coder__user__username__iexact=username)
            else:
                with transaction.atomic():
                    user = User.objects.create_user(username, token.email)
                    token.coder = Coder.objects.create(user=user)
                    token.save()
                return signup(request)

        tokens = Token.objects.filter(q_token).filter(~Q(id=token_id))
        context["tokens"] = tokens

        if tokens.count():
            if token.n_viewed_tokens >= settings.LIMIT_N_TOKENS_VIEW:
                now = timezone.now()
                if token.tokens_view_time is None:
                    token.tokens_view_time = now
                if token.tokens_view_time + timedelta(hours=settings.LIMIT_TOKENS_VIEW_WAIT_IN_HOURS) < now:
                    token.n_viewed_tokens = 0
                    token.tokens_view_time = None
                else:
                    context["limit_tokens_view"] = True
            token.n_viewed_tokens += 1
            token.save()

        context["token"] = token
    else:
        if request.user.is_authenticated:
            redirect_url = request.session.pop("next", reverse("clist:main"))
            return allowed_redirect(redirect_url)
        return redirect("auth:login")

    return render(request, "signup.html", context)


@require_POST
def logout(request):
    if request.user.is_authenticated:
        auth.logout(request)
    return redirect("/")


@permission_required("my_oauth.view_services_dump_data")
def services_dumpdata(request):
    out = StringIO()
    dumpdata.Command(stdout=out).run_from_argv(["manage.py", "dumpdata", "my_oauth.service", "--format", "json"])
    services = json.loads(out.getvalue())
    for service in services:
        service["fields"]["secret"] = None
        service["fields"]["app_id"] = None
    return HttpResponse(json.dumps(services), content_type="application/json")


def _form_window_error(form):
    return HttpResponseBadRequest("Form is closed" if form.is_closed() else "Form is not open yet")


def form(request, uuid):
    form = get_object_or_404(Form.objects.select_related("service"), pk=uuid)

    timestamp = request.session.get("form_token_timestamp", None)
    logout_delay = timedelta(minutes=settings.FORM_LOGOUT_DELAY_IN_MINUTES)
    if not timestamp or timezone.now().timestamp() - timestamp > logout_delay.total_seconds():
        request.session.pop("form_token_id", None)

    action = request.GET.get("action")
    if action:
        form_url = reverse("auth:form", args=(uuid,))
        if action == "logout":
            _clear_token_context(request)
            request.session.pop("form_token_id", None)
            return allowed_redirect(form_url)
        if not form.is_open():
            return _form_window_error(form)
        if action == "login":
            if form.service.disable:
                raise Http404
            _clear_token_context(request)
            request.session.pop("form_token_id", None)
            request.session["form_id"] = str(form.pk)
            request.session["token_service_id"] = form.service_id
            request.session["token_id_field"] = "form_token_id"
            request.session["token_timestamp_field"] = "form_token_timestamp"
            request.session["token_url"] = form_url
            request.session["token_code_args"] = form.service_code_args
            return redirect(reverse("auth:query", args=(form.service.name,)))
        if action == "register":
            if request.headers.get("X-Secret") != form.secret:
                return HttpResponseBadRequest("Unauthorized")
            actions = []
            registration_error = None
            with transaction.atomic():
                if form.grant_credentials:
                    login = request.GET.get("login")
                    credential = Credential.objects.select_for_update().filter(form=form, login=login).first()
                form.refresh_from_db(fields=["start_time", "end_time"])
                if not form.is_open():
                    return _form_window_error(form)
                if form.grant_credentials:
                    if not credential:
                        return HttpResponseBadRequest("Credential not found")
                    if credential.is_approved():
                        return HttpResponseBadRequest("Credential already approved")
                    credential.state = Credential.State.APPROVED
                    credential.save(update_fields=["state"])
                    actions.append({"name": "approve", "login": credential.login})
                if form.registration:
                    register_url = form.register_url.format(**request.GET.dict())
                    register_headers = json.loads(form.register_headers.format(**request.headers))
                    form.refresh_from_db(fields=["start_time", "end_time"])
                    if not form.is_open():
                        transaction.set_rollback(True)
                        return _form_window_error(form)
                    try:
                        response = requests.post(register_url, headers=register_headers, timeout=10)
                    except requests.RequestException as exc:
                        # Preserve approval after a remote attempt, which may already have taken effect.
                        registration_error = exc
                    else:
                        actions.append({"name": "register", "code": response.status_code, "text": response.text})
            if registration_error is not None:
                raise registration_error
            return JsonResponse({"actions": actions})
        return HttpResponseBadRequest("Unknown action")

    credential = None
    code = None
    error = None
    token = None
    token_id = request.session.get("form_token_id")
    if token_id and request.session.get("form_id") == str(form.pk) and form.is_open():
        token = Token.objects.filter(pk=token_id, service_id=form.service_id, service__disable=False).first()
    if token and form.grant_credentials:
        with transaction.atomic():
            # Serialize requests for the same identity before checking its existing assignment.
            token = Token.objects.select_for_update().get(pk=token.pk)
            credential = Credential.objects.filter(form=form, token=token).first()
            if not credential:
                credential = (
                    Credential.objects
                    .select_for_update(skip_locked=True)
                    .filter(form=form, token__isnull=True, state=Credential.State.UNASSIGNED)
                    .order_by("?")
                    .first()
                )
            service_active = Service.active_objects.filter(pk=token.service_id).exists()
            form.refresh_from_db(fields=["start_time", "end_time", "service"])
            if not service_active or token.service_id != form.service_id or not form.is_open():
                token = credential = None
            elif credential and credential.token_id is None:
                credential.token = token
                credential.state = Credential.State.ASSIGNED
                credential.save(update_fields=["token", "state"])
        if token and not credential:
            error = "No accounts are currently available. Please try again later."
    if token and not error:
        data = {k: quote(str(v)) for k, v in flatten(token.data, reducer="underscore").items()}
        if credential:
            data["credential_login"] = credential.login
        code = form.code.format(**data)

    return render(
        request,
        "form.html",
        {
            "form": form,
            "code": code,
            "token": token,
            "credential": credential,
            "error": error,
            "nofavicon": True,
            "nocounter": True,
        },
    )


@login_required
@permission_required_or_403("my_oauth.view_form_stats", (Form, "pk", "uuid"))
def form_stats(request, uuid):
    form = get_object_or_404(Form.objects, pk=uuid)
    credentials = Credential.objects.filter(form=form)
    credentials = credentials.annotate_choices("state", Credential.State)
    credentials_stats = credentials.values("state", "state_name").annotate(count=Count("id")).order_by("state")

    chart_credentials = credentials
    timing = request.get_filtered_value("timing", options=["current", "total"])
    if timing == "current" or (not timing and not form.is_closed()):
        if not form.start_time:
            request.logger.warning("Form has no start time, showing total statistics instead.")
        else:
            chart_credentials = credentials.filter(modified__gte=form.start_time)
    credentials_chart = make_chart(chart_credentials, "modified", groupby="state_name")

    return render(
        request,
        "form_stats.html",
        {
            "form": form,
            "credentials_stats": credentials_stats,
            "credentials_chart": credentials_chart,
            "nofavicon": True,
            "nocounter": True,
        },
    )
