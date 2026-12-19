from collections import Counter

import humanfriendly
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.db import DatabaseError, transaction
from django.db.models import Prefetch, Q
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotFound
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.template.loader import get_template
from django.utils.timezone import now, timedelta
from django.views.decorators.cache import cache_page
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.csp import csp_override
from django_countries import countries
from el_pagination.decorators import page_templates

import true_coders.views
from clist.models import Resource
from clist.views import get_timeformat, get_timezone
from events.models import Event, JoinRequest, Participant, Team, TeamStatus, TshirtSize
from ranking.models import Account
from true_coders.models import Coder, Organization
from utils.regex import get_iregex_filter


def events(request):
    context = {
        "events": Event.objects.order_by("-created"),
    }
    return render(request, "events.html", context)


@transaction.atomic
def _register_participant(request, event, coder, team, *, is_coach):
    coder = Coder.objects.select_for_update().get(pk=coder.pk)
    if not is_coach and Participant.objects.filter(coder=coder, event=event).exists():
        messages.info(request, "You have already joined the event")
        return
    if is_coach:
        team = (
            Team._base_manager
            .select_for_update(of=("self",))
            .filter(pk=team.pk, event=event, status=TeamStatus.ADD_COACH, author__coder=coder, author__event=event)
            .first()
            if team
            else None
        )
        if team is None:
            raise ValidationError("First you need to create a team")

    participant_fields = [
        "first_name",
        "last_name",
        "email",
        "first_name_native",
        "last_name_native",
        "middle_name_native",
        "phone_number",
        "tshirt_size",
    ]
    extra_fields = []
    if not is_coach:
        participant_fields.extend(["date_of_birth", "country", "organization"])
        extra_fields = [field["name"] for field in event.fields_info.get("addition_fields", [])]
    disabled = set(event.fields_info.get("disabled_fields", []))
    participant = Participant(event=event, coder=None if is_coach else coder, is_coach=is_coach)
    organization_name = None
    for attr in participant_fields:
        name = attr.replace("_", "-")
        if name in disabled:
            continue
        value = request.POST.get(name, "").strip()
        if not value and attr != "middle_name_native":
            raise ValidationError("You must specify all the information")
        if attr == "organization":
            organization_name = Organization._meta.get_field("name").clean(value, None)
        else:
            if attr == "tshirt_size":
                if value not in {str(size) for size in TshirtSize.labels}:
                    raise ValidationError("Invalid T-shirt size")
                value = int(value)
            setattr(participant, attr, value)
    participant.clean_fields(exclude={"event", "coder", "team", "organization"})
    if not is_coach and "email" not in disabled and not coder.token_set.filter(email=participant.email).exists():
        raise ValidationError("Invalid email. Check that the account with this email is connected")
    for field in extra_fields:
        if field in disabled:
            continue
        value = request.POST.get(field, "").strip()
        if not value:
            raise ValidationError("You must specify all the information")
        participant.addition_fields[field] = value

    if organization_name:
        participant.organization, _ = Organization.objects.get_or_create(
            name=organization_name, defaults={"name_ru": organization_name, "author": coder}
        )
    participant.save()
    if is_coach:
        team.coach = participant
        team.status = TeamStatus.PENDING
        team.save(update_fields=["coach", "status"])


def _skip_coach(event, actor, team):
    if not team or team.author != actor:
        raise ValidationError("First you need to create a team")
    # Only advance the current pending transition; a concurrent registration may have completed it.
    if not Team._base_manager.filter(pk=team.pk, event=event, author=actor, status=TeamStatus.ADD_COACH).update(
        status=TeamStatus.PENDING, modified=now()
    ):
        raise ValidationError("Not necessary skip coach")


@transaction.atomic
def _resolve_join_request(event, actor, request_id, *, accept):
    team = (
        Team._base_manager
        .select_for_update(of=("self",))
        .filter(Q(author=actor) | Q(coach=actor), event=event, joinrequest__pk=request_id)
        .first()
    )
    pending = (
        JoinRequest.objects
        .select_related("participant")
        .select_for_update(of=("self",))
        .filter(pk=request_id, team=team, participant__event=event)
        .first()
    )
    if not pending:
        raise ValidationError("First you need to create a join request")
    if accept:
        applicant = pending.participant
        if applicant.is_coach:
            if team.coach_id:
                raise ValidationError("Team already has coach")
            team.coach = applicant
            team.save(update_fields=["coach"])
        elif team.participants.count() >= event.team_size:
            raise ValidationError("Too many team participants")
        else:
            team.participants.add(applicant)
    pending.delete()


