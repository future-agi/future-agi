import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from tracer.models.trace_investigation import TraceInvestigationRequirementCheck
from tracer.models.trace_scan import TraceScanConfig
from tracer.queries.trace_scanner import get_scan_config
from tracer.serializers.trace_investigation import (
    FindingAttributionRoleSerializer,
    InvestigationFindingSerializer,
    InvestigationRequirementCheckSerializer,
    PublishInvestigationRequestSerializer,
)
from tracer.services.trace_investigation import canonical_wire_result_digest


def test_legacy_scanner_rejects_omega_project_config():
    assert TraceScanConfig._meta.get_field("scan_version").get_default() == "omega-v1"
    config = SimpleNamespace(enabled=True, scan_version="omega-v1")
    with patch(
        "tracer.queries.trace_scanner.TraceScanConfig.objects.get_or_create",
        return_value=(config, False),
    ):
        assert get_scan_config("project-id") is None


def test_attribution_explanation_is_optional_and_only_for_supported_roles():
    old = FindingAttributionRoleSerializer(
        data={"status": "supported", "span_id": "span-1", "evidence_ids": ["ev-1"]}
    )
    assert old.is_valid(), old.errors
    assert "explanation" not in old.validated_data

    explained = FindingAttributionRoleSerializer(
        data={
            "status": "supported",
            "span_id": "span-1",
            "evidence_ids": ["ev-1"],
            "explanation": "This call returned the wrong amount.",
        }
    )
    assert explained.is_valid(), explained.errors
    assert (
        explained.validated_data["explanation"]
        == "This call returned the wrong amount."
    )

    unsupported = FindingAttributionRoleSerializer(
        data={
            "status": "unknown",
            "span_id": None,
            "evidence_ids": [],
            "explanation": "Guess",
        }
    )
    assert not unsupported.is_valid()


def test_simulation_goal_name_fits_report_requirement_ids():
    goal_name = "g" * 256
    assert (
        TraceInvestigationRequirementCheck._meta.get_field("requirement_id").max_length
        == 256
    )
    check = InvestigationRequirementCheckSerializer(
        data={
            "requirement_id": goal_name,
            "requirement": "Agent handles the authored goal",
            "status": "satisfied",
            "evidence_ids": ["call-1:0:256"],
        }
    )
    assert check.is_valid(), check.errors

    unknown_role = {"status": "unknown", "call_execution_id": None, "evidence_ids": []}
    finding = InvestigationFindingSerializer(
        data={
            "finding_id": "finding-1",
            "kind": "goal_failure",
            "statement": "Agent did not complete the goal",
            "requirement_id": goal_name,
            "evidence_ids": ["call-1:0:256"],
            "recovery": "not_recovered",
            "attribution": {
                "origin": unknown_role,
                "decisive": unknown_role,
                "symptom": unknown_role,
            },
        }
    )
    assert finding.is_valid(), finding.errors

    too_long = InvestigationRequirementCheckSerializer(
        data={**check.initial_data, "requirement_id": goal_name + "g"}
    )
    assert not too_long.is_valid()


def test_queued_legacy_task_skips_omega_project_before_embedding():
    from tracer.tasks.trace_scanner import scan_traces_task

    with (
        patch("tracer.tasks.trace_scanner.get_scan_config", return_value=None),
        patch("tracer.tasks.trace_scanner.scan_and_write") as scan,
        patch("tracer.tasks.trace_scanner.embed_trace_inputs_task") as embed,
    ):
        scan_traces_task._original_func(["t"], "p")
    scan.assert_not_called()
    embed.apply_async.assert_not_called()


def test_pg_ingested_root_enters_omega_ledger_with_stable_identity():
    from tracer.utils.trace_ingestion import _record_inline_omega_roots

    project_id = uuid.uuid4()
    organization_id = uuid.uuid4()
    project = SimpleNamespace(
        id=project_id, organization_id=organization_id, workspace_id=None
    )
    root = SimpleNamespace(
        id=uuid.uuid4(),
        trace_id=uuid.uuid4(),
        project_id=project_id,
        parent_span_id=None,
        end_time=datetime(2026, 9, 17, tzinfo=UTC),
    )
    with (
        patch("tracer.utils.trace_ingestion.Project") as projects,
        patch("tracer.utils.trace_ingestion.record_trace_notifications") as record,
    ):
        projects.no_workspace_objects.filter.return_value = [project]
        _record_inline_omega_roots([root], str(organization_id))
        _record_inline_omega_roots([root], str(organization_id))
    first = record.call_args_list[0].kwargs["deliveries"][0]
    second = record.call_args_list[1].kwargs["deliveries"][0]
    assert first == second
    assert first["value"]["traces"][0]["trace_id"] == root.trace_id


