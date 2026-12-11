"""Verify dashboard chart reads and widget edits by workspace role at the
authenticated MCP protocol boundary.

These run in the default backend job, unlike the e2e-marked transport module
whose ``protocol_client`` they reuse.
"""

from contextlib import asynccontextmanager
from inspect import getmembers, isfunction
from unittest.mock import patch
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async

from mcp_server.tests.test_streamable_transport import (
    protocol_client as protocol_client,
)
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _workspace_viewer(organization, workspace):
    """A user whose only workspace is ``workspace``, where they are a Viewer."""
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.user import User
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    viewer = User.objects.create_user(
        email=f"mcp-viewer-{uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Viewer",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER_VIEW_ONLY,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=viewer,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=viewer,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_VIEWER,
            "level": Level.WORKSPACE_VIEWER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return viewer


_BUCKET_START = "2026-08-01T00:00:00+00:00"


def _completed_chart(query_config, value):
    """Format a synthetic row using the metric and window from the cache key."""
    formatter = DashboardQueryBuilderV2(query_config)
    status = {
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    rows = [{"time_bucket": _BUCKET_START, "value": value}]
    chart = formatter.format_results(
        [
            ({**formatter.metric_info(metric), **status}, rows)
            for metric in formatter.metrics
        ]
    )
    return {
        **chart,
        **status,
        "query_exact": True,
        "query_provenance": "exact_snapshot",
    }


@pytest.fixture
def chart_fixture(user, workspace):
    """A dashboard with one working widget over a project in ``workspace``."""
    from model_hub.models.ai_model import AIModel
    from tracer.models.project import Project

    project = Project.objects.create(
        name=f"mcp-chart-{uuid4().hex[:8]}",
        organization=user.organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    dashboard = Dashboard.objects.create(
        workspace=workspace,
        name="Shared chart",
        created_by=user,
        updated_by=user,
    )
    query_config = {
        "project_ids": [str(project.id)],
        "granularity": "day",
        "time_range": {
            "custom_start": _BUCKET_START,
            "custom_end": "2026-08-01T12:00:00+00:00",
        },
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
    }
    widget = DashboardWidget.objects.create(
        dashboard=dashboard,
        name="Average latency",
        position=0,
        width=6,
        height=4,
        query_config=query_config,
        chart_config={"chart_type": "line"},
        created_by=user,
    )
    return project, dashboard, widget, query_config


@asynccontextmanager
async def _cached_chart_reads(value):
    """Serve every chart read from a finished cache entry and record the
    cache identity each read asked for. Nothing reaches ClickHouse."""
    probed = []

    def probe(_namespace, identity, **_kwargs):
        probed.append(identity)
        return _completed_chart(identity["query_config"], value)

    with (
        patch("tracer.views.dashboard.is_clickhouse_enabled", return_value=True),
        patch(
            "tracer.views.dashboard.read_or_schedule_exact_snapshot",
            side_effect=probe,
        ),
    ):
        yield probed


async def _read_charts(client, dashboard, widget, query_config):
    saved = await client.call_tool(
        "query_dashboard_widget",
        {"dashboard_pk": str(dashboard.id), "id": str(widget.id)},
    )
    ad_hoc = await client.call_tool("query_dashboard_metrics", dict(query_config))
    return saved, ad_hoc


async def test_a_viewer_reads_the_same_chart_data_as_a_writer(
    protocol_client, user, workspace, chart_fixture
):
    project, dashboard, widget, query_config = chart_fixture
    viewer = await sync_to_async(_workspace_viewer)(user.organization, workspace)

    async with _cached_chart_reads(123.0) as probed:
        async with protocol_client() as client:
            writer_saved, writer_ad_hoc = await _read_charts(
                client, dashboard, widget, query_config
            )
        async with protocol_client(key_user=viewer) as client:
            viewer_saved, viewer_ad_hoc = await _read_charts(
                client, dashboard, widget, query_config
            )

    (requested_metric,) = query_config["metrics"]
    window = query_config["time_range"]
    for result in (writer_saved, writer_ad_hoc, viewer_saved, viewer_ad_hoc):
        assert result.isError is False, result
        chart = result.structuredContent
        (metric,) = chart["metrics"]
        assert metric["id"] == requested_metric["id"]
        assert metric["name"] == requested_metric["name"]
        assert metric["aggregation"] == requested_metric["aggregation"]
        assert chart["time_range"] == {
            "start": window["custom_start"],
            "end": window["custom_end"],
        }
        assert metric["series"] == [
            {"name": "total", "data": [{"timestamp": _BUCKET_START, "value": 123.0}]}
        ]

    writer_saved_id, writer_ad_hoc_id, viewer_saved_id, viewer_ad_hoc_id = probed
    assert writer_saved_id == writer_ad_hoc_id == viewer_saved_id == viewer_ad_hoc_id
    assert writer_saved_id["workspace_id"] == str(workspace.id)
    config = writer_saved_id["query_config"]
    assert config["project_ids"] == [str(project.id)]
    (metric,) = config["metrics"]
    assert {key: metric[key] for key in requested_metric} == requested_metric


def test_dashboard_write_exemptions_are_limited_to_chart_and_catalog_reads():
    from tracer.views.dashboard import DashboardViewSet, DashboardWidgetViewSet

    for viewset, expected in (
        # The two catalog reads also accept filters via POST.
        (DashboardViewSet, {"query", "metrics", "filter_values"}),
        (DashboardWidgetViewSet, {"execute_query"}),
    ):
        assert not getattr(viewset, "workspace_write_exempt", False)
        assert {
            name
            for name, handler in getmembers(viewset, isfunction)
            if getattr(handler, "_read_query_post", False) is True
        } == expected


async def test_a_viewer_reads_widget_config_but_cannot_write_dashboards_or_widgets(
    protocol_client, user, workspace, chart_fixture
):
    _project, dashboard, widget, query_config = chart_fixture
    viewer = await sync_to_async(_workspace_viewer)(user.organization, workspace)

    async with protocol_client(key_user=viewer) as client:
        read = await client.call_tool(
            "get_dashboard_widget",
            {"dashboard_pk": str(dashboard.id), "id": str(widget.id)},
        )
        created = await client.call_tool(
            "create_dashboard", {"name": "Viewer dashboard"}
        )
        changed = await client.call_tool(
            "update_dashboard_widget",
            {
                "dashboard_pk": str(dashboard.id),
                "id": str(widget.id),
                "width": 12,
                "chart_config": {"chart_type": "bar"},
            },
        )

    assert read.isError is False, read
    assert read.structuredContent["query_config"] == query_config
    assert read.structuredContent["chart_config"] == {"chart_type": "line"}
    for write in (created, changed):
        assert write.isError is True, write
        assert write.structuredContent["error"]["code"] == "HTTP_403"
    stored = await sync_to_async(DashboardWidget.objects.get)(pk=widget.pk)
    assert stored.width == 6
    assert stored.query_config == query_config
    assert stored.chart_config == {"chart_type": "line"}


async def test_another_workspace_gets_no_chart_data_from_these_ids(
    protocol_client, user, workspace, chart_fixture
):
    from accounts.models.workspace import Workspace

    _project, dashboard, widget, query_config = chart_fixture
    elsewhere = await sync_to_async(Workspace.objects.create)(
        name="Another workspace",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    outsider = await sync_to_async(_workspace_viewer)(user.organization, elsewhere)
    # An empty project list is valid in either workspace. Only widget ownership
    # should block the saved query; the ad-hoc query still names a foreign project.
    widget.query_config = {**query_config, "project_ids": []}
    await widget.asave(update_fields=["query_config"])

    async with _cached_chart_reads(123.0) as probed:
        async with protocol_client(
            key_user=outsider, key_workspace=elsewhere
        ) as client:
            saved, ad_hoc = await _read_charts(client, dashboard, widget, query_config)
            config = await client.call_tool(
                "get_dashboard_widget",
                {"dashboard_pk": str(dashboard.id), "id": str(widget.id)},
            )

    # Each refusal comes from the workspace's own resource checks, not from
    # the write check, and no chart read was attempted.
    assert saved.isError is True
    assert saved.structuredContent["error"]["code"] in {"HTTP_400", "HTTP_404"}
    assert ad_hoc.isError is True
    assert ad_hoc.structuredContent["error"]["code"] == "HTTP_400"
    assert config.isError is True
    assert config.structuredContent["error"]["code"] == "HTTP_404"
    assert probed == []
    for result in (saved, ad_hoc, config):
        assert "123.0" not in result.content[0].text
