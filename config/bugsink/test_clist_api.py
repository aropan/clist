from datetime import timedelta
from urllib.parse import urlencode

from bsmain.models import AuthToken
from bugsink.test_utils import TransactionTestCase25251
from django.utils.timezone import now
from issues.factories import get_or_create_issue
from issues.models import Issue, TurningPoint
from projects.models import Project
from rest_framework.test import APIClient


class ConditionalResolveTest(TransactionTestCase25251):
    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.project = Project.objects.create(name="CLIST")
        self.issue, _ = get_or_create_issue(self.project)
        self.cutoff = now() - timedelta(days=60)
        Issue.objects.filter(pk=self.issue.pk).update(last_seen=self.cutoff - timedelta(days=1))
        query = urlencode({"project": self.project.pk, "cutoff": self.cutoff.isoformat()})
        self.url = f"/clist/issues/{self.issue.pk}/resolve-if-stale/?{query}"
        token = AuthToken.objects.create(
            issues_read=True, issues_triage=True, is_project_bound=True, project=self.project
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")

    def test_recurrence_after_listing_keeps_issue_open(self):
        listed = self.client.get("/api/canonical/0/issues/", {"project": self.project.pk}).json()["results"]
        assert [issue["id"] for issue in listed] == [str(self.issue.pk)]
        Issue.objects.filter(pk=self.issue.pk).update(last_seen=self.cutoff)
        response = self.client.post(self.url)
        assert response.status_code == 200
        assert response.json() == {"skipped": True}
        self.issue.refresh_from_db()
        assert not self.issue.is_resolved
        assert not TurningPoint.objects.filter(issue=self.issue).exists()

    def test_only_open_stale_issue_is_resolved_once(self):
        Issue.objects.filter(pk=self.issue.pk).update(is_muted=True)
        assert self.client.post(self.url).json() == {"skipped": True}
        Issue.objects.filter(pk=self.issue.pk).update(is_muted=False)
        resolved = self.client.post(self.url).json()
        assert resolved["is_resolved"]
        assert resolved["is_resolved_unconditionally"]
        assert self.client.post(self.url).json() == {"skipped": True}
        assert TurningPoint.objects.filter(issue=self.issue).count() == 1

    def test_requires_triage_permission(self):
        token = AuthToken.objects.create(issues_read=True, is_project_bound=True, project=self.project)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token.token}")
        assert self.client.post(self.url).status_code == 403
        self.issue.refresh_from_db()
        assert not self.issue.is_resolved
