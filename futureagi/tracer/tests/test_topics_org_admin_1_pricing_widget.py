"""What Topics costs (GET /tracer/topics/pricing/, E38) and adding a Topics
view to a dashboard (POST /tracer/topics/dashboard-widget/, E43).

Pricing reads only, so Viewers may use it; where nothing is billed every
credit number is null. E43 adds the view to the workspace's Weekly AI
review dashboard as a Topics widget, after the usual checks: a Viewer is
refused the write, a project outside the caller's scope is not found, and
a view that isn't one is a bad request.
"""

from __future__ import annotations

import sys
import types

import pytest
from django.core.cache import cache
from django.urls import include, path
from rest_framework import status

from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.serializers.topics_org import TopicsPricingResponseSerializer
from tracer.tests._topics import elsewhere, live, switch_on, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import org as org_views
from tracer.views.topics.org import TopicsDashboardWidgetView, TopicsPricingView

urlpatterns = [
    path("tracer/topics/pricing/", TopicsPricingView.as_view(), name="topics-pricing"),
    path(
        "tracer/topics/dashboard-widget/",
        TopicsDashboardWidgetView.as_view(),
        name="topics-dashboard-widget",
    ),
    path("", include("tfc.urls")),
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

PRICING = "/tracer/topics/pricing/"
WIDGET = "/tracer/topics/dashboard-widget/"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights")
    cache.clear()
    yield settings
    cache.clear()


@pytest.fixture
def billed(monkeypatch):
    """A Topics billing module that bills, with fixed prices."""
    module = types.ModuleType("ee.agenthub.topics.billing")
    prices = {"fast": 2.0, "balanced": 6.0, "thorough": 12.0}
    module.applies = lambda organization: True
    module.price_per_1k = lambda model, org_id: prices[model]
    module.model_reads = lambda project, since: 43000
    module.credits_summary = lambda organization, project: {
        "per_1k_sessions": 2.0,
        "month_to_date": 12.4,
        "week_estimate": 86,
        "cap": 500.0,
        "used": 12.4,
        "paused": True,
        "billed": True,
    }
    monkeypatch.setattr(org_views, "_topics_billing", lambda: module)
    monkeypatch.setattr(org_views, "_ask_per_1k", lambda organization: 59)
    monkeypatch.setattr(org_views, "_reports_per_1k", lambda project: 1000)
    return module


# ─── E38 ─────────────────────────────────────────────────────────────────────
def test_nothing_is_priced_where_nothing_is_billed(
    auth_client, observe_project, monkeypatch
):
    module = types.ModuleType("ee.agenthub.topics.billing")
    module.applies = lambda organization: False
    monkeypatch.setattr(org_views, "_topics_billing", lambda: module)
    live(observe_project, credit_cap=200.0)

    response = auth_client.get(PRICING, {"project_id": str(observe_project.id)})

    assert response.status_code == status.HTTP_200_OK, response.content
    assert TopicsPricingResponseSerializer(data=response.json()).is_valid()
    assert response.json()["result"] == {
        "billed": False,
        "per_1k": {
            "topics": {"fast": None, "balanced": None, "thorough": None},
            "ask": None,
            "reports": None,
        },
        "week_estimate": {"sessions": None, "credits": None},
        "cap": {"credits": 200.0, "used": None, "paused": False},
    }


def test_nothing_is_priced_without_the_billing_module(
    auth_client, observe_project, monkeypatch
):
    import ee.agenthub.topics as topics_package

    monkeypatch.delattr(topics_package, "billing", raising=False)
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", None)
    assert org_views._topics_billing() is None
    response = auth_client.get(PRICING, {"project_id": str(observe_project.id)})
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["billed"] is False


def test_a_billed_project_is_priced(auth_client, observe_project, billed):
    TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.PAUSED_CREDITS,
        credit_cap=500.0,
    )

    response = auth_client.get(PRICING, {"project_id": str(observe_project.id)})

    assert response.status_code == status.HTTP_200_OK, response.content
    assert TopicsPricingResponseSerializer(data=response.json()).is_valid()
    result = response.json()["result"]
    assert result["billed"] is True
    assert result["per_1k"] == {
        "topics": {"fast": 2.0, "balanced": 6.0, "thorough": 12.0},
        "ask": 59,
        "reports": 1000,
    }
    assert result["week_estimate"] == {"sessions": 43000, "credits": 86}
    assert result["cap"] == {"credits": 500.0, "used": 12.4, "paused": True}


def test_a_viewer_reads_the_pricing(organization, workspace, observe_project, billed):
    response = viewer(organization, workspace).get(
        PRICING, {"project_id": str(observe_project.id)}
    )
    assert response.status_code == status.HTTP_200_OK, response.content


