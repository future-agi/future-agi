"""Per-call Debug Analysis of a simulation run and its Omega claim boundaries."""

import json
import uuid
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.test import override_settings
from django.utils import timezone

from simulate.models import Scenarios
from simulate.models.agent_definition import AgentDefinition
from simulate.models.agent_version import AgentVersion
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution
from tracer.models.trace_grouping import (
    GroupingFeatureState,
    TraceGroupingFeatureJob,
)
from tracer.models.trace_investigation import (
    TraceInvestigationAttempt,
    TraceInvestigationJob,
    TraceInvestigationJobState,
    TraceInvestigationReport,
)
from tracer.queries.grouping import export_grouping_snapshot
from tracer.services.grouping import context as grouping_context
from tracer.services.grouping.control import claim_feature_jobs, claim_grouping_work
from tracer.services.grouping.feature_completion import complete_feature_job
from tracer.services.simulation_diagnosis import _is_caller_fault
from tracer.services.simulation_investigation import (
    _CALLER_TEXT_LIMIT,
    SimulationInvestigationConflict,
    _tool_calls,
    simulation_evidence_page,
)
from tracer.services.trace_investigation import (
    InvestigationConflict,
    canonical_wire_result_digest,
    claim_due_investigations,
    publish_investigation,
    update_investigation_attempt,
)
from tracer.tests.test_grouping_runtime import FakeFeatureStore, _feature_rows

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("_debug_failures_readable"),
]


def _execution(organization, workspace, scenario, name, call_status):
    run = RunTest.objects.create(
        name=name, organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run, status=TestExecution.ExecutionStatus.COMPLETED
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=call_status,
        call_summary=f"{name} only",
    )
    return execution, call


def test_debug_claim_reads_only_the_selected_execution(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    selected, selected_call = _execution(
        organization, workspace, scenario, "selected", CallExecution.CallStatus.FAILED
    )
    other, other_call = _execution(
        organization, workspace, scenario, "other", CallExecution.CallStatus.COMPLETED
    )
    url = f"/simulate/test-executions/{selected.id}/debug-analysis/"

    assert auth_client.get(url).json()["status"] == "not_requested"
    started = auth_client.post(url)
    assert started.status_code == 202
    assert started.json()["status"] == "pending"
    assert auth_client.post(url).json()["job_id"] == started.json()["job_id"]
    assert (
        auth_client.get(f"/simulate/test-executions/{other.id}/debug-analysis/").json()[
            "status"
        ]
        == "not_requested"
    )

    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]
    assert claim["workload_type"] == "simulation_test_execution"
    assert claim["test_execution_id"] == selected.id
    assert "trace_id" not in claim
    page = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )
    assert page["total_calls"] == 1
    assert page["next_cursor"] == 1
    assert page["calls"][0]["call_execution_id"] == str(selected_call.id)
    assert page["calls"][0]["call_summary"] == "selected only"
    assert str(other_call.id) not in str(page)
    with pytest.raises(SimulationInvestigationConflict, match="Attempt is not active"):
        simulation_evidence_page(
            attempt_id=claim["attempt_id"], lease_token="wrong-lease", cursor=0
        )


def _failure_result(claim, call):
    """A completed Omega report finding one failure in `call`."""
    result = {
        "contract_version": claim["contract_version"],
        "workload_type": claim["workload_type"],
        "organization_id": claim["organization_id"],
        "workspace_id": claim["workspace_id"],
        "project_id": claim["project_id"],
        "job_id": claim["job_id"],
        "generation": claim["generation"],
        "attempt_id": claim["attempt_id"],
        "test_execution_id": claim["test_execution_id"],
        "engine_version": claim["engine_version"],
        "read_cutoff": claim["read_cutoff"],
        "memory_snapshot_id": claim["memory"]["snapshot_id"],
        "memory_digest": claim["memory"]["digest"],
        "evidence_digest": f"sha256:{'e' * 64}",
        "execution_status": "completed",
        "outcome": "failure",
        "findings": [
            {
                "finding_id": "refund-mismatch",
                "kind": "outcome",
                "statement": "The refund amount was incorrect.",
                "requirement_id": "refund-policy",
                "evidence_ids": ["refund-evidence"],
                "recovery": "not_observed",
                "attribution": {
                    role: {
                        "status": "unknown" if role == "origin" else "supported",
                        "call_execution_id": None if role == "origin" else call.id,
                        "evidence_ids": [] if role == "origin" else ["refund-evidence"],
                    }
                    for role in ("origin", "decisive", "symptom")
                },
            }
        ],
        "requirement_checks": [
            {
                "requirement_id": "refund-policy",
                "requirement": "Refund the requested amount.",
                "status": "violated",
                "evidence_ids": ["refund-evidence"],
            }
        ],
        "evidence_receipts": [
            {
                "evidence_id": "refund-evidence",
                "call_execution_id": call.id,
                "excerpt": "requested=100 executed=10",
            }
        ],
        "verification_receipts": [],
        "coverage": {
            "scope": "completed simulation calls",
            "observed_call_count": 1,
            "read_complete": True,
        },
        "usage": {
            "model_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0,
            "cost_status": "fully_priced",
        },
        "gateway_accounting": [],
    }
    result["result_digest"] = canonical_wire_result_digest(result)
    return result


def test_debug_investigates_each_call_as_its_own_job(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, first_call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    second_call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.FAILED,
        call_summary="second call",
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"

    assert auth_client.post(url).status_code == 202
    assert auth_client.post(url).status_code == 202
    jobs = TraceInvestigationJob.no_workspace_objects.filter(test_execution=execution)
    assert {job.call_execution_id for job in jobs} == {first_call.id, second_call.id}

    claims = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=2
    )["claims"]
    read = set()
    for claim in claims:
        page = simulation_evidence_page(
            attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
        )
        # A claim reads exactly one call, the way a trace claim reads one trace.
        assert page["total_calls"] == 1
        read.add(page["calls"][0]["call_execution_id"])
    assert read == {str(first_call.id), str(second_call.id)}