@page_templates((
    ("team-participants.html", "teams"),
    ("participants.html", "participants"),
    ("team-participants-admin.html", "teams-admin"),
    ("participants-admin.html", "participants-admin"),
))
def event(request, slug, tab=None, template="event.html", extra_context=None):
    admin_view = tab == "admin" or template in {"team-participants-admin.html", "participants-admin.html"}
    if admin_view and not request.user.has_perm("events.change_team"):
        return HttpResponseForbidden()
    event = get_object_or_404(Event, slug=slug)
    if tab is not None and tab not in ["information", "registration", "teams", "participants", "admin"]:
        return HttpResponseNotFound()
    user = request.user
    coder = getattr(user, "coder", None)
    participant = event.participant_set.filter(coder=coder, coder__isnull=False).first()
    if participant:
        join_requests = participant.joinrequest_set.all()
        team = (
            event.team_set
            .filter(participants__pk=participant.pk)
            .prefetch_related("joinrequest_set", "participants")
            .first()
        )
    else:
        join_requests = None
        team = None
    has_join_requests = join_requests is not None and join_requests.exists()

    end_registration = event.registration_deadline < now()
    registration_timeleft = event.registration_deadline - now()
    if coder and coder.settings.get("unlimited_deadline"):
        registration_timeleft = timedelta(minutes=42)
        end_registration = False

    query = request.POST.get("query")
    if query is not None and not end_registration and coder:
        if not request.META.get("HTTP_REFERER"):
            return redirect(resolve_url("events:event-tab", slug=event.slug, tab="registration"))
        if query in {"delete-team", "register", "accept-team", "reject-team"} and participant is None:
            return HttpResponseForbidden()
        if query == "skip-coach":
            try:
                _skip_coach(event, participant, team)
            except ValidationError as error:
                messages.error(request, error.message)
        elif query in {"join", "add-coach"}:
            try:
                _register_participant(request, event, coder, team, is_coach=query == "add-coach")
            except ValidationError as error:
                messages.error(request, "; ".join(error.messages))
            except DatabaseError:
                messages.error(request, "Could not save registration. Please try again.")
        elif query == "create-team":
            team_name = request.POST.get("team")
            team_name_limit = event.limits.get("team_name_length")
            if not team_name:
                messages.error(request, "You must specify team name")
            elif team_name_limit and len(team_name) > team_name_limit:
                messages.error(request, f"The team name is too long (limit is {team_name_limit})")
            elif participant and participant.is_coach:
                team = Team.objects.create(event=event, name=team_name, author=participant)
                team.coach = participant
                team.save()
            elif team or has_join_requests:
                messages.error(request, "You have already committed an action")
            else:
                team = Team.objects.create(event=event, name=team_name, author=participant)
                team.participants.add(participant)
                team.save()
        elif query == "join-team":
            JoinRequest.objects.delete_expired(event)
            is_coach = participant and participant.is_coach
            if not is_coach and (team or has_join_requests):
                messages.error(request, "You have already committed an action")
            else:
                team_id = int(request.POST.get("team"))
                team = Team.objects.get(pk=team_id, event=event, status=TeamStatus.NEW)
                if not JoinRequest.objects.filter(team=team, participant=participant).exists():
                    JoinRequest.objects.create(team=team, participant=participant)
        elif query == "cancel-request":
            if not has_join_requests:
                messages.error(request, "Join request not found")
            else:
                join_request_id = request.POST.get("request_id")
                JoinRequest.objects.filter(pk=join_request_id, participant=participant).delete()
        elif query in {"accept-team", "reject-team"}:
            try:
                _resolve_join_request(event, participant, request.POST.get("request_id"), accept=query == "accept-team")
            except ValidationError as error:
                messages.error(request, error.message)
        elif query in ["register", "delete-team"]:
            with transaction.atomic():
                team = (
                    Team._base_manager
                    .select_for_update()
                    .filter(Q(author=participant) | Q(coach=participant), pk=request.POST.get("team_id"), event=event)
                    .first()
                )
                if not team:
                    messages.error(request, "First you need to create a team")
                elif team.status != TeamStatus.NEW:
                    messages.error(request, "Team already registered")
                elif query == "delete-team":
                    team.delete()
                elif not 0 < team.participants.count() <= event.team_size:
                    messages.error(request, "Team should be consists of one to three participants")
                else:
                    team.status = TeamStatus.PENDING if team.coach_id else TeamStatus.ADD_COACH
                    team.save()
        elif query == "cancel-registration":
            if has_join_requests:
                request.logger.error("Cancel join requests before cancel registration")
            elif team:
                request.logger.error("Remove team before cancel registration")
            elif not participant:
                request.logger.error("Register before cancel registration")
            else:
                participant.delete()
        elif query == "looking-for":
            if has_join_requests:
                request.logger.error("Cancel join requests")
            elif team:
                request.logger.error("Remove team before")
            elif not participant:
                request.logger.error("Register before")
            else:
                participant.looking_for = not participant.looking_for
                participant.save()
        else:
            request.logger.error(f'Unknown query "{query}"')

        return redirect(resolve_url("events:event-tab", slug=event.slug, tab="registration"))

    teams = Team.objects.filter(event=event).order_by("-modified")
    teams = teams.prefetch_related(
        "participants__coder__user",
        "participants__organization",
    )
    teams = teams.select_related(
        "author__coder__user",
        "author__organization",
        "coach__coder__user",
        "coach__organization",
    )
    codeforces_resource = Resource.objects.get(host="codeforces.com")
    teams = teams.prefetch_related(
        Prefetch(
            "participants__coder__account_set",
            queryset=Account.objects.filter(resource=codeforces_resource),
        ),
        "participants__coder__account_set__resource",
    )

    approved_statuses = {k for k, v in TeamStatus.descriptions.items() if v in ["approved", "disqualified"]}
    team_search = request.GET.get("team_search")
    if team_search:
        team_search_filter = get_iregex_filter(
            team_search,
            "name",
            "participants__first_name",
            "participants__last_name",
            "participants__organization__name",
            "participants__organization__abbreviation",
            "coach__first_name",
            "coach__last_name",
            "coach__organization__name",
            "coach__organization__abbreviation",
        )
        teams = teams.filter(team_search_filter)
    team_participants = teams.filter(status__in=approved_statuses)

    participants = Participant.objects.filter(
        event=event,
        is_coach=False,
    ).filter(
        Q(team=None) | Q(team__status=TeamStatus.NEW),
    )
    participant_search = request.GET.get("participant_search")
    if participant_search:
        participant_search_filter = get_iregex_filter(
            participant_search,
            "first_name",
            "last_name",
            "organization__name",
            "organization__abbreviation",
            "team__name",
        )
        participants = participants.filter(participant_search_filter)
    qs = Participant.objects.filter(team__isnull=False).order_by("-created")
    qs = qs.prefetch_related("team__participants").select_related("team__author")
    participants = participants.prefetch_related(Prefetch("coder__participant_set", queryset=qs)).order_by("-modified")

    status = request.GET.get("status")
    if status is not None:
        teams = teams.filter(status=status)

    context = {
        "slug": slug,
        "event": event,
        "tab": tab,
        "svg_r": 5,
        "coder": coder,
        "participant": participant,
        "team_participants": team_participants,
        "participants": participants,
        "team": team,
        "join_requests": join_requests,
        "team_status": TeamStatus,
        "tshirt_size": TshirtSize,
        "teams": teams,
        "timezone": get_timezone(request),
        "timeformat": get_timeformat(request),
        "defaults": {
            "country": {"code": "BY", "name": dict(countries)["BY"]},
        },
        "registration": {
            "over": end_registration,
            "timeleft": humanfriendly.format_timespan(registration_timeleft),
        },
        "codeforces_resource": codeforces_resource,
    }

    if extra_context is not None:
        context.update(extra_context)

    return render(request, template, context)


