"""
SDK Simulation Analytics API Tests

Tests for the three simulation analytics endpoints:
- GET /sdk/api/v1/simulation/metrics/
- GET /sdk/api/v1/simulation/runs/
- GET /sdk/api/v1/simulation/analytics/

These endpoints use APIKeyAuthentication (x-api-key / x-secret-key headers).
"""

import json
import uuid
from decimal import Decimal
from itertools import permutations
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey, User
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.evals_metric import EvalTemplate
from model_hub.utils.eval_template_visibility import visible_eval_template_q
from sdk.views.analytics import SimulationAnalyticsView
from simulate.models import CallExecution, SimulateEvalConfig, TestExecution
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.services.run_results_v3_queries import build_run_analytics
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def api_key(organization, user, db):
    """Create an API key for testing SDK endpoints."""
    api_key, _ = OrgApiKey.objects.get_or_create(
        organization=organization,
        user=user,
        defaults={
            "api_key": "test_analytics_api_key",
            "secret_key": "test_analytics_secret_key",
            "name": "Analytics Test API Key",
            "enabled": True,
            "type": "user",
        },
    )
    return api_key


@pytest.fixture
def sdk_client(api_client, api_key):
    """API client with SDK API key headers."""
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    return api_client


@pytest.fixture
def scenario(organization, workspace, db):
    """Create a test scenario."""
    return Scenarios.objects.create(
        name="Test Scenario",
        description="A test scenario",
        source="test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def run_test(organization, workspace, db):
    """Create a test RunTest."""
    return RunTest.objects.create(
        name="test-run",
        description="Test run",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def test_execution(run_test, db):
    """Create a test TestExecution."""
    return TestExecution.objects.create(
        run_test=run_test,
        status="completed",
        total_calls=3,
        completed_calls=2,
        failed_calls=1,
        started_at=timezone.now(),
        completed_at=timezone.now(),
        eval_explanation_summary={"summary": "test summary data"},
        eval_explanation_summary_status="completed",
    )


@pytest.fixture
def call_execution(test_execution, scenario, db):
    """Create a test CallExecution with metrics."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status="completed",
        duration_seconds=120,
        cost_cents=50,
        stt_cost_cents=10,
        llm_cost_cents=30,
        tts_cost_cents=10,
        avg_agent_latency_ms=250,
        response_time_ms=300,
        user_wpm=150.0,
        bot_wpm=140.0,
        talk_ratio=0.8,
        user_interruption_count=2,
        user_interruption_rate=0.5,
        ai_interruption_count=1,
        ai_interruption_rate=0.2,
        avg_stop_time_after_interruption_ms=500,
        overall_score=85.0,
        started_at=timezone.now(),
        completed_at=timezone.now(),
        call_summary="Test call summary",
        ended_reason="completed",
        eval_outputs={
            "eval-config-1": {
                "name": "Accuracy",
                "output": "Passed",
                "output_type": "Pass/Fail",
            },
            "eval-config-2": {
                "name": "Fluency",
                "output": 0.9,
                "output_type": "score",
            },
        },
        conversation_metrics_data={
            "total_tokens": 1500,
            "input_tokens": 800,
            "output_tokens": 700,
            "avg_latency_ms": 200.0,
            "turn_count": 10,
            "csat_score": 4.5,
        },
    )


@pytest.fixture
def second_call_execution(test_execution, scenario, db):
    """Create a second CallExecution for pagination/aggregation tests."""
    return CallExecution.objects.create(
        test_execution=test_execution,
        scenario=scenario,
        status="completed",
        duration_seconds=90,
        cost_cents=40,
        avg_agent_latency_ms=200,
        response_time_ms=280,
        user_wpm=130.0,
        bot_wpm=120.0,
        talk_ratio=0.7,
        overall_score=80.0,
        started_at=timezone.now(),
        completed_at=timezone.now(),
        eval_outputs={
            "eval-config-1": {
                "name": "Accuracy",
                "output": "Failed",
                "output_type": "Pass/Fail",
            },
        },
    )


@pytest.fixture
def another_org(db):
    """Create a second organization for cross-org tests."""
    return Organization.objects.create(name="Other Organization")


# Stub for the raw SQL that get_kpi_metrics_query returns.
# The cursor mock must expose .description and .fetchone/.fetchall.
FAKE_KPI_COLUMNS = [
    "total_calls",
    "pending_calls",
    "queued_calls",
    "failed_calls",
    "completed_calls",
    "connected_voice_calls",
    "avg_score",
    "avg_response",
    "total_duration",
    "avg_agent_latency",
    "avg_user_interruption_count",
    "avg_user_interruption_rate",
    "avg_user_wpm",
    "avg_bot_wpm",
    "avg_talk_ratio",
    "avg_ai_interruption_count",
    "avg_ai_interruption_rate",
    "avg_stop_time",
    "avg_total_tokens",
    "avg_input_tokens",
    "avg_output_tokens",
    "avg_chat_latency_ms",
    "avg_turn_count",
    "avg_csat_score",
]

FAKE_KPI_ROW = (
    3,  # total_calls
    0,  # pending_calls
    0,  # queued_calls
    1,  # failed_calls
    2,  # completed_calls
    2,  # connected_voice_calls
    82.5,  # avg_score
    290,  # avg_response
    210,  # total_duration
    225,  # avg_agent_latency
    2,  # avg_user_interruption_count
    0.5,  # avg_user_interruption_rate
    140,  # avg_user_wpm
    130,  # avg_bot_wpm
    0.75,  # avg_talk_ratio
    1,  # avg_ai_interruption_count
    0.2,  # avg_ai_interruption_rate
    500,  # avg_stop_time
    1500,  # avg_total_tokens
    800,  # avg_input_tokens
    700,  # avg_output_tokens
    200,  # avg_chat_latency_ms
    10,  # avg_turn_count
    4.5,  # avg_csat_score
)


def _build_mock_cursor(description_columns, rows, single=True):
    """Build a mock cursor context manager that returns the given data."""
    cursor = MagicMock()
    cursor.description = [(col,) for col in description_columns]
    if single:
        cursor.fetchone.return_value = rows
    else:
        cursor.fetchall.return_value = rows
    return cursor


# ---------------------------------------------------------------------------
# URL constants
# ---------------------------------------------------------------------------

METRICS_URL = "/sdk/api/v1/simulation/metrics/"
RUNS_URL = "/sdk/api/v1/simulation/runs/"
ANALYTICS_URL = "/sdk/api/v1/simulation/analytics/"


# ===========================================================================
# Authentication tests (shared across all 3 endpoints)
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsAuth:
    """Authentication tests shared across all simulation analytics endpoints."""

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL, ANALYTICS_URL])
    def test_unauthenticated_request_is_rejected(self, api_client, url):
        """Request without any credentials returns 401 before business validation."""
        response = api_client.get(url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL, ANALYTICS_URL])
    def test_invalid_api_key_returns_401(self, api_client, url):
        """Request with invalid API key returns 401."""
        api_client.credentials(
            HTTP_X_API_KEY="invalid_key",
            HTTP_X_SECRET_KEY="invalid_secret",
        )
        response = api_client.get(url)
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_valid_api_key_passes_auth_on_metrics(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """Valid API key returns 200 for metrics endpoint."""
        with patch("sdk.views.analytics.connection") as mock_conn:
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
            response = sdk_client.get(
                METRICS_URL,
                {"execution_id": str(test_execution.id)},
            )
        assert response.status_code == status.HTTP_200_OK

    def test_valid_api_key_passes_auth_on_runs(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """Valid API key returns 200 for runs endpoint."""
        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions") as mock_calls,
            patch("sdk.views.analytics._build_template_statistics") as mock_stats,
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))
            mock_calls.return_value = []
            mock_stats.return_value = {}
            response = sdk_client.get(
                RUNS_URL,
                {"execution_id": str(test_execution.id)},
            )
        assert response.status_code == status.HTTP_200_OK

    def test_valid_api_key_passes_auth_on_analytics(
        self, sdk_client, run_test, test_execution
    ):
        """Valid API key returns 200 for analytics endpoint."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id)},
        )
        assert response.status_code == status.HTTP_200_OK


# ===========================================================================
# Input validation tests (shared across all 3 endpoints)
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsInputValidation:
    """Input validation tests for simulation analytics endpoints."""

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL])
    def test_no_params_returns_400(self, sdk_client, url):
        """Request without any query params returns 400."""
        response = sdk_client.get(url)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_analytics_no_params_returns_400(self, sdk_client):
        """Analytics endpoint with no params returns 400."""
        response = sdk_client.get(ANALYTICS_URL)
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL, ANALYTICS_URL])
    def test_invalid_uuid_execution_id_returns_400(self, sdk_client, url):
        """Invalid UUID for execution_id returns 400."""
        response = sdk_client.get(url, {"execution_id": "not-a-uuid"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL])
    def test_invalid_uuid_call_execution_id_returns_400(self, sdk_client, url):
        """Invalid UUID for call_execution_id returns 400."""
        response = sdk_client.get(url, {"call_execution_id": "invalid"})
        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ===========================================================================
