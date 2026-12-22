"""Tests for per-call simulated vs production provenance in voice-provider imports."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from simulate.models import CallExecution, EvidenceImport, EvidenceImportCase
from simulate.selectors.evidence_import import (
    _source_texts,
    evidence_digest,
    evidence_document,
    import_bundle,
    simulated_source_ids,
)
from tracer.selectors.observe_evidence import (
    SourceEvidence,
    Turn,
    _evidence,
    _extract_provider_call_ids,
)


def _make_call_evidence(
    source_id: str,
    provider_call_id: str,
    *,
    marked_simulated: bool = False,
) -> SourceEvidence:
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
                role="agent",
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
        provider_call_ids=(provider_call_id,) if provider_call_id else (),
        marked_simulated=marked_simulated,
    )


def test_extract_provider_call_ids_reads_chspan_attrs_and_skips_generic_id():
    roots = [
        SimpleNamespace(
            attrs_string={
                "vapi.call_id": "vapi-call-1",
                "call.id": "generic-non-provider-id",
            },
            attrs_number={},
            attrs_bool={},
            attributes_extra=json.dumps(
                {
                    "retell": {"call_id": "retell-call-2"},
                    "provider_call_id": "prov-3",
                }
            ),
        ),
        SimpleNamespace(
            attrs_string={},
            attrs_number={},
            attrs_bool={},
            attributes_extra="",
        ),
    ]
    assert _extract_provider_call_ids(roots) == (
        "vapi-call-1",
        "prov-3",
        "retell-call-2",
    )


def test_evidence_reads_canonical_simulation_mark_and_classifies_retell_call():
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    marked_root = SimpleNamespace(
        trace_id="trace-retell-sim",
        observation_type="conversation",
        start_time=now,
        end_time=now,
        attrs_string={
            "fi.simulation.origin": "simulator",
            "fi.simulator.call_execution_id": str(uuid4()),
        },
        attrs_number={},
        attrs_bool={},
        attributes_extra="",
    )
    unmarked_root = SimpleNamespace(
        trace_id="trace-retell-prod",
        observation_type="conversation",
        start_time=now,
        end_time=now,
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        attributes_extra="",
    )

    sim_ev = _evidence("trace-retell-sim", "call", [marked_root], None, ())
    prod_ev = _evidence("trace-retell-prod", "call", [unmarked_root], None, ())

    assert sim_ev.marked_simulated is True
    assert prod_ev.marked_simulated is False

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
    with patch.object(CallExecution, "no_workspace_objects") as manager:
        qs = manager.filter.return_value.filter.return_value
        qs.values_list.return_value = []
        matched = simulated_source_ids(
            ev_import,
            {"trace-retell-sim": sim_ev, "trace-retell-prod": prod_ev},
        )

    assert matched == frozenset({"trace-retell-sim"})


def test_evidence_digest_ignores_provider_call_ids_for_upgrade_safety():
    with_ids = _make_call_evidence("trace-fixed", "vapi-sim-123")
    without_ids = SourceEvidence(**{**asdict(with_ids), "provider_call_ids": ()})
    marked = SourceEvidence(**{**asdict(with_ids), "marked_simulated": True})
    baseline_dict = asdict(without_ids)
    del baseline_dict["expected"], baseline_dict["expected_truncated"]
    del baseline_dict["provider_call_ids"], baseline_dict["marked_simulated"]
    expected_digest = hashlib.sha256(
        json.dumps(baseline_dict, sort_keys=True, default=str).encode()
    ).hexdigest()

    assert evidence_digest(with_ids) == expected_digest
    assert evidence_digest(without_ids) == expected_digest
    assert evidence_digest(marked) == expected_digest


def test_simulated_source_ids_tolerates_stub_without_provider_call_ids():
    org_id = uuid4()
    project = SimpleNamespace(
        id=uuid4(),
        organization_id=org_id,
        simulation_agent_id=None,
    )
    ev_import = SimpleNamespace(
        id=uuid4(),
        project=project,
        source_kind=EvidenceImport.SourceKind.SESSION,
        declared_production=False,
    )
    stub_source = SimpleNamespace(source_id="session-1")
    assert simulated_source_ids(ev_import, {"session-1": stub_source}) == frozenset()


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
        new_sub_goals=[],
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
        new_sub_goals=[],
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
            side_effect=lambda cases, ev: (
                {
                    (sid, part, i, f): (text, [])
                    for sid, src in ev.items()
                    for part, i, f, text in _source_texts(src)
                },
                "presidio",
                "",
            ),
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