def result(request, slug, name):
    event = get_object_or_404(Event, slug=slug)
    standings_urls = {s["name"].lower(): s["url"] for s in event.standings_urls}
    url = standings_urls.get(name)
    if url is None:
        return HttpResponseNotFound()
    if url.startswith("http"):
        return redirect(url)
    template = get_template(url)
    html = template.render()
    return HttpResponse(html)


@permission_required("events.change_team")
def team_admin_view(request, slug, team_id):
    event = get_object_or_404(Event, slug=slug)

    teams = Team.objects
    teams = teams.prefetch_related(
        "participants__coder__user",
        "participants__organization",
    )
    teams = teams.select_related(
        "author__coder__user",
        "author__organization",
        "coach__coder__user",
        "coach__organization",
    )
    codeforces_resource = Resource.objects.get(host="codeforces.com")
    teams = teams.prefetch_related(
        Prefetch(
            "participants__coder__account_set",
            queryset=Account.objects.filter(resource=codeforces_resource),
        ),
        "participants__coder__account_set__resource",
    )

    team = get_object_or_404(teams, pk=team_id, event=event)

    if "action" in request.POST:
        action = request.POST.get("action")
        if action == "change":
            status = request.POST.get("status")
            team_name = request.POST.get("name")
            team.name = team_name
            team.status = int(status)
            team.save()
        elif action == "email":
            subject = request.POST["subject"]
            message = request.POST["message"]
            emails = list(map(str.strip, request.POST["emails"].split(",")))
            with event.email_backend() as connection:
                email = EmailMessage(
                    subject,
                    message,
                    from_email=event.email_conf["from_email"],
                    to=emails,
                )
                connection.send_messages([email])
        return redirect("events:team-details", slug=slug, team_id=team_id)

    return render(
        request,
        "team-admin-view.html",
        {
            "slug": slug,
            "team": team,
            "event": event,
            "team_status": TeamStatus,
            "tshirt_size": TshirtSize,
            "svg_r": 5,
            "codeforces_resource": codeforces_resource,
        },
    )


