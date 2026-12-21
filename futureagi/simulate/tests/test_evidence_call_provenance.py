"""Unit tests for per-call simulated vs production provenance in evidence imports."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from simulate.models import CallExecution, EvidenceImport, EvidenceImportCase
from simulate.selectors.evidence_import import (
    evidence_document,
    import_bundle,
    simulated_source_ids,
)
from tracer.selectors.observe_evidence import (
    SourceEvidence,
    Turn,
    _extract_provider_call_ids,
)


def _make_call_evidence(source_id: str, provider_call_id: str) -> SourceEvidence:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    return SourceEvidence(
        source_id=source_id,
        trace_ids=(source_id,),
        started_at=now,
        ended_at=now,
        turns=(
            Turn(
                role="user",
                text="hello",
                truncated=False,
                trace_id=source_id,
                at=now,
            ),
            Turn(
                role="assistant",
                text="hi",
                truncated=False,
                trace_id=source_id,
                at=now,
            ),
        ),
        turns_truncated=False,
        turns_omitted=0,
        transcript_unreadable=False,
        tool_calls=(),
        tool_calls_truncated=False,
        labels=(),
        provider_call_ids=(provider_call_id,),
    )


def test_extract_provider_call_ids_handles_flat_and_nested_attributes():
    roots = [
        SimpleNamespace(
            span_attributes={
                "vapi.call_id": "vapi-call-1",
                "retell": {"call_id": "retell-call-2"},
            }
        ),
        SimpleNamespace(span_attributes='{"provider_call_id": "prov-3"}'),
        SimpleNamespace(span_attributes={}),
    ]
    assert _extract_provider_call_ids(roots) == (
        "vapi-call-1",
        "retell-call-2",
        "prov-3",
    )


def test_simulated_source_ids_distinguishes_simulated_and_production_calls():
    org_id = uuid4()
    project = SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        simulation_agent_id=None,
    )
    ev_import = SimpleNamespace(
        id=uuid4(),
        project=project,
        source_kind=EvidenceImport.SourceKind.CALL,
        declared_production=False,
    )
    evidence = {
        "trace-sim": _make_call_evidence("trace-sim", "vapi-sim-123"),
        "trace-prod": _make_call_evidence("trace-prod", "vapi-prod-999"),
    }

    with patch.object(CallExecution, "no_workspace_objects") as manager:
        qs = manager.filter.return_value.filter.return_value
        qs.values_list.return_value = [("vapi-sim-123", None)]
        matched = simulated_source_ids(ev_import, evidence)

    assert matched == frozenset({"trace-sim"})
    manager.filter.assert_called_once_with(
        test_execution__run_test__organization_id=org_id,
        deleted=False,
    )


def test_import_bundle_and_brief_mark_mixed_provider_project_calls_per_case():
    org_id = uuid4()
    project = SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        simulation_agent_id=None,
    )
    case_sim = SimpleNamespace(
        id=uuid4(),
        source_id="trace-sim",
        source_unit="call",
        source_ref="",
        source_scenario_key="",
        source_run_id=None,
        variant=None,
        status=EvidenceImportCase.Status.PENDING,
        reason="",
        scenario_key=None,
        scenario_name="",
        new_checks=[],
        parts={"transcript": "present"},
        digest=None,
        duplicate_of_id=None,
    )
    case_prod = SimpleNamespace(
        id=uuid4(),
        source_id="trace-prod",
        source_unit="call",
        source_ref="",
        source_scenario_key="",
        source_run_id=None,
        variant=None,
        status=EvidenceImportCase.Status.PENDING,
        reason="",
        scenario_key=None,
        scenario_name="",
        new_checks=[],
        parts={"transcript": "present"},
        digest=None,
        duplicate_of_id=None,
    )
    cases_rel = SimpleNamespace(all=lambda: [case_sim, case_prod])
    ev_import = SimpleNamespace(
        id=uuid4(),
        environment_id=uuid4(),
        project_id=project.id,
        project=project,
        dataset_id=None,
        agent_version_id=None,
        source_kind=EvidenceImport.SourceKind.CALL,
        created_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        drafting_job_id=None,
        declared_production=False,
        redaction={},
        cases=cases_rel,
    )
    evidence = {
        "trace-sim": _make_call_evidence("trace-sim", "vapi-sim-123"),
        "trace-prod": _make_call_evidence("trace-prod", "vapi-prod-999"),
    }

    with (
        patch(
            "simulate.selectors.evidence_import._provenance",
            return_value=({}, {}),
        ),
        patch(
            "simulate.selectors.evidence_import._analysed_sources",
            return_value=({}, "presidio", ""),
        ),
        patch.object(CallExecution, "no_workspace_objects") as manager,
    ):
        qs = manager.filter.return_value.filter.return_value
        qs.values_list.return_value = [("vapi-sim-123", None)]

        bundle = import_bundle(ev_import, evidence=evidence)
        doc = evidence_document(
            ev_import,
            [case_sim.id, case_prod.id],
            evidence=evidence,
        )

    by_source = {c.source_id: c for c in bundle.cases}
    assert by_source["trace-sim"].simulated is True
    assert by_source["trace-prod"].simulated is False
    assert "mixes simulated and production calls" in doc
    assert f"== case {case_sim.id} (call trace-sim, simulated," in doc
    assert f"== case {case_prod.id} (call trace-prod, production," in doc
