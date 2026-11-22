from datetime import datetime

from bugsink.api_capabilities import lookup, token_guard
from bugsink.decorators import login_exempt
from django.urls import path
from issues.api_views import IssueViewSet
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response


class InactiveIssueViewSet(IssueViewSet):
    @token_guard("issues:triage", guarding_issue=lookup(url="pk"))
    def resolve_if_stale(self, request, issue, pk=None):
        try:
            cutoff = datetime.fromisoformat(request.query_params.get("cutoff", ""))
        except ValueError:
            raise ValidationError({"cutoff": "Expected an ISO 8601 timestamp with timezone."}) from None
        if cutoff.utcoffset() is None:
            raise ValidationError({"cutoff": "Expected an ISO 8601 timestamp with timezone."})

        # IssueViewSet runs the lookup and action under the same write lock as event ingestion.
        if (
            issue.project.slug != "clist"
            or str(issue.project_id) != request.query_params.get("project")
            or issue.is_resolved
            or issue.is_muted
            or issue.last_seen >= cutoff
        ):
            return Response({"skipped": True})
        return self._apply_issue_action(issue, "resolve")


urlpatterns = [
    path(
        "clist/issues/<str:pk>/resolve-if-stale/",
        login_exempt(InactiveIssueViewSet.as_view({"post": "resolve_if_stale"})),
    ),
]
