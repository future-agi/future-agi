"""
Monitor/Alerts API Tests

Tests for /tracer/user-alerts/ and /tracer/user-alert-logs/ endpoints.
"""

import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.http import QueryDict
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from model_hub.models.evals_metric import EvalTemplate
from tfc.constants.levels import Level
from tfc.ee_gating import FeatureUnavailable
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.monitor import (
    ThresholdCalculationMethodChoices,
    ThresholdRuleChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.models.project import Project


def get_result(response):
    """Extract result from API response wrapper."""
    data = response.json()
    return data.get("result", data)


def get_result_rows(response):
    """Extract rows from wrapped, paginated, or raw list responses."""
    data = get_result(response)
    if isinstance(data, dict) and "results" in data:
        return data["results"]
    return data


def test_alert_log_list_bounds_clamp_and_preserve_offset_contract():
    from tracer.views.monitor import _alert_log_list_bounds

    assert _alert_log_list_bounds(QueryDict("limit=1000000&offset=-4")) == (1_000, 0)
    assert _alert_log_list_bounds(QueryDict("limit=1&offset=7")) == (1, 7)


@pytest.fixture
def non_utc_host_tz():
    """Run the test body with the process wall clock on a non-UTC zone.

    Reproduces the deployment condition in #2632: `datetime.now()` returns the
    host's local time, which Django then labels with `settings.TIME_ZONE`
    (UTC), shifting the stored instant by the host's offset.
    """
    previous = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Kolkata"
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


def create_other_workspace_project_and_monitor(organization, user):
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name=f"Other Workspace Observe {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=other_workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    other_monitor = UserAlertMonitor.no_workspace_objects.create(
        organization=organization,
        workspace=other_workspace,
        project=other_project,
        name=f"Other Workspace Alert {uuid.uuid4().hex[:8]}",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
    )
    return other_workspace, other_project, other_monitor


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorCreateAPI:
    """Tests for POST /tracer/user-alerts/ endpoint."""

    def test_create_monitor_unauthenticated(self, api_client, observe_project):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "New Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.requires_ee
    def test_create_monitor_success(self, auth_client, observe_project):
        """Create a new user alert monitor."""
        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Error Rate Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        monitor = UserAlertMonitor.objects.get(name="Error Rate Alert")
        assert monitor.workspace_id == observe_project.workspace_id
        # The server seeds the creation audit entry (regression guard: this must
        # not be dropped by any read-only field handling).
        assert monitor.logs and monitor.logs[0]["type"] == "INFO"

    @pytest.mark.requires_ee
    def test_create_log_timestamp_is_utc_on_a_non_utc_host(
        self, auth_client, observe_project, non_utc_host_tz
    ):
        """The creation log entry's timestamp, written with a Z suffix, is UTC.

        It used to format `datetime.now()`, the host's local wall clock, so on a
        non-UTC host the stamp was off by the host's UTC offset.
        """
        before = timezone.now()
        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "UTC Log Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )
        after = timezone.now()
        assert response.status_code == status.HTTP_200_OK

        monitor = UserAlertMonitor.objects.get(name="UTC Log Alert")
        stamp = datetime.strptime(
            monitor.logs[0]["timestamp"], "%Y-%m-%dT%H:%M:%S.%fZ"
        ).replace(tzinfo=UTC)
        assert before <= stamp <= after

    def test_create_ignores_client_supplied_server_owned_fields(
        self, auth_client, observe_project
    ):
        """Client cannot set operational/soft-delete fields on create."""
        from django.utils import timezone

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Tamper Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 1,
                "alert_frequency": 60,
                "last_checked_at": timezone.now().isoformat(),
                "last_evaluation_state": "anomaly",
                "last_evaluation_at": timezone.now().isoformat(),
                "deleted": True,
                "logs": [{"message": "injected"}],
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        monitor = UserAlertMonitor.objects.get(name="Tamper Alert")
        assert monitor.last_checked_at is None
        assert monitor.last_evaluation_state == ""
        assert monitor.last_evaluation_at is None
        assert monitor.deleted is False
        assert all(entry.get("message") != "injected" for entry in monitor.logs)

    def test_update_ignores_client_supplied_server_owned_fields(
        self, auth_client, user_alert_monitor
    ):
        """Client cannot tamper with last_checked_at / deleted via update."""
        from django.utils import timezone

        stamp = timezone.now().isoformat()
        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {
                "last_checked_at": stamp,
                "last_evaluation_state": "anomaly",
                "last_evaluation_at": stamp,
                "deleted": True,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.last_checked_at is None
        assert user_alert_monitor.last_evaluation_state == ""
        assert user_alert_monitor.last_evaluation_at is None
        assert user_alert_monitor.deleted is False

    @pytest.mark.parametrize(
        "field,value",
        [
            ("anomaly_std_multiplier", 0),
            ("anomaly_std_multiplier", 0.05),
            ("anomaly_std_multiplier", 50.5),
            ("anomaly_history_periods", 0),
            ("anomaly_history_periods", 2),
            ("anomaly_history_periods", 91),
        ],
    )
    def test_update_rejects_anomaly_settings_out_of_range(
        self, auth_client, user_alert_monitor, field, value
    ):
        """The API refuses the k and history values the worker would not use."""
        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {field: value},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert field in str(response.json())
        user_alert_monitor.refresh_from_db()
        saved = {"anomaly_std_multiplier": 3.0, "anomaly_history_periods": 7}
        assert getattr(user_alert_monitor, field) == saved[field]

    @pytest.mark.parametrize(
        "field,value",
        [
            ("anomaly_std_multiplier", 0.1),
            ("anomaly_std_multiplier", 50),
            ("anomaly_history_periods", 3),
            ("anomaly_history_periods", 90),
        ],
    )
    def test_update_accepts_anomaly_settings_at_the_bounds(
        self, auth_client, user_alert_monitor, field, value
    ):
        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {field: value},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert getattr(user_alert_monitor, field) == value

    def test_edit_without_recipients_keeps_an_unsubscribed_address_out(
        self, auth_client, user_alert_monitor
    ):
        """TH-9836: the alert form leaves out recipients it didn't change, so
        an edit after someone unsubscribed doesn't add them back."""
        from tfc.utils import email_unsubscribe as eu

        user_alert_monitor.notification_emails = ["a@example.com", "b@example.com"]
        user_alert_monitor.save(update_fields=["notification_emails"])
        eu.set_subscribed(
            eu.Link("b@example.com", eu.MONITOR_ALERTS, str(user_alert_monitor.id)),
            False,
        )

        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {"name": "Renamed alert"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.name == "Renamed alert"
        assert user_alert_monitor.notification_emails == ["a@example.com"]

    def test_edit_reads_a_removal_made_after_the_monitor_was_loaded(
        self, auth_client, user_alert_monitor
    ):
        """The update saves every column, so it must work from the locked,
        current row, not the copy loaded at the start of the request."""
        from unittest import mock

        from tfc.utils import email_unsubscribe as eu
        from tracer.views.monitor import UserAlertMonitorView

        user_alert_monitor.notification_emails = ["a@example.com", "b@example.com"]
        user_alert_monitor.save(update_fields=["notification_emails"])
        stale = UserAlertMonitor.objects.get(pk=user_alert_monitor.pk)
        eu.set_subscribed(
            eu.Link("b@example.com", eu.MONITOR_ALERTS, str(user_alert_monitor.id)),
            False,
        )

        with mock.patch.object(UserAlertMonitorView, "get_object", return_value=stale):
            response = auth_client.patch(
                f"/tracer/user-alerts/{user_alert_monitor.id}/",
                {"name": "Renamed again"},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.notification_emails == ["a@example.com"]

    def test_edit_changing_recipients_keeps_unsubscribed_address_out(
        self, auth_client, user_alert_monitor
    ):
        """An edit that adds or updates recipients from a stale list must not
        silently restore another recipient who unsubscribed in the meantime."""
        from tfc.utils import email_unsubscribe as eu

        user_alert_monitor.notification_emails = ["a@example.com", "b@example.com"]
        user_alert_monitor.save(update_fields=["notification_emails"])
        eu.set_subscribed(
            eu.Link("b@example.com", eu.MONITOR_ALERTS, str(user_alert_monitor.id)),
            False,
        )

        # Simulate a stale edit form that still carried b@example.com while adding c@example.com.
        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {
                "notification_emails": [
                    "a@example.com",
                    "b@example.com",
                    "c@example.com",
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.notification_emails == [
            "a@example.com",
            "c@example.com",
        ]

    @pytest.mark.requires_ee
    def test_create_monitor_rejects_other_workspace_project(
        self, auth_client, organization, user
    ):
        _, other_project, _ = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(other_project.id),
                "name": "Cross Workspace Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not UserAlertMonitor.no_workspace_objects.filter(
            name="Cross Workspace Alert"
        ).exists()

    def test_create_monitor_limit_counts_monitors_in_other_workspaces(
        self, auth_client, organization, user, observe_project
    ):
        """Org monitor plan check counts monitors across all workspaces."""
        create_other_workspace_project_and_monitor(organization, user)
        observed_counts = []

        def _enforce_limit(resource, *, org_id, current_count):
            observed_counts.append(current_count)
            if current_count >= 1:
                raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

        with patch("tfc.ee_gating.check_ee_can_create", side_effect=_enforce_limit):
            response = auth_client.post(
                "/tracer/user-alerts/",
                {
                    "project": str(observe_project.id),
                    "name": "Default Workspace Limit Alert",
                    "metric_type": "count_of_errors",
                    "threshold_operator": "greater_than",
                    "threshold_type": "static",
                    "critical_threshold_value": 0.15,
                    "alert_frequency": 60,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert observed_counts == [1]
        assert (
            UserAlertMonitor.no_workspace_objects.filter(
                organization=organization, deleted=False
            ).count()
            == 1
        )

    def test_create_monitor_limit_from_non_default_workspace_counts_org_wide(
        self, auth_client, organization, user, user_alert_monitor
    ):
        """Creating from a non-default workspace counts monitors in all workspaces."""
        other_workspace, other_project, _ = create_other_workspace_project_and_monitor(
            organization, user
        )
        observed_counts = []

        def _enforce_limit(resource, *, org_id, current_count):
            observed_counts.append(current_count)
            if current_count >= 2:
                raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

        with patch("tfc.ee_gating.check_ee_can_create", side_effect=_enforce_limit):
            response = auth_client.post(
                "/tracer/user-alerts/",
                {
                    "project": str(other_project.id),
                    "name": "Non Default Workspace Limit Alert",
                    "metric_type": "count_of_errors",
                    "threshold_operator": "greater_than",
                    "threshold_type": "static",
                    "critical_threshold_value": 0.15,
                    "alert_frequency": 60,
                },
                format="json",
                HTTP_X_WORKSPACE_ID=str(other_workspace.id),
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert observed_counts == [2]
        assert (
            UserAlertMonitor.no_workspace_objects.filter(
                organization=organization, deleted=False
            ).count()
            == 2
        )

    @pytest.mark.requires_ee
    def test_create_monitor_with_slack_config(self, auth_client, observe_project):
        """Create monitor with Slack notification config."""
        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Slack Alert",
                "metric_type": "span_response_time",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 5000,
                "alert_frequency": 60,
                "slack_webhook_url": "https://hooks.slack.com/services/T0/B0/fixture",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    @pytest.mark.requires_ee
    def test_create_monitor_accepts_canonical_span_attribute_filters(
        self, auth_client, observe_project
    ):
        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Canonical Filter Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 1,
                "alert_frequency": 60,
                "filters": {
                    "span_attributes_filters": [
                        {
                            "column_id": "customer_tier",
                            "filter_config": {
                                "filter_type": "text",
                                "filter_op": "equals",
                                "filter_value": "enterprise",
                                "col_type": "SPAN_ATTRIBUTE",
                            },
                        }
                    ]
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        monitor = UserAlertMonitor.objects.get(name="Canonical Filter Alert")
        assert monitor.filters["span_attributes_filters"][0]["column_id"] == (
            "customer_tier"
        )

    @pytest.mark.requires_ee
    def test_create_monitor_rejects_camel_case_span_attribute_filters(
        self, auth_client, observe_project
    ):
        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Camel Filter Alert",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 1,
                "alert_frequency": 60,
                "filters": {
                    "span_attributes_filters": [
                        {
                            "columnId": "customer_tier",
                            "filterConfig": {
                                "filterType": "text",
                                "filterOp": "equals",
                                "filterValue": "enterprise",
                                "colType": "SPAN_ATTRIBUTE",
                            },
                        }
                    ]
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def _create_eval_config(
        self, organization, workspace, observe_project, output_type, choices
    ):
        """Build an EvalTemplate + CustomEvalConfig pinned to observe_project.

        Alert creation only accepts an `observe`-typed project, so the eval
        config must live on `observe_project`, not the `experiment`-typed
        `project` fixture used elsewhere in conftest.py.
        """
        template = EvalTemplate.objects.create(
            name=f"Test Eval Template {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": output_type},
            choices=choices,
        )
        return CustomEvalConfig.objects.create(
            name=f"Test Custom Eval {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )

    def test_create_score_eval_with_choice_rejected(
        self, auth_client, organization, workspace, observe_project
    ):
        """A score-typed eval carries labels but its metric is the mean score,
        so a stored choice must be rejected."""
        eval_config = self._create_eval_config(
            organization,
            workspace,
            observe_project,
            "score",
            ["Complete", "Partial", "Incomplete"],
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Score Eval Alert",
                "metric_type": "evaluation_metrics",
                "metric": str(eval_config.id),
                "threshold_metric_value": "Incomplete",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "must be empty for evals without predefined choices" in str(
            response.json()
        )

    @pytest.mark.parametrize("output, accepted", [("score", True), ("float", False)])
    def test_create_score_eval_without_choice(
        self, auth_client, organization, workspace, observe_project, output, accepted
    ):
        eval_config = self._create_eval_config(
            organization,
            workspace,
            observe_project,
            output,
            ["Complete", "Partial", "Incomplete"],
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Score Eval Alert No Choice",
                "metric_type": "evaluation_metrics",
                "metric": str(eval_config.id),
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        if not accepted:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "This evaluation output is not supported for alerts." in str(
                response.json()
            )
            assert not UserAlertMonitor.objects.filter(
                metric=str(eval_config.id)
            ).exists()
            return

        assert response.status_code == status.HTTP_200_OK
        monitor = UserAlertMonitor.objects.get(name="Score Eval Alert No Choice")
        assert monitor.threshold_metric_value is None

    def test_create_pass_fail_eval_choice(
        self, auth_client, organization, workspace, observe_project
    ):
        eval_config = self._create_eval_config(
            organization,
            workspace,
            observe_project,
            "Pass/Fail",
            ["Passed", "Failed"],
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Pass Fail Eval Alert",
                "metric_type": "evaluation_metrics",
                "metric": str(eval_config.id),
                "threshold_metric_value": "Passed",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert UserAlertMonitor.objects.filter(name="Pass Fail Eval Alert").exists()

    def test_create_pass_fail_eval_invalid_choice_rejected(
        self, auth_client, organization, workspace, observe_project
    ):
        eval_config = self._create_eval_config(
            organization,
            workspace,
            observe_project,
            "Pass/Fail",
            ["Passed", "Failed"],
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Pass Fail Eval Alert Invalid",
                "metric_type": "evaluation_metrics",
                "metric": str(eval_config.id),
                "threshold_metric_value": "Maybe",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "is not valid" in str(response.json())

    def test_create_choices_eval_valid_choice(
        self, auth_client, organization, workspace, observe_project
    ):
        eval_config = self._create_eval_config(
            organization,
            workspace,
            observe_project,
            "choices",
            ["never", "occasionally", "frequently", "always"],
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Choices Eval Alert",
                "metric_type": "evaluation_metrics",
                "metric": str(eval_config.id),
                "threshold_metric_value": "frequently",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert UserAlertMonitor.objects.filter(name="Choices Eval Alert").exists()

    def test_create_choices_eval_without_choice_rejected(
        self, auth_client, organization, workspace, observe_project
    ):
        eval_config = self._create_eval_config(
            organization,
            workspace,
            observe_project,
            "choices",
            ["never", "occasionally", "frequently", "always"],
        )

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "project": str(observe_project.id),
                "name": "Choices Eval Alert No Choice",
                "metric_type": "evaluation_metrics",
                "metric": str(eval_config.id),
                "threshold_metric_value": None,
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.15,
                "alert_frequency": 60,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "required for evals with predefined choices" in str(response.json())


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorListAPI:
    """Tests for GET /tracer/user-alerts/list_monitors/ endpoint."""

    def test_root_list_monitors_success(
        self, auth_client, observe_project, user_alert_monitor
    ):
        """Root list endpoint should return paginated monitors for SDK clients."""
        response = auth_client.get(
            "/tracer/user-alerts/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

        data = get_result(response)
        assert data["metadata"]["total_rows"] == 1
        assert data["metadata"]["page_number"] == 0
        assert data["metadata"]["page_size"] == 30
        assert len(data["results"]) == 1
        assert data["results"][0]["id"] == str(user_alert_monitor.id)
        assert data["results"][0]["name"] == "Test Alert"

    def test_list_monitors_unauthenticated(self, api_client, observe_project):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_list_monitors_success(
        self, auth_client, observe_project, user_alert_monitor
    ):
        """List monitors for a project."""
        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert "table" in data or "metadata" in data

    def test_list_monitors_says_when_it_fires_and_where(
        self, auth_client, observe_project, user_alert_monitor
    ):
        """Falcon took the threshold from the text of old alerts: it stood nowhere."""
        user_alert_monitor.threshold_operator = "greater_than"
        user_alert_monitor.critical_threshold_value = 999999.0
        user_alert_monitor.warning_threshold_value = 5000.0
        user_alert_monitor.save()
        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        [row] = get_result(response)["table"]
        assert row["threshold_operator"] == "greater_than"
        assert row["critical_threshold_value"] == 999999.0
        assert row["warning_threshold_value"] == 5000.0
        assert str(row["project_id"]) == str(observe_project.id)
        assert row["project_name"] == observe_project.name

    def test_list_monitors_names_no_project_of_another_workspace(
        self, auth_client, organization, user, observe_project, user_alert_monitor
    ):
        """A rule from before rules had a workspace stands in the default one."""
        from accounts.models.workspace import Workspace

        other = Workspace.objects.create(
            name="Secret",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        hidden = Project.no_workspace_objects.create(
            name="Acquisition of Globex",
            organization=organization,
            workspace=other,
            model_type=observe_project.model_type,
            trace_type="observe",
        )
        UserAlertMonitor.no_workspace_objects.filter(pk=user_alert_monitor.pk).update(
            workspace=None, project=hidden
        )
        response = auth_client.get("/tracer/user-alerts/list_monitors/")
        [row] = get_result(response)["table"]
        assert row["id"] == str(user_alert_monitor.pk)
        assert row["project_id"] is None and row["project_name"] is None
        assert "Globex" not in response.content.decode()

        # An agent gets shorter answers of its own, also of the alerts that fired.
        UserAlertMonitorLog.objects.create(
            alert=UserAlertMonitor.no_workspace_objects.get(pk=user_alert_monitor.pk),
            message=(
                "Metric 'Slow (p95) 'answers'' for Project 'Acquisition of Globex'"
                "(5.00) breached the critical threshold (greater_than 1.0)."
            ),
            link=f"https://app.example.com/dashboard/observe/{hidden.pk}/",
            type="critical",
        )
        for tool, rows in (
            ("list_alert_rules", "table"),
            ("list_fired_alerts", "results"),
        ):
            answer = auth_client.post(
                "/mcp/internal/tool-call/",
                {"tool_name": tool, "params": {}},
                format="json",
            )
            assert answer.status_code == status.HTTP_200_OK, answer.content
            [row] = answer.data["result"]["data"][rows]
            assert row["project_id"] is None and row["project_name"] is None, tool
            assert "Globex" not in answer.content.decode()
            assert str(hidden.pk) not in answer.content.decode()
        assert row["message"] == (
            "Metric 'Slow (p95) 'answers'' (5.00) breached the critical threshold "
            "(greater_than 1.0)."
        )
        assert row["link"] is None

    @pytest.mark.parametrize(
        ("message", "said"),
        [
            (
                "Metric 'm' for project 'Plan (B) 'x'' (5.00) is outside its expected "
                "range (1.00 to 2.00; mean 1.50 over the last 9 hours).",
                "Metric 'm' (5.00) is outside its expected range (1.00 to 2.00; mean "
                "1.50 over the last 9 hours).",
            ),
            (
                "Metric 'Latency for project 'Europe' (p95)' for Project 'Plan (B)'"
                "(5.00) breached the critical threshold (greater_than 1.0).",
                "Metric 'Latency for project 'Europe' (p95)' (5.00) breached the "
                "critical threshold (greater_than 1.0).",
            ),
            ("Plan (B) 'x' is slow", "The alert fired."),
        ],
    )
    def test_an_alert_text_loses_only_the_project(self, message, said):
        from types import SimpleNamespace

        from tracer.serializers.monitor import AgentAlertLogSerializer

        name = "Latency for project 'Europe' (p95)"
        rule = SimpleNamespace(project_id=uuid.uuid4(), name=name)
        log = SimpleNamespace(alert=rule, message=message, project_is_shown=False)
        assert AgentAlertLogSerializer().get_message(log) == said
        log.project_is_shown = True
        assert AgentAlertLogSerializer().get_message(log) == message

    def test_list_monitors_empty(self, auth_client, observe_project):
        """List returns empty when no monitors exist."""
        UserAlertMonitor.objects.filter(project=observe_project).delete()

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_list_monitors_batches_trends_without_n_plus_one_or_log_prefetch(
        self, auth_client, organization, workspace, observe_project, user
    ):
        """list_monitors runs one grouped 7-day trend query with no unbounded log
        prefetch, so query count stays constant as monitor count grows."""
        from datetime import timedelta

        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone

        now = timezone.now()

        def _make_monitor(idx: int) -> UserAlertMonitor:
            monitor = UserAlertMonitor.objects.create(
                name=f"Batched Trend Monitor {idx}",
                metric_type="latency",
                threshold_type="static",
                threshold_operator="greater_than",
                critical_threshold_value=100.0,
                project=observe_project,
                organization=organization,
                workspace=workspace,
                created_by=user,
            )
            recent = UserAlertMonitorLog.objects.create(
                alert=monitor,
                message="recent",
                type="critical",
            )
            old = UserAlertMonitorLog.objects.create(
                alert=monitor,
                message="old",
                type="critical",
            )
            UserAlertMonitorLog.objects.filter(pk=recent.pk).update(
                created_at=now - timedelta(hours=6)
            )
            UserAlertMonitorLog.objects.filter(pk=old.pk).update(
                created_at=now - timedelta(days=30)
            )
            return monitor

        m0 = _make_monitor(0)
        _make_monitor(1)
        with CaptureQueriesContext(connection) as ctx_two:
            resp_two = auth_client.get(
                "/tracer/user-alerts/list_monitors/",
                {"project_id": str(observe_project.id), "page_size": 30},
            )
        assert resp_two.status_code == status.HTTP_200_OK

        for idx in range(2, 5):
            _make_monitor(idx)
        with CaptureQueriesContext(connection) as ctx_five:
            resp_five = auth_client.get(
                "/tracer/user-alerts/list_monitors/",
                {"project_id": str(observe_project.id), "page_size": 30},
            )
        assert resp_five.status_code == status.HTTP_200_OK
        assert len(ctx_five) == len(ctx_two)

        rows_by_id = {row["id"]: row for row in get_result(resp_five)["table"]}
        m0_trends = rows_by_id[str(m0.id)]["trends"]
        assert sum(b["count"] for b in m0_trends) == 1

    def test_list_monitors_score_eval_hides_stale_choice_suffix(
        self, auth_client, organization, workspace, observe_project
    ):
        """A monitor saved before this branch may still carry a stored
        threshold_metric_value on a score-typed eval. Neither the alerts
        list's Alert Type column nor the detail sheet's metric_name must
        render that stale value as a suffix."""
        template = EvalTemplate.objects.create(
            name=f"Score Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "score"},
            choices=["Complete", "Partial", "Incomplete"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=f"Score Eval Config {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Stale Score Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Incomplete",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

        data = get_result(response)
        rows = [row for row in data["table"] if row["name"] == "Stale Score Alert"]
        assert len(rows) == 1
        rendered = rows[0]["metric_type"]
        assert rendered == eval_config.name

        response = auth_client.get(f"/tracer/user-alerts/{monitor.id}/details/")
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["metric_name"] == eval_config.name

    def test_list_monitors_choices_eval_keeps_choice_suffix(
        self, auth_client, organization, workspace, observe_project
    ):
        """A monitor on a choices-typed eval keeps its stored choice in the
        Alert Type column."""
        template = EvalTemplate.objects.create(
            name=f"Choices Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "choices"},
            choices=["Complete", "Partial", "Incomplete"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=f"Choices Eval Config {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )
        UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Choices Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Incomplete",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

        data = get_result(response)
        rows = [row for row in data["table"] if row["name"] == "Choices Alert"]
        assert len(rows) == 1
        rendered = rows[0]["metric_type"]
        assert rendered == f"{eval_config.name} (Incomplete)"

    @staticmethod
    def _eval_template(organization, workspace, name):
        return EvalTemplate.objects.create(
            name=f"{name} {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "score"},
        )

    @staticmethod
    def _eval_config(project, template, name):
        return CustomEvalConfig.objects.create(
            name=name,
            project=project,
            eval_template=template,
            config={},
            mapping={},
            filters={},
        )

    @staticmethod
    def _monitor(organization, workspace, project, name, metric_type, metric):
        return UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=project,
            name=name,
            metric_type=metric_type,
            metric=metric,
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

    def test_list_monitors_filters_by_eval_template_id(
        self, auth_client, organization, workspace, observe_project
    ):
        """eval_template_id returns the evaluation monitors on any config of
        that template in the monitor's own project, whatever the config name."""
        template = self._eval_template(organization, workspace, "toxicity")
        other_template = self._eval_template(organization, workspace, "tone")
        config = self._eval_config(observe_project, template, "toxicity_23_Dec_2026")
        other_config = self._eval_config(observe_project, other_template, "tone")
        second_project = Project.no_workspace_objects.create(
            name=f"Second Observe {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        second_project_config = self._eval_config(
            second_project, template, "toxicity_24_Dec_2026"
        )

        def make(name, metric_type, metric):
            return self._monitor(
                organization, workspace, observe_project, name, metric_type, metric
            )

        m1 = make("M1", "evaluation_metrics", str(config.id))
        make("M2", "evaluation_metrics", str(other_config.id))
        make("M3", "count_of_errors", str(config.id))
        m4 = make("M4", "evaluation_metrics", str(config.id).upper())
        # A config of the template in another project does not match.
        make("M6", "evaluation_metrics", str(second_project_config.id))

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {
                "metric_type": "evaluation_metrics",
                "eval_template_id": str(template.id),
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        filtered_ids = {row["id"] for row in data["table"]}
        assert filtered_ids == {str(m1.id), str(m4.id)}
        assert data["metadata"]["total_rows"] == 2

        response = auth_client.get("/tracer/user-alerts/list_monitors/")
        assert response.status_code == status.HTTP_200_OK
        unfiltered_ids = {row["id"] for row in get_result(response)["table"]}
        seeded_ids = {
            str(monitor.id)
            for monitor in UserAlertMonitor.objects.filter(
                name__in=["M1", "M2", "M3", "M4", "M6"]
            )
        }
        assert len(seeded_ids) == 5
        assert seeded_ids <= unfiltered_ids

        # Consistency: the same rows as matching each unfiltered monitor's
        # metric against the template's live configs in its own project.
        expected_ids = set()
        for monitor in UserAlertMonitor.objects.filter(id__in=unfiltered_ids):
            template_config_ids = {
                str(config_id)
                for config_id in CustomEvalConfig.objects.filter(
                    eval_template=template, project=monitor.project, deleted=False
                ).values_list("id", flat=True)
            }
            if (
                monitor.metric_type == "evaluation_metrics"
                and monitor.metric
                and monitor.metric.lower() in template_config_ids
            ):
                expected_ids.add(str(monitor.id))
        assert filtered_ids == expected_ids

    def test_list_monitors_eval_template_id_skips_non_uuid_metric(
        self, auth_client, organization, workspace, observe_project
    ):
        template = self._eval_template(organization, workspace, "toxicity")
        config = self._eval_config(observe_project, template, "toxicity_23_Dec_2026")
        m1 = self._monitor(
            organization,
            workspace,
            observe_project,
            "M1",
            "evaluation_metrics",
            str(config.id),
        )
        self._monitor(
            organization,
            workspace,
            observe_project,
            "M5",
            "evaluation_metrics",
            "not-a-uuid",
        )

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"eval_template_id": str(template.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert [row["id"] for row in data["table"]] == [str(m1.id)]
        assert data["metadata"]["total_rows"] == 1

    def test_list_monitors_rejects_invalid_eval_template_id(self, auth_client):
        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"eval_template_id": "not-a-uuid"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_root_list_ignores_eval_template_id(
        self, auth_client, observe_project, user_alert_monitor
    ):
        response = auth_client.get(
            "/tracer/user-alerts/",
            {"project_id": str(observe_project.id), "eval_template_id": "not-a-uuid"},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["metadata"]["total_rows"] == 1
        assert data["results"][0]["id"] == str(user_alert_monitor.id)

    @pytest.mark.parametrize("config_name", [None, "Named Eval Config"])
    def test_choice_monitor_metric_name_uses_display_name(
        self, auth_client, organization, workspace, observe_project, config_name
    ):
        template = EvalTemplate.objects.create(
            name=f"Choices Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "choices"},
            choices=["Complete", "Incomplete"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=config_name,
            project=observe_project,
            eval_template=template,
            config={},
            mapping={},
            filters={},
        )
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Choice Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Incomplete",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )
        expected = f"{config_name or template.name} (Incomplete)"

        response = auth_client.get(
            "/tracer/user-alerts/", {"project_id": str(observe_project.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        assert get_result_rows(response)[0]["metric_name"] == expected

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["table"][0]["metric_type"] == expected

        response = auth_client.get(f"/tracer/user-alerts/{monitor.id}/details/")
        assert response.status_code == status.HTTP_200_OK
        assert get_result(response)["metric_name"] == expected

    def test_list_monitors_returns_threshold_type_and_rule(
        self, auth_client, organization, workspace, observe_project, user_alert_monitor
    ):
        earlier = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Earlier Rule Alert",
            metric_type="count_of_errors",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=10.0,
            alert_frequency=60,
        )
        UserAlertMonitor.objects.filter(pk=earlier.pk).update(
            threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
            threshold_rule=ThresholdRuleChoices.EARLIER,
        )

        response = auth_client.get(
            "/tracer/user-alerts/list_monitors/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        rows = {row["id"]: row for row in get_result(response)["table"]}

        expected = {
            str(user_alert_monitor.id): ("static", "current"),
            str(earlier.id): ("percentage_change", "earlier"),
        }
        for monitor_id, (threshold_type, threshold_rule) in expected.items():
            row = rows[monitor_id]
            assert row["threshold_type"] == threshold_type
            assert row["threshold_rule"] == threshold_rule

            details = auth_client.get(f"/tracer/user-alerts/{monitor_id}/details/")
            assert details.status_code == status.HTTP_200_OK
            detail = get_result(details)
            assert row["threshold_type"] == detail["threshold_type"]
            assert row["threshold_rule"] == detail["threshold_rule"]


def _list_monitor_rows(client, **params):
    response = client.get("/tracer/user-alerts/list_monitors/", params)
    assert response.status_code == status.HTTP_200_OK
    data = get_result(response)
    rows = {row["name"]: row["status"] for row in data["table"]}
    return rows, data["metadata"]["total_rows"]


@pytest.fixture
def monitors_with_and_without_project(organization, workspace, observe_project):
    """Two linked monitors (healthy, triggered) and two without a project,
    one of which still has an unresolved log from before."""

    def make(name, project, unresolved):
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=project,
            name=name,
            metric_type="count_of_errors",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.1,
            alert_frequency=60,
        )
        if unresolved:
            UserAlertMonitorLog.objects.create(
                alert=monitor,
                type="critical",
                message="Error rate exceeded threshold",
                resolved=False,
            )
        return monitor

    return {
        "linked healthy": make("linked healthy", observe_project, False),
        "linked triggered": make("linked triggered", observe_project, True),
        "unlinked quiet": make("unlinked quiet", None, False),
        "unlinked with log": make("unlinked with log", None, True),
    }


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorListWithoutProject:
    """A monitor without a project cannot run, so the alerts list must not
    report it as healthy or triggered."""

    def test_unfiltered_list_labels_monitor_without_project(
        self, auth_client, monitors_with_and_without_project
    ):
        rows, total = _list_monitor_rows(auth_client)

        assert total == 4
        assert rows == {
            "linked healthy": "healthy",
            "linked triggered": "triggered",
            "unlinked quiet": "needs_project",
            "unlinked with log": "needs_project",
        }

    @pytest.mark.parametrize(
        ("status_filter", "expected"),
        [
            ("healthy", {"linked healthy": "healthy"}),
            ("triggered", {"linked triggered": "triggered"}),
            (
                ["healthy", "triggered"],
                {"linked healthy": "healthy", "linked triggered": "triggered"},
            ),
        ],
    )
    def test_status_filters_exclude_monitor_without_project(
        self, auth_client, monitors_with_and_without_project, status_filter, expected
    ):
        rows, total = _list_monitor_rows(auth_client, status=status_filter)

        assert rows == expected
        assert total == len(expected)

    def test_linking_a_project_restores_normal_status(
        self, auth_client, observe_project, monitors_with_and_without_project
    ):
        UserAlertMonitor.objects.filter(
            id__in=[
                monitors_with_and_without_project["unlinked quiet"].id,
                monitors_with_and_without_project["unlinked with log"].id,
            ]
        ).update(project=observe_project)

        rows, _ = _list_monitor_rows(auth_client)
        assert rows["unlinked quiet"] == "healthy"
        assert rows["unlinked with log"] == "triggered"

        healthy, _ = _list_monitor_rows(auth_client, status="healthy")
        assert set(healthy) == {"linked healthy", "unlinked quiet"}
        triggered, _ = _list_monitor_rows(auth_client, status="triggered")
        assert set(triggered) == {"linked triggered", "unlinked with log"}


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorDetailsAPI:
    """Tests for GET /tracer/user-alerts/{id}/details/ endpoint."""

    def test_root_read_monitor_success(self, auth_client, user_alert_monitor):
        """Generated root detail alias should read a scoped monitor."""
        response = auth_client.get(f"/tracer/user-alerts/{user_alert_monitor.id}/")

        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["id"] == str(user_alert_monitor.id)
        assert data["name"] == "Test Alert"

    def test_root_read_rejects_other_workspace_monitor(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.get(f"/tracer/user-alerts/{other_monitor.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_details_unauthenticated(self, api_client, user_alert_monitor):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/"
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_get_details_success(self, auth_client, user_alert_monitor):
        """Get monitor details."""
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["name"] == "Test Alert"

    def test_get_details_not_found(self, auth_client):
        """Get details for non-existent monitor fails."""
        fake_id = uuid.uuid4()
        response = auth_client.get(f"/tracer/user-alerts/{fake_id}/details/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_get_details_rejects_other_workspace_monitor(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.get(f"/tracer/user-alerts/{other_monitor.id}/details/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def _seed_three_logs(self, monitor):
        base = timezone.now() - timedelta(hours=3)
        specs = [
            ("latency high", "warning", base),
            ("error spike", "critical", base + timedelta(hours=1)),
            ("token burst", "critical", base + timedelta(hours=2)),
        ]
        logs = []
        for message, log_type, ts in specs:
            log = UserAlertMonitorLog.objects.create(
                alert=monitor,
                type=log_type,
                message=message,
                time_window_start=ts - timedelta(minutes=15),
                time_window_end=ts,
            )
            UserAlertMonitorLog.objects.filter(pk=log.pk).update(created_at=ts)
            log.refresh_from_db()
            logs.append(log)
        return logs

    def test_details_search_text_filters_logs(self, auth_client, user_alert_monitor):
        logs = self._seed_three_logs(user_alert_monitor)
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/",
            {"search_text": "spike", "page_number": 0, "page_size": 10},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["logs"]["metadata"]["total_rows"] == 1
        assert [row["message"] for row in data["logs"]["results"]] == ["error spike"]
        assert data["last_triggered_at"] is not None
        assert data["window_start"] is not None
        assert data["window_end"] is not None
        assert len(logs) == 3

    def test_details_sort_created_at_asc(self, auth_client, user_alert_monitor):
        self._seed_three_logs(user_alert_monitor)
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/",
            {"sort_by": "created_at", "sort_direction": "asc"},
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert [row["message"] for row in data["logs"]["results"]] == [
            "latency high",
            "error spike",
            "token burst",
        ]

    def test_details_sort_message_asc_and_desc(self, auth_client, user_alert_monitor):
        self._seed_three_logs(user_alert_monitor)
        asc = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/",
            {"sort_by": "message", "sort_direction": "asc"},
        )
        assert asc.status_code == status.HTTP_200_OK
        assert [row["message"] for row in get_result(asc)["logs"]["results"]] == [
            "error spike",
            "latency high",
            "token burst",
        ]

        desc = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/",
            {"sort_by": "message", "sort_direction": "desc"},
        )
        assert desc.status_code == status.HTTP_200_OK
        assert [row["message"] for row in get_result(desc)["logs"]["results"]] == [
            "token burst",
            "latency high",
            "error spike",
        ]

    def test_details_default_and_unknown_sort_newest_first(
        self, auth_client, user_alert_monitor
    ):
        self._seed_three_logs(user_alert_monitor)
        for params in ({}, {"sort_by": "deleted", "sort_direction": "asc"}):
            response = auth_client.get(
                f"/tracer/user-alerts/{user_alert_monitor.id}/details/",
                params,
            )
            assert response.status_code == status.HTTP_200_OK
            data = get_result(response)
            assert data["logs"]["metadata"]["total_rows"] == 3
            assert [row["message"] for row in data["logs"]["results"]] == [
                "token burst",
                "error spike",
                "latency high",
            ]

    def test_details_search_combines_with_type_and_pagination(
        self, auth_client, user_alert_monitor
    ):
        self._seed_three_logs(user_alert_monitor)
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/details/",
            {
                "search_text": "e",
                "type": ["critical"],
                "page_number": 0,
                "page_size": 1,
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert data["logs"]["metadata"]["total_rows"] == 2
        assert data["logs"]["metadata"]["total_pages"] == 2
        assert len(data["logs"]["results"]) == 1

    def test_get_details_pass_fail_eval_keeps_choice_suffix(
        self, auth_client, organization, workspace, observe_project
    ):
        """A monitor on a Pass/Fail-typed eval keeps its stored choice in the
        detail sheet's rendered metric name."""
        template = EvalTemplate.objects.create(
            name=f"Pass Fail Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "Pass/Fail"},
            choices=["Passed", "Failed"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=f"Pass Fail Eval Config {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Pass Fail Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Passed",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

        response = auth_client.get(f"/tracer/user-alerts/{monitor.id}/details/")
        assert response.status_code == status.HTTP_200_OK

        data = get_result(response)
        rendered = data["metric_name"]
        assert rendered == f"{eval_config.name} (Passed)"


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorUpdateAPI:
    """Tests for PATCH /tracer/user-alerts/{id}/ endpoint."""

    def test_update_monitor_unauthenticated(self, api_client, user_alert_monitor):
        """Unauthenticated requests should be rejected."""
        response = api_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {"name": "Updated Alert"},
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_update_monitor_success(self, auth_client, user_alert_monitor):
        """Update a monitor."""
        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {
                "name": "Updated Alert Name",
                "critical_threshold_value": 0.2,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.name == "Updated Alert Name"
        assert user_alert_monitor.critical_threshold_value == 0.2

    def test_partial_update_preserves_request_scoped_fields(
        self, auth_client, organization, user, user_alert_monitor
    ):
        other_workspace, _, _ = create_other_workspace_project_and_monitor(
            organization, user
        )
        other_user = User.objects.create_user(
            email=f"alert-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
            password="testpassword123",
            name="Other Alert Owner",
            organization=organization,
        )
        user_alert_monitor.created_by = user
        user_alert_monitor.save(update_fields=["created_by"])

        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {
                "name": "Scoped Alert Rename",
                "workspace": str(other_workspace.id),
                "created_by": str(other_user.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.name == "Scoped Alert Rename"
        assert user_alert_monitor.workspace_id != other_workspace.id
        assert user_alert_monitor.created_by_id == user.id

    def test_put_update_preserves_request_scoped_fields(
        self, auth_client, organization, user, observe_project, user_alert_monitor
    ):
        other_workspace, _, _ = create_other_workspace_project_and_monitor(
            organization, user
        )
        user_alert_monitor.created_by = user
        user_alert_monitor.save(update_fields=["created_by"])

        response = auth_client.put(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {
                "project": str(observe_project.id),
                "name": "Scoped Alert Replace",
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 0.25,
                "alert_frequency": 60,
                "workspace": str(other_workspace.id),
                "created_by": None,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.name == "Scoped Alert Replace"
        assert user_alert_monitor.critical_threshold_value == 0.25
        assert user_alert_monitor.workspace_id == observe_project.workspace_id
        assert user_alert_monitor.created_by_id == user.id

    def test_update_monitor_ignores_legacy_filters_when_filters_unchanged(
        self, auth_client, user_alert_monitor
    ):
        """Unrelated edits should not fail because older saved filters predate the contract."""
        user_alert_monitor.filters = {
            "span_attributes_filters": [
                {
                    "columnId": "customer_tier",
                    "filterConfig": {
                        "filterType": "text",
                        "filterOp": "equals",
                        "filterValue": "enterprise",
                        "colType": "SPAN_ATTRIBUTE",
                    },
                }
            ]
        }
        user_alert_monitor.save(update_fields=["filters"])

        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {"name": "Updated Alert Name"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    def test_update_monitor_rejects_camel_case_filter_update(
        self, auth_client, user_alert_monitor
    ):
        response = auth_client.patch(
            f"/tracer/user-alerts/{user_alert_monitor.id}/",
            {
                "filters": {
                    "span_attributes_filters": [
                        {
                            "columnId": "customer_tier",
                            "filterConfig": {
                                "filterType": "text",
                                "filterOp": "equals",
                                "filterValue": "enterprise",
                                "colType": "SPAN_ATTRIBUTE",
                            },
                        }
                    ]
                }
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_update_eval_monitor_to_system_metric_clears_eval_fields(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        custom_eval_config,
    ):
        """Changing metric types should not retain stale eval-only fields."""
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Eval Alert",
            metric_type="evaluation_metrics",
            metric=str(custom_eval_config.id),
            threshold_operator="greater_than",
            threshold_type="static",
            threshold_metric_value=None,
            critical_threshold_value=0.1,
            alert_frequency=60,
        )

        response = auth_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            {
                "project": str(observe_project.id),
                "name": "System Alert",
                "metric_type": "span_response_time",
                "metric": None,
                "threshold_metric_value": None,
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "critical_threshold_value": 5000,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        monitor.refresh_from_db()
        assert monitor.name == "System Alert"
        assert monitor.metric_type == "span_response_time"
        assert monitor.metric is None
        assert monitor.threshold_metric_value is None
        assert monitor.critical_threshold_value == 5000

    def _eval_monitor(self, organization, workspace, project, eval_config):
        return UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=project,
            name="Eval Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_operator="greater_than",
            threshold_type="static",
            threshold_metric_value="stale-choice",
            critical_threshold_value=0.9,
            warning_threshold_value=0.5,
            alert_frequency=60,
        )

    def _system_metric_body(self, project) -> dict:
        # The edit form's PATCH for a system metric: no metric keys.
        return {
            "project": str(project.id),
            "name": "Eval Alert",
            "metric_type": "count_of_errors",
            "threshold_operator": "greater_than",
            "threshold_type": "static",
            "critical_threshold_value": 10,
            "warning_threshold_value": 5,
            "alert_frequency": 60,
            "filters": {},
        }

    def test_patch_eval_monitor_to_system_metric_without_metric_keys(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        custom_eval_config,
    ):
        monitor = self._eval_monitor(
            organization, workspace, observe_project, custom_eval_config
        )

        response = auth_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            self._system_metric_body(observe_project),
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data

        monitor.refresh_from_db()
        assert monitor.metric_type == "count_of_errors"
        assert monitor.metric is None
        assert monitor.threshold_metric_value is None
        assert monitor.critical_threshold_value == 10

    def test_patch_eval_monitor_to_system_metric_rejects_sent_metric(
        self,
        auth_client,
        organization,
        workspace,
        observe_project,
        custom_eval_config,
    ):
        monitor = self._eval_monitor(
            organization, workspace, observe_project, custom_eval_config
        )
        body = self._system_metric_body(observe_project)
        body["metric"] = str(custom_eval_config.id)

        response = auth_client.patch(
            f"/tracer/user-alerts/{monitor.id}/", body, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

        monitor.refresh_from_db()
        assert monitor.metric_type == "evaluation_metrics"
        assert monitor.metric == str(custom_eval_config.id)

    @staticmethod
    def _stale_score_monitor(organization, workspace, observe_project):
        """A score-typed eval alert saved before scoring evals stopped taking a
        choice, so it still carries a stored threshold_metric_value."""
        template = EvalTemplate.objects.create(
            name=f"Score Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "score"},
            choices=["Complete", "Partial", "Incomplete"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=f"Score Eval Config {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )
        return UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Stale Score Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Incomplete",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

    def test_patch_score_eval_with_stale_choice_clears_it(
        self, auth_client, organization, workspace, observe_project
    ):
        """An unrelated edit to such an alert must not fail on the stored
        choice the client never sent; the stale value is dropped instead."""
        monitor = self._stale_score_monitor(organization, workspace, observe_project)

        response = auth_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            {"warning_threshold_value": 0.1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        monitor.refresh_from_db()
        assert monitor.warning_threshold_value == 0.1
        assert monitor.threshold_metric_value is None

    def test_patch_score_eval_with_explicit_choice_still_rejected(
        self, auth_client, organization, workspace, observe_project
    ):
        """Only the stored value is forgiven; sending a choice for a scoring
        eval is still an error."""
        monitor = self._stale_score_monitor(organization, workspace, observe_project)

        response = auth_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            {"threshold_metric_value": "Complete"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        monitor.refresh_from_db()
        assert monitor.threshold_metric_value == "Incomplete"

    def test_patch_pass_fail_eval_without_choice_keeps_stored_choice(
        self, auth_client, organization, workspace, observe_project
    ):
        """The form leaves threshold_metric_value out when it can't resolve the
        eval; a Pass/Fail alert must keep the choice it already has."""
        template = EvalTemplate.objects.create(
            name=f"Pass Fail Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "Pass/Fail"},
            choices=["Passed", "Failed"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=f"Pass Fail Eval Config {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Pass Fail Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Passed",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

        response = auth_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            {"warning_threshold_value": 0.1},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        monitor.refresh_from_db()
        assert monitor.warning_threshold_value == 0.1
        assert monitor.threshold_metric_value == "Passed"


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorDeleteAPI:
    """Tests for DELETE /tracer/user-alerts/ endpoint."""

    def test_root_delete_monitor_success(self, auth_client, user_alert_monitor):
        """Generated root detail delete should soft-delete one monitor."""
        response = auth_client.delete(f"/tracer/user-alerts/{user_alert_monitor.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.deleted is True

    def test_root_delete_rejects_other_workspace_monitor(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.delete(f"/tracer/user-alerts/{other_monitor.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        other_monitor.refresh_from_db()
        assert other_monitor.deleted is False

    def test_delete_monitor_unauthenticated(self, api_client, user_alert_monitor):
        """Unauthenticated requests should be rejected."""
        # API expects ids list in body
        response = api_client.delete(
            "/tracer/user-alerts/",
            {"ids": [str(user_alert_monitor.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_delete_monitor_success(self, auth_client, user_alert_monitor):
        """Delete a monitor."""
        # API expects ids list in body
        response = auth_client.delete(
            "/tracer/user-alerts/",
            {"ids": [str(user_alert_monitor.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.deleted is True

    def test_delete_monitor_rejects_other_workspace_monitor(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.delete(
            "/tracer/user-alerts/",
            {"ids": [str(other_monitor.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_monitor.refresh_from_db()
        assert other_monitor.deleted is False


@pytest.fixture
def monitor_signed_in_client(user, workspace):
    """Exercise the actual token and workspace-header path as a member, not Owner."""
    from rest_framework.test import APIClient

    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        level=Level.MEMBER
    )
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    ).update(level=Level.WORKSPACE_MEMBER)
    client = APIClient()
    response = client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {response.data['access']}",
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.mark.integration
@pytest.mark.api
class TestMonitorAuthenticatedWorkspaceBoundary:
    """Legacy collection DELETE and ordinary actions share the member boundary."""

    @pytest.mark.parametrize("detail", [False, True])
    def test_member_delete_monitor(
        self, monitor_signed_in_client, user_alert_monitor, detail
    ):
        path = "/tracer/user-alerts/"
        if detail:
            path += f"{user_alert_monitor.id}/"
        response = monitor_signed_in_client.delete(
            path, {"ids": [str(user_alert_monitor.id)]}, format="json"
        )
        expected = status.HTTP_204_NO_CONTENT if detail else status.HTTP_200_OK
        assert response.status_code == expected
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.deleted is True

    def test_collection_delete_preserves_foreign_workspace(
        self, monitor_signed_in_client, user_alert_monitor, organization, user
    ):
        _, _, foreign = create_other_workspace_project_and_monitor(organization, user)
        response = monitor_signed_in_client.delete(
            "/tracer/user-alerts/",
            {"ids": [str(user_alert_monitor.id), str(foreign.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        user_alert_monitor.refresh_from_db()
        foreign.refresh_from_db()
        assert user_alert_monitor.deleted is True
        assert foreign.deleted is False

    def test_member_cannot_select_unassigned_workspace(
        self, monitor_signed_in_client, organization, user
    ):
        foreign_workspace, _, foreign = create_other_workspace_project_and_monitor(
            organization, user
        )
        monitor_signed_in_client.credentials(
            HTTP_AUTHORIZATION=monitor_signed_in_client._credentials[
                "HTTP_AUTHORIZATION"
            ],
            HTTP_X_WORKSPACE_ID=str(foreign_workspace.id),
        )
        response = monitor_signed_in_client.delete(
            "/tracer/user-alerts/",
            {"ids": [str(foreign.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        foreign.refresh_from_db()
        assert foreign.deleted is False

    def test_inactive_org_membership_denies_collection_delete(
        self, monitor_signed_in_client, user_alert_monitor, user
    ):
        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            is_active=False
        )
        response = monitor_signed_in_client.delete(
            "/tracer/user-alerts/",
            {"ids": [str(user_alert_monitor.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.deleted is False

    @pytest.mark.parametrize(
        "client_fixture", ["auth_client", "monitor_signed_in_client"]
    )
    @pytest.mark.parametrize(
        "operation", ["collection-delete", "detail-delete", "bulk-mute"]
    )
    def test_viewer_cannot_mutate_monitor(
        self, request, user, workspace, user_alert_monitor, client_fixture, operation
    ):
        # force_authenticate isolates the view permission; real sign-in also
        # proves the authentication layer continues to deny Viewer writes.
        client = request.getfixturevalue(client_fixture)
        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            level=Level.VIEWER
        )
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=workspace
        ).update(level=Level.WORKSPACE_VIEWER)
        path = "/tracer/user-alerts/"
        body = {"ids": [str(user_alert_monitor.id)]}
        if operation == "bulk-mute":
            response = client.post(
                path + "bulk-mute/", {**body, "is_mute": True}, format="json"
            )
        else:
            if operation == "detail-delete":
                path += f"{user_alert_monitor.id}/"
            response = client.delete(path, body, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.deleted is False
        assert user_alert_monitor.is_mute is False

    def test_unauthenticated_detail_delete_does_not_change_monitor(
        self, api_client, user_alert_monitor
    ):
        response = api_client.delete(f"/tracer/user-alerts/{user_alert_monitor.id}/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.deleted is False

    @pytest.mark.parametrize("action", [None, 7])
    @pytest.mark.parametrize("level", [Level.WORKSPACE_VIEWER, Level.WORKSPACE_MEMBER])
    def test_invalid_post_action_keeps_member_requirement(
        self, user, workspace, organization, action, level
    ):
        from types import SimpleNamespace

        from tracer.permissions.metrics import MetricWorkspacePermission

        OrganizationMembership.no_workspace_objects.filter(user=user).update(
            level=level
        )
        WorkspaceMembership.no_workspace_objects.filter(
            user=user, workspace=workspace
        ).update(level=level)
        request = SimpleNamespace(
            user=user, workspace=workspace, organization=organization, method="POST"
        )
        allowed = MetricWorkspacePermission().has_permission(
            request, SimpleNamespace(action=action)
        )
        assert allowed is (level == Level.WORKSPACE_MEMBER)


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorBulkMuteAPI:
    """Tests for POST /tracer/user-alerts/bulk-mute/ endpoint."""

    def test_bulk_mute_unauthenticated(self, api_client, user_alert_monitor):
        """Unauthenticated requests should be rejected."""
        # API expects 'ids' not 'alert_ids'
        response = api_client.post(
            "/tracer/user-alerts/bulk-mute/",
            {"ids": [str(user_alert_monitor.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_bulk_mute_success(self, auth_client, user_alert_monitor):
        """Bulk mute multiple monitors."""
        # API expects 'ids' not 'alert_ids', 'is_mute' not 'mute'
        response = auth_client.post(
            "/tracer/user-alerts/bulk-mute/",
            {
                "ids": [str(user_alert_monitor.id)],
                "is_mute": True,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.is_mute is True

    def test_bulk_mute_rejects_other_workspace_monitor(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.post(
            "/tracer/user-alerts/bulk-mute/",
            {
                "ids": [str(other_monitor.id)],
                "is_mute": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_monitor.refresh_from_db()
        assert other_monitor.is_mute is False


def _names_with_flag(monitors, field):
    for monitor in monitors.values():
        monitor.refresh_from_db()
    return {name for name, monitor in monitors.items() if getattr(monitor, field)}


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorSelectAllFilters:
    """``select_all`` bulk actions act on the filtered list, not every alert."""

    @pytest.mark.parametrize(
        ("filters", "expected_muted"),
        [
            ({"search_text": "triggered"}, {"linked triggered"}),
            ({"status": ["healthy"]}, {"linked healthy"}),
        ],
    )
    def test_bulk_mute_select_all_applies_list_filters(
        self, auth_client, monitors_with_and_without_project, filters, expected_muted
    ):
        listed, _ = _list_monitor_rows(auth_client, **filters)
        assert set(listed) == expected_muted

        response = auth_client.post(
            "/tracer/user-alerts/bulk-mute/",
            {"select_all": True, "is_mute": True, **filters},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        muted = _names_with_flag(monitors_with_and_without_project, "is_mute")
        assert muted == expected_muted

    def test_bulk_mute_select_all_applies_project_filter(
        self, auth_client, observe_project, monitors_with_and_without_project
    ):
        response = auth_client.post(
            "/tracer/user-alerts/bulk-mute/",
            {
                "select_all": True,
                "is_mute": True,
                "project_id": [str(observe_project.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        muted = _names_with_flag(monitors_with_and_without_project, "is_mute")
        assert muted == {"linked healthy", "linked triggered"}

    def test_delete_select_all_applies_status_filter(
        self, auth_client, monitors_with_and_without_project
    ):
        response = auth_client.delete(
            "/tracer/user-alerts/",
            {"select_all": True, "status": ["triggered"]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        deleted = _names_with_flag(monitors_with_and_without_project, "deleted")
        assert deleted == {"linked triggered"}

    def test_delete_select_all_applies_search_and_exclusions(
        self, auth_client, monitors_with_and_without_project
    ):
        response = auth_client.delete(
            "/tracer/user-alerts/",
            {
                "select_all": True,
                "search_text": "unlinked",
                "exclude_ids": [
                    str(monitors_with_and_without_project["unlinked quiet"].id)
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        deleted = _names_with_flag(monitors_with_and_without_project, "deleted")
        assert deleted == {"unlinked with log"}

    @pytest.mark.parametrize(
        "filters",
        [{"metric_type": ["no_such_metric"]}, {"project_id": ["not-a-uuid"]}],
    )
    def test_delete_select_all_with_no_match_changes_nothing(
        self, auth_client, monitors_with_and_without_project, filters
    ):
        response = auth_client.delete(
            "/tracer/user-alerts/",
            {"select_all": True, **filters},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _names_with_flag(monitors_with_and_without_project, "deleted") == set()

    @pytest.mark.parametrize("search_text", ["linked triggered ", "   "])
    def test_select_all_search_matches_the_list_with_spaces(
        self, auth_client, monitors_with_and_without_project, search_text
    ):
        listed, _ = _list_monitor_rows(auth_client, search_text=search_text)

        response = auth_client.post(
            "/tracer/user-alerts/bulk-mute/",
            {"select_all": True, "is_mute": True, "search_text": search_text},
            format="json",
        )

        assert response.status_code in (
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        )
        muted = _names_with_flag(monitors_with_and_without_project, "is_mute")
        assert muted == set(listed)

    def test_delete_select_all_string_false_selects_nothing(
        self, auth_client, monitors_with_and_without_project
    ):
        response = auth_client.delete(
            "/tracer/user-alerts/",
            {"select_all": "false"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        deleted = _names_with_flag(monitors_with_and_without_project, "deleted")
        assert deleted == set()


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorDuplicateAPI:
    """Tests for POST /tracer/user-alerts/duplicate/ endpoint."""

    def test_duplicate_monitor_unauthenticated(self, api_client, user_alert_monitor):
        response = api_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(user_alert_monitor.id), "name": "Copy Alert"},
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_duplicate_monitor_success(self, auth_client, user_alert_monitor):
        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(user_alert_monitor.id), "name": "Copy Alert"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        copied_monitor = UserAlertMonitor.objects.get(name="Copy Alert")
        assert copied_monitor.id != user_alert_monitor.id
        assert copied_monitor.project == user_alert_monitor.project
        assert copied_monitor.metric_type == user_alert_monitor.metric_type
        assert (
            copied_monitor.threshold_operator == user_alert_monitor.threshold_operator
        )
        assert copied_monitor.is_mute is False

    @pytest.mark.parametrize("rule", ["earlier", "current"])
    def test_duplicate_keeps_the_threshold_rule(
        self, auth_client, user_alert_monitor, rule
    ):
        # A copy reads its thresholds in the meaning the original's are in: an
        # "earlier" provider error-rate monitor is read on the share with no
        # errors, a "current" one on the share with errors.
        user_alert_monitor.metric_type = "service_provider_error_rates"
        user_alert_monitor.threshold_rule = rule
        user_alert_monitor.save(update_fields=["metric_type", "threshold_rule"])

        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(user_alert_monitor.id), "name": f"Copy {rule}"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        copied_monitor = UserAlertMonitor.objects.get(name=f"Copy {rule}")
        assert copied_monitor.threshold_rule == rule

    def test_duplicate_keeps_the_anomaly_settings(
        self, auth_client, user_alert_monitor
    ):
        # A copy fires at the same band; it has not been checked yet.
        user_alert_monitor.threshold_type = "anomaly_detection"
        user_alert_monitor.critical_threshold_value = None
        user_alert_monitor.anomaly_std_multiplier = 2.5
        user_alert_monitor.anomaly_history_periods = 14
        user_alert_monitor.last_evaluation_state = "anomaly"
        user_alert_monitor.last_evaluation_at = timezone.now()
        user_alert_monitor.save()

        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(user_alert_monitor.id), "name": "Copy anomaly"},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        copied_monitor = UserAlertMonitor.objects.get(name="Copy anomaly")
        assert copied_monitor.threshold_type == "anomaly_detection"
        assert copied_monitor.anomaly_std_multiplier == 2.5
        assert copied_monitor.anomaly_history_periods == 14
        assert copied_monitor.last_evaluation_state == ""
        assert copied_monitor.last_evaluation_at is None

    def test_duplicate_monitor_rejects_duplicate_name(
        self, auth_client, user_alert_monitor
    ):
        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(user_alert_monitor.id), "name": user_alert_monitor.name},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_duplicate_monitor_not_found(self, auth_client):
        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(uuid.uuid4()), "name": "Copy Alert"},
            format="json",
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_duplicate_monitor_rejects_other_workspace_monitor(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(other_monitor.id), "name": "Cross Workspace Copy"},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not UserAlertMonitor.no_workspace_objects.filter(
            name="Cross Workspace Copy"
        ).exists()

    def test_duplicate_drops_stale_choice_on_score_eval(
        self, auth_client, organization, workspace, observe_project
    ):
        """A monitor saved before this branch may still carry a stored
        threshold_metric_value on a score-typed eval. Duplicating it must not
        copy that stale value onto the new row."""
        template = EvalTemplate.objects.create(
            name=f"Score Eval {uuid.uuid4().hex[:8]}",
            description="A test evaluation template",
            organization=organization,
            workspace=workspace,
            config={"output": "score"},
            choices=["Complete", "Partial", "Incomplete"],
        )
        eval_config = CustomEvalConfig.objects.create(
            name=f"Score Eval Config {uuid.uuid4().hex[:8]}",
            project=observe_project,
            eval_template=template,
            config={"threshold": 0.8},
            mapping={"input": "input", "output": "output"},
            filters={},
        )
        monitor = UserAlertMonitor.objects.create(
            organization=organization,
            workspace=workspace,
            project=observe_project,
            name="Stale Score Alert",
            metric_type="evaluation_metrics",
            metric=str(eval_config.id),
            threshold_metric_value="Incomplete",
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.15,
            alert_frequency=60,
        )

        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(monitor.id), "name": "Stale Score Alert Copy"},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        copied_monitor = UserAlertMonitor.objects.get(name="Stale Score Alert Copy")
        assert copied_monitor.threshold_metric_value is None

    def test_duplicate_monitor_refused_at_plan_limit(
        self, auth_client, organization, user_alert_monitor
    ):
        def _enforce_limit(resource, *, org_id, current_count):
            if current_count >= 1:
                raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

        with patch("tfc.ee_gating.check_ee_can_create", side_effect=_enforce_limit):
            response = auth_client.post(
                "/tracer/user-alerts/duplicate/",
                {"id": str(user_alert_monitor.id), "name": "Limit Copy"},
                format="json",
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert not UserAlertMonitor.no_workspace_objects.filter(
            name="Limit Copy"
        ).exists()
        assert (
            UserAlertMonitor.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 1
        )

    def test_duplicate_monitor_limit_counts_whole_org(
        self, auth_client, organization, user, user_alert_monitor
    ):
        create_other_workspace_project_and_monitor(organization, user)
        observed_counts = []

        def _enforce_limit(resource, *, org_id, current_count):
            observed_counts.append(current_count)
            if current_count >= 2:
                raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

        with patch("tfc.ee_gating.check_ee_can_create", side_effect=_enforce_limit):
            response = auth_client.post(
                "/tracer/user-alerts/duplicate/",
                {"id": str(user_alert_monitor.id), "name": "Org Limit Copy"},
                format="json",
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert observed_counts == [2]
        assert (
            UserAlertMonitor.no_workspace_objects.filter(
                organization=organization
            ).count()
            == 2
        )


@pytest.mark.django_db
def test_omega_defaults_deferred_uses_live_monitor_count(
    organization, user, observe_project, user_alert_monitor
):
    """The Omega batch quota counts live monitors in every workspace."""
    from tracer.services.omega_deployments.ensure.quota import defaults_deferred
    from tracer.utils.monitor import live_monitor_count

    create_other_workspace_project_and_monitor(organization, user)
    UserAlertMonitor.no_workspace_objects.create(
        organization=organization,
        workspace=observe_project.workspace,
        project=observe_project,
        name=f"Deleted Alert {uuid.uuid4().hex[:8]}",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
        deleted=True,
    )
    observed = []

    def _record(resource, *, org_id, current_count):
        observed.append(current_count)

    with patch(
        "tracer.services.omega_deployments.ensure.quota.check_ee_can_create",
        side_effect=_record,
    ):
        assert defaults_deferred(str(organization.id), 2) is None

    assert live_monitor_count(organization.id) == 2
    assert observed == [3]


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorMetricOptionsAPI:
    """Tests for GET /tracer/user-alerts/metric-options/ endpoint."""

    def test_metric_options_unauthenticated(self, api_client, observe_project):
        response = api_client.get(
            "/tracer/user-alerts/metric-options/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_metric_options_success(self, auth_client, observe_project):
        response = auth_client.get(
            "/tracer/user-alerts/metric-options/",
            {"project_id": str(observe_project.id)},
        )
        assert response.status_code == status.HTTP_200_OK

        options = get_result(response)
        span_response_time = next(
            option for option in options if option["id"] == "span_response_time"
        )
        assert span_response_time == {
            "id": "span_response_time",
            "name": "Span response time",
            "metric_type": "span_response_time",
            "output_type": "system_metric",
        }
        assert all(option["metric_type"] != "system_metric" for option in options)

    def test_metric_options_requires_project_id(self, auth_client):
        response = auth_client.get("/tracer/user-alerts/metric-options/")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_metric_options_rejects_other_workspace_project(
        self, auth_client, organization, user
    ):
        _, other_project, _ = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.get(
            "/tracer/user-alerts/metric-options/",
            {"project_id": str(other_project.id)},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorGraphAPI:
    """Tests for GET /tracer/user-alerts/{id}/graph/ endpoint."""

    def test_get_graph_unauthenticated(self, api_client, user_alert_monitor):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(f"/tracer/user-alerts/{user_alert_monitor.id}/graph/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_get_graph_success(self, auth_client, user_alert_monitor):
        """Get graph data for a monitor."""
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/graph/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert isinstance(data, dict) or isinstance(data, list)

    def test_get_graph_invalid_config_is_400(self, auth_client, user_alert_monitor):
        """A monitor with unparseable stored filters is a client error (400)."""
        user_alert_monitor.filters = {
            "span_attributes_filters": [
                {
                    "column_id": "x",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "nonsense_op",
                        "filter_value": "v",
                    },
                }
            ]
        }
        user_alert_monitor.save()
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/graph/"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_graph_projectless_monitor_is_400(
        self, auth_client, user_alert_monitor
    ):
        """A monitor with no project is a config error (400), not a CH 500."""
        user_alert_monitor.project = None
        user_alert_monitor.save()
        response = auth_client.get(
            f"/tracer/user-alerts/{user_alert_monitor.id}/graph/"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_graph_ch_failure_is_500_without_leak(
        self, auth_client, user_alert_monitor
    ):
        """A ClickHouse failure is a 5xx with a generic body (no SQL/host leak)."""
        from unittest import mock

        secret = "clickhouse://internal-host:9000 SELECT secret_table"
        with mock.patch(
            "tracer.views.monitor.get_graph_data", side_effect=RuntimeError(secret)
        ):
            response = auth_client.get(
                f"/tracer/user-alerts/{user_alert_monitor.id}/graph/"
            )
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert secret not in response.content.decode()


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorPreviewGraphAPI:
    """Tests for POST /tracer/user-alerts/preview-graph/ endpoint."""

    def test_preview_graph_unauthenticated(self, api_client, observe_project):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/user-alerts/preview-graph/",
            {
                "project": str(observe_project.id),
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_preview_graph_success(self, auth_client, observe_project):
        """Preview graph for a new monitor config."""
        response = auth_client.post(
            "/tracer/user-alerts/preview-graph/",
            {
                "project": str(observe_project.id),
                "metric_type": "count_of_errors",
                "threshold_operator": "greater_than",
                "threshold_type": "static",
                "alert_frequency": 60,
                "critical_threshold_value": 0.1,  # Required field
            },
            format="json",
        )
        # May return 200 or 400 depending on additional required fields
        assert response.status_code in [status.HTTP_200_OK, status.HTTP_400_BAD_REQUEST]


# =====================
# Alert Logs Tests
# =====================


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorLogRootAPI:
    """Tests for generated /tracer/user-alert-logs/ root CRUD aliases."""

    def test_root_list_logs_excludes_other_workspace_logs(
        self, auth_client, organization, user, user_alert_log
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )
        other_log = UserAlertMonitorLog.no_workspace_objects.create(
            alert=other_monitor,
            type="critical",
            message="Other workspace alert",
            resolved=False,
        )

        response = auth_client.get("/tracer/user-alert-logs/")

        assert response.status_code == status.HTTP_200_OK
        ids = {row["id"] for row in get_result_rows(response)}
        assert str(user_alert_log.id) in ids
        assert str(other_log.id) not in ids

    def test_root_create_log_success(self, auth_client, user_alert_monitor):
        response = auth_client.post(
            "/tracer/user-alert-logs/",
            {
                "alert": str(user_alert_monitor.id),
                "type": "critical",
                "message": "Generated root log",
                "resolved": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        log = UserAlertMonitorLog.objects.get(message="Generated root log")
        assert log.alert_id == user_alert_monitor.id

    def test_root_create_rejects_other_workspace_alert(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )

        response = auth_client.post(
            "/tracer/user-alert-logs/",
            {
                "alert": str(other_monitor.id),
                "type": "critical",
                "message": "Cross workspace log",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not UserAlertMonitorLog.no_workspace_objects.filter(
            message="Cross workspace log"
        ).exists()

    def test_root_read_update_patch_delete_log_success(
        self, auth_client, user_alert_monitor, user_alert_log
    ):
        read_response = auth_client.get(f"/tracer/user-alert-logs/{user_alert_log.id}/")
        assert read_response.status_code == status.HTTP_200_OK
        assert get_result(read_response)["id"] == str(user_alert_log.id)

        put_response = auth_client.put(
            f"/tracer/user-alert-logs/{user_alert_log.id}/",
            {
                "alert": str(user_alert_monitor.id),
                "type": "warning",
                "message": "Updated generated root log",
                "resolved": True,
            },
            format="json",
        )
        assert put_response.status_code == status.HTTP_200_OK
        user_alert_log.refresh_from_db()
        assert user_alert_log.type == "warning"
        assert user_alert_log.message == "Updated generated root log"
        assert user_alert_log.resolved is True

        patch_response = auth_client.patch(
            f"/tracer/user-alert-logs/{user_alert_log.id}/",
            {"message": "Patched generated root log"},
            format="json",
        )
        assert patch_response.status_code == status.HTTP_200_OK
        user_alert_log.refresh_from_db()
        assert user_alert_log.message == "Patched generated root log"

        delete_response = auth_client.delete(
            f"/tracer/user-alert-logs/{user_alert_log.id}/"
        )
        assert delete_response.status_code == status.HTTP_204_NO_CONTENT
        user_alert_log.refresh_from_db()
        assert user_alert_log.deleted is True

    def test_root_read_rejects_other_workspace_log(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )
        other_log = UserAlertMonitorLog.no_workspace_objects.create(
            alert=other_monitor,
            type="critical",
            message="Other workspace alert",
            resolved=False,
        )

        response = auth_client.get(f"/tracer/user-alert-logs/{other_log.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorLogListAllAPI:
    """Tests for GET /tracer/user-alert-logs/all/ endpoint."""

    def test_list_all_logs_unauthenticated(self, api_client):
        """Unauthenticated requests should be rejected."""
        response = api_client.get("/tracer/user-alert-logs/all/")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_list_all_logs_success(self, auth_client, user_alert_log):
        """List all alert logs."""
        response = auth_client.get("/tracer/user-alert-logs/all/")
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert isinstance(data, list)

    def test_list_all_supports_bounded_limit_and_offset(
        self, auth_client, user_alert_log
    ):
        for index in range(2):
            UserAlertMonitorLog.no_workspace_objects.create(
                alert=user_alert_log.alert,
                type="critical",
                message=f"Additional alert {index}",
                resolved=False,
            )

        response = auth_client.get(
            "/tracer/user-alert-logs/all/", {"limit": 1, "offset": 1}
        )

        assert response.status_code == status.HTTP_200_OK
        assert isinstance(get_result(response), list)
        assert len(get_result(response)) == 1

    def test_list_all_joins_resolved_user_organization(
        self, auth_client, user_alert_log, user
    ):
        user_alert_log.resolved = True
        user_alert_log.resolved_by = user
        user_alert_log.save(update_fields=["resolved", "resolved_by"])

        with CaptureQueriesContext(connection) as queries:
            response = auth_client.get("/tracer/user-alert-logs/all/", {"limit": 1})

        assert response.status_code == status.HTTP_200_OK
        log_table = UserAlertMonitorLog._meta.db_table
        log_queries = [query["sql"] for query in queries if log_table in query["sql"]]
        assert any('"accounts_organization"' in sql for sql in log_queries)

    def test_list_all_excludes_other_workspace_logs(
        self, auth_client, organization, user, user_alert_log
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )
        other_log = UserAlertMonitorLog.no_workspace_objects.create(
            alert=other_monitor,
            type="critical",
            message="Other workspace alert",
            resolved=False,
        )

        response = auth_client.get("/tracer/user-alert-logs/all/")

        assert response.status_code == status.HTTP_200_OK
        ids = {row["id"] for row in get_result(response)}
        assert str(user_alert_log.id) in ids
        assert str(other_log.id) not in ids


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorLogListForAlertAPI:
    """Tests for GET /tracer/user-alert-logs/{id}/list/ endpoint."""

    def test_list_logs_for_alert_unauthenticated(self, api_client, user_alert_monitor):
        """Unauthenticated requests should be rejected."""
        response = api_client.get(
            f"/tracer/user-alert-logs/{user_alert_monitor.id}/list/"
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_list_logs_for_alert_success(
        self, auth_client, user_alert_monitor, user_alert_log
    ):
        """List logs for a specific alert."""
        response = auth_client.get(
            f"/tracer/user-alert-logs/{user_alert_monitor.id}/list/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = get_result(response)
        assert isinstance(data, list)

    def test_list_logs_for_alert_supports_bounded_limit_and_offset(
        self, auth_client, user_alert_monitor, user_alert_log
    ):
        for index in range(2):
            UserAlertMonitorLog.no_workspace_objects.create(
                alert=user_alert_monitor,
                type="critical",
                message=f"Additional alert log {index}",
                resolved=False,
            )

        response = auth_client.get(
            f"/tracer/user-alert-logs/{user_alert_monitor.id}/list/",
            {"limit": 1, "offset": 1},
        )

        assert response.status_code == status.HTTP_200_OK
        assert isinstance(get_result(response), list)
        assert len(get_result(response)) == 1

    def test_list_logs_for_alert_excludes_other_workspace_alert(
        self, auth_client, organization, user
    ):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )
        UserAlertMonitorLog.no_workspace_objects.create(
            alert=other_monitor,
            type="critical",
            message="Other workspace alert",
            resolved=False,
        )

        response = auth_client.get(f"/tracer/user-alert-logs/{other_monitor.id}/list/")

        assert response.status_code == status.HTTP_200_OK
        assert get_result(response) == []


@pytest.mark.integration
@pytest.mark.api
class TestUserAlertMonitorLogResolveAPI:
    """Tests for POST /tracer/user-alert-logs/resolve/ endpoint."""

    def test_resolve_logs_unauthenticated(self, api_client, user_alert_log):
        """Unauthenticated requests should be rejected."""
        response = api_client.post(
            "/tracer/user-alert-logs/resolve/",
            {"log_ids": [str(user_alert_log.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_resolve_logs_success(self, auth_client, user_alert_log):
        """Resolve alert logs."""
        response = auth_client.post(
            "/tracer/user-alert-logs/resolve/",
            {"log_ids": [str(user_alert_log.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        user_alert_log.refresh_from_db()
        assert user_alert_log.resolved is True

    def test_resolve_rejects_other_workspace_log(self, auth_client, organization, user):
        _, _, other_monitor = create_other_workspace_project_and_monitor(
            organization, user
        )
        other_log = UserAlertMonitorLog.no_workspace_objects.create(
            alert=other_monitor,
            type="critical",
            message="Other workspace alert",
            resolved=False,
        )

        response = auth_client.post(
            "/tracer/user-alert-logs/resolve/",
            {"log_ids": [str(other_log.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        other_log.refresh_from_db()
        assert other_log.resolved is False

    def test_resolve_multiple_logs(self, auth_client, user_alert_monitor):
        """Resolve multiple alert logs."""
        # Create multiple logs with correct field names
        log1 = UserAlertMonitorLog.objects.create(
            alert=user_alert_monitor,
            type="critical",
            message="Alert 1",
            resolved=False,
        )
        log2 = UserAlertMonitorLog.objects.create(
            alert=user_alert_monitor,
            type="warning",
            message="Alert 2",
            resolved=False,
        )

        response = auth_client.post(
            "/tracer/user-alert-logs/resolve/",
            {"log_ids": [str(log1.id), str(log2.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        log1.refresh_from_db()
        log2.refresh_from_db()
        assert log1.resolved is True
        assert log2.resolved is True

    def test_resolve_sets_timezone_aware_resolved_at_on_non_utc_host(
        self, auth_client, user_alert_log, non_utc_host_tz
    ):
        """`resolved_at` is real UTC even when the host wall clock is not UTC.

        The bulk resolver used to write `datetime.now()`, a naive local wall
        clock. Django labels a naive value with `settings.TIME_ZONE`, so it is
        stored and read back as an aware datetime that is wrong by the host's
        UTC offset. Reverting the fix fails the instant assertion by 5h30m.
        """
        before = timezone.now()

        response = auth_client.post(
            "/tracer/user-alert-logs/resolve/",
            {"log_ids": [str(user_alert_log.id)]},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        after = timezone.now()
        user_alert_log.refresh_from_db()

        assert user_alert_log.resolved is True
        assert user_alert_log.resolved_at is not None
        # Timezone-aware UTC, as the field declares.
        assert user_alert_log.resolved_at.tzinfo is not None
        assert user_alert_log.resolved_at.utcoffset() == timedelta(0)
        # And the instant itself is correct, not shifted by the host offset.
        assert before <= user_alert_log.resolved_at <= after


@pytest.mark.django_db
class TestMonitorViewHardening:
    """Pagination input guard + preview-graph config-error mapping."""

    def test_list_non_integer_page_params_is_400(self, auth_client, observe_project):
        response = auth_client.get("/tracer/user-alerts/?page_number=abc")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        response = auth_client.get("/tracer/user-alerts/?page_size=abc")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_preview_graph_deleted_eval_config_is_400(
        self, auth_client, observe_project
    ):
        # Real path, no mocks: build_monitor_ch_builder raises for the missing
        # eval config, so the graph surfaces the misconfig instead of
        # rendering silently empty.
        payload = {
            "project": str(observe_project.id),
            "metric_type": "evaluation_metrics",
            "metric": "22222222-2222-2222-2222-222222222222",
            "threshold_operator": "greater_than",
            "threshold_type": "static",
            "critical_threshold_value": 0.15,
            "alert_frequency": 60,
        }
        response = auth_client.post(
            "/tracer/user-alerts/preview-graph/", payload, format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_preview_graph_config_error_is_400(self, auth_client, observe_project):
        from unittest import mock

        from tracer.utils.monitor import MonitorConfigError

        payload = {
            "project": str(observe_project.id),
            "metric_type": "count_of_errors",
            "threshold_operator": "greater_than",
            "threshold_type": "static",
            "critical_threshold_value": 0.15,
            "alert_frequency": 60,
        }
        with mock.patch(
            "tracer.views.monitor.get_graph_data",
            side_effect=MonitorConfigError("bad stored filter"),
        ):
            response = auth_client.post(
                "/tracer/user-alerts/preview-graph/", payload, format="json"
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