def test_debug_rejects_nonterminal_calls_then_retries_cancelled_job(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Billing",
        source="Billing policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "retry", CallExecution.CallStatus.PENDING
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    assert auth_client.post(url).status_code == 409
    assert auth_client.get(url).json()["status"] == "not_requested"

    call.status = CallExecution.CallStatus.COMPLETED
    call.save(update_fields=["status"])
    first = auth_client.post(url).json()
    job = TraceInvestigationJob.no_workspace_objects.get(call_execution=call)
    job.state = TraceInvestigationJobState.CANCELLED
    job.save(update_fields=["state"])
    assert auth_client.get(url).json()["status"] == "failed"

    retried = auth_client.post(url)
    assert retried.status_code == 202
    assert retried.json()["status"] == "pending"
    assert (
        TraceInvestigationJob.no_workspace_objects.filter(
            test_execution=execution
        ).count()
        == 1
    )
    assert retried.json()["generation"] == first["generation"] + 1
    assert auth_client.post(url).json()["generation"] == retried.json()["generation"]


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_debug_publication_retains_scoped_findings_for_grouping(
    auth_client, client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "selected", CallExecution.CallStatus.FAILED
    )
    _, foreign_call = _execution(
        organization, workspace, scenario, "other", CallExecution.CallStatus.FAILED
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    assert auth_client.post(url).status_code == 202
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]
    # A sibling call in the same run: the report covers only its own call.
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    result = _failure_result(claim, call)

    foreign = deepcopy(result)
    foreign["evidence_receipts"][0]["call_execution_id"] = foreign_call.id
    foreign["result_digest"] = canonical_wire_result_digest(foreign)
    with pytest.raises(InvestigationConflict, match="outside execution scope"):
        publish_investigation(
            idempotency_key=str(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            result=foreign,
            wire_result_digest=foreign["result_digest"],
        )
    wire_result = deepcopy(result)
    wire_result["read_cutoff"] = claim["read_cutoff"].isoformat()
    wire_result["result_digest"] = canonical_wire_result_digest(wire_result)

    response = client.post(
        "/tracer/internal/error-feed-v2/reports/",
        {
            "idempotency_key": str(claim["attempt_id"]),
            "lease_token": claim["lease_token"],
            "result": wire_result,
        },
        content_type="application/json",
        HTTP_AUTHORIZATION="Bearer test-secret",
    )
    assert response.status_code == 200, response.json()
    receipt = response.json()
    assert receipt["status"] == "accepted"
    assert receipt["grouping_status"] == "pending"
    report = TraceInvestigationReport.no_workspace_objects.get(id=receipt["report_id"])
    assert report.test_execution_id == execution.id
    assert report.trace_id is None
    assert report.evidence_receipts.get().call_execution_id == call.id
    assert (
        auth_client.get(url).json()["findings"][0]["statement"]
        == result["findings"][0]["statement"]
    )

    snapshot = export_grouping_snapshot(report=report)
    assert snapshot["report"]["workload_type"] == "simulation_test_execution"
    assert snapshot["report"]["test_execution_id"] == str(execution.id)
    assert snapshot["report"]["evidence_receipts"][0]["call_execution_id"] == str(
        call.id
    )
    assert snapshot["report"]["trace_id"] is None


def test_debug_finding_without_a_broken_goal_is_grouped(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "passing", CallExecution.CallStatus.COMPLETED
    )
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]
    result = _failure_result(claim, call)
    result["outcome"] = "success"
    result["requirement_checks"][0]["status"] = "satisfied"
    result["findings"][0].update(requirement_id=None, recovery="unrecovered")
    result["result_digest"] = canonical_wire_result_digest(result)

    receipt = publish_investigation(
        idempotency_key=str(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        result=result,
        wire_result_digest=result["result_digest"],
    )

    # A one-off no authored goal covers groups with the same one-off on other calls.
    report = TraceInvestigationReport.no_workspace_objects.get(id=receipt["report_id"])
    snapshot = export_grouping_snapshot(report=report)
    assert receipt["grouping_status"] == "pending"
    assert report.has_issues is True
    assert [
        finding["requirement_id"] for finding in snapshot["report"]["findings"]
    ] == [None]
    assert len(snapshot["occurrences"]) == 1


def test_debug_evidence_carries_the_runs_live_eval_verdicts(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "evals", CallExecution.CallStatus.COMPLETED
    )
    call.eval_outputs = {
        "harness-check": {
            "name": "answers_in_callers_language",
            "output": "Passed",
            "output_type": "Pass/Fail",
            "reason": "Replied in Spanish throughout.",
            "source": "harness",
            "status": "completed",
        },
        # A verdict whose config no longer exists is not evidence.
        str(uuid.uuid4()): {"name": "removed_eval", "output": "Failed"},
    }
    call.save(update_fields=["eval_outputs"])
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]

    page = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )

    assert page["calls"][0]["evaluations"] == [
        {
            "name": "answers_in_callers_language",
            "value": "Passed",
            "passed": True,
            "reason": "Replied in Spanish throughout.",
        }
    ]


@pytest.mark.parametrize("flag", ["", "0", "1"])
def test_debug_evidence_tags_eval_category_only_when_the_worker_reads_it(
    auth_client, organization, workspace, monkeypatch, flag
):
    # A worker that does not read `category` refuses a row carrying it, so the
    # key is sent only once the worker is switched to read it.
    monkeypatch.setenv("SIMULATION_EVIDENCE_EVAL_CATEGORY", flag)
    scenario = Scenarios.objects.create(
        name="Pickup",
        source="Pickup policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization,
        workspace,
        scenario,
        "category",
        CallExecution.CallStatus.COMPLETED,
    )
    call.eval_outputs = {
        "harness-check": {
            "name": "answers_in_callers_language",
            "output": "Passed",
            "output_type": "Pass/Fail",
            "reason": "Replied in Spanish throughout.",
            "source": "harness",
            "status": "completed",
        },
        "sub-goal-check": {
            "name": "pickup_matches_caller",
            "output": "Passed",
            "output_type": "Pass/Fail",
            "reason": "The harness judged the pickup correct.",
            "source": "harness",
            "kind": "judge",
            "status": "completed",
        },
        # A verdict whose config no longer exists is not evidence either way.
        str(uuid.uuid4()): {"name": "removed_eval", "output": "Failed"},
    }
    call.save(update_fields=["eval_outputs"])
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]

    page = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )

    expected = [
        {
            "name": "answers_in_callers_language",
            "value": "Passed",
            "passed": True,
            "reason": "Replied in Spanish throughout.",
        },
        {
            "name": "pickup_matches_caller",
            "value": "Passed",
            "passed": True,
            "reason": "The harness judged the pickup correct.",
        },
    ]
    if flag == "1":
        expected[0]["category"] = "evaluation"
        expected[1]["category"] = "sub_goal"
    assert page["calls"][0]["evaluations"] == expected


