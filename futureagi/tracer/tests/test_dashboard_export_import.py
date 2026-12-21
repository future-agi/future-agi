"""Tests for versioned JSON export and import on DashboardViewSet."""

import pytest

from accounts.models.workspace import Workspace
from tracer.models.dashboard import Dashboard, DashboardWidget
from tracer.serializers.dashboard import DASHBOARD_EXPORT_SCHEMA_VERSION


def _sample_query_config():
    return {
        "time_range": {"preset": "7D"},
        "granularity": "day",
        "metrics": [
            {
                "id": "m1",
                "type": "system_metric",
                "metric": "trace_count",
                "aggregation": "count",
                "source": "traces",
            }
        ],
    }


@pytest.mark.django_db
class TestDashboardExportImport:
    def test_export_returns_versioned_json_with_active_widgets_in_order(
        self, auth_client, workspace, user
    ):
        dashboard = Dashboard.objects.create(
            workspace=workspace,
            name="Latency Overview",
            description="Production traces",
            created_by=user,
            updated_by=user,
        )
        DashboardWidget.objects.create(
            dashboard=dashboard,
            name="Second Widget",
            description="Later position",
            position=2,
            width=6,
            height=4,
            query_config=_sample_query_config(),
            chart_config={"chart_type": "line"},
            created_by=user,
        )
        DashboardWidget.objects.create(
            dashboard=dashboard,
            name="First Widget",
            description="Earlier position",
            position=0,
            width=12,
            height=5,
            query_config={},
            chart_config={"chart_type": "bar"},
            created_by=user,
        )
        DashboardWidget.objects.create(
            dashboard=dashboard,
            name="Deleted Widget",
            position=1,
            width=6,
            height=4,
            deleted=True,
            created_by=user,
        )

        response = auth_client.get(f"/tracer/dashboard/{dashboard.id}/export/")

        assert response.status_code == 200
        payload = response.json()["result"]
        assert payload["schema_version"] == DASHBOARD_EXPORT_SCHEMA_VERSION
        assert payload["exported_at"]
        exported_dash = payload["dashboard"]
        assert exported_dash["name"] == "Latency Overview"
        assert exported_dash["description"] == "Production traces"
        assert "id" not in exported_dash
        assert "workspace" not in exported_dash
        assert [w["name"] for w in exported_dash["widgets"]] == [
            "First Widget",
            "Second Widget",
        ]
        assert exported_dash["widgets"][0]["width"] == 12
        assert exported_dash["widgets"][1]["chart_config"] == {"chart_type": "line"}
        assert "id" not in exported_dash["widgets"][0]

    def test_export_then_import_round_trip_creates_dashboard_and_widgets(
        self, auth_client, workspace, user
    ):
        source = Dashboard.objects.create(
            workspace=workspace,
            name="Golden Dashboard",
            description="Exported spec",
            created_by=user,
            updated_by=user,
        )
        DashboardWidget.objects.create(
            dashboard=source,
            name="Trace Count",
            description="Daily volume",
            position=0,
            width=8,
            height=6,
            query_config=_sample_query_config(),
            chart_config={"chart_type": "column"},
            created_by=user,
        )

        export_resp = auth_client.get(f"/tracer/dashboard/{source.id}/export/")
        assert export_resp.status_code == 200
        exported_payload = export_resp.json()["result"]

        import_resp = auth_client.post(
            "/tracer/dashboard/import/",
            exported_payload,
            format="json",
        )
        assert import_resp.status_code == 201
        created = import_resp.json()["result"]
        assert created["id"] != str(source.id)
        assert created["name"] == "Golden Dashboard"
        assert created["description"] == "Exported spec"
        assert created["workspace"] == str(workspace.id)
        assert len(created["widgets"]) == 1
        widget = created["widgets"][0]
        assert widget["name"] == "Trace Count"
        assert widget["width"] == 8
        assert widget["height"] == 6
        assert widget["chart_config"] == {"chart_type": "column"}
        assert widget["query_config"]["metrics"][0]["metric"] == "trace_count"

    def test_export_other_workspace_dashboard_returns_404(
        self, auth_client, organization, user
    ):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            is_active=True,
            created_by=user,
        )
        other_dashboard = Dashboard.objects.create(
            workspace=other_workspace,
            name="Private Dashboard",
            created_by=user,
            updated_by=user,
        )

        response = auth_client.get(f"/tracer/dashboard/{other_dashboard.id}/export/")
        assert response.status_code == 404

    def test_import_rejects_unsupported_schema_version(self, auth_client):
        response = auth_client.post(
            "/tracer/dashboard/import/",
            {
                "schema_version": 99,
                "dashboard": {"name": "Future Schema", "widgets": []},
            },
            format="json",
        )
        assert response.status_code == 400
        assert not Dashboard.objects.filter(name="Future Schema").exists()

    def test_import_rejects_unknown_fields(self, auth_client):
        response = auth_client.post(
            "/tracer/dashboard/import/",
            {
                "schema_version": 1,
                "unexpected_top_level": True,
                "dashboard": {"name": "Strict Check", "widgets": []},
            },
            format="json",
        )
        assert response.status_code == 400
        assert not Dashboard.objects.filter(name="Strict Check").exists()

    def test_import_rejects_invalid_widget_chart_type_without_persisting_dashboard(
        self, auth_client
    ):
        response = auth_client.post(
            "/tracer/dashboard/import/",
            {
                "schema_version": 1,
                "dashboard": {
                    "name": "Invalid Chart",
                    "widgets": [
                        {
                            "name": "Bad Widget",
                            "chart_config": {"chart_type": "not_a_chart"},
                        }
                    ],
                },
            },
            format="json",
        )
        assert response.status_code == 400
        assert not Dashboard.objects.filter(name="Invalid Chart").exists()

    def test_import_rejects_distribution_chart_without_distribution_query_mode(
        self, auth_client
    ):
        response = auth_client.post(
            "/tracer/dashboard/import/",
            {
                "schema_version": 1,
                "dashboard": {
                    "name": "Mismatched Distribution",
                    "widgets": [
                        {
                            "name": "Histogram",
                            "query_config": _sample_query_config(),
                            "chart_config": {"chart_type": "distribution"},
                        }
                    ],
                },
            },
            format="json",
        )
        assert response.status_code == 400
        assert not Dashboard.objects.filter(name="Mismatched Distribution").exists()

    def test_import_requires_authentication(self, api_client):
        response = api_client.post(
            "/tracer/dashboard/import/",
            {
                "schema_version": 1,
                "dashboard": {"name": "Anon Dashboard", "widgets": []},
            },
            format="json",
        )
        assert response.status_code in (401, 403)