def test_omega_replaces_legacy_sweep():
    from tfc.temporal.schedules import tracer as schedules

    assert "sweep-scannable-traces" not in {
        item.schedule_id for item in schedules.TRACER_SCHEDULES
    }
    assert not any(
        "omega" in item.schedule_id or "error-feed-v2" in item.schedule_id
        for item in schedules.TRACER_SCHEDULES
    )


def test_canonical_wire_result_digest_interoperability_vector():
    wire_result = {
        "read_cutoff": "2026-09-12T10:20:30.123456Z",
        "gateway_accounting": [
            {"cost": None, "model_used": "openai/test", "raw": {"charged": False}},
            {"cost": 0, "model_used": "openai/test", "raw": {"units": 1}},
            {"cost": 1, "model_used": "openai/test", "raw": None},
        ],
        "nested": {"small": 0.001, "large": 1000000000000000},
        "result_digest": "ignored",
    }

    assert canonical_wire_result_digest(wire_result) == (
        "sha256:c0c2d86a98393d4a34d1ec1f7aabff4b5c134d06c7fb568185f607bbb91e09c8"
    )


def test_publish_serializer_hashes_raw_wire_before_datetime_normalization():
    serializer = PublishInvestigationRequestSerializer(
        data={
            "idempotency_key": "attempt:result",
            "lease_token": "token",
            "result": {
                "contract_version": "omega-investigation/v1",
                "organization_id": "11111111-1111-1111-1111-111111111111",
                "workspace_id": None,
                "project_id": "22222222-2222-2222-2222-222222222222",
                "job_id": "33333333-3333-3333-3333-333333333333",
                "generation": 1,
                "attempt_id": "44444444-4444-4444-4444-444444444444",
                "trace_id": "55555555-5555-5555-5555-555555555555",
                "engine_version": "omega-v1",
                "read_cutoff": "2026-09-12T10:20:30.123456Z",
                "memory_snapshot_id": "snapshot-1",
                "memory_digest": f"sha256:{'a' * 64}",
                "evidence_digest": f"sha256:{'b' * 64}",
                "execution_status": "completed",
                "outcome": "success",
                "findings": [],
                "requirement_checks": [],
                "evidence_receipts": [],
                "verification_receipts": [],
                "coverage": {
                    "scope": "available trace at cutoff",
                    "observed_span_count": 1,
                    "read_complete": True,
                    "future_arrivals_known": False,
                },
                "usage": {
                    "model_calls": 1,
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "cost_usd": None,
                    "cost_status": "unpriced",
                },
                "gateway_accounting": [{"model_used": "openai/test", "cost": None}],
                "result_digest": f"sha256:{'c' * 64}",
            },
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["wire_result_digest"] == (
        canonical_wire_result_digest(serializer.initial_data["result"])
    )


def test_finding_serializer_accepts_extended_omega_rca_fields():
    unknown_role = {"status": "unknown", "span_id": None, "evidence_ids": []}
    finding = InvestigationFindingSerializer(
        data={
            "finding_id": "finding-rca-1",
            "kind": "tool_failure",
            "statement": "Checkout tool returned 500",
            "evidence_ids": ["ev-1"],
            "recovery": "not_recovered",
            "severity": "critical",
            "title": "Checkout API 500 during payment confirmation",
            "rca": {
                "title": "Checkout API 500 during payment confirmation",
                "severity": "critical",
                "workflow_type": "tool_calling",
                "root_cause": "x" * 5000,
                "trigger_span_id": "span-origin",
                "trigger_span_alias": "S4",
                "symptom_span_id": "span-symptom",
                "causal_chain": ["S4 tool call timed out", "S7 LLM hallucinated"],
                "user_impact": "y" * 2500,
                "suggested_fix": "z" * 2500,
                "evidence_refs": [f"ev-{i}" for i in range(60)],
                "linked_traces": ["trace-1"],
                "media_ids": [],
            },
            "attribution": {
                "origin": unknown_role,
                "decisive": unknown_role,
                "symptom": unknown_role,
            },
        }
    )
    assert finding.is_valid(), finding.errors
    assert finding.validated_data["severity"] == "critical"
    assert (
        finding.validated_data["title"]
        == "Checkout API 500 during payment confirmation"
    )
    assert len(finding.validated_data["rca"]["root_cause"]) == 5000
    assert len(finding.validated_data["rca"]["evidence_refs"]) == 60


def test_persist_investigation_details_stores_omega_severity_title_and_rca(
    db, organization, workspace, observe_project
):
    from django.utils import timezone

    from tracer.models.trace_investigation import (
        TraceInvestigationAttempt,
        TraceInvestigationFinding,
        TraceInvestigationGroupingStatus,
        TraceInvestigationJob,
        TraceInvestigationReport,
        TraceInvestigationSource,
    )
    from tracer.services.trace_investigation import _persist_investigation_details

    now = timezone.now()
    trace_id = uuid.uuid4()
    job = TraceInvestigationJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=observe_project,
        trace_id=trace_id,
        not_before=now,
    )
    attempt = TraceInvestigationAttempt.no_workspace_objects.create(
        job=job,
        generation=1,
        worker_id="worker-1",
        engine_version="omega-v1",
        lease_token_digest="a" * 64,
        lease_expires_at=now,
        read_cutoff=now,
        memory_snapshot_id="snap-1",
        memory_digest="sha256:" + "b" * 64,
    )
    report = TraceInvestigationReport.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=observe_project,
        source=TraceInvestigationSource.OMEGA,
        trace_id=trace_id,
        recorded_at=now,
        is_current=True,
        job=job,
        attempt=attempt,
        idempotency_key=f"idem:{attempt.id}",
        result_digest="sha256:" + "c" * 64,
        contract_version="omega-investigation/v1",
        evidence_digest="sha256:" + "d" * 64,
        execution_status="completed",
        outcome="failure",
        coverage_scope="full",
        observed_span_count=3,
        read_complete=True,
        future_arrivals_known=False,
        model_calls=1,
        input_tokens=10,
        output_tokens=5,
        cost_status="priced",
        grouping_status=TraceInvestigationGroupingStatus.PENDING,
    )
    rca = {
        "title": "Payment gateway timeout",
        "severity": "high",
        "root_cause": "Stripe call timed out after 30s",
        "suggested_fix": "Add retry with idempotency key",
        "user_impact": "Order confirmation failed",
    }
    _persist_investigation_details(
        report,
        {
            "requirement_checks": [],
            "evidence_receipts": [
                {
                    "evidence_id": "ev-1",
                    "span_id": "span-1",
                    "excerpt": "504 Gateway Timeout",
                }
            ],
            "findings": [
                {
                    "finding_id": "f-1",
                    "kind": "tool_failure",
                    "statement": "Payment gateway timed out",
                    "evidence_ids": ["ev-1"],
                    "recovery": "not_recovered",
                    "severity": "high",
                    "title": "Payment gateway timeout",
                    "rca": rca,
                    "attribution": {
                        "origin": {
                            "status": "supported",
                            "span_id": "span-1",
                            "evidence_ids": ["ev-1"],
                            "explanation": "Timeout occurred on payment tool span",
                        },
                        "decisive": {
                            "status": "unknown",
                            "span_id": None,
                            "evidence_ids": [],
                        },
                        "symptom": {
                            "status": "unknown",
                            "span_id": None,
                            "evidence_ids": [],
                        },
                    },
                }
            ],
            "verification_receipts": [],
            "gateway_accounting": [],
        },
    )

    stored = TraceInvestigationFinding.no_workspace_objects.get(
        report=report, finding_id="f-1"
    )
    assert stored.severity == "high"
    assert stored.title == "Payment gateway timeout"
    assert stored.rca == rca
