from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from time import monotonic, sleep
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission, User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from clist.models import Resource
from events.models import Event, JoinRequest, Participant, Team, TeamStatus
from events.views import _resolve_join_request, _skip_coach
from my_oauth.models import Service, Token
from ranking.models import Account
from true_coders.models import Coder, Organization


class EventViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.event = Event.objects.create(
            name="Event", slug="event", registration_deadline=timezone.now() + timedelta(days=1)
        )
        with patch.object(Resource, "update_icon"):
            cls.resource = Resource.objects.create(host="codeforces.com", url="https://codeforces.com/", enable=True)
        cls.user = User.objects.create_user("participant")
        cls.coder = Coder.objects.create(user=cls.user, username=cls.user.username)
        cls.url = reverse("events:event", args=[cls.event.slug])

    def test_result_requires_configured_name(self):
        standings_url = "https://example.org/standings/"
        self.event.standings_urls = [{"name": "Final", "url": standings_url}]
        self.event.save(update_fields=["standings_urls"])

        unknown = reverse("events:result", args=[self.event.slug, "missing"])
        assert self.client.get(unknown).status_code == 404

        final = reverse("events:result", args=[self.event.slug, "final"])
        self.assertRedirects(self.client.get(final), standings_url, fetch_redirect_response=False)

    def test_admin_fragments_require_team_permission(self):
        self.client.force_login(self.user)
        permission = Permission.objects.get(content_type__app_label="events", codename="change_team")
        for allowed in (False, True):
            if allowed:
                self.user.user_permissions.add(permission)
            for fragment in ("teams-admin", "participants-admin"):
                response = self.client.get(
                    self.url, {"querystring_key": fragment}, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
                )
                assert response.status_code == (200 if allowed else 403), fragment

    def submit(self, query, **fields):
        return self.client.post(self.url, {"query": query, **fields}, HTTP_REFERER=self.url)

    def registration(self):
        self.client.force_login(self.user)
        self.account = Account.objects.create(key="handle", resource=self.resource, rating=1800)
        Token.objects.create(service=Service.objects.create(name="provider"), coder=self.coder, email="new@example.org")
        return {
            "first-name": "New",
            "last-name": "Person",
            "email": "new@example.org",
            "first-name-native": "First",
            "last-name-native": "Last",
            "phone-number": "+442079460018",
            "tshirt-size": "2",
            "date-of-birth": "1998-06-02",
            "organization": "School",
            "country": "PL",
            "codeforces-handle": "handle",
        }

    def assert_registration_empty(self):
        self.user.refresh_from_db()
        self.coder.refresh_from_db()
        assert self.user.email == ""
        assert self.coder.organization_id is None
        assert not self.account.coders.filter(pk=self.coder.pk).exists()
        assert not Participant.objects.filter(event=self.event).exists()
        assert not Organization.objects.filter(name="School").exists()

    def test_registration_is_independent_of_profile_and_account_links(self):
        data = self.registration()
        self.user.first_name = "Existing"
        self.user.save(update_fields=["first_name"])
        self.coder.country = "DE"
        self.coder.auto_detect_country = True
        self.coder.save(update_fields=["country", "auto_detect_country"])
        owner = Coder.objects.create(username="owner")
        self.account.coders.add(owner)
        self.submit("join", **data)
        participant = Participant.objects.get(event=self.event, coder=self.coder)
        assert participant.country == "PL"
        assert participant.email == data["email"]
        team = Team.objects.create(event=self.event, name="Team", author=participant)
        team.participants.add(participant)
        self.submit("join", **{**data, "organization": "Other", "first-name": "Changed"})
        participant.refresh_from_db()
        self.user.refresh_from_db()
        self.coder.refresh_from_db()
        assert participant.team_id == team.pk
        assert participant.first_name == "New"
        assert participant.organization.name == "School"
        assert self.user.first_name == "Existing"
        assert self.user.email == ""
        assert self.coder.country == "DE"
        assert self.coder.auto_detect_country
        assert self.coder.organization_id is None
        assert list(self.account.coders.all()) == [owner]

    def test_invalid_registration_preserves_profile(self):
        data = self.registration()
        self.submit("join", **{**data, "email": "unlinked@example.org"})
        self.assert_registration_empty()

    def test_registration_rolls_back_organization_on_save_failure(self):
        data = self.registration()
        with patch.object(Participant, "save", side_effect=IntegrityError("test")):
            self.submit("join", **data)
        self.assert_registration_empty()

    def test_team_actions_require_event_participation_and_ownership(self):
        self.client.force_login(self.user)
        author = Participant.objects.create(event=self.event)
        applicant = Participant.objects.create(event=self.event)
        team = Team.objects.create(event=self.event, name="Team", author=author)
        team.participants.add(author)
        pending = JoinRequest.objects.create(team=team, participant=applicant)
        other_event = Event.objects.create(
            name="Other", slug="other", registration_deadline=self.event.registration_deadline
        )
        for action in ("register", "delete-team", "accept-team", "reject-team"):
            assert self.submit(action, team_id=team.pk, request_id=pending.pk).status_code == 403

        actor = Participant.objects.create(event=self.event, coder=self.coder)
        self.submit("reject-team", request_id=pending.pk)
        assert JoinRequest.objects.filter(pk=pending.pk).exists()

        # Even the team's author cannot manage it through a different event.
        team.event = other_event
        team.author = actor
        team.save()
        self.submit("delete-team", team_id=team.pk)
        self.submit("accept-team", request_id=pending.pk)
        assert Team.objects.filter(pk=team.pk).exists()
        assert JoinRequest.objects.filter(pk=pending.pk).exists()
        assert set(team.participants.all()) == {author}

    def test_dissolving_team_preserves_registrations(self):
        self.client.force_login(self.user)
        author = Participant.objects.create(event=self.event, coder=self.coder)
        coach = Participant.objects.create(event=self.event, is_coach=True)
        team = Team.objects.create(event=self.event, name="Team", author=author, coach=coach)
        team.participants.add(author)
        member = Participant.objects.create(event=self.event, team=team)
        self.submit("delete-team", team_id=team.pk)
        assert not Team.objects.filter(pk=team.pk).exists()
        assert set(Participant.objects.filter(event=self.event, team=None)) == {author, coach, member}

    def test_coach_withdrawal_preserves_other_participants_when_team_is_deleted(self):
        self.client.force_login(self.user)
        author = Participant.objects.create(event=self.event)
        coach = Participant.objects.create(event=self.event, coder=self.coder, is_coach=True)
        team = Team.objects.create(event=self.event, name="Team", author=author, coach=coach)
        member = Participant.objects.create(event=self.event, team=team)
        team.participants.add(author)

        self.submit("cancel-registration")
        assert not Participant.objects.filter(pk=coach.pk).exists()
        assert not Team.objects.filter(pk=team.pk).exists()
        assert set(Participant.objects.filter(event=self.event, team=None)) == {author, member}

    def test_coach_can_resolve_requests_and_register_the_team(self):
        self.client.force_login(self.user)
        coach = Participant.objects.create(event=self.event, coder=self.coder, is_coach=True)
        author = Participant.objects.create(event=self.event)
        team = Team.objects.create(event=self.event, name="Team", author=author, coach=coach)
        team.participants.add(author)
        member = Participant.objects.create(event=self.event)
        accepted = JoinRequest.objects.create(team=team, participant=member)
        rejected = JoinRequest.objects.create(team=team, participant=Participant.objects.create(event=self.event))

        self.submit("reject-team", request_id=rejected.pk)
        assert list(team.joinrequest_set.all()) == [accepted]
        assert list(team.participants.all()) == [author]
        self.submit("accept-team", request_id=accepted.pk)
        self.submit("register", team_id=team.pk)
        team.refresh_from_db()
        assert set(team.participants.all()) == {author, member}
        assert team.status == TeamStatus.PENDING

    def test_only_author_completes_coach_registration(self):
        data = self.registration()
        member = Participant.objects.create(event=self.event, coder=self.coder)
        owner_user = User.objects.create_user("author")
        owner = Coder.objects.create(user=owner_user, username=owner_user.username)
        author = Participant.objects.create(event=self.event, coder=owner)
        team = Team.objects.create(event=self.event, name="Team", author=author, status=TeamStatus.ADD_COACH)
        team.participants.add(author, member)
        self.submit("add-coach", **data)
        team.refresh_from_db()
        assert team.coach_id is None
        self.client.force_login(owner_user)
        self.submit("add-coach", **data)
        # This instance represents a skip-coach request that read the old status before registration.
        with pytest.raises(ValidationError, match="Not necessary skip coach"):
            _skip_coach(self.event, author, team)
        team.refresh_from_db()
        assert team.coach.is_coach
        assert team.status == TeamStatus.PENDING