def test_debug_evidence_carries_the_agent_prompt_and_recorded_tool_calls(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Booking",
        source="Booking policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "tools", CallExecution.CallStatus.COMPLETED
    )
    agent = AgentDefinition.objects.create(
        agent_name="Booking Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+15551230000",
        inbound=True,
        description="Draft prompt",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "description": "You book tables. Confirm the party size first.",
            "api_key": "never-served",
        },
    )
    call.agent_version = version
    call.call_metadata = {"agent_prompt": "You book tables."}
    call.provider_call_data = {
        "livekit": {
            "tool_calls": [
                {
                    "name": "book_table",
                    "arguments": {"party_size": 4},
                    "result": "x" * 4100,
                    "ok": True,
                    "error": None,
                    "refused": False,
                    "at": 12.5,
                    "start_time_ms": 12500,
                },
                {"arguments": {}},
            ]
        }
    }
    call.save(update_fields=["agent_version", "call_metadata", "provider_call_data"])
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]

    served = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )["calls"][0]

    # The version's prompt wins over call_metadata's copy, and nothing else
    # from the snapshot is served.
    assert served["agent_prompt"] == "You book tables. Confirm the party size first."
    assert "never-served" not in str(served)
    [tool] = served["tool_calls"]
    assert tool["name"] == "book_table"
    assert tool["arguments"] == {"party_size": 4}
    assert tool["start_time_ms"] == 12500
    assert "at" not in tool
    assert tool["result"].startswith("x" * 4000)
    assert tool["result"].endswith("... [100 more characters]")

    # A call no provider recorded tools for has no tool_calls, not an empty list.
    call.provider_call_data = {"livekit": {"transcript": []}}
    call.agent_version = None
    call.save(update_fields=["provider_call_data", "agent_version"])
    served = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )["calls"][0]
    assert "tool_calls" not in served
    assert served["agent_prompt"] == "You book tables."


def _tool_call(index, **fields):
    return {"name": f"tool_{index}", "ok": True, **fields}


def _served_tool_calls(tool_calls):
    return _tool_calls(
        SimpleNamespace(provider_call_data={"livekit": {"tool_calls": tool_calls}})
    )


def test_tool_call_values_are_cut_by_their_serialized_size():
    small = {"party_size": 4}
    large = {"rows": ["x" * 100] * 100}
    [served] = _served_tool_calls(
        [_tool_call(0, arguments=small, result=large, error=["y" * 5000])]
    )

    assert served["arguments"] == small
    assert served["result"].startswith('{"rows":["')
    assert "more characters]" in served["result"]
    assert len(served["result"]) < 4100
    assert served["error"].startswith('["yyy')
    assert served["ok"] is True


def test_tool_calls_stop_at_the_total_and_say_how_many_were_left_out():
    served = _served_tool_calls(
        [_tool_call(index, result="x" * 4000) for index in range(100)]
    )

    assert len(json.dumps(served)) < 260_000
    assert served[-1]["name"] == "tool_calls_omitted"
    assert served[-1]["result"].startswith(f"{101 - len(served)} more recorded")
    assert [entry["name"] for entry in served[:3]] == ["tool_0", "tool_1", "tool_2"]


def test_tool_calls_stop_at_the_count_limit_the_worker_accepts():
    fits = [_tool_call(index) for index in range(500)]
    assert _served_tool_calls(fits) == fits

    served = _served_tool_calls([_tool_call(index) for index in range(600)])
    assert len(served) == 500
    assert served[-1]["name"] == "tool_calls_omitted"
    assert served[-1]["result"].startswith("101 more recorded")


def test_debug_evidence_page_fits_a_call_with_the_most_tool_calls(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Booking",
        source="Booking policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "large", CallExecution.CallStatus.COMPLETED
    )
    # As many tool calls as a call may carry, each with a large dict: about 7 MB
    # before the limits, which would fail the whole analysis.
    call.call_metadata = {"agent_prompt": "Follow the booking policy. " * 2000}
    call.provider_call_data = {
        "livekit": {
            "tool_calls": [
                _tool_call(
                    index,
                    arguments={"rows": ["x" * 100] * 100},
                    result="y" * 4000,
                )
                for index in range(500)
            ]
        }
    }
    call.save(update_fields=["call_metadata", "provider_call_data"])
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]

    page = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )

    assert len(json.dumps(page, separators=(",", ":")).encode()) < 1_800_000
    [served] = page["calls"]
    assert served["tool_calls"][0]["name"] == "tool_0"
    assert served["tool_calls"][-1]["name"] == "tool_calls_omitted"
    assert page["next_cursor"] == page["total_calls"] == 1