@cache_page(1 if settings.DEBUG else 30 * 60)
@xframe_options_exempt
@csp_override({})
def frame(request, slug, status):
    event = get_object_or_404(Event, slug=slug)
    statuses = []
    if status == TeamStatus.labels[TeamStatus.SCHOOL_FINAL]:
        statuses.append(TeamStatus.SCHOOL_FINAL)
    elif status == TeamStatus.labels[TeamStatus.FINAL]:
        statuses.append(TeamStatus.INVITED)
        statuses.append(TeamStatus.FINAL)
    else:
        for s in (
            TeamStatus.INVITED,
            TeamStatus.FINAL,
            TeamStatus.SCHOOL_FINAL,
            TeamStatus.BSU_SEMIFINAL,
            TeamStatus.SCHOOL_SEMIFINAL,
            TeamStatus.SEMIFINAL,
            TeamStatus.QUARTERFINAL,
            TeamStatus.QUALIFICATION,
            TeamStatus.EDITING,
            TeamStatus.DISQUALIFIED,
        ):
            statuses.append(s)
            if TeamStatus.labels[s] == status:
                break

    codeforces_resource = Resource.objects.get(host="codeforces.com")

    teams = Team.objects.filter(event=event, status__in=statuses).order_by("-created")
    teams = teams.prefetch_related(
        "participants__coder__user",
        "participants__organization",
        Prefetch(
            "participants__coder__account_set",
            queryset=Account.objects.filter(resource=codeforces_resource),
        ),
        "participants__coder__account_set__resource",
    )
    teams = teams.select_related(
        "author__coder__user",
        "author__organization",
        "coach__coder__user",
        "coach__organization",
    )
    countries = Counter(t.country for t in teams)

    base_css_path = staticfiles_storage.path("css/base.css")
    with open(base_css_path) as fo:
        base_css = fo.read()

    return render(
        request,
        "frame-team.html",
        {
            "teams": teams,
            "countries": countries.most_common(),
            "team_status": TeamStatus,
            "base_css": base_css,
            "codeforces_resource": codeforces_resource,
        },
    )


@login_required
def change(request, slug):
    return true_coders.views.change(request)


@login_required
def search(request, slug):
    event = get_object_or_404(Event, slug=slug)
    return true_coders.views.search(request, event=event)
