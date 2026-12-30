"""Historical threshold preview: bounded, read-only and save-validation parity."""

from unittest.mock import patch

import pytest

from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog


@pytest.fixture
def definition(observe_project):
    return {
        "name": "Preview only",
        "project": str(observe_project.id),
        "metric_type": "count_of_errors",
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "critical_threshold_value": 5,
        "warning_threshold_value": 2,
        "alert_frequency": 60,
        "filters": {},
    }


@pytest.mark.django_db
class TestThresholdPreviewAPI:
    def test_returns_fires_without_saving(self, auth_client, definition):
        before = (UserAlertMonitor.objects.count(), UserAlertMonitorLog.objects.count())
        result = {"series": [], "fired_buckets": [], "fire_count": 0}
        with patch(
            "tracer.views.monitor.get_threshold_preview", return_value=result
        ) as preview:
            response = auth_client.post(
                "/tracer/user-alerts/preview/", definition, format="json"
            )
        assert response.status_code == 200
        assert response.json()["result"] == result
        assert str(preview.call_args.args[0].project_id) == definition["project"]
        assert before == (
            UserAlertMonitor.objects.count(),
            UserAlertMonitorLog.objects.count(),
        )


    def test_unauthenticated_refused(self, api_client, definition):
        response = api_client.post(
            "/tracer/user-alerts/preview/", definition, format="json"
        )
        assert response.status_code == 401

    @pytest.mark.parametrize("scope", ["organization", "workspace"])
    def test_foreign_project_refused_before_query(
        self, auth_client, definition, observe_project, organization, user, scope
    ):
        from accounts.models.organization import Organization
        from accounts.models.workspace import Workspace
        from tracer.models.project import Project

        org = (
            Organization.objects.create(name="Other preview org")
            if scope == "organization"
            else organization
        )
        workspace = Workspace.no_workspace_objects.create(
            name="Other preview workspace",
            organization=org,
            created_by=user,
            is_default=False,
        )
        project = Project.no_workspace_objects.create(
            name="Other preview project",
            organization=org,
            workspace=workspace,
            model_type=observe_project.model_type,
            trace_type="observe",
            metadata={},
        )
        definition["project"] = str(project.id)
        with patch("tracer.views.monitor.get_threshold_preview") as preview:
            response = auth_client.post(
                "/tracer/user-alerts/preview/", definition, format="json"
            )
        assert response.status_code == 400
        preview.assert_not_called()

    @pytest.mark.parametrize(
        "invalid",
        [
            {"alert_frequency": 0},
            {"metric_type": "invalid"},
            {"critical_threshold_value": None},
            {"filters": ["invalid"]},
            {"critical_threshold_value": 1, "warning_threshold_value": 2},
        ],
    )
    def test_validation_matches_save(self, auth_client, definition, invalid):
        definition.update(invalid)
        with (
            patch("tfc.ee_gating.check_ee_can_create"),
            patch("tracer.views.monitor.get_threshold_preview") as preview,
        ):
            saved = auth_client.post("/tracer/user-alerts/", definition, format="json")
            response = auth_client.post(
                "/tracer/user-alerts/preview/", definition, format="json"
            )
        assert response.status_code == saved.status_code == 400
        assert response.json() == saved.json()
        preview.assert_not_called()

    def test_edit_preview_accepts_unchanged_name_without_mutating_saved_monitor(
        self, auth_client, definition, observe_project, organization, workspace
    ):
        monitor = UserAlertMonitor.objects.create(
            **{key: value for key, value in definition.items() if key != "project"},
            project=observe_project,
            organization=organization,
            workspace=workspace,
        )
        updated = {**definition, "critical_threshold_value": 10}
        with patch(
            "tracer.views.monitor.get_threshold_preview", return_value={"fire_count": 0}
        ) as preview:
            response = auth_client.post(
                f"/tracer/user-alerts/{monitor.id}/preview/", updated, format="json"
            )
        assert response.status_code == 200
        assert preview.call_args.args[0].critical_threshold_value == 10
        monitor.refresh_from_db()
        assert monitor.critical_threshold_value == 5
        assert monitor.name == "Preview only"