@override_settings(
    INTERNAL_API_SECRET="test-secret",
    ERROR_FEED_GROUPING_ENABLED=True,
    ERROR_FEED_GROUPING_BUDGET_ENFORCED=False,
)
def test_debug_reports_of_sibling_calls_stay_current_for_grouping(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, first_call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claims = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=2
    )["claims"]
    reports = []
    for claim in claims:
        call = TraceInvestigationJob.no_workspace_objects.get(
            id=claim["job_id"]
        ).call_execution
        result = _failure_result(claim, call)
        receipt = publish_investigation(
            idempotency_key=str(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            result=result,
            wire_result_digest=result["result_digest"],
        )
        reports.append(receipt["report_id"])

    # One call's report must not replace its sibling's: both stay current and
    # keep their grouping work, so the run's calls can cluster together.
    current = TraceInvestigationReport.no_workspace_objects.filter(
        id__in=reports, is_current=True
    )
    assert current.count() == 2
    live = TraceGroupingFeatureJob.no_workspace_objects.filter(
        report_id__in=reports
    ).exclude(state=GroupingFeatureState.SUPERSEDED)
    assert live.count() == 2


def _ready_features():
    for feature in claim_feature_jobs(worker_id="test-feature-worker", limit=10)[
        "claims"
    ]:
        complete_feature_job(
            feature_job_id=uuid.UUID(feature["feature_job_id"]),
            lease_token=feature["lease_token"],
            status="ready",
            features=_feature_rows(feature["snapshot"]),
            store=FakeFeatureStore(),
        )


def _publish(claim):
    call = TraceInvestigationJob.no_workspace_objects.get(
        id=claim["job_id"]
    ).call_execution
    result = _failure_result(claim, call)
    publish_investigation(
        idempotency_key=str(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        result=result,
        wire_result_digest=result["result_digest"],
    )


@override_settings(
    ERROR_FEED_GROUPING_ENABLED=True,
    ERROR_FEED_GROUPING_ALL_PROJECTS=True,
    ERROR_FEED_GROUPING_DEBOUNCE_SECONDS=0,
    ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="10",
    ERROR_FEED_GROUPING_WORK_BUDGET_USD="10",
    ERROR_FEED_GROUPING_TENANT_BUDGET_USD="10",
)
def test_debug_groups_a_run_once_every_call_is_read(
    auth_client, organization, workspace, monkeypatch
):
    monkeypatch.setattr(grouping_context, "GroupingFeatureStore", FakeFeatureStore)
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, _ = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    first, second = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=2
    )["claims"]
    _publish(first)
    _ready_features()

    # One call is still being read: grouping it alone would show discovery a
    # single call, so the run waits.
    assert claim_grouping_work(worker_id="test-f6-worker", limit=1)["claims"] == []

    _publish(second)
    _ready_features()

    # The first call's work is still held back from its wait; it joins anyway.
    (claim,) = claim_grouping_work(worker_id="test-f6-worker", limit=1)["claims"]
    # The whole run is one cohort, so a failure shared across calls meets its peers.
    assert len(claim["pending_snapshots"]) == 2

    from simulate.services.call_rerun import clear_call_for_rerun
    from tracer.models.trace_grouping import GroupingWorkState, TraceGroupingWork

    job = TraceInvestigationJob.objects.get(pk=first["job_id"])
    clear_call_for_rerun(job.call_execution, clear_metadata=False)
    assert (
        TraceGroupingWork.objects.get(report_id=job.current_report_id).state
        == GroupingWorkState.SUPERSEDED
    )


@override_settings(
    ERROR_FEED_GROUPING_ENABLED=True,
    ERROR_FEED_GROUPING_ALL_PROJECTS=True,
    ERROR_FEED_GROUPING_DEBOUNCE_SECONDS=0,
    ERROR_FEED_GROUPING_PROJECT_BUDGET_USD="10",
    ERROR_FEED_GROUPING_WORK_BUDGET_USD="10",
    ERROR_FEED_GROUPING_TENANT_BUDGET_USD="10",
)
def test_claim_grouping_work_defers_settling_run_in_one_batch_and_skips_active_scope(
    auth_client, organization, workspace, monkeypatch
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from tracer.models.trace_grouping import GroupingWorkState, TraceGroupingWork

    monkeypatch.setattr(grouping_context, "GroupingFeatureStore", FakeFeatureStore)
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )

    # Settling simulation run: 5 completed reports + 1 call still running.
    settling_exec, _ = _execution(
        organization,
        workspace,
        scenario,
        "settling",
        CallExecution.CallStatus.COMPLETED,
    )
    for idx in range(5):
        CallExecution.objects.create(
            test_execution=settling_exec,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
            call_summary=f"settling {idx}",
        )
    auth_client.post(f"/simulate/test-executions/{settling_exec.id}/debug-analysis/")
    settling_claims = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=6
    )["claims"]
    for claim in settling_claims[:5]:
        _publish(claim)
    _ready_features()

    # First, with ONLY the 5-work settling run due, verify all 5 works defer in
    # one O(1) batch (bounded query count, no N+1 row-by-row deferral).
    before = timezone.now()
    with CaptureQueriesContext(connection) as settle_queries:
        empty = claim_grouping_work(worker_id="test-f6-worker", limit=1)
    assert empty == {"claims": []}
    assert len(settle_queries) < 15
    deferred = list(
        TraceGroupingWork.no_workspace_objects.filter(
            report__test_execution_id=settling_exec.id,
            state=GroupingWorkState.PENDING,
        ).values_list("not_before", flat=True)
    )
    assert len(deferred) == 5
    assert all(ts > before for ts in deferred)

    # Ready simulation run #2: all calls completed, ready to claim immediately
    # even when settling_exec's works are due again.
    TraceGroupingWork.no_workspace_objects.filter(
        report__test_execution_id=settling_exec.id,
        state=GroupingWorkState.PENDING,
    ).update(not_before=before - timedelta(seconds=5))
    ready_exec, _ = _execution(
        organization, workspace, scenario, "ready", CallExecution.CallStatus.COMPLETED
    )
    auth_client.post(f"/simulate/test-executions/{ready_exec.id}/debug-analysis/")
    (ready_claim,) = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"]
    _publish(ready_claim)
    _ready_features()

    result = claim_grouping_work(worker_id="test-f6-worker", limit=1)
    assert len(result["claims"]) == 1
    assert result["claims"][0]["project_id"] == str(ready_claim["project_id"])

    # Now create a second ready run while ready_exec holds a live CLAIMED attempt;
    # the busy scope must be skipped without blocking the new ready scope.
    third_exec, _ = _execution(
        organization, workspace, scenario, "third", CallExecution.CallStatus.COMPLETED
    )
    auth_client.post(f"/simulate/test-executions/{third_exec.id}/debug-analysis/")
    (third_claim,) = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"]
    _publish(third_claim)
    _ready_features()

    next_result = claim_grouping_work(worker_id="test-f6-worker", limit=1)
    assert len(next_result["claims"]) == 1
    assert next_result["claims"][0]["project_id"] == str(third_claim["project_id"])