def test_a_project_outside_the_callers_scope_is_not_found(
    auth_client, organization, user, billed
):
    other = elsewhere(organization, user)
    response = auth_client.get(PRICING, {"project_id": str(other.id)})
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_pricing_is_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on
):
    topics_on.TOPICS_TAB = False
    response = auth_client.get(PRICING, {"project_id": str(observe_project.id)})
    assert response.status_code == status.HTTP_404_NOT_FOUND


# ─── E43 ─────────────────────────────────────────────────────────────────────
def test_all_projects_lands_on_the_weekly_ai_review(auth_client, workspace):
    """The first view added makes the workspace's Weekly AI review; the
    next one is added after it on the same dashboard."""
    from tracer.models.dashboard import Dashboard, DashboardWidget

    filters = [{"column_id": "status", "filter_config": {"filter_value": "OK"}}]
    first = auth_client.post(
        WIDGET,
        {"project_id": None, "view": "org_overview", "params": {"filters": filters}},
        format="json",
    )
    assert first.status_code == status.HTTP_200_OK, first.content
    result = first.json()["result"]
    dashboard = Dashboard.no_workspace_objects.get(id=result["dashboard_id"])
    assert dashboard.workspace_id == workspace.id
    assert dashboard.name == result["dashboard_name"] == "Weekly AI review"
    assert result["url"] == f"/dashboard/dashboards/{dashboard.id}"
    widget = DashboardWidget.objects.get(id=result["widget_id"])
    assert widget.name == "All projects this week"
    assert widget.position == 0
    assert widget.query_config == {
        "source": "topics",
        "view": "org_overview",
        "project_id": None,
        "params": {"filters": filters},
    }
    assert widget.chart_config == {"chart_type": "topics"}

    second = auth_client.post(WIDGET, {"view": "org_overview"}, format="json")
    added = second.json()["result"]
    assert added["dashboard_id"] == str(dashboard.id)
    assert DashboardWidget.objects.get(id=added["widget_id"]).position == 1
    assert org_views.DASHBOARD_WIDGET_SUPPORTED is True


def test_a_project_view_names_its_project(auth_client, observe_project):
    from tracer.models.dashboard import DashboardWidget

    response = auth_client.post(
        WIDGET,
        {"project_id": str(observe_project.id), "view": "explore:moved"},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    widget = DashboardWidget.objects.get(id=response.json()["result"]["widget_id"])
    assert widget.name == f"{observe_project.name} · What moved this week"
    assert widget.query_config["project_id"] == str(observe_project.id)
    assert widget.dashboard.workspace_id == observe_project.workspace_id


def test_a_topic_pages_view_names_its_topic(auth_client, observe_project):
    from tracer.models.dashboard import DashboardWidget
    from tracer.tests._topics import topic

    refunds = topic(observe_project, "Refund status")
    response = auth_client.post(
        WIDGET,
        {
            "project_id": str(observe_project.id),
            "view": "explore:moved",
            "params": {"lens": "want", "topic_id": str(refunds.id)},
        },
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    widget = DashboardWidget.objects.get(id=response.json()["result"]["widget_id"])
    assert widget.name == (
        f"{observe_project.name} · Refund status · What moved this week"
    )
    # A topic id that is not one of the project's names nothing more.
    other = auth_client.post(
        WIDGET,
        {
            "project_id": str(observe_project.id),
            "view": "explore:moved",
            "params": {"topic_id": "not-a-topic"},
        },
        format="json",
    )
    assert other.status_code == status.HTTP_200_OK, other.content
    named = DashboardWidget.objects.get(id=other.json()["result"]["widget_id"])
    assert named.name == f"{observe_project.name} · What moved this week"


def test_the_map_widget_takes_the_title_of_the_card_it_came_from(observe_project):
    """The toast names the Explore card ("What do the clusters look
    like?"); the widget it adds carries the same title."""
    from tracer.services.topics.dashboard_widget import widget_name

    name = widget_name("map", observe_project)
    assert name == f"{observe_project.name} · What do the clusters look like?"


def test_a_project_view_needs_its_project(auth_client):
    response = auth_client.post(WIDGET, {"view": "map"}, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_a_viewer_may_not_add_a_widget(organization, workspace, observe_project):
    response = viewer(organization, workspace).post(
        WIDGET,
        {"project_id": None, "view": "org_overview", "params": {}},
        format="json",
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN


def test_a_widget_for_a_project_outside_scope_is_not_found(
    auth_client, organization, user
):
    other = elsewhere(organization, user)
    response = auth_client.post(
        WIDGET, {"project_id": str(other.id), "view": "org_overview"}, format="json"
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("view", ["explore:nothing", "dashboard", "", "map;drop"])
def test_a_view_that_isnt_one_is_refused(auth_client, view):
    response = auth_client.post(WIDGET, {"view": view}, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
