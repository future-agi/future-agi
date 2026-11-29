"""Run verdicts and Debug failures distinguish hosted faults from agent failures."""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.models.eval_config import SimulateEvalConfig

pytestmark = pytest.mark.django_db


@pytest.fixture
def run(organization, workspace):
    run_test = RunTest.objects.create(
        name="Refund run", organization=organization, workspace=workspace
    )
    scenario = Scenarios.objects.create(
        name="Refund", source="test", organization=organization, workspace=workspace
    )
    return TestExecution.objects.create(run_test=run_test, status="completed"), scenario


@pytest.fixture
def hosted(run, organization, workspace):
    execution, _ = run
    deadline = timezone.now() + timedelta(hours=1)
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_test=execution.run_test,
        test_execution=execution,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=deadline,
        scenario_count=1,
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=deadline,
    )
    return job, attempt


def _call(run, *, status="completed", metadata=None, eval_outputs=None):
    execution, scenario = run
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=status,
        simulation_call_type=CallExecution.SimulationCallType.VOICE,
        duration_seconds=30,
        call_metadata=metadata or {},
        eval_outputs=eval_outputs or {},
    )


@pytest.mark.parametrize(
    ("receipt_status", "failure", "expected"),
    [
        ("errored", {"domain": "world", "code": "evidence_unmeasured"}, 0),
        ("errored", None, 0),
        ("errored", {"domain": "agent", "code": "agent_stalled"}, 1),
        # Legacy sealed receipts can retain `failed` after their call is graded `errored`.
        ("failed", {"domain": "world", "code": "evidence_unmeasured"}, 0),
    ],
    ids=["world", "unattributed", "agent", "legacy-world-graded-after-seal"],
)
def test_hosted_errors_only_count_against_the_agent_when_attributed(
    auth_client, run, hosted, receipt_status, failure, expected
):
    execution, _ = run
    job, attempt = hosted
    body = {"status": receipt_status}
    if failure is not None:
        body["failure"] = failure
    call = _call(
        run,
        status="failed",
        metadata={"harness_outcome_status": "errored", "hosted_harness_receipt": body},
    )
    registration = HostedHarnessScenario.objects.create(
        job=job, scenario_key="refund", call_execution=call
    )
    HostedHarnessReceipt.objects.create(
        job=job,
        attempt=attempt,
        scenario=registration,
        attempt_number=1,
        digest="sha256:" + "0" * 64,
        status=receipt_status,
        body=body,
    )

    kpis = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
    analytics = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    )
    listed = auth_client.get(f"/simulate/run-tests/{execution.run_test_id}/executions/")

    assert kpis.status_code == 200, kpis.content
    assert kpis.json()["failing_calls"] == expected
    assert analytics.status_code == 200, analytics.content
    assert listed.status_code == 200, listed.content
    [row] = listed.json()["results"]
    assert row["outcome_failed"] == row["scored"] == expected
    assert row["outcome_errored"] == 1 - expected
    verdict = "failed" if expected else "no_score"
    assert (
        analytics.json()["summary"]["outcome_status"]
        == row["outcome_status"]
        == verdict
    )


def test_skipped_scenarios_still_count_but_user_stops_do_not(auth_client, run):
    execution, _ = run
    _call(run, status="cancelled", metadata={"harness_outcome_status": "skipped"})
    _call(run, status="cancelled")

    response = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")

    assert response.status_code == 200, response.content
    assert response.json()["failing_calls"] == 1


def test_analytics_summary_keeps_a_plain_failed_call_in_the_run_verdict(
    auth_client, organization, run
):
    execution, _ = run
    template = EvalTemplate.objects.create(
        name="Gate",
        config={"output": "Pass/Fail"},
        organization=organization,
        output_type_normalized="pass_fail",
    )
    gate = SimulateEvalConfig.objects.create(
        name="Gate", eval_template=template, run_test=execution.run_test
    )
    for _ in range(14):
        _call(
            run,
            eval_outputs={str(gate.id): {"status": "completed", "output": "Passed"}},
        )
    _call(run, status="failed")

    kpis = auth_client.get(f"/simulate/test-executions/{execution.id}/kpis/")
    analytics = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/analytics/"
    )

    assert kpis.status_code == 200, kpis.content
    assert analytics.status_code == 200, analytics.content
    summary = analytics.json()["summary"]
    assert summary["outcomes"]["passed"] == 14
    assert summary["outcomes"]["error"] == 1
    assert summary["outcome_status"] == "failed"
    assert kpis.json()["failing_calls"] == 1