def _unreadable_result(claim, call):
    """An Omega attempt that could not read the call (e.g. unparseable output)."""
    result = _failure_result(claim, call)
    result.update(
        execution_status="failed", outcome="unknown", findings=[], requirement_checks=[]
    )
    result["result_digest"] = canonical_wire_result_digest(result)
    return result


def test_debug_reads_a_call_again_once_when_its_analysis_fails(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    auth_client.post(url)

    def fail_once_more():
        (claim,) = claim_due_investigations(
            worker_id="test-worker", engine_version="omega-v1", limit=1
        )["claims"]
        result = _unreadable_result(claim, call)
        publish_investigation(
            idempotency_key=str(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            result=result,
            wire_result_digest=result["result_digest"],
        )
        return TraceInvestigationJob.no_workspace_objects.get(call_execution=call)

    # The first failure is read again before anyone sees it.
    job = fail_once_more()
    assert (job.state, job.generation, job.current_report_id) == (
        TraceInvestigationJobState.WAITING,
        2,
        None,
    )
    assert auth_client.get(url).json()["status"] == "pending"

    # One that repeats is left for the user to retry.
    job = fail_once_more()
    assert (job.state, job.generation) == (TraceInvestigationJobState.COMPLETED, 2)
    assert job.current_report.execution_status == "failed"


def test_debug_reads_a_call_again_when_its_read_outlived_its_lease(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    (claim,) = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"]
    # The result lands after the attempt's lease ran out, so it cannot count.
    TraceInvestigationAttempt.no_workspace_objects.filter(
        id=claim["attempt_id"]
    ).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    result = _failure_result(claim, call)
    publish_investigation(
        idempotency_key=str(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        result=result,
        wire_result_digest=result["result_digest"],
    )

    job = TraceInvestigationJob.no_workspace_objects.get(call_execution=call)
    assert (job.state, job.generation) == (TraceInvestigationJobState.WAITING, 2)


def test_debug_counts_calls_whose_own_analysis_ended_without_a_report(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, _ = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    auth_client.post(url)
    published, abandoned = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=2
    )["claims"]
    job = TraceInvestigationJob.no_workspace_objects.get(id=published["job_id"])
    result = _failure_result(published, job.call_execution)
    publish_investigation(
        idempotency_key=str(published["attempt_id"]),
        lease_token=published["lease_token"],
        result=result,
        wire_result_digest=result["result_digest"],
    )
    abandoned_call_id = TraceInvestigationJob.no_workspace_objects.get(
        id=abandoned["job_id"]
    ).call_execution_id
    TraceInvestigationJob.no_workspace_objects.filter(id=abandoned["job_id"]).update(
        state=TraceInvestigationJobState.CANCELLED
    )

    body = auth_client.get(url).json()
    # The run still has an answer, but it must not read the unread call as clean.
    assert body["status"] == "completed"
    assert body["summary"]["unanalyzed_call_ids"] == [str(abandoned_call_id)]

    # A call deleted after its job was queued must not break the polled read.
    CallExecution.objects.filter(id=abandoned_call_id).update(deleted=True)
    assert auth_client.get(url).status_code == 200


_CALL_ERROR_PREFIX = "The call's own error: "


def _requested_run(auth_client, organization, workspace, call_count):
    """A run whose Debug analysis was requested: its URL and its calls."""
    scenario = Scenarios.objects.create(
        name="Refund",
        source="Refund policy",
        organization=organization,
        workspace=workspace,
    )
    execution, first_call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    calls = [first_call]
    for _ in range(call_count - 1):
        calls.append(
            CallExecution.objects.create(
                test_execution=execution,
                scenario=scenario,
                status=CallExecution.CallStatus.COMPLETED,
            )
        )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    assert auth_client.post(url).status_code == 202
    return url, calls


def _abandon(calls):
    """End the calls' analyses with neither a report nor a reason."""
    TraceInvestigationJob.no_workspace_objects.filter(call_execution__in=calls).update(
        state=TraceInvestigationJobState.CANCELLED
    )


def _cancel(claim, reason):
    update_investigation_attempt(
        attempt_id=claim["attempt_id"],
        organization_id=claim["organization_id"],
        workspace_id=claim["workspace_id"],
        project_id=claim["project_id"],
        job_id=claim["job_id"],
        lease_token=claim["lease_token"],
        action="cancel",
        reason=reason,
    )


def _claim_all(count):
    claims = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=count
    )["claims"]
    assert len(claims) == count
    return claims


def _failed_message(auth_client, url):
    body = auth_client.get(url).json()
    assert body["status"] == "failed"
    return body["error_message"]


def test_debug_failure_does_not_read_the_calls_ended_reason(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 1)
    CallExecution.objects.filter(id=calls[0].id).update(
        ended_reason="customer-ended-call"
    )
    _abandon(calls)

    assert _failed_message(auth_client, url) == (
        "Debug analysis could not read 1 call. Retry the analysis."
    )


def test_debug_failure_prefers_the_report_then_the_cancellation(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 1)
    CallExecution.objects.filter(id=calls[0].id).update(error_message="line dropped")
    (claim,) = _claim_all(1)
    _cancel(claim, "worker_shutdown")
    assert _failed_message(auth_client, url) == "worker_shutdown"

    # A new generation does not inherit the reason the last one was cancelled for.
    assert auth_client.post(url).status_code == 202
    _abandon(calls)
    assert _failed_message(auth_client, url) == f"{_CALL_ERROR_PREFIX}line dropped"

    # The analysis's own report outranks the call's error. Its first failure is read
    # again on its own, so it takes two to settle.
    assert auth_client.post(url).status_code == 202
    for _ in range(2):
        (claim,) = _claim_all(1)
        result = _unreadable_result(claim, calls[0])
        result["error_message"] = "gateway_upstream_error:http_502"
        result["result_digest"] = canonical_wire_result_digest(result)
        publish_investigation(
            idempotency_key=str(claim["attempt_id"]),
            lease_token=claim["lease_token"],
            result=result,
            wire_result_digest=result["result_digest"],
        )
    assert _failed_message(auth_client, url) == "gateway_upstream_error:http_502"


def test_debug_failure_cuts_and_labels_the_calls_own_error(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 1)
    CallExecution.objects.filter(id=calls[0].id).update(error_message="x" * 500)
    _abandon(calls)

    assert _failed_message(auth_client, url) == f"{_CALL_ERROR_PREFIX}{'x' * 197}..."


def test_debug_failure_with_one_reason_still_names_every_call(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 3)
    claims = _claim_all(3)
    _cancel(claims[0], "worker_shutdown")
    explained = TraceInvestigationJob.no_workspace_objects.get(
        id=claims[0]["job_id"]
    ).call_execution_id
    _abandon([call for call in calls if call.id != explained])

    message = _failed_message(auth_client, url)
    assert message.startswith(
        f"Debug analysis failed for 3 calls: worker_shutdown (1 call: {explained}) | "
        "no reason recorded; retry the analysis (2 calls: "
    )
    assert all(message.count(str(call.id)) == 1 for call in calls)


def test_debug_failure_without_any_reason_asks_for_a_retry(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 2)
    _abandon(calls)

    message = _failed_message(auth_client, url)
    assert message.startswith(
        "Debug analysis failed for 2 calls: "
        "no reason recorded; retry the analysis (2 calls: "
    )
    assert all(str(call.id) in message for call in calls)


def test_debug_failure_lists_only_the_first_calls_of_a_reason(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 7)
    CallExecution.objects.filter(id__in=[call.id for call in calls]).update(
        error_message="line dropped"
    )
    _abandon(calls)

    message = _failed_message(auth_client, url)
    assert f"{_CALL_ERROR_PREFIX}line dropped (7 calls: " in message
    assert message.endswith(" and 2 more)")
    assert sum(str(call.id) in message for call in calls) == 5


def test_debug_failure_counts_the_reasons_it_leaves_out(
    auth_client, organization, workspace
):
    url, calls = _requested_run(auth_client, organization, workspace, 13)
    # The last call has no reason: it is still named after the cut.
    for index, call in enumerate(calls[:-1]):
        CallExecution.objects.filter(id=call.id).update(
            error_message=f"line dropped {index}"
        )
    _abandon(calls)

    message = _failed_message(auth_client, url)
    assert message.count(_CALL_ERROR_PREFIX) == 10
    assert message.endswith(
        " | 2 more reasons (2 calls) | "
        f"no reason recorded; retry the analysis (1 call: {calls[-1].id})"
    )


def _hosted_run(organization, workspace, execution, catalogue=None, **scenario_fields):
    """An environment job holding one authored scenario, and the run's child job."""

    def job(**fields):
        return HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=uuid.uuid4(),
            idempotency_key=uuid.uuid4().hex,
            request_digest="digest",
            schema_version="1.6",
            seed=1,
            artifact_level="standard",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            scenario_count=1,
            payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
            **fields,
        )

    environment = job(
        stage_outputs=[{"kind": "sub_goals", "data": {"sub_goals": catalogue or []}}]
    )
    job(environment=environment, run_test=execution.run_test, test_execution=execution)
    return HostedHarnessScenario.no_workspace_objects.create(
        job=environment,
        scenario_key="pin-booking",
        use_case="Book a guest ride",
        sub_goals=["exact_greeting", "spoken_pin_guidance"],
        tests="the agent books after a spoken PIN",
        **scenario_fields,
    )


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_simulation_evidence_http_page_matches_documented_contract(
    client, auth_client, organization, workspace
):
    from pathlib import Path

    from jsonschema import Draft4Validator

    scenario = Scenarios.objects.create(
        name="Booking", organization=organization, workspace=workspace
    )
    execution, _ = _execution(
        organization, workspace, scenario, "booking", CallExecution.CallStatus.COMPLETED
    )
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    (claim,) = claim_due_investigations(
        worker_id="worker", engine_version="omega-v1", limit=1
    )["claims"]
    route = "/tracer/internal/error-feed-v2/attempts/{attempt_id}/simulation-evidence/"

    def request(token):
        return client.post(
            route.format(**claim),
            {"lease_token": token, "cursor": 0},
            content_type="application/json",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )

    assert request("expired").status_code == 409
    response = request(claim["lease_token"])
    assert response.status_code == 200
    body = response.json()
    swagger = json.loads(
        (
            Path(__file__).resolve().parents[3] / "api_contracts/openapi/swagger.json"
        ).read_text()
    )
    documented = swagger["paths"][route]["post"]["responses"]["200"]["schema"]

    def native(schema):
        if isinstance(schema, list):
            return [native(item) for item in schema]
        if not isinstance(schema, dict):
            return schema
        if "$ref" in schema:
            return native(swagger["definitions"][schema["$ref"].split("/")[-1]])
        if schema.get("x-json-value"):
            return {}
        result = {
            key: native(item) for key, item in schema.items() if key != "x-nullable"
        }
        return (
            {"anyOf": [result, {"type": "null"}]}
            if schema.get("x-nullable")
            else result
        )

    validator = Draft4Validator(native(documented))
    validator.validate(body)
    for persona in (None, {"traits": ["patient", None, {"active": True}]}):
        body["calls"][0]["persona"] = persona
        validator.validate(body)
    for persona in (False, []):
        body["calls"][0]["persona"] = persona
        assert not validator.is_valid(body)
    del body["calls"][0]["persona"]
    assert not validator.is_valid(body)


def test_debug_evidence_carries_the_simulated_callers_situation_and_persona(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Fee disputes",
        source="Billing support",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "caller", CallExecution.CallStatus.COMPLETED
    )
    call.call_metadata = {"harness_scenario_key": "pin-booking"}
    call.save(update_fields=["call_metadata"])
    persona = {
        "name": "Dana Reyes",
        "personality": "impatient",
        "communication_style": "direct",
        "multilingual": True,
        "metadata": {"first_language": "Spanish", "member_id": "M-1042"},
    }
    authored = _hosted_run(
        organization,
        workspace,
        execution,
        instruction="You want a late-cancellation fee removed.",
        persona=persona,
    )
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    claim = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"][0]

    def served():
        return simulation_evidence_page(
            attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
        )["calls"][0]

    sibling = TestExecution.objects.create(run_test=execution.run_test)
    _hosted_run(
        organization,
        workspace,
        sibling,
        instruction="A different call",
        persona={"name": "Other"},
    )
    call_record = served()
    assert call_record["situation"] == "You want a late-cancellation fee removed."
    # The whole authored persona, including what the amend whitelist leaves out: the
    # caller's name, whether it switches language, and its languages and identifiers.
    assert call_record["persona"] == persona

    # Any shape but a persona object is left out, so the worker never refuses the
    # page over it.
    for malformed in ("A busy office manager.", ["impatient"], {}):
        authored.persona = malformed
        authored.save(update_fields=["persona"])
        assert served()["persona"] is None

    # A blank instruction is no situation.
    authored.instruction = "  \n\t "
    authored.save(update_fields=["instruction"])
    assert served()["situation"] is None

    # Outsized authored values are cut, so one scenario cannot push the page past
    # the payload limit. The persona stays an object with every key.
    authored.instruction = "x" * 930_000
    authored.persona = {**persona, "metadata": {"notes": "y" * 930_000}}
    authored.save(update_fields=["instruction", "persona"])
    call_record = served()
    assert call_record["situation"] == (
        "x" * _CALLER_TEXT_LIMIT
        + f"... [{930_000 - _CALLER_TEXT_LIMIT} more characters]"
    )
    assert set(call_record["persona"]) == set(persona)
    assert call_record["persona"]["name"] == "Dana Reyes"
    assert call_record["persona"]["metadata"].endswith("more characters]")
    assert len(json.dumps(call_record["persona"])) < 2 * _CALLER_TEXT_LIMIT

    # Older jobs have no execution link. Neither matching key proves identity.
    HostedHarnessJob.no_workspace_objects.filter(test_execution=execution).update(
        test_execution=None
    )
    call_record = served()
    assert (call_record["goals"], call_record["situation"], call_record["persona"]) == (
        None,
        None,
        None,
    )


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_debug_findings_are_filed_under_the_calls_authored_goals(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Guest rides",
        source="Guest booking",
        organization=organization,
        workspace=workspace,
    )
    execution, call = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    call.call_metadata = {"harness_scenario_key": "pin-booking"}
    call.save(update_fields=["call_metadata"])
    _hosted_run(organization, workspace, execution)
    auth_client.post(f"/simulate/test-executions/{execution.id}/debug-analysis/")
    (claim,) = claim_due_investigations(
        worker_id="test-worker", engine_version="omega-v1", limit=1
    )["claims"]

    page = simulation_evidence_page(
        attempt_id=claim["attempt_id"], lease_token=claim["lease_token"], cursor=0
    )
    assert page["calls"][0]["goals"] == {
        "use_case": "Book a guest ride",
        "sub_goals": ["exact_greeting", "spoken_pin_guidance"],
        "expected_outcome": "the agent books after a spoken PIN",
    }

    result = _failure_result(claim, call)
    invented = deepcopy(result["findings"][0])
    invented["finding_id"] = "invented"
    invented["requirement_id"] = "polite_tone"
    result["findings"][0]["requirement_id"] = "exact_greeting"
    result["findings"].append(invented)
    result["requirement_checks"] = [
        {**result["requirement_checks"][0], "requirement_id": name}
        for name in ("exact_greeting", "polite_tone")
    ]
    result["result_digest"] = canonical_wire_result_digest(result)
    publish_investigation(
        idempotency_key=str(claim["attempt_id"]),
        lease_token=claim["lease_token"],
        result=result,
        wire_result_digest=result["result_digest"],
    )

    findings = auth_client.get(
        f"/simulate/test-executions/{execution.id}/debug-analysis/"
    ).json()["findings"]
    # Only a sub-goal the call was authored to test becomes a goal.
    assert sorted(f["goal"] or "" for f in findings) == ["", "exact_greeting"]


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_debug_diagnosis_counts_broken_goals_from_the_evals(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Guest rides",
        source="Guest booking",
        organization=organization,
        workspace=workspace,
    )
    execution, greeted = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    looped = CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status="completed"
    )
    derailed = CallExecution.objects.create(
        test_execution=execution, scenario=scenario, status="completed"
    )
    verdicts = {
        greeted.id: [
            {"name": "exact_greeting", "held": False, "judged": True},
            {"name": "spoken_pin_guidance", "held": True, "judged": True},
            {"name": "ride_recorded", "held": True, "judged": False},
            {"judged": True, "held": False},  # malformed: no name
        ],
        looped.id: [
            # Nothing decided this one, so it was not tested on this call.
            {"name": "exact_greeting", "held": None, "judged": True},
            {"name": "spoken_pin_guidance", "held": True, "judged": True},
            # A code checkpoint is a goal too.
            {"name": "ride_recorded", "held": False, "judged": False},
        ],
        derailed.id: [
            {"name": "exact_greeting", "held": True, "judged": True},
            {"name": "ride_recorded", "held": True, "judged": False},
        ],
    }
    for call in (greeted, looped, derailed):
        call.call_metadata = {
            "harness_scenario_key": "pin-booking",
            "hosted_harness_receipt": {"sub_goals": verdicts[call.id]},
        }
        call.save(update_fields=["call_metadata"])
    _hosted_run(
        organization,
        workspace,
        execution,
        catalogue=[
            {
                "name": "exact_greeting",
                "what": "Opens with the exact greeting",
                "judged": "Pass when the agent says the greeting verbatim.",
            }
        ],
    )
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    auth_client.post(url)
    statements = {
        greeted.id: [
            ("exact_greeting", "It opened with 'This call is being recorded' first."),
            ("spoken_pin_guidance", "It asked for the PIN twice."),
        ],
        looped.id: [
            ("exact_greeting", "The caller simulator repeated its PIN and hung up."),
            ("exact_greeting", "It skipped the booking offer in its greeting."),
            ("fare_quote", "It never quoted the fare."),
        ],
        derailed.id: [
            ("exact_greeting", "The caller simulator kept repeating its PIN."),
            (
                "pin_readback",
                "It read the caller's PIN back as 'seven sixty two'.",
            ),
        ],
    }
    published = 0
    while published < len(statements):
        claims = claim_due_investigations(
            worker_id="test-worker", engine_version="omega-v1", limit=3
        )["claims"]
        assert claims
        for claim in claims:
            call = TraceInvestigationJob.no_workspace_objects.get(
                id=claim["job_id"]
            ).call_execution
            result = _failure_result(claim, call)
            template = result["findings"][0]
            result["findings"] = [
                {
                    **deepcopy(template),
                    "finding_id": f"f{i}",
                    "requirement_id": goal,
                    "statement": statement,
                }
                for i, (goal, statement) in enumerate(statements[call.id])
            ]
            result["requirement_checks"] = [
                {**result["requirement_checks"][0], "requirement_id": goal}
                for goal in dict(statements[call.id])
            ]
            result["result_digest"] = canonical_wire_result_digest(result)
            publish_investigation(
                idempotency_key=str(claim["attempt_id"]),
                lease_token=claim["lease_token"],
                result=result,
                wire_result_digest=result["result_digest"],
            )
            published += 1

    # A call the run page shows as errored never counts, analysed or not.
    errored = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status="completed",
        call_metadata={"harness_outcome_status": "errored"},
    )

    body = auth_client.get(url).json()
    goals = {goal["goal"]: goal for goal in body["goals"]}
    greeting = goals["exact_greeting"]
    # The eval decides which calls broke; the catalogue names the goal.
    assert greeting["label"] == "Opens with the exact greeting"
    assert greeting["broken_call_ids"] == [str(greeted.id)]
    assert greeting["tested_call_count"] == 2
    assert len(greeting["ways"]) == 1
    assert goals["ride_recorded"]["broken_call_ids"] == [str(looped.id)]
    assert goals["ride_recorded"]["tested_call_count"] == 3
    # A finding on a goal the eval passed is never a one-off: the eval decides
    # what broke. It is listed apart, as an issue Omega saw on a passing goal.
    # One on a goal the eval left undecided, or on no authored goal, is a one-off.
    # An agent mistake on a call our caller derailed is still the agent's.
    assert [way["title"] for way in body["one_offs"]] == [
        "It skipped the booking offer in its greeting.",
        "It never quoted the fare.",
        "It read the caller's PIN back as 'seven sixty two'.",
    ]
    assert [(way["title"], way["call_ids"]) for way in body["eval_disagreements"]] == [
        ("It asked for the PIN twice.", [str(greeted.id)])
    ]
    # Shown once: never also a one-off, and never counted as a broken goal.
    assert "spoken_pin_guidance" not in goals
    assert body["summary"]["one_off_count"] == 3
    # A caller-fault finding is never shown; the evals still measure its call.
    assert all("simulator" not in w["title"] for w in body["one_offs"])
    assert body["summary"]["excluded_call_ids"] == [str(errored.id)]
    assert body["summary"]["measured_call_count"] == 3
    assert body["summary"]["broken_call_count"] == 2
    assert body["summary"]["unanalyzed_call_ids"] == []


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_debug_diagnosis_shows_one_way_per_unclustered_kind(
    auth_client, organization, workspace
):
    scenario = Scenarios.objects.create(
        name="Guest rides",
        source="Guest booking",
        organization=organization,
        workspace=workspace,
    )
    execution, first = _execution(
        organization, workspace, scenario, "run", CallExecution.CallStatus.COMPLETED
    )
    second, third, fourth, fifth = [
        CallExecution.objects.create(
            test_execution=execution, scenario=scenario, status="completed"
        )
        for _ in range(4)
    ]
    findings = {
        first.id: ("added_preamble", "It opened with a recording notice."),
        second.id: ("added_preamble", "It opened with a legal disclaimer."),
        third.id: ("skipped_offer", "It skipped the booking offer."),
        fourth.id: ("", "It disconnected before finishing the greeting."),
        fifth.id: ("", "It cut off after saying hello."),
    }
    for call in (first, second, third, fourth, fifth):
        call.call_metadata = {
            "harness_scenario_key": "pin-booking",
            "hosted_harness_receipt": {
                "sub_goals": [{"name": "exact_greeting", "held": False, "judged": True}]
            },
        }
        call.save(update_fields=["call_metadata"])
    _hosted_run(organization, workspace, execution)
    url = f"/simulate/test-executions/{execution.id}/debug-analysis/"
    auth_client.post(url)
    published = 0
    while published < len(findings):
        claims = claim_due_investigations(
            worker_id="test-worker", engine_version="omega-v1", limit=5
        )["claims"]
        assert claims
        for claim in claims:
            call = TraceInvestigationJob.no_workspace_objects.get(
                id=claim["job_id"]
            ).call_execution
            kind, statement = findings[call.id]
            result = _failure_result(claim, call)
            result["findings"][0].update(
                kind=kind, statement=statement, requirement_id="exact_greeting"
            )
            result["requirement_checks"][0]["requirement_id"] = "exact_greeting"
            result["result_digest"] = canonical_wire_result_digest(result)
            publish_investigation(
                idempotency_key=str(claim["attempt_id"]),
                lease_token=claim["lease_token"],
                result=result,
                wire_result_digest=result["result_digest"],
            )
            published += 1

    (greeting,) = auth_client.get(url).json()["goals"]
    # Two unclustered findings of one kind collapse into one way; empty kinds stay separate.
    assert [(way["phrase"], way["call_ids"]) for way in greeting["ways"]] == [
        ("added preamble", [str(first.id), str(second.id)]),
        ("skipped offer", [str(third.id)]),
        ("", [str(fourth.id)]),
        ("", [str(fifth.id)]),
    ]
    assert greeting["ways"][0]["id"] == "kind:added_preamble"
    assert greeting["unexplained_call_ids"] == []


@pytest.mark.parametrize(
    "kind, statement, ours",
    [
        # Our caller never set the scenario up, so nothing about the agent was tested.
        (
            "untriggered_sub_goal_evaluation",
            "The call ended without the caller challenging the assistant.",
            True,
        ),
        ("pin_loop", "The caller simulator repeated its PIN and hung up.", True),
        # The agent's own mistake while our caller misbehaved is still the agent's.
        ("incorrect_pin_readback", "It read the caller's PIN back as 762.", False),
    ],
)
def test_debug_caller_faults_are_ours_not_the_agents(kind, statement, ours):
    assert _is_caller_fault(SimpleNamespace(kind=kind, statement=statement)) is ours