# Not found tests
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsNotFound:
    """Not-found tests for simulation analytics endpoints."""

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL])
    def test_nonexistent_call_execution_id_returns_404(self, sdk_client, url):
        """Non-existent call_execution_id returns 404."""
        fake_id = str(uuid.uuid4())
        response = sdk_client.get(url, {"call_execution_id": fake_id})
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL, ANALYTICS_URL])
    def test_nonexistent_execution_id_returns_404(self, sdk_client, url):
        """Non-existent execution_id returns 404."""
        fake_id = str(uuid.uuid4())
        response = sdk_client.get(url, {"execution_id": fake_id})
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL])
    def test_nonexistent_run_test_name_returns_404(self, sdk_client, url):
        """Non-existent run_test_name returns 404."""
        response = sdk_client.get(url, {"run_test_name": "nonexistent-run"})
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_analytics_nonexistent_run_test_name_returns_404(self, sdk_client):
        """Analytics endpoint with non-existent run_test_name returns 404."""
        response = sdk_client.get(ANALYTICS_URL, {"run_test_name": "nonexistent-run"})
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_cross_org_execution_id_returns_404(
        self, sdk_client, another_org, workspace, db
    ):
        """Execution belonging to another org returns 404 (org isolation)."""
        other_run_test = RunTest.objects.create(
            name="other-org-run",
            organization=another_org,
            workspace=None,
        )
        other_execution = TestExecution.objects.create(
            run_test=other_run_test,
            status="completed",
        )
        response = sdk_client.get(
            METRICS_URL, {"execution_id": str(other_execution.id)}
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_cross_org_call_execution_returns_404(
        self, sdk_client, another_org, scenario, db
    ):
        """Call execution belonging to another org returns 404."""
        other_run_test = RunTest.objects.create(
            name="other-org-run",
            organization=another_org,
            workspace=None,
        )
        other_execution = TestExecution.objects.create(
            run_test=other_run_test,
            status="completed",
        )
        other_call = CallExecution.objects.create(
            test_execution=other_execution,
            scenario=scenario,
            status="completed",
        )
        response = sdk_client.get(
            METRICS_URL, {"call_execution_id": str(other_call.id)}
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND


def _create_workspace_member_client(organization, creator, workspace_name, key_prefix):
    """Create a non-default workspace, a member limited to it, and a bound key."""
    ws = Workspace.no_workspace_objects.create(
        name=workspace_name,
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )
    member = User.objects.create_user(
        email=f"{key_prefix}-{uuid.uuid4().hex[:8]}@example.test",
        password="testpassword123",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=ws,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=ws,
        user=member,
        api_key=f"{key_prefix}_api_{uuid.uuid4().hex[:8]}",
        secret_key=f"{key_prefix}_secret_{uuid.uuid4().hex[:8]}",
        name=f"{workspace_name} key",
        enabled=True,
        type="user",
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return ws, client


def _create_completed_simulation(
    organization, ws, tag, *, cost_cents, latency_ms, duration_seconds
):
    """Create a completed RunTest, TestExecution, and CallExecution with markers."""
    scenario = Scenarios.no_workspace_objects.create(
        name=f"{tag}-scenario-marker",
        description=f"Scenario for {tag}",
        source="test source",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=ws,
    )
    run_test = RunTest.no_workspace_objects.create(
        name=f"{tag}-run-marker",
        description=f"Run for {tag}",
        organization=organization,
        workspace=ws,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status="completed",
        total_calls=1,
        completed_calls=1,
        failed_calls=0,
        started_at=timezone.now(),
        completed_at=timezone.now(),
        eval_explanation_summary={"summary": f"{tag}-summary-marker"},
        eval_explanation_summary_status="completed",
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        duration_seconds=duration_seconds,
        cost_cents=cost_cents,
        stt_cost_cents=10,
        llm_cost_cents=cost_cents - 20,
        tts_cost_cents=10,
        avg_agent_latency_ms=latency_ms,
        response_time_ms=latency_ms + 50,
        user_wpm=150.0,
        bot_wpm=140.0,
        talk_ratio=0.8,
        overall_score=85.0,
        started_at=timezone.now(),
        completed_at=timezone.now(),
        call_summary=f"{tag}-call-summary-marker",
        ended_reason="completed",
        eval_outputs={
            f"eval-{tag}": {
                "name": f"{tag}-eval-marker",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
        },
    )
    return {
        "execution_id": str(execution.id),
        "call_execution_id": str(call.id),
        "cost_marker": str(cost_cents),
        "duration_marker": str(duration_seconds),
        "call_summary_marker": f"{tag}-call-summary-marker",
        "eval_marker": f"{tag}-eval-marker",
        "summary_marker": f"{tag}-summary-marker",
    }


DETAIL_ISOLATION_BRANCHES = [
    (METRICS_URL, "call_execution_id", "cost_marker"),
    (METRICS_URL, "execution_id", "duration_marker"),
    (RUNS_URL, "call_execution_id", "call_summary_marker"),
    (RUNS_URL, "execution_id", "eval_marker"),
    (ANALYTICS_URL, "execution_id", "summary_marker"),
]


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsWorkspaceIsolation:
    """Workspace-bound API keys only read simulation detail records in their scope."""

    @pytest.mark.parametrize(
        ("url", "param_name", "marker_key"),
        DETAIL_ISOLATION_BRANCHES,
    )
    def test_sibling_workspace_detail_isolation(
        self, organization, user, url, param_name, marker_key
    ):
        """Reader bound to workspace A cannot read workspace B detail records."""
        clear_workspace_context()
        ws_a, client_a = _create_workspace_member_client(
            organization, user, "Workspace A", "ws_a_reader"
        )
        ws_b, client_b = _create_workspace_member_client(
            organization, user, "Workspace B", "ws_b_reader"
        )
        records_a = _create_completed_simulation(
            organization,
            ws_a,
            "ws-a",
            cost_cents=111111,
            latency_ms=1234,
            duration_seconds=4545,
        )
        records_b = _create_completed_simulation(
            organization,
            ws_b,
            "ws-b",
            cost_cents=777777,
            latency_ms=4321,
            duration_seconds=321321,
        )

        # Workspace B reader accesses B's record and receives B's synthetic marker.
        bob_resp = client_b.get(url, {param_name: records_b[param_name]})
        assert bob_resp.status_code == status.HTTP_200_OK
        bob_body = bob_resp.content.decode()
        assert records_b[marker_key] in bob_body
        assert records_b[param_name] in bob_body

        # Workspace A reader is denied B's record without exposing B's marker.
        alice_cross = client_a.get(url, {param_name: records_b[param_name]})
        assert alice_cross.status_code == status.HTTP_404_NOT_FOUND
        alice_cross_body = alice_cross.content.decode()
        assert records_b[marker_key] not in alice_cross_body
        assert records_b[param_name] not in alice_cross_body

        # Workspace A reader retains access to A's own record.
        alice_own = client_a.get(url, {param_name: records_a[param_name]})
        assert alice_own.status_code == status.HTTP_200_OK
        alice_own_body = alice_own.content.decode()
        assert records_a[marker_key] in alice_own_body
        assert records_a[param_name] in alice_own_body

        # Workspace B reader cannot read A's record either.
        bob_cross = client_b.get(url, {param_name: records_a[param_name]})
        assert bob_cross.status_code == status.HTTP_404_NOT_FOUND
        bob_cross_body = bob_cross.content.decode()
        assert records_a[marker_key] not in bob_cross_body
        assert records_a[param_name] not in bob_cross_body

    @pytest.mark.parametrize(
        ("url", "param_name", "marker_key"),
        DETAIL_ISOLATION_BRANCHES,
    )
    def test_default_workspace_key_isolates_sibling_and_cross_org_records(
        self, sdk_client, organization, another_org, user, url, param_name, marker_key
    ):
        """Default-workspace key sees same-org legacy rows, not sibling or other org."""
        clear_workspace_context()
        ws_b = Workspace.no_workspace_objects.create(
            name="Sibling Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        sibling = _create_completed_simulation(
            organization,
            ws_b,
            "sibling",
            cost_cents=666666,
            latency_ms=3456,
            duration_seconds=65432,
        )
        same_org_legacy = _create_completed_simulation(
            organization,
            None,
            "legacy-org",
            cost_cents=555555,
            latency_ms=2525,
            duration_seconds=54321,
        )
        other_org_legacy = _create_completed_simulation(
            another_org,
            None,
            "other-org",
            cost_cents=888888,
            latency_ms=8765,
            duration_seconds=87654,
        )

        # Same-org legacy (workspace=None) remains readable in the default workspace.
        legacy_resp = sdk_client.get(url, {param_name: same_org_legacy[param_name]})
        assert legacy_resp.status_code == status.HTTP_200_OK
        assert same_org_legacy[marker_key] in legacy_resp.content.decode()

        # Non-default sibling workspace in the same org is excluded.
        sibling_resp = sdk_client.get(url, {param_name: sibling[param_name]})
        assert sibling_resp.status_code == status.HTTP_404_NOT_FOUND
        assert sibling[marker_key] not in sibling_resp.content.decode()

        # Cross-organization workspace=None records remain excluded.
        other_resp = sdk_client.get(url, {param_name: other_org_legacy[param_name]})
        assert other_resp.status_code == status.HTTP_404_NOT_FOUND
        assert other_org_legacy[marker_key] not in other_resp.content.decode()


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsRelatedRecordScope:
    """A readable run shows only the scenarios and eval templates in scope."""

    @pytest.fixture(params=["member", "default"])
    def reader(self, request, organization, user, workspace, another_org, sdk_client):
        """A key's client, its workspace, and the workspace of each record."""
        clear_workspace_context()
        if request.param == "member":
            active, client = _create_workspace_member_client(
                organization, user, "Reader Workspace", "scope_reader"
            )
        else:
            active, client = workspace, sdk_client
        sibling = Workspace.no_workspace_objects.create(
            name="Sibling Workspace",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        readable = {"own", "deleted"}
        if request.param == "default":
            # Records saved with no workspace belong to the default workspace.
            readable.add("legacy")
        return {
            "client": client,
            "workspace": active,
            "readable": readable,
            "owners": {
                "own": (organization, active),
                "deleted": (organization, active),
                "sibling": (organization, sibling),
                "legacy": (organization, None),
                "other-org": (another_org, None),
            },
        }

    @staticmethod
    def _create_run(organization, workspace, name="scoped-run"):
        run_test = RunTest.no_workspace_objects.create(
            name=name,
            description="Run with related records",
            organization=organization,
            workspace=workspace,
        )
        execution = TestExecution.objects.create(
            run_test=run_test,
            status="completed",
            started_at=timezone.now(),
            completed_at=timezone.now(),
        )
        return run_test, execution

    @staticmethod
    def _create_scenario(key, organization, workspace):
        scenario = Scenarios.no_workspace_objects.create(
            name=f"{key}-scenario-marker",
            source="test source",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
        )
        if key == "deleted":
            scenario.delete()
        return scenario

    @staticmethod
    def _bind_template(key, organization, workspace, run_test):
        template = EvalTemplate.no_workspace_objects.create(
            name=f"{key}-template-marker",
            organization=organization,
            workspace=workspace,
            owner="system" if key == "builtin" else "user",
            config={"output": "Pass/Fail"},
            output_type_normalized="pass_fail",
        )
        config = SimulateEvalConfig.objects.create(
            name=f"{key} check", eval_template=template, run_test=run_test
        )
        if key == "deleted":
            template.delete()
        return config

    def test_calls_name_only_scenarios_in_scope(self, reader, organization):
        """Every call is listed; a scenario out of scope is left out of its call."""
        _, execution = self._create_run(organization, reader["workspace"])
        scenarios, calls = {}, {}
        for key, owner in reader["owners"].items():
            scenarios[key] = self._create_scenario(key, *owner)
            calls[key] = CallExecution.objects.create(
                test_execution=execution,
                scenario=scenarios[key],
                status="completed",
                duration_seconds=30,
            )

        listed = reader["client"].get(RUNS_URL, {"execution_id": str(execution.id)})

        assert listed.status_code == status.HTTP_200_OK
        call_results = listed.json()["result"]["call_results"]
        assert call_results["count"] == len(calls)
        rows = {row["call_execution_id"]: row for row in call_results["results"]}
        for key, call in calls.items():
            detail = reader["client"].get(RUNS_URL, {"call_execution_id": str(call.id)})
            assert detail.status_code == status.HTTP_200_OK
            for row in (rows[str(call.id)], detail.json()["result"]):
                assert row["status"] == "completed"
                assert row["duration_seconds"] == 30
                if key in reader["readable"]:
                    assert row["scenario_id"] == str(scenarios[key].id)
                    assert row["scenario_name"] == scenarios[key].name
                else:
                    assert "scenario_id" not in row
                    assert "scenario_name" not in row

    @pytest.mark.parametrize("lookup", ["execution_id", "run_test_name"])
    def test_eval_results_cover_only_templates_in_scope(
        self, reader, organization, lookup
    ):
        """Runs and analytics report the evals whose template is in scope."""
        run_test, execution = self._create_run(organization, reader["workspace"])
        owners = {**reader["owners"], "builtin": (None, None)}
        configs = {
            key: self._bind_template(key, *owner, run_test)
            for key, owner in owners.items()
        }
        CallExecution.objects.create(
            test_execution=execution,
            scenario=self._create_scenario("own", organization, reader["workspace"]),
            status="completed",
            eval_outputs={
                str(config.id): {
                    "name": config.name,
                    "status": "completed",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                }
                for config in configs.values()
            },
        )
        readable = reader["readable"] | {"builtin"}
        params = {
            "execution_id": {"execution_id": str(execution.id)},
            "run_test_name": {"run_test_name": run_test.name},
        }[lookup]

        runs = reader["client"].get(RUNS_URL, params)
        analytics = reader["client"].get(ANALYTICS_URL, params)

        assert runs.status_code == status.HTTP_200_OK
        assert analytics.status_code == status.HTTP_200_OK
        run_result = runs.json()["result"]
        if lookup == "run_test_name":
            (run_result,) = run_result["results"]
        analytics_result = analytics.json()["result"]
        for result in (run_result, analytics_result):
            assert {row["name"] for row in result["eval_results"]} == {
                f"{key}-template-marker" for key in readable
            }
        assert analytics_result["eval_averages"] == {
            f"avg_{key}_check": 100.0 for key in readable
        }

        # Asking for an eval by name does not widen the scope.
        named = reader["client"].get(
            ANALYTICS_URL, {**params, "eval_name": "own check,sibling check"}
        )
        assert named.status_code == status.HTTP_200_OK
        named_result = named.json()["result"]
        assert [row["name"] for row in named_result["eval_results"]] == [
            "own-template-marker"
        ]
        assert named_result["eval_averages"] == {"avg_own_check": 100.0}

    def test_run_list_builds_the_template_scope_once(self, reader, organization):
        """A page of runs shares one template scope."""
        run_test, _ = self._create_run(organization, reader["workspace"])
        for _i in range(2):
            TestExecution.objects.create(run_test=run_test, status="completed")

        with patch(
            "sdk.views.analytics.visible_eval_template_q",
            wraps=visible_eval_template_q,
        ) as scope:
            response = reader["client"].get(RUNS_URL, {"run_test_name": run_test.name})

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["count"] == 3
        scope.assert_called_once()

    @pytest.mark.parametrize("url", [METRICS_URL, RUNS_URL, ANALYTICS_URL])
    def test_run_name_finds_only_runs_in_scope(self, reader, organization, url):
        """A run name shared by two workspaces finds the reader's own run."""
        _, own = self._create_run(organization, reader["workspace"])
        self._create_run(*reader["owners"]["sibling"])
        self._create_run(*reader["owners"]["sibling"], name="sibling-only-run")

        shared = reader["client"].get(url, {"run_test_name": "scoped-run"})
        missing = reader["client"].get(url, {"run_test_name": "sibling-only-run"})

        assert shared.status_code == status.HTTP_200_OK
        result = shared.json()["result"]
        rows = [result] if url == ANALYTICS_URL else result["results"]
        assert [row["execution_id"] for row in rows] == [str(own.id)]
        assert missing.status_code == status.HTTP_404_NOT_FOUND


# ===========================================================================
# SimulationMetricsView — happy path
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestSimulationMetricsView:
    """Happy path tests for GET /sdk/api/v1/simulation/metrics/."""

    def test_call_execution_id_returns_correct_structure(
        self, sdk_client, call_execution
    ):
        """call_execution_id mode returns per-call raw metrics."""
        response = sdk_client.get(
            METRICS_URL, {"call_execution_id": str(call_execution.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["status"] is True
        result = data["result"]

        assert result["call_execution_id"] == str(call_execution.id)
        assert result["execution_id"] == str(call_execution.test_execution_id)
        assert result["status"] == "completed"
        assert result["duration_seconds"] == 120

        # Latency block
        assert "latency" in result
        assert result["latency"]["avg_agent_latency_ms"] == 250
        assert result["latency"]["response_time_ms"] == 300

        # Cost block
        assert "cost" in result
        assert result["cost"]["total_cost_cents"] == 50
        assert result["cost"]["stt_cost_cents"] == 10
        assert result["cost"]["llm_cost_cents"] == 30
        assert result["cost"]["tts_cost_cents"] == 10

        # Conversation block
        assert "conversation" in result
        assert result["conversation"]["user_wpm"] == 150.0
        assert result["conversation"]["bot_wpm"] == 140.0
        assert result["conversation"]["talk_ratio"] == 0.8

        # Chat metrics
        assert "chat_metrics" in result

    def test_execution_id_returns_aggregated_metrics(
        self, sdk_client, test_execution, call_execution
    ):
        """execution_id mode returns aggregated metrics for an execution."""
        with patch("sdk.views.analytics.connection") as mock_conn:
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
            response = sdk_client.get(
                METRICS_URL, {"execution_id": str(test_execution.id)}
            )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data["result"]

        assert result["execution_id"] == str(test_execution.id)
        assert result["status"] == "completed"
        assert "metrics" in result

        metrics = result["metrics"]
        assert "latency" in metrics
        assert "cost" in metrics
        assert "conversation" in metrics
        assert "chat" in metrics
        assert "calls" in metrics

        assert metrics["calls"]["total"] == 3
        assert metrics["calls"]["completed"] == 2
        assert metrics["calls"]["failed"] == 1

    def test_run_test_name_returns_paginated_results(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """run_test_name mode returns paginated per-execution metrics."""
        with patch("sdk.views.analytics.connection") as mock_conn:
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
            response = sdk_client.get(METRICS_URL, {"run_test_name": run_test.name})

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data["result"]

        assert "total_pages" in result
        assert "current_page" in result
        assert "count" in result
        assert "results" in result
        assert result["count"] >= 1
        assert len(result["results"]) >= 1

        first = result["results"][0]
        assert "execution_id" in first
        assert "metrics" in first

    def test_execution_metrics_latency_percentiles(
        self, sdk_client, test_execution, call_execution, second_call_execution
    ):
        """Execution metrics include latency percentiles when data is available."""
        fake_percentiles = {"p50": 225.0, "p95": 248.0, "p99": 249.5}
        with (
            patch("sdk.views.analytics.connection") as mock_conn,
            patch(
                "sdk.views.analytics._compute_latency_percentiles_sql",
                return_value=fake_percentiles,
            ),
        ):
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
            response = sdk_client.get(
                METRICS_URL, {"execution_id": str(test_execution.id)}
            )

        assert response.status_code == status.HTTP_200_OK
        metrics = response.json()["result"]["metrics"]
        percentiles = metrics["latency"]["percentiles"]
        assert percentiles == fake_percentiles

    def test_execution_metrics_empty_kpi_row(
        self, sdk_client, test_execution, call_execution
    ):
        """When SQL returns no row, metrics is an empty dict."""
        with (
            patch("sdk.views.analytics.connection") as mock_conn,
            patch(
                "sdk.views.analytics._compute_latency_percentiles_sql",
                return_value={},
            ),
        ):
            mock_cursor = MagicMock()
            mock_cursor.description = [(col,) for col in FAKE_KPI_COLUMNS]
            mock_cursor.fetchone.return_value = None
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
            response = sdk_client.get(
                METRICS_URL, {"execution_id": str(test_execution.id)}
            )

        assert response.status_code == status.HTTP_200_OK
        metrics = response.json()["result"]["metrics"]
        assert metrics == {}


# ===========================================================================
# SimulationRunsView — happy path
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestSimulationRunsView:
    """Happy path tests for GET /sdk/api/v1/simulation/runs/."""

    def test_call_execution_id_returns_detail(self, sdk_client, call_execution):
        """call_execution_id mode returns full call detail."""
        response = sdk_client.get(
            RUNS_URL, {"call_execution_id": str(call_execution.id)}
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        result = data["result"]

        assert result["call_execution_id"] == str(call_execution.id)
        assert result["execution_id"] == str(call_execution.test_execution_id)
        assert result["scenario_id"] == str(call_execution.scenario_id)
        assert result["scenario_name"] == "Test Scenario"
        assert result["status"] == "completed"
        assert "eval_outputs" in result
        assert "latency" in result
        assert "cost" in result

    def test_call_execution_eval_outputs_present(self, sdk_client, call_execution):
        """Call detail includes eval_outputs with all configured evals."""
        response = sdk_client.get(
            RUNS_URL, {"call_execution_id": str(call_execution.id)}
        )
        result = response.json()["result"]
        assert "eval-config-1" in result["eval_outputs"]
        assert "eval-config-2" in result["eval_outputs"]
        assert result["eval_outputs"]["eval-config-1"]["name"] == "Accuracy"

    def test_execution_id_returns_execution_with_call_results(
        self, sdk_client, test_execution, call_execution
    ):
        """execution_id mode returns execution summary + paginated call results."""
        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions") as mock_calls,
            patch("sdk.views.analytics._build_template_statistics") as mock_stats,
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[{"name": "Accuracy", "avg_score": 50.0}],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))
            mock_calls.return_value = []
            mock_stats.return_value = {}

            response = sdk_client.get(
                RUNS_URL, {"execution_id": str(test_execution.id)}
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]

        assert result["execution_id"] == str(test_execution.id)
        assert result["status"] == "completed"
        assert "eval_results" in result

        # call_results is paginated
        assert "call_results" in result
        call_results = result["call_results"]
        assert "total_pages" in call_results
        assert "current_page" in call_results
        assert "count" in call_results
        assert "results" in call_results

    def test_execution_id_with_summary_true(
        self, sdk_client, test_execution, call_execution
    ):
        """summary=true includes eval_explanation_summary in response."""
        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))

            response = sdk_client.get(
                RUNS_URL,
                {
                    "execution_id": str(test_execution.id),
                    "summary": "true",
                },
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "eval_explanation_summary" in result
        assert result["eval_explanation_summary"] == {"summary": "test summary data"}
        assert "eval_explanation_summary_status" in result
        assert result["eval_explanation_summary_status"] == "completed"

    def test_execution_id_without_summary_excludes_fields(
        self, sdk_client, test_execution, call_execution
    ):
        """summary=false (default) does not include eval_explanation_summary."""
        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))

            response = sdk_client.get(
                RUNS_URL,
                {"execution_id": str(test_execution.id)},
            )

        result = response.json()["result"]
        assert "eval_explanation_summary" not in result

    def test_run_test_name_returns_paginated_executions(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """run_test_name mode returns paginated list of executions with eval scores."""
        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))

            response = sdk_client.get(RUNS_URL, {"run_test_name": run_test.name})

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "total_pages" in result
        assert "current_page" in result
        assert "count" in result
        assert "results" in result
        assert result["count"] >= 1

    def test_eval_name_filter_on_call_execution(self, sdk_client, call_execution):
        """eval_name filter only returns matching evals in eval_outputs."""
        response = sdk_client.get(
            RUNS_URL,
            {
                "call_execution_id": str(call_execution.id),
                "eval_name": "Accuracy",
            },
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        eval_outputs = result["eval_outputs"]
        # Only Accuracy should remain, Fluency should be filtered out
        for _config_id, data in eval_outputs.items():
            assert data["name"].lower() == "accuracy"

    def test_eval_name_filter_comma_separated(self, sdk_client, call_execution):
        """eval_name accepts comma-separated names."""
        response = sdk_client.get(
            RUNS_URL,
            {
                "call_execution_id": str(call_execution.id),
                "eval_name": "Accuracy,Fluency",
            },
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        eval_outputs = result["eval_outputs"]
        names = {d["name"] for d in eval_outputs.values()}
        assert "Accuracy" in names
        assert "Fluency" in names

    def test_eval_name_filter_no_match_returns_empty(self, sdk_client, call_execution):
        """eval_name filter with non-matching name returns empty eval_outputs."""
        response = sdk_client.get(
            RUNS_URL,
            {
                "call_execution_id": str(call_execution.id),
                "eval_name": "Nonexistent",
            },
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["eval_outputs"] == {}


# ===========================================================================
# SimulationAnalyticsView — happy path
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestSimulationAnalyticsView:
    """Happy path tests for GET /sdk/api/v1/simulation/analytics/."""

    def test_execution_id_returns_correct_structure(
        self, sdk_client, test_execution, call_execution
    ):
        """execution_id mode returns analytics with expected fields."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]

        assert result["execution_id"] == str(test_execution.id)
        assert result["run_test_name"] == "test-run"
        assert result["status"] == "completed"
        assert "eval_results" in result
        assert "eval_averages" in result
        assert "system_summary" in result

        # summary=true by default for analytics
        assert "eval_explanation_summary" in result
        assert "eval_explanation_summary_status" in result

    @pytest.mark.parametrize(
        ("passed", "failed"),
        [({"failure": False}, "Failed"), ("Passed", {"failure": True})],
    )
    def test_stored_output_types_in_eval_rates(
        self, sdk_client, organization, test_execution, scenario, passed, failed
    ):
        template = EvalTemplate.objects.create(
            name="Quality", config={"output": " PASS_FAIL "}, organization=organization
        )
        accuracy = SimulateEvalConfig.objects.create(
            name="Accuracy", eval_template=template, run_test=test_execution.run_test
        )
        other = SimulateEvalConfig.objects.create(
            name="Other", eval_template=template, run_test=test_execution.run_test
        )
        cells = [
            (" pass_fail ", passed),
            ("\tPASS/FAIL\n", failed),
            ("unrecognized", "Failed"),
            ("pass_fail", {"failure": "false"}),
            ("pass_fail", []),
        ]
        for output_type, verdict in cells:
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                eval_outputs={
                    str(accuracy.id): {
                        "name": accuracy.name,
                        "output_type": output_type,
                        "output": verdict,
                    },
                    str(other.id): {
                        "name": other.name,
                        "output_type": "unrecognized",
                        "output": "Passed",
                    },
                },
            )

        response = sdk_client.get(
            ANALYTICS_URL, {"execution_id": str(test_execution.id)}
        )

        # Any stored output type is answered. The padded config output is not
        # "pass/fail" as the scoring spec reads it, so the bindings report the
        # score family, and every cell is graded as run results grade it.
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        (summary,) = result["eval_results"]
        assert summary["output_type"] == "score"
        figures = {
            row["id"]: row for row in build_run_analytics(test_execution)["evaluations"]
        }
        # A space-padded verdict type still marks a final verdict, while cells
        # typed "unrecognized" grade nothing.
        assert figures[str(accuracy.id)]["passed"] >= 1
        assert figures[str(other.id)]["average_score"] is None
        bindings = {binding["id"]: binding for binding in summary["result"]}
        for config in (accuracy, other):
            expected = figures[str(config.id)]
            binding = bindings[str(config.id)]
            mean = expected["average_score"]
            average = result["eval_averages"][f"avg_{config.name.lower()}"]
            assert binding["total_cells"] == expected["measured"]
            if mean is None:
                # Nothing graded reports no average rather than zero.
                assert binding.get("avg_score") is None
                assert binding["output"] == {}
                assert average is None
            else:
                assert binding["avg_score"] == pytest.approx(mean * 100, abs=0.006)
                assert average == pytest.approx(mean * 100, abs=0.06)
                assert summary["total_avg"] == pytest.approx(mean * 100, abs=0.006)

    def test_stored_outputs_that_are_not_objects_are_skipped(
        self, sdk_client, organization, test_execution, scenario
    ):
        template = EvalTemplate.objects.create(
            name="Quality", config={"output": "Pass/Fail"}, organization=organization
        )
        accuracy = SimulateEvalConfig.objects.create(
            name="Accuracy", eval_template=template, run_test=test_execution.run_test
        )
        for eval_outputs in (
            ["not", "an", "object"],
            {str(accuracy.id): ["Passed"]},
            {
                str(accuracy.id): {
                    "name": accuracy.name,
                    "output_type": "Pass/Fail",
                    "output": "Passed",
                }
            },
        ):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                eval_outputs=eval_outputs,
            )

        response = sdk_client.get(
            ANALYTICS_URL, {"execution_id": str(test_execution.id)}
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        (summary,) = result["eval_results"]
        assert summary["total_pass_rate"] == 100
        assert result["eval_averages"] == {"avg_accuracy": 100}

    def test_score_summary_clamps_before_converting_to_percent(
        self, sdk_client, organization, test_execution, scenario
    ):
        template = EvalTemplate.objects.create(
            name="Quality",
            config={"output": "score"},
            output_type_normalized="percentage",
            organization=organization,
        )
        binding = SimulateEvalConfig.objects.create(
            name="Accuracy", eval_template=template, run_test=test_execution.run_test
        )
        for value in (1e307, -5, "NaN", "Infinity"):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                eval_outputs={
                    str(binding.id): {
                        "name": binding.name,
                        "output_type": "score",
                        "output": value,
                    }
                },
            )

        response = sdk_client.get(
            ANALYTICS_URL, {"execution_id": str(test_execution.id)}
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        (summary,) = result["eval_results"]
        (stats,) = summary["result"]
        assert stats["total_cells"] == 2
        assert stats["output"]["p50"] == 50
        assert stats["output"]["p100"] == 100
        assert stats["avg_score"] == summary["total_avg"] == 50
        assert result["eval_averages"] == {"avg_accuracy": 50}

    def test_execution_id_eval_averages_populated(
        self, sdk_client, test_execution, call_execution, second_call_execution
    ):
        """eval_averages contains averaged eval metric values."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        eval_averages = result["eval_averages"]
        # Accuracy: Passed and Failed; Fluency: one 0.9.
        assert eval_averages == {"avg_accuracy": 50.0, "avg_fluency": 90.0}

    @pytest.mark.parametrize(
        ("output_type", "outputs", "expected"),
        [
            ("Pass/Fail", (None, "Not applicable"), None),
            ("score", (None, "Not applicable"), None),
            ("Pass/Fail", ("Passed", "Not applicable", "Failed"), 50.0),
            ("score", (0.5, None, 1.0), 75.0),
            ("Pass/Fail", ("Failed", "Failed"), 0.0),
        ],
    )
    def test_eval_average_counts_only_graded_results(
        self, sdk_client, test_execution, scenario, output_type, outputs, expected
    ):
        for output in outputs:
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                eval_outputs={
                    "eval-1": {
                        "name": "Accuracy",
                        "output_type": output_type,
                        "output": output,
                    },
                },
            )

        response = sdk_client.get(
            ANALYTICS_URL, {"execution_id": str(test_execution.id)}
        )

        assert response.status_code == status.HTTP_200_OK
        average = response.json()["result"]["eval_averages"]["avg_accuracy"]
        assert average == expected
        if expected is not None:
            assert isinstance(average, float)

    @pytest.mark.parametrize(
        ("eval_rows", "expected_json"),
        [
            (
                [
                    ("eval-score", "Tone", "score", Decimal("NaN"), None, 0),
                    ("eval-choice", "Rating", "choices", Decimal("1e400"), None, 0),
                ],
                '{"avg_tone":null}',
            ),
            (
                [
                    ("eval-score", "Tone", "score", 75.0, None, None),
                    ("eval-choice", "Avg Tone", "choices", None, "positive", 4),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-choice":{"positive":4}}',
            ),
            (
                [
                    ("eval-choice", "Avg Tone", "choices", None, "positive", 4),
                    ("eval-score", "Tone", "score", 75.0, None, None),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-choice":{"positive":4}}',
            ),
            (
                [
                    ("eval-score", "Tone", "score", 75.0, None, None),
                    ("eval-choice", "Avg Tone", "choices", None, "positive", 4),
                    ("eval-other", "Avg Tone__eval-choice", "choices", None, "no", 2),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-choice_":{"positive":4},'
                '"avg_tone__eval-choice":{"no":2}}',
            ),
            (
                [
                    ("eval-numeric", "Tone", "choices", 4.0, None, 0),
                    ("eval-score", "Tone", "score", 75.0, None, None),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-numeric":4.0}',
            ),
            (
                [
                    ("eval-first", "Tone", "score", 10.0, None, 0),
                    ("x__y", "Tone", "score", 20.0, None, 0),
                    ("eval-other", "Tone__x", "score", 30.0, None, 0),
                    ("y", "Tone__x", "score", 40.0, None, 0),
                ],
                '{"avg_tone":10.0,"avg_tone__x__y":20.0,'
                '"avg_tone__x":30.0,"avg_tone__x__y_":40.0}',
            ),
            (
                [
                    ("eval-first", "Tone", "score", 75.0, None, None),
                    ("eval-second", "tone", "score", 65.0, None, None),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-second":65.0}',
            ),
            (
                [
                    ("eval-second", "tone", "score", 65.0, None, None),
                    ("eval-first", "Tone", "score", 75.0, None, None),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-second":65.0}',
            ),
            (
                [
                    ("eval-score", "Tone", "score", 75.0, None, None),
                    ("eval-choice", "Sentiment", "choices", None, "positive", 4),
                ],
                '{"avg_tone":75.0,"sentiment":{"positive":4}}',
            ),
            (
                [
                    ("eval-category", "Avg Tone", "choices", None, "positive", 2),
                    ("eval-numeric", "Tone", "choices", 4.0, None, 0),
                ],
                '{"avg_tone":4.0,"avg_tone__eval-category":{"positive":2}}',
            ),
            (
                [
                    ("eval-numeric", "Tone", "choices", 4.0, None, 0),
                    ("eval-category", "Avg Tone", "choices", None, "positive", 2),
                ],
                '{"avg_tone":4.0,"avg_tone__eval-category":{"positive":2}}',
            ),
            (
                [
                    ("eval-choice", "Avg Tone", "choices", None, "positive", 2),
                    ("eval-empty", "Empty", "choices", None, None, 0),
                    ("eval-score", "Tone", "score", 75.0, None, 0),
                ],
                '{"avg_tone":75.0,"avg_tone__eval-choice":{"positive":2}}',
            ),
            (
                [
                    ("eval-shared", "Tone", "Pass/Fail", 66.7, None, 0),
                    ("eval-shared", "Tone", "score", None, None, 0),
                    ("eval-other", "Accuracy", "score", 82.5, None, 0),
                ],
                '{"avg_tone":null,"avg_accuracy":82.5}',
            ),
            (
                [
                    ("eval-shared", "Tone", "score", None, None, 0),
                    ("eval-shared", "Tone", "Pass/Fail", 66.7, None, 0),
                    ("eval-other", "Accuracy", "score", 82.5, None, 0),
                ],
                '{"avg_tone":66.7,"avg_accuracy":82.5}',
            ),
            (
                [
                    ("eval-category", "Avg Tone", "choices", None, "positive", 2),
                    ("eval-shared", "Tone", "score", None, None, 0),
                    ("eval-shared", "Tone", "Pass/Fail", 66.7, None, 0),
                ],
                '{"avg_tone":66.7,"avg_tone__eval-category":{"positive":2}}',
            ),
        ],
    )
    def test_execution_id_eval_averages_keep_distinct_metrics(
        self, eval_rows, expected_json
    ):
        # Some of these row sets (one binding id with both a Pass/Fail and a
        # score row) no longer come from real rows, so the key rules are
        # checked on the rows directly.
        averages = SimulationAnalyticsView()._build_eval_averages(eval_rows)
        assert json.loads(json.dumps(averages)) == json.loads(expected_json)

    @pytest.mark.parametrize(
        "eval_rows",
        permutations(
            [
                ("eval-shared", "Tone", "score", 75.0, None, None),
                ("eval-shared", "tone", "score", 65.0, None, None),
                ("eval-shared", "TONE", "score", 55.0, None, None),
            ]
        ),
    )
    def test_execution_id_repeated_metric_names_keep_prior_value(self, eval_rows):
        averages = SimulationAnalyticsView()._build_eval_averages(eval_rows)
        assert averages == {"avg_tone": eval_rows[-1][3]}

    @pytest.mark.parametrize(
        "eval_rows",
        [
            [
                ("eval-a", "Tone", "score", 75.0, None, None),
                ("eval-b", "tone", "Pass/Fail", 50.0, None, None),
                ("eval-b", "TONE", "score", 40.0, None, None),
            ],
            [
                ("eval-b", "TONE", "score", 40.0, None, None),
                ("eval-a", "Tone", "score", 75.0, None, None),
                ("eval-b", "tone", "Pass/Fail", 50.0, None, None),
            ],
        ],
    )
    def test_execution_id_repeated_rows_reuse_metric_key(self, eval_rows):
        averages = SimulationAnalyticsView()._build_eval_averages(eval_rows)
        last_b_value = next(row[3] for row in reversed(eval_rows) if row[0] == "eval-b")
        assert averages == {
            "avg_tone": 75.0,
            "avg_tone__eval-b": last_b_value,
        }

    @pytest.mark.parametrize(
        "eval_rows",
        [
            [
                ("eval-errored", "Tone", "choices", None, None, 0),
                ("eval-valid", "TONE", "choices", None, "Positive", 4),
            ],
            [
                ("eval-valid", "TONE", "choices", None, "Positive", 4),
                ("eval-errored", "Tone", "choices", None, None, 0),
            ],
        ],
    )
    def test_execution_id_errored_choice_does_not_claim_key(self, eval_rows):
        averages = SimulationAnalyticsView()._build_eval_averages(eval_rows)
        assert averages == {"tone": {"positive": 4}}

    def test_execution_id_system_summary_populated(
        self, sdk_client, test_execution, call_execution, second_call_execution
    ):
        """system_summary contains aggregated call statistics."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        system_summary = response.json()["result"]["system_summary"]
        assert system_summary["total_calls"] == 2
        assert system_summary["completed_calls"] == 2
        assert system_summary["failed_calls"] == 0
        # (85 + 80) / 2, (300 + 280) / 2 and 120 + 90.
        assert system_summary["avg_score"] == 82.5
        assert system_summary["avg_response_time_ms"] == 290
        assert system_summary["total_duration_seconds"] == 210

    def test_summary_false_excludes_explanation(
        self, sdk_client, test_execution, call_execution
    ):
        """summary=false does not include eval_explanation_summary."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {
                "execution_id": str(test_execution.id),
                "summary": "false",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "eval_explanation_summary" not in result
        assert "eval_explanation_summary_status" not in result

    def test_run_test_name_uses_latest_completed_execution(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """run_test_name mode uses the latest completed execution."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"run_test_name": run_test.name},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["execution_id"] == str(test_execution.id)
        assert result["run_test_name"] == run_test.name

    def test_run_test_name_no_completed_executions(self, sdk_client, run_test, db):
        """run_test_name with no completed executions returns empty analytics."""
        # Create a pending execution (not completed)
        TestExecution.objects.create(
            run_test=run_test,
            status="pending",
        )
        response = sdk_client.get(ANALYTICS_URL, {"run_test_name": run_test.name})
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["run_test_name"] == run_test.name
        assert result["eval_results"] == []
        assert result["eval_averages"] == {}
        assert result["system_summary"] == {}
        assert "message" in result

    def test_eval_name_filter_on_analytics(
        self, sdk_client, organization, run_test, test_execution, scenario
    ):
        """eval_name filter keeps only the named bindings in eval_results."""
        configs = {
            name: SimulateEvalConfig.objects.create(
                name=name,
                run_test=run_test,
                eval_template=EvalTemplate.objects.create(
                    name=f"{name} template",
                    organization=organization,
                    output_type_normalized="pass_fail",
                ),
            )
            for name in ("Accuracy", "Fluency")
        }
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            eval_outputs={
                str(config.id): {
                    "name": name,
                    "status": "completed",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                }
                for name, config in configs.items()
            },
        )

        response = sdk_client.get(
            ANALYTICS_URL,
            {
                "execution_id": str(test_execution.id),
                "eval_name": "Accuracy",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        eval_results = response.json()["result"]["eval_results"]
        assert [
            binding["name"]
            for template in eval_results
            for binding in template["result"]
        ] == ["Accuracy"]

    def test_analytics_empty_kpi_row(self, sdk_client, test_execution):
        """When the KPI query returns no row, system_summary is empty."""
        # A real COUNT(*) always returns a row, so only the KPI cursor is
        # stubbed; the evaluation rows are read from the database.
        with patch("sdk.views.analytics.connection") as mock_conn:
            mock_cursor_kpi = MagicMock()
            mock_cursor_kpi.description = [(col,) for col in FAKE_KPI_COLUMNS]
            mock_cursor_kpi.fetchone.return_value = None
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor_kpi
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

            response = sdk_client.get(
                ANALYTICS_URL,
                {"execution_id": str(test_execution.id)},
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["system_summary"] == {}
        assert result["eval_averages"] == {}


# ===========================================================================
# Pagination tests
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsPagination:
    """Pagination tests for paginated endpoints."""

    def test_metrics_pagination_params(self, sdk_client, run_test, db, scenario):
        """Metrics run_test_name mode respects page and limit params."""
        # Create multiple executions
        for _i in range(15):
            exec_obj = TestExecution.objects.create(
                run_test=run_test,
                status="completed",
                total_calls=1,
            )
            CallExecution.objects.create(
                test_execution=exec_obj,
                scenario=scenario,
                status="completed",
            )

        with (
            patch("sdk.views.analytics.connection") as mock_conn,
            patch(
                "sdk.views.analytics._compute_latency_percentiles_sql",
                return_value={"p50": 0.0, "p95": 0.0, "p99": 0.0},
            ),
        ):
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

            response = sdk_client.get(
                METRICS_URL,
                {"run_test_name": run_test.name, "page": 1, "limit": 5},
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["count"] == 15
        assert len(result["results"]) == 5
        assert result["total_pages"] == 3
        assert result["current_page"] == 1

    def test_runs_execution_id_call_results_pagination(
        self, sdk_client, test_execution, scenario, db
    ):
        """Runs execution_id mode paginates call_results."""
        # Create 12 call executions
        for _i in range(12):
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
            )

        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))

            response = sdk_client.get(
                RUNS_URL,
                {
                    "execution_id": str(test_execution.id),
                    "page": 1,
                    "limit": 5,
                },
            )

        assert response.status_code == status.HTTP_200_OK
        call_results = response.json()["result"]["call_results"]
        assert call_results["count"] == 12
        assert len(call_results["results"]) == 5
        assert call_results["total_pages"] == 3

    def test_runs_run_test_name_pagination(self, sdk_client, run_test, scenario, db):
        """Runs run_test_name mode paginates executions."""
        for _i in range(8):
            TestExecution.objects.create(
                run_test=run_test,
                status="completed",
            )

        with (
            patch("sdk.views.analytics._get_eval_configs_with_template") as mock_eval,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_eval.return_value = MagicMock(filter=MagicMock(return_value=[]))

            response = sdk_client.get(
                RUNS_URL,
                {"run_test_name": run_test.name, "page": 2, "limit": 3},
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["count"] == 8
        assert result["current_page"] == 2
        assert len(result["results"]) == 3


# ===========================================================================
# Edge cases and error handling
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAnalyticsEdgeCases:
    """Edge case and error handling tests."""

    def test_call_execution_with_null_eval_outputs(
        self, sdk_client, test_execution, scenario, db
    ):
        """Call execution with null eval_outputs returns empty dict."""
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            eval_outputs=None,
        )
        response = sdk_client.get(RUNS_URL, {"call_execution_id": str(call.id)})
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["eval_outputs"] == {}

    def test_call_execution_with_empty_eval_outputs(
        self, sdk_client, test_execution, scenario, db
    ):
        """Call execution with empty eval_outputs returns empty dict."""
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            eval_outputs={},
        )
        response = sdk_client.get(RUNS_URL, {"call_execution_id": str(call.id)})
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["eval_outputs"] == {}

    def test_call_execution_with_null_metrics(
        self, sdk_client, test_execution, scenario, db
    ):
        """Call execution with all null metric fields still returns valid response."""
        call = CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="pending",
        )
        response = sdk_client.get(METRICS_URL, {"call_execution_id": str(call.id)})
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["latency"]["avg_agent_latency_ms"] is None
        assert result["cost"]["total_cost_cents"] is None

    def test_metrics_view_handles_internal_error(self, sdk_client, db):
        """Metrics view catches exceptions and returns 500."""
        with patch(
            "sdk.views.analytics.SimulationMetricsView._handle_execution",
            side_effect=RuntimeError("boom"),
        ):
            response = sdk_client.get(METRICS_URL, {"execution_id": str(uuid.uuid4())})
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_runs_view_handles_internal_error(self, sdk_client, db):
        """Runs view catches exceptions and returns 500."""
        with patch(
            "sdk.views.analytics.SimulationRunsView._handle_execution_detail",
            side_effect=RuntimeError("boom"),
        ):
            response = sdk_client.get(RUNS_URL, {"execution_id": str(uuid.uuid4())})
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_analytics_view_handles_internal_error(self, sdk_client, db):
        """Analytics view catches exceptions and returns 500."""
        with patch(
            "sdk.views.analytics.SimulationAnalyticsView._handle_execution",
            side_effect=RuntimeError("boom"),
        ):
            response = sdk_client.get(
                ANALYTICS_URL, {"execution_id": str(uuid.uuid4())}
            )
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_priority_call_execution_over_execution_id(
        self, sdk_client, test_execution, call_execution
    ):
        """When both call_execution_id and execution_id are provided,
        call_execution_id takes priority (metrics endpoint)."""
        response = sdk_client.get(
            METRICS_URL,
            {
                "call_execution_id": str(call_execution.id),
                "execution_id": str(test_execution.id),
            },
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        # call_execution_id mode returns call_execution_id field (not execution_id as top-level)
        assert "call_execution_id" in result

    def test_priority_call_execution_over_run_test_name(
        self, sdk_client, run_test, call_execution
    ):
        """When both call_execution_id and run_test_name are provided,
        call_execution_id takes priority (runs endpoint)."""
        response = sdk_client.get(
            RUNS_URL,
            {
                "call_execution_id": str(call_execution.id),
                "run_test_name": run_test.name,
            },
        )
        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "call_execution_id" in result
        assert result["call_execution_id"] == str(call_execution.id)

    def test_analytics_choices_eval_type(self, sdk_client, test_execution, scenario):
        """Analytics correctly handles choices-type eval metrics."""
        for label in ["positive"] * 5 + ["negative"] * 3:
            CallExecution.objects.create(
                test_execution=test_execution,
                scenario=scenario,
                status="completed",
                eval_outputs={
                    "eval-3": {
                        "name": "Sentiment",
                        "status": "completed",
                        "output": label,
                        "output_type": "choices",
                    }
                },
            )

        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        eval_averages = response.json()["result"]["eval_averages"]
        assert "sentiment" in eval_averages
        assert eval_averages["sentiment"]["positive"] == 5
        assert eval_averages["sentiment"]["negative"] == 3


# ===========================================================================
# Additional coverage tests for gaps
# ===========================================================================


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestAdditionalCoverage:
    """Tests covering previously untested scenarios."""

    def test_runs_execution_id_with_eval_name_filter(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """eval_name filter works on execution_id mode — filters both
        eval summary and per-call eval_outputs."""
        with (
            patch(
                "sdk.views.analytics._get_eval_configs_with_template"
            ) as mock_configs,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_qs = MagicMock()
            mock_qs.filter.return_value = mock_qs
            mock_configs.return_value = mock_qs

            response = sdk_client.get(
                RUNS_URL,
                {
                    "execution_id": str(test_execution.id),
                    "eval_name": "Accuracy",
                },
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]

        # eval_configs should have been filtered by name
        mock_qs.filter.assert_called_once_with(name__in=["Accuracy"])

        # per-call eval_outputs should only contain Accuracy
        for call in result["call_results"]["results"]:
            for _config_id, data in call["eval_outputs"].items():
                assert data["name"].lower() == "accuracy"

    def test_runs_execution_id_summary_serializer_includes_fields(
        self, sdk_client, run_test, test_execution, call_execution
    ):
        """When summary=true, ExecutionRunsSerializer output includes
        eval_explanation_summary added by the view."""
        with (
            patch(
                "sdk.views.analytics._get_eval_configs_with_template"
            ) as mock_configs,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_configs.return_value = MagicMock(
                filter=MagicMock(return_value=MagicMock())
            )

            response = sdk_client.get(
                RUNS_URL,
                {
                    "execution_id": str(test_execution.id),
                    "summary": "true",
                },
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "eval_explanation_summary" in result
        assert result["eval_explanation_summary"] == {"summary": "test summary data"}
        assert result["eval_explanation_summary_status"] == "completed"

    @pytest.mark.parametrize(
        ("summary_status", "requested"),
        [
            ("pending", False),
            ("running", True),
            ("completed", True),
            ("failed", True),
        ],
    )
    @pytest.mark.parametrize(
        "url", [RUNS_URL, ANALYTICS_URL], ids=["runs", "analytics"]
    )
    def test_summary_says_whether_anyone_asked_for_it(
        self, sdk_client, test_execution, call_execution, url, summary_status, requested
    ):
        """A run's summary is made only when a person asks for it in the app.
        "pending" means nobody has asked since the run last changed, so a
        script waiting on it would wait forever; the answer says so."""
        test_execution.eval_explanation_summary_status = summary_status
        # A job that is alive: asked for just now.
        test_execution.eval_explanation_summary_last_updated = timezone.now()
        test_execution.save(
            update_fields=[
                "eval_explanation_summary_status",
                "eval_explanation_summary_last_updated",
            ]
        )
        with (
            patch(
                "sdk.views.analytics._get_eval_configs_with_template"
            ) as mock_configs,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_configs.return_value = MagicMock(
                filter=MagicMock(return_value=MagicMock())
            )
            response = sdk_client.get(
                url, {"execution_id": str(test_execution.id), "summary": "true"}
            )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["eval_explanation_summary_status"] == summary_status
        assert result["eval_explanation_summary_requested"] is requested

    def test_a_script_can_ask_for_the_summary_with_its_api_keys(
        self, sdk_client, test_execution
    ):
        """No SDK method starts the summary; a script with the SDK's API keys
        asks for it through the same refresh route the app's button calls."""
        test_execution.eval_explanation_summary_status = "pending"
        test_execution.save(update_fields=["eval_explanation_summary_status"])
        with patch(
            "simulate.tasks.eval_summary_tasks.run_eval_summary_task.apply_async"
        ) as queued:
            response = sdk_client.post(
                f"/simulate/test-executions/{test_execution.id}"
                "/eval-explanation-summary/refresh/",
                {},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        test_execution.refresh_from_db()
        # The job is handed the press's stamp, the one it claims by.
        queued.assert_called_once_with(
            args=(
                str(test_execution.id),
                test_execution.eval_explanation_summary_last_updated.isoformat(),
            )
        )
        assert test_execution.eval_explanation_summary_status == "running"

    def test_pagination_page_2_returns_different_data(
        self, sdk_client, run_test, scenario, db
    ):
        """Page 2 returns different executions than page 1."""
        executions = []
        for i in range(3):
            executions.append(
                TestExecution.objects.create(
                    run_test=run_test,
                    status="completed",
                    total_calls=i + 1,
                    started_at=timezone.now(),
                )
            )

        with (
            patch(
                "sdk.views.analytics._get_eval_configs_with_template"
            ) as mock_configs,
            patch("sdk.views.analytics._get_completed_call_executions"),
            patch("sdk.views.analytics._build_template_statistics"),
            patch(
                "sdk.views.analytics._calculate_final_template_summaries",
                return_value=[],
            ),
        ):
            mock_configs.return_value = MagicMock(
                filter=MagicMock(return_value=MagicMock())
            )

            resp_page1 = sdk_client.get(
                RUNS_URL,
                {"run_test_name": run_test.name, "limit": 2, "page": 1},
            )
            resp_page2 = sdk_client.get(
                RUNS_URL,
                {"run_test_name": run_test.name, "limit": 2, "page": 2},
            )

        assert resp_page1.status_code == status.HTTP_200_OK
        assert resp_page2.status_code == status.HTTP_200_OK

        page1_ids = {r["execution_id"] for r in resp_page1.json()["result"]["results"]}
        page2_ids = {r["execution_id"] for r in resp_page2.json()["result"]["results"]}
        assert page1_ids.isdisjoint(page2_ids)
        assert len(page1_ids) == 2
        assert len(page2_ids) == 1

    def test_run_test_name_with_spaces(self, sdk_client, organization, workspace, db):
        """run_test_name with spaces works correctly."""
        rt = RunTest.objects.create(
            name="my agent test",
            organization=organization,
            workspace=workspace,
        )
        TestExecution.objects.create(
            run_test=rt,
            status="completed",
            total_calls=1,
            started_at=timezone.now(),
        )

        with (
            patch("sdk.views.analytics.connection") as mock_conn,
            patch(
                "sdk.views.analytics._compute_latency_percentiles_sql",
                return_value={},
            ),
        ):
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

            response = sdk_client.get(
                METRICS_URL,
                {"run_test_name": "my agent test"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["count"] == 1

    def test_analytics_serializer_excludes_summary_when_false(
        self, sdk_client, test_execution
    ):
        """AnalyticsResponseSerializer.to_representation excludes summary
        fields when summary=false."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id), "summary": "false"},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "eval_explanation_summary" not in result
        assert "eval_explanation_summary_status" not in result

    def test_analytics_serializer_includes_summary_when_true(
        self, sdk_client, test_execution
    ):
        """AnalyticsResponseSerializer.to_representation includes summary
        fields when summary=true."""
        response = sdk_client.get(
            ANALYTICS_URL,
            {"execution_id": str(test_execution.id), "summary": "true"},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert "eval_explanation_summary" in result
        assert result["eval_explanation_summary"] == {"summary": "test summary data"}

    def test_execution_metrics_with_zero_calls(self, sdk_client, run_test, db):
        """execution with no CallExecution records returns empty percentiles."""
        execution = TestExecution.objects.create(
            run_test=run_test,
            status="completed",
            total_calls=0,
            started_at=timezone.now(),
        )

        with (
            patch("sdk.views.analytics.connection") as mock_conn,
            patch(
                "sdk.views.analytics._compute_latency_percentiles_sql",
                return_value={},
            ),
        ):
            mock_cursor = _build_mock_cursor(FAKE_KPI_COLUMNS, FAKE_KPI_ROW)
            mock_conn.cursor.return_value.__enter__ = MagicMock(
                return_value=mock_cursor
            )
            mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)

            response = sdk_client.get(
                METRICS_URL,
                {"execution_id": str(execution.id)},
            )

        assert response.status_code == status.HTTP_200_OK
        metrics = response.json()["result"]["metrics"]
        # No calls with avg_agent_latency_ms → empty percentiles
        assert metrics["latency"]["percentiles"] == {}

    def test_analytics_multiple_run_tests_same_name(
        self, sdk_client, organization, workspace, scenario, db
    ):
        """When multiple RunTests share the same name, analytics uses
        the latest completed execution across all of them."""
        rt1 = RunTest.objects.create(
            name="shared-name",
            organization=organization,
            workspace=workspace,
        )
        rt2 = RunTest.objects.create(
            name="shared-name",
            organization=organization,
            workspace=workspace,
        )

        # rt1 has an older completed execution
        TestExecution.objects.create(
            run_test=rt1,
            status="completed",
            total_calls=5,
            started_at=timezone.now(),
            completed_at=timezone.now(),
        )
        # rt2 has a newer completed execution
        import datetime

        newer = TestExecution.objects.create(
            run_test=rt2,
            status="completed",
            total_calls=10,
            started_at=timezone.now(),
            completed_at=timezone.now() + datetime.timedelta(hours=1),
        )

        response = sdk_client.get(
            ANALYTICS_URL,
            {"run_test_name": "shared-name"},
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        # Should pick the newer execution (from rt2)
        assert result["execution_id"] == str(newer.id)


@pytest.mark.django_db
@pytest.mark.integration
@pytest.mark.api
class TestSimulationAnalyticsEvalNameAverages:
    """eval_name narrows eval_averages to the evals kept in eval_results."""

    @staticmethod
    def _bind(organization, run_test, name, output, normalized):
        return SimulateEvalConfig.objects.create(
            name=name,
            run_test=run_test,
            eval_template=EvalTemplate.objects.create(
                name=f"{name} template",
                config={"output": output},
                organization=organization,
                output_type_normalized=normalized,
            ),
        )

    @pytest.mark.parametrize(
        ("eval_name", "expected"),
        [
            ("Accuracy", {"avg_accuracy": 100.0}),
            ("Fluency", {"avg_fluency": 90.0}),
            ("Nonexistent", {}),
            (None, {"avg_accuracy": 100.0, "avg_fluency": 90.0}),
        ],
    )
    def test_eval_name_filter_limits_eval_averages(
        self,
        sdk_client,
        organization,
        run_test,
        test_execution,
        scenario,
        eval_name,
        expected,
    ):
        """eval_name drops averages of evals it excludes."""
        accuracy = self._bind(
            organization, run_test, "Accuracy", "Pass/Fail", "pass_fail"
        )
        fluency = self._bind(organization, run_test, "Fluency", "score", "percentage")
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            eval_outputs={
                str(accuracy.id): {
                    "name": "Accuracy",
                    "status": "completed",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                },
                str(fluency.id): {
                    "name": "Fluency",
                    "status": "completed",
                    "output": 0.9,
                    "output_type": "score",
                },
            },
        )
        params = {"execution_id": str(test_execution.id), "summary": "false"}
        if eval_name is not None:
            params["eval_name"] = eval_name

        response = sdk_client.get(ANALYTICS_URL, params)

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["eval_averages"] == expected
        # eval_results and eval_averages cover the same evals
        assert sorted(
            binding["name"]
            for template in result["eval_results"]
            for binding in template["result"]
        ) == sorted(
            name
            for name in ("Accuracy", "Fluency")
            if f"avg_{name.lower()}" in expected
        )
        # The execution-wide summary is not narrowed by the eval filter
        assert result["system_summary"]["total_calls"] == 1

    @pytest.mark.parametrize(
        ("eval_name", "kept"),
        [("Correctness", True), ("Tone check", False)],
    )
    def test_eval_name_filter_follows_renamed_eval(
        self,
        sdk_client,
        organization,
        run_test,
        test_execution,
        scenario,
        eval_name,
        kept,
    ):
        """After a rename, eval_averages and eval_results pick the same eval."""
        config = self._bind(
            organization, run_test, "Tone check", "Pass/Fail", "pass_fail"
        )
        CallExecution.objects.create(
            test_execution=test_execution,
            scenario=scenario,
            status="completed",
            eval_outputs={
                str(config.id): {
                    "name": "Tone check",
                    "status": "completed",
                    "output": "Passed",
                    "output_type": "Pass/Fail",
                }
            },
        )
        # Renamed without a rerun: the stored outputs keep the old name
        config.name = "Correctness"
        config.save()

        response = sdk_client.get(
            ANALYTICS_URL,
            {
                "execution_id": str(test_execution.id),
                "eval_name": eval_name,
                "summary": "false",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        result_config_ids = [
            config_stats["id"]
            for template_summary in result["eval_results"]
            for config_stats in template_summary["result"]
        ]
        assert result_config_ids == ([str(config.id)] if kept else [])
        assert list(result["eval_averages"].values()) == ([100.0] if kept else [])
