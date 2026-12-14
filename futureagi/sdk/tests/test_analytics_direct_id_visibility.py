"""Direct-ID visibility tests for SDK simulation analytics endpoints.

Direct-ID reads (``execution_id`` and ``call_execution_id``) across:
- ``GET /sdk/api/v1/simulation/metrics/``
- ``GET /sdk/api/v1/simulation/runs/``
- ``GET /sdk/api/v1/simulation/analytics/``

must apply the same user-run visibility filter (``user_executions()``) and
soft-delete exclusion (``RunTest.deleted``, ``TestExecution.deleted``, and
``CallExecution.deleted``) as list reads.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models import OrgApiKey
from simulate.models import (
    AgentDefinition,
    AgentFixRun,
    AgentVersion,
    CallExecution,
    HostedHarnessJob,
    RunTest,
    Scenarios,
    TestExecution,
)

pytestmark = pytest.mark.django_db

METRICS_URL = "/sdk/api/v1/simulation/metrics/"
RUNS_URL = "/sdk/api/v1/simulation/runs/"
ANALYTICS_URL = "/sdk/api/v1/simulation/analytics/"

EXECUTION_ID_URLS = (METRICS_URL, RUNS_URL, ANALYTICS_URL)
CALL_EXECUTION_ID_URLS = (METRICS_URL, RUNS_URL)


@pytest.fixture
def sdk_client(api_client, organization, user):
    """API client authenticated with a real OrgApiKey."""
    suffix = uuid.uuid4().hex[:10]
    api_key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"sdk_direct_vis_key_{suffix}",
        secret_key=f"sdk_direct_vis_secret_{suffix}",
        name=f"Direct Visibility Test Key {suffix}",
        enabled=True,
        type="user",
    )
    api_client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
    )
    return api_client


@pytest.fixture
def scenario(organization, workspace):
    return Scenarios.objects.create(
        name=f"Direct Visibility Scenario {uuid.uuid4().hex[:8]}",
        description="Scenario for direct-id visibility tests",
        source="direct visibility test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
    )


def _make_run_bundle(organization, workspace, scenario, *, name=None):
    now = timezone.now()
    run_test = RunTest.objects.create(
        name=name or f"sim-run-{uuid.uuid4().hex[:8]}",
        description="SDK analytics run test",
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_calls=1,
        completed_calls=1,
        failed_calls=0,
        started_at=now - timedelta(minutes=2),
        completed_at=now,
        eval_explanation_summary={"summary": "visible summary"},
        eval_explanation_summary_status="completed",
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        duration_seconds=45,
        cost_cents=12,
        avg_agent_latency_ms=180,
        response_time_ms=210,
        overall_score=90.0,
        started_at=now - timedelta(minutes=2),
        completed_at=now,
        call_summary="Visible call summary",
        ended_reason="completed",
    )
    return run_test, execution, call


def _make_hosted_job(
    organization,
    workspace,
    *,
    run_test=None,
    test_execution=None,
    payload=None,
    verify_of=None,
    fix_run=None,
):
    return HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{uuid.uuid4().hex}",
        request_digest=f"sha256:{uuid.uuid4().hex}{uuid.uuid4().hex}",
        schema_version="1.0",
        payload=payload or {},
        seed=1,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        run_test=run_test,
        test_execution=test_execution,
        verify_of=verify_of,
        fix_run=fix_run,
    )


def _attach_non_user_job(kind, organization, workspace, run_test, execution):
    if kind == "verify_run":
        parent_env = _make_hosted_job(organization, workspace)
        return _make_hosted_job(
            organization,
            workspace,
            run_test=run_test,
            test_execution=execution,
            verify_of=parent_env,
        )
    if kind == "validation_job":
        return _make_hosted_job(
            organization,
            workspace,
            run_test=run_test,
            test_execution=execution,
            payload={"metadata": {"certify_only": True}},
        )
    if kind == "benchmark_worker":
        return _make_hosted_job(
            organization,
            workspace,
            run_test=run_test,
            test_execution=execution,
            payload={
                "metadata": {
                    "benchmark_job": {
                        "schema_version": "futureagi.benchmark-job.v1",
                    }
                }
            },
        )
    if kind == "fix_check_run":
        parent_env = _make_hosted_job(organization, workspace)
        agent = AgentDefinition.objects.create(
            agent_name=f"Fix Agent {uuid.uuid4().hex[:8]}",
            inbound=True,
            description="Agent for fix check run",
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.objects.create(
            agent_definition=agent,
            organization=organization,
            workspace=workspace,
            version_number=1,
            description="Base version",
            commit_message="",
        )
        fix_run = AgentFixRun.objects.create(
            organization=organization,
            workspace=workspace,
            environment=parent_env,
            base_agent_version=version,
            request={},
        )
        return _make_hosted_job(
            organization,
            workspace,
            run_test=run_test,
            test_execution=execution,
            fix_run=fix_run,
        )
    raise AssertionError(f"Unexpected non-user job kind: {kind}")


# ---------------------------------------------------------------------------
# Positive controls: ordinary runs remain readable on all direct-ID endpoints
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hosted", [False, True], ids=["plain-run", "hosted-user-run"])
def test_ordinary_user_runs_remain_readable_by_direct_ids(
    sdk_client, organization, workspace, scenario, hosted
):
    run_test, execution, call = _make_run_bundle(organization, workspace, scenario)
    if hosted:
        _make_hosted_job(
            organization,
            workspace,
            run_test=run_test,
            test_execution=execution,
            payload={},
        )

    for url in EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"execution_id": str(execution.id)})
        assert res.status_code == status.HTTP_200_OK, (url, res.json())
        assert res.json()["result"]["execution_id"] == str(execution.id)

    for url in CALL_EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"call_execution_id": str(call.id)})
        assert res.status_code == status.HTTP_200_OK, (url, res.json())
        assert res.json()["result"]["call_execution_id"] == str(call.id)


# ---------------------------------------------------------------------------
# Gap 1: runs outside user_executions() are 404 on every direct-ID endpoint
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    ["fix_check_run", "verify_run", "validation_job", "benchmark_worker"],
)
def test_non_user_runs_return_404_on_direct_execution_and_call_ids(
    sdk_client, organization, workspace, scenario, kind
):
    run_test, execution, call = _make_run_bundle(organization, workspace, scenario)
    _attach_non_user_job(kind, organization, workspace, run_test, execution)

    for url in EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"execution_id": str(execution.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (kind, url, res.json())

    for url in CALL_EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"call_execution_id": str(call.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (kind, url, res.json())

    # List reads already hide the same non-user execution.
    metrics_list = sdk_client.get(METRICS_URL, {"run_test_name": run_test.name})
    assert metrics_list.status_code == status.HTTP_200_OK
    assert metrics_list.json()["result"]["results"] == []

    runs_list = sdk_client.get(RUNS_URL, {"run_test_name": run_test.name})
    assert runs_list.status_code == status.HTTP_200_OK
    assert runs_list.json()["result"]["results"] == []

    analytics_latest = sdk_client.get(ANALYTICS_URL, {"run_test_name": run_test.name})
    assert analytics_latest.status_code == status.HTTP_200_OK
    assert "execution_id" not in analytics_latest.json()["result"]


# ---------------------------------------------------------------------------
# Gap 2: soft-deleted runs are 404 on every direct-ID endpoint
# ---------------------------------------------------------------------------


def test_soft_deleted_run_test_returns_404_on_direct_execution_and_call_ids(
    sdk_client, organization, workspace, scenario
):
    run_test, execution, call = _make_run_bundle(organization, workspace, scenario)
    RunTest.objects.filter(id=run_test.id).update(deleted=True)

    for url in EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"execution_id": str(execution.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (url, res.json())

    for url in CALL_EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"call_execution_id": str(call.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (url, res.json())

    # List reads also return 404 for the soft-deleted RunTest.
    for url in EXECUTION_ID_URLS:
        list_res = sdk_client.get(url, {"run_test_name": run_test.name})
        assert list_res.status_code == status.HTTP_404_NOT_FOUND, (url, list_res.json())


def test_soft_deleted_execution_returns_404_on_direct_execution_and_call_ids(
    sdk_client, organization, workspace, scenario
):
    _, execution, call = _make_run_bundle(organization, workspace, scenario)
    TestExecution.objects.filter(id=execution.id).update(deleted=True)

    for url in EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"execution_id": str(execution.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (url, res.json())

    for url in CALL_EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"call_execution_id": str(call.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (url, res.json())


def test_soft_deleted_call_returns_404_on_direct_call_ids(
    sdk_client, organization, workspace, scenario
):
    _, _, call = _make_run_bundle(organization, workspace, scenario)
    CallExecution.objects.filter(id=call.id).update(deleted=True)

    for url in CALL_EXECUTION_ID_URLS:
        res = sdk_client.get(url, {"call_execution_id": str(call.id)})
        assert res.status_code == status.HTTP_404_NOT_FOUND, (url, res.json())