class JoinRequestConcurrencyTest(TransactionTestCase):
    def check_competing_requests(self, reject):
        event = Event.objects.create(name="Event", slug="event", registration_deadline=timezone.now(), team_size=2)
        author = Participant.objects.create(event=event)
        member = Participant.objects.create(event=event)
        team = Team.objects.create(event=event, name="Team", author=author)
        team.participants.add(author)
        request_id = JoinRequest.objects.create(team=team, participant=member).pk
        other = member if reject else Participant.objects.create(event=event)
        competing_id = request_id if reject else JoinRequest.objects.create(team=team, participant=other).pk
        worker_pid = Queue()

        def accept():
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    worker_pid.put(cursor.fetchone()[0])
                _resolve_join_request(event, author, competing_id, accept=True)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                _resolve_join_request(event, author, request_id, accept=not reject)
                pending = pool.submit(accept)
                pid = worker_pid.get(timeout=5)
                # Commit the first decision once the competing one is waiting.
                deadline = monotonic() + 5
                while True:
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    assert monotonic() < deadline, "Acceptance did not wait for the first decision"
                    sleep(0.01)
            with pytest.raises(ValidationError, match="join request" if reject else "Too many team participants"):
                pending.result(timeout=5)
        other.refresh_from_db()
        assert other.team_id is None
        assert set(team.participants.all()) == ({author} if reject else {author, member})

    def test_acceptance_waits_for_pending_rejection(self):
        self.check_competing_requests(reject=True)

    def test_concurrent_acceptances_preserve_last_team_slot(self):
        self.check_competing_requests(reject=False)


class TeamCountryTest(TestCase):
    def setUp(self):
        self.event = Event.objects.create(name="Test event", slug="test-event", registration_deadline=timezone.now())
        self.author = Participant.objects.create(event=self.event, country=None)
        self.team = Team.objects.create(name="Test team", event=self.event, author=self.author)

    def test_empty_team_has_no_country(self):
        assert self.team.country == ""

    def test_missing_and_unknown_countries_are_ignored(self):
        for country in (None, "", "XX"):
            Participant.objects.create(event=self.event, team=self.team, country=country)
        assert self.team.country == ""

        participant = Participant.objects.create(event=self.event, team=self.team, country="BY")
        assert self.team.country == participant.country.name

    def test_most_common_known_country_is_selected(self):
        for country in (None, "BY", "PL", "BY", ""):
            participant = Participant.objects.create(event=self.event, team=self.team, country=country)
            if country == "BY":
                expected = participant.country.name
        assert self.team.country == expected
