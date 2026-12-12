from datetime import datetime, timedelta

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand
from django.core.validators import URLValidator
from django.utils import timezone
from django.utils.html import escape
from pytz import UTC
from traceback_with_variables import prints_exc

from clist.models import Contest, Resource
from legacy.api.google_calendar.acl import ensure_calendar_public
from legacy.api.google_calendar.common import service
from utils.attrdict import AttrDict

validate_contest_url = URLValidator(schemes=["http", "https"])
NUM_RETRIES = 3


def get_all_calendars():
    ret = []
    page_token = None
    while True:
        calendar_list = service.calendarList().list(pageToken=page_token).execute(num_retries=NUM_RETRIES)
        ret += calendar_list["items"]
        page_token = calendar_list.get("nextPageToken")
        if not page_token:
            break
    return ret


def get_all_events(**kwargs):
    ret = []
    page_token = None
    while True:
        events = service.events().list(pageToken=page_token, **kwargs).execute(num_retries=NUM_RETRIES)
        ret += events.get("items", [])
        page_token = events.get("nextPageToken")
        if not page_token:
            break
    return ret


def create_resource_calendar(resource, calendarId=None):
    body = {
        "summary": resource.host,
        "location": resource.url,
        "selected": True,
    }
    if calendarId:
        entry = service.calendars().update(calendarId=calendarId, body=body).execute(num_retries=NUM_RETRIES)
        if entry["id"] != resource.uid:
            raise Exception(
                "Different id calendar for {}, excepted '{}', found '{}'".format(resource, resource.uid, entry["id"])
            )
    else:
        entry = service.calendars().insert(body=body).execute(num_retries=NUM_RETRIES)
        resource.uid = entry["id"]
        resource.save(update_fields=["uid"])
        ensure_calendar_public(service, resource.uid)


def contest_event_link(url):
    if not url or "\\" in url:
        return ""
    try:
        validate_contest_url(url)
    except ValidationError:
        return ""
    return f"Link: {escape(url)}\n"


def create_contest_event(calendarId, contest, eventId=None):
    body = {
        "summary": contest.title,
        "start": {"dateTime": contest.start_time.isoformat()},
        "end": {"dateTime": contest.end_time.isoformat()},
        "description": f"{contest_event_link(contest.url)}Updated: {contest.modified:%Y-%m-%dT%H:%M:%S.%fZ}\n",
        "visibility": "public",
        "status": "confirmed",
        "transparency": "transparent",
        "attendees": [{"email": "clist.x10.mx@gmail.com", "responseStatus": "accepted"}],
    }
    if eventId:
        entry = (
            service.events().update(calendarId=calendarId, eventId=eventId, body=body).execute(num_retries=NUM_RETRIES)
        )
        if entry["id"] != contest.uid:
            raise Exception(
                "Different id event for {}, excepted '{}', found '{}'".format(contest, contest.uid, entry["id"])
            )
    else:
        entry = service.events().insert(calendarId=calendarId, body=body).execute(num_retries=NUM_RETRIES)
        contest.uid = entry["id"]
        contest.save()
    return entry


def get_time_with_tz(time, tz=UTC):
    return timezone.make_aware(datetime.strptime(time, "%Y-%m-%dT%H:%M:%S.%fZ"), tz)


class Command(BaseCommand):
    help = "Update google calendars"

    def add_arguments(self, parser):
        parser.add_argument("-r", "--resources", metavar="HOST", nargs="*", help="host name for update")
        parser.add_argument("-d", "--days", type=int, default=8, help="number of days to update")
        parser.add_argument(
            "--clean-old-links",
            action="store_true",
            help="remove unsupported links from previously published contest descriptions",
        )

    def clean_old_links(self, resources):
        for resource in resources:
            if not resource.uid:
                continue
            events = get_all_events(calendarId=resource.uid, fields="nextPageToken,items(id,etag,description)")
            cleaned = 0
            for event in events:
                description = event.get("description") or ""
                link, separator, updated = description.rpartition("\nUpdated: ")
                if not separator or not link.startswith("Link: ") or contest_event_link(link.removeprefix("Link: ")):
                    continue
                try:
                    get_time_with_tz(updated.removesuffix("\n"))
                except ValueError:
                    continue
                request = service.events().patch(
                    calendarId=resource.uid,
                    eventId=event["id"],
                    body={"description": f"Updated: {updated}"},
                    sendUpdates="none",
                )
                request.headers["If-Match"] = event["etag"]
                request.execute(num_retries=NUM_RETRIES)
                cleaned += 1
            self.stdout.write(f"Cleaned {cleaned} event description(s) for {resource.host}")

    @prints_exc
    def handle(self, *args, **options):
        args = AttrDict(options)

        resources = Resource.get(args.resources) if args.resources else Resource.objects.all()
        if options.get("clean_old_links"):
            self.clean_old_links(resources)
            return

        now = timezone.now()
        print(now)
        print()
        current = now - timedelta(days=args.days)

        calendars = {entry["id"]: entry for entry in get_all_calendars()}

        print(f"Calendars ({len(calendars)}):")
        for c in sorted(calendars.values(), key=lambda c: c["summary"]):
            print("    {summary}, {id}".format(**c))

        resources_uids = set()
        for r in resources:
            if r.uid:
                if r.uid not in calendars:
                    raise Exception(f"Calendar with id='{r.uid}' not found, resource {r.host}")
                if calendars[r.uid]["summary"] != r.host:
                    print(f"!   {r}")
                    create_resource_calendar(r, r.uid)
            else:
                print(f"+   {r}")
                create_resource_calendar(r)
            resources_uids.add(r.uid)

        if not args.resources:
            for uid, cal in calendars.items():
                if cal["summary"] == "CLIST":
                    continue
                if uid not in resources_uids:
                    print(f"-   {cal['summary']}")
                    service.calendarList().delete(calendarId=uid).execute(num_retries=NUM_RETRIES)

        for r in resources:
            events = {entry["id"]: entry for entry in get_all_events(calendarId=r.uid, timeMin=current.isoformat())}
            contests = Contest.visible.filter(resource=r, end_time__gt=current)

            print(f"{r} <{len(events):d} event(s), {len(contests):d} contest(s)>:")
            for c in contests:
                if not c.uid or c.uid not in events:
                    create_contest_event(r.uid, c)
                    print(f"+   {c}")
                else:
                    entry = events[c.uid]
                    stale_link = (entry.get("description") or "").startswith("Link: ") and not contest_event_link(c.url)
                    if stale_link or get_time_with_tz(entry["updated"]) < c.modified - timedelta(minutes=1):
                        entry = create_contest_event(r.uid, c, c.uid)
                        updated = get_time_with_tz(entry["updated"])
                        if c.modified - updated > timedelta(minutes=1):
                            print(f"!   {c}")

            for e in list(events.values()):
                if not Contest.visible.filter(resource=r, uid=e["id"]):
                    print("-   {}".format(e.get("summary") or e["id"]))
                    service.events().delete(calendarId=r.uid, eventId=e["id"]).execute(num_retries=NUM_RETRIES)
