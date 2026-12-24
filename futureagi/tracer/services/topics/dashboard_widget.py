"""A Topics view added to a dashboard (E43, "+ Add to dashboard").

The view lands on the workspace's "Weekly AI review" dashboard, made the
first time one is added. Its widget stores which Topics view it shows and
its scope in ``query_config`` (``source: "topics"``), the way a saved SQL
query's widget stores ``source: "sql"``: the dashboard draws it with the
Topics read itself, over the last 7 days to the hour, so the numbers are the
same as on the Topics page. Nothing is copied into the dashboard.
"""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max

from tracer.models.dashboard import Dashboard, DashboardWidget

DASHBOARD_NAME = "Weekly AI review"
DASHBOARD_DESCRIPTION = "Topics views added from Insights."
SOURCE = "topics"
CHART_TYPE = "topics"
# The widget's size on the dashboard's 12-column grid.
WIDTH = 12
HEIGHT = 5
MAP_TITLE = "What do the clusters look like?"
EXPLORE_TITLES = {
    "moved": "What moved this week",
    "fixfirst": "Fix first",
    "hurt": "Who is hit hardest",
    "trends": "Trends",
    "silent": "Failing quietly",
    "evals": "Did your evals notice?",
    "spend": "Where the spend goes",
}


def widget_name(view: str, project=None, topic_name: str | None = None) -> str:
    """The widget's title: the view's name, with its project's, and its
    topic's when it was added from a topic page ("support-agent · Refund
    status · What moved this week")."""
    if view == "org_overview":
        return "All projects this week"
    if view == "map":
        # The title of the Explore card it was added from, as its toast
        # names it.
        name = MAP_TITLE
    else:
        name = EXPLORE_TITLES.get(view.split(":", 1)[-1], "Topics")
    if topic_name:
        name = f"{topic_name} · {name}"
    return f"{project.name} · {name}" if project is not None else name


def _topic_name(project, params: dict) -> str | None:
    """The name of the project's topic a view was added from, if any."""
    from tracer.models.topics import Topic

    topic_id = params.get("topic_id")
    if project is None or not topic_id:
        return None
    try:
        topic = Topic.objects.filter(project=project, id=topic_id).first()
    except (ValueError, TypeError, ValidationError):
        return None
    name = str(getattr(topic, "name", "") or "").strip()
    return name or None


def add_view(*, workspace, user, view: str, project=None, params=None) -> dict:
    """Adds ``view`` (of ``project``, or of every project for All projects)
    to the workspace's Weekly AI review dashboard, after its other widgets;
    the dashboard is made when the workspace has none. Returns its ids, name
    and address."""
    params = dict(params or {})
    with transaction.atomic():
        dashboard = (
            Dashboard.no_workspace_objects.select_for_update()
            .filter(workspace=workspace, name=DASHBOARD_NAME)
            .order_by("created_at")
            .first()
        )
        if dashboard is None:
            dashboard = Dashboard.objects.create(
                workspace=workspace,
                name=DASHBOARD_NAME,
                description=DASHBOARD_DESCRIPTION,
                created_by=user,
                updated_by=user,
            )
        last = DashboardWidget.objects.filter(dashboard=dashboard).aggregate(
            last=Max("position")
        )["last"]
        widget = DashboardWidget.objects.create(
            dashboard=dashboard,
            name=widget_name(view, project, _topic_name(project, params)),
            position=(last + 1) if last is not None else 0,
            width=WIDTH,
            height=HEIGHT,
            query_config={
                "source": SOURCE,
                "view": view,
                "project_id": str(project.id) if project is not None else None,
                "params": params,
            },
            chart_config={"chart_type": CHART_TYPE},
            created_by=user,
        )
    return {
        "dashboard_id": dashboard.id,
        "widget_id": widget.id,
        "dashboard_name": dashboard.name,
        "url": f"/dashboard/dashboards/{dashboard.id}",
    }
