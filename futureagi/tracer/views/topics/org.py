"""
The organization-wide Topics reads.

GET    /tracer/topics/org-overview/?start=…&end=…&compare=…&filters=…&part=…
                                                                         (E21)
GET    /tracer/topics/pricing/?project_id=…                            (E38)
POST   /tracer/topics/dashboard-widget/                                (E43)

E21 is the All projects page: every Observe project the caller can see in
its organization and workspace, with what Topics found in each, the topics
several projects share and the biggest movers. E38 is what Topics, Ask and
Reports cost in credits for a project, with its Topics cap. Both only read,
so Viewers may use them.

E43 adds a Topics view to the workspace's "Weekly AI review" dashboard
(``dashboard_widget``): a widget whose ``query_config`` names the view and
its scope (``source: "topics"``), which the dashboard draws with the Topics
read itself. It is a write, so a Viewer is refused.

Every view needs the Insights entitlement (Topics is part of Insights) and
answers 404 while Topics is off for the caller's organization.
"""

from datetime import UTC, datetime, timedelta

from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.topics_org import (
    TopicsDashboardWidgetRequestSerializer,
    TopicsDashboardWidgetResponseSerializer,
    TopicsOrgOverviewQuerySerializer,
    TopicsOrgOverviewResponseSerializer,
    TopicsPricingQuerySerializer,
    TopicsPricingResponseSerializer,
)
from tracer.services.topics import dashboard_widget, org_overview, scope
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.feed._permissions import get_accessible_project_ids
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    request_organization,
    scoped_project,
    scoped_projects,
)

# A dashboard shows a Topics view as a widget of its own (``source:
# "topics"``, drawn by the dashboard with the Topics read).
DASHBOARD_WIDGET_SUPPORTED = True
NO_WORKSPACE_MESSAGE = "Open a workspace to add this view to its dashboard."
READING_MODELS = ("fast", "balanced", "thorough")
_COUNTED_STATUSES = ("live", "paused_credits", "backfilling")


class TopicsOrgOverviewView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicsOrgOverviewQuerySerializer,
        responses={200: TopicsOrgOverviewResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """Every Observe project the caller can see, with what Topics found
        in each over the window, the topics several share and the topics
        that moved most."""
        data = request.validated_query_data
        accessible = set(get_accessible_project_ids(request))
        projects = list(
            scoped_projects(request)
            .filter(id__in=accessible, trace_type="observe")
            .order_by("name")
        )
        if not projects:
            return self._gm.success_response(org_overview.empty())
        filters = data["filters"]
        if filters:
            filters = scope.bound_filters(request, filters)
        try:
            result = org_overview.overview(
                projects,
                window=(data["start"], data["end"]),
                compare=data["compare"],
                filters=filters,
                part=data.get("part") or org_overview.ALL,
            )
        except scope.ScopeUnavailable as exc:
            return scope.unavailable_response(self._gm, exc)
        return self._gm.success_response(result)


def _topics_billing():
    try:
        from ee.agenthub.topics import billing
    except ImportError:
        return None
    return billing


def _ask_per_1k(organization=None) -> float | None:
    """Credits for 1,000 answers in Ask, or None where it isn't billed."""
    try:
        from tracer.services.instant_eval_run import (
            CreditCheckUnavailable,
            credits_per_answer,
            credits_per_answer_for_org,
        )
    except ImportError:
        return None
    try:
        rate = (
            credits_per_answer_for_org(organization)
            if organization is not None
            else credits_per_answer()
        )
    except CreditCheckUnavailable:
        return None
    return round(rate * 1000) if rate is not None else None


def _reports_per_1k(project) -> float | None:
    """Credits for 1,000 sessions in a report, at the default sample."""
    try:
        from ee.agenthub.insights import billing as insights_billing
    except ImportError:
        return None
    from tracer.views import insights as insight_views

    sample = insight_views.DEFAULT_SAMPLE
    sizing = insight_views._sizing("sessions", project)
    cost = insights_billing.run_cost(sample, **sizing)
    credits = insights_billing.credits(cost, project.organization_id)
    return round(credits * 1000 / sample) if credits > 0 else None


def pricing(organization, project) -> dict:
    """The E38 result. Every credit number is None where nothing is billed
    (self-hosted, OSS, or a build without the billing module)."""
    from tracer.models.topics import TopicConfig

    config = (
        TopicConfig._base_manager.filter(project_id=project.id, deleted=False)
        .order_by("-created_at")
        .first()
    )
    status_now = getattr(config, "status", None) or "off"
    result = {
        "billed": False,
        "per_1k": {
            "topics": dict.fromkeys(READING_MODELS),
            "ask": None,
            "reports": None,
        },
        "week_estimate": {"sessions": None, "credits": None},
        "cap": {
            "credits": getattr(config, "credit_cap", None),
            "used": None,
            "paused": status_now == "paused_credits",
        },
    }
    billing = _topics_billing()
    if billing is None or not billing.applies(organization):
        return result
    summary = billing.credits_summary(organization, project)
    sessions = None
    if status_now in _COUNTED_STATUSES:
        sessions = billing.model_reads(project, datetime.now(UTC) - timedelta(days=7))
    try:
        ask_price = _ask_per_1k(organization)
    except TypeError:
        # Existing integrations may replace the pre-org helper with a
        # zero-argument callable.
        ask_price = _ask_per_1k()
    result.update(
        {
            "billed": True,
            "per_1k": {
                "topics": {
                    model: billing.price_per_1k(model, organization.pk)
                    for model in READING_MODELS
                },
                "ask": ask_price,
                "reports": _reports_per_1k(project),
            },
            "week_estimate": {
                "sessions": sessions,
                "credits": summary.get("week_estimate"),
            },
            "cap": {
                "credits": summary.get("cap"),
                "used": summary.get("month_to_date"),
                "paused": bool(summary.get("paused")),
            },
        }
    )
    return result


class TopicsPricingView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicsPricingQuerySerializer,
        responses={200: TopicsPricingResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """What reading 1,000 sessions costs in Topics on each reading
        model, next to Ask and Reports, this week's estimate and the
        project's Topics cap. Nulls where nothing is billed."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        return self._gm.success_response(
            pricing(request_organization(request), project)
        )


class TopicsDashboardWidgetView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicsDashboardWidgetRequestSerializer,
        responses={
            200: TopicsDashboardWidgetResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Adds a Topics view to the workspace's Weekly AI review dashboard,
        made the first time: All projects, or a project's map or Explore
        view. Answers the dashboard and the widget added."""
        data = request.validated_data
        project = None
        project_id = data.get("project_id")
        if project_id is not None:
            project = scoped_project(request, project_id)
            if project is None:
                return self._gm.not_found("Project not found")
        elif data["view"] != "org_overview":
            return self._gm.bad_request("Pick the project this view belongs to.")
        workspace = (
            project.workspace
            if project is not None
            else getattr(request, "workspace", None)
        )
        if workspace is None:
            return self._gm.bad_request(NO_WORKSPACE_MESSAGE)
        added = dashboard_widget.add_view(
            workspace=workspace,
            user=request.user,
            view=data["view"],
            project=project,
            params=data.get("params") or {},
        )
        return self._gm.success_response(added)
