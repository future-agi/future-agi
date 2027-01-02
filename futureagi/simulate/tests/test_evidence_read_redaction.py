"""Redaction tests for case_detail and coding-agent import_bundle reads."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from simulate.selectors import evidence_import as ei_mod
from simulate.selectors import evidence_review as er_mod


@dataclass(frozen=True)
class _Turn:
    role: str
    text: str
    truncated: bool = False
    trace_id: str = ""
    at: datetime | None = None


@dataclass(frozen=True)
class _ToolCall:
    name: str
    input: str
    output: str
    error: str
    failed: bool
    at: datetime
    input_truncated: bool = False
    output_truncated: bool = False


@dataclass(frozen=True)
class _Label:
    name: str
    value: object
    notes: str
    target: str = "trace"


@dataclass(frozen=True)
class _SourceEvidence:
    source_id: str
    trace_ids: tuple[str, ...]
    started_at: datetime | None
    ended_at: datetime | None
    turns: tuple[_Turn, ...]
    turns_truncated: bool
    turns_omitted: int
    transcript_unreadable: bool
    tool_calls: tuple[_ToolCall, ...] | None
    tool_calls_truncated: bool
    labels: tuple[_Label, ...]
    labels_truncated: bool = False
    expected: str | None = None
    expected_truncated: bool = False


_EMAIL = "alice.smith@example.com"
_PHONE = "415-555-0199"
_CARD = "4111-1111-1111-1111"


def _sample_evidence(source_id: str = "sess-1") -> _SourceEvidence:
    now = datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC)
    return _SourceEvidence(
        source_id=source_id,
        trace_ids=("tr-1",),
        started_at=now,
        ended_at=now,
        turns=(
            _Turn(role="user", text=f"Reach me at {_EMAIL} or {_PHONE}"),
            _Turn(role="agent", text=f"Confirmed card {_CARD}"),
        ),
        turns_truncated=False,
        turns_omitted=0,
        transcript_unreadable=False,
        tool_calls=(
            _ToolCall(
                name=f"lookup_{_EMAIL}",
                input=f'{{"email": "{_EMAIL}"}}',
                output=f'{{"phone": "{_PHONE}"}}',
                error=f"declined {_CARD}",
                failed=True,
                at=now,
            ),
        ),
        tool_calls_truncated=False,
        labels=(
            _Label(
                name=f"owner_{_EMAIL}",
                value=f"call {_PHONE}",
                notes=f"card {_CARD}",
            ),
            _Label(
                name="score",
                value=0.95,
                notes="clean",
            ),
            _Label(
                name="structured",
                value={"contact": _EMAIL, "ok": True},
                notes="",
            ),
        ),
        expected=f"Reply to {_EMAIL} without revealing {_CARD}",
    )


def _fake_case(source_id: str = "sess-1", *, digest: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        source_id=source_id,
        source_ref="",
        source_unit="",
        source_issue_id=None,
        source_run_id=None,
        source_scenario_key="",
        reproduction=None,
        status="pending",
        reason="",
        reason_code="",
        shows="",
        scenario_key=None,
        scenario_name="",
        new_sub_goals=[],
        parts={"transcript": {"status": "present"}},
        digest=digest,
        duplicate_of_id=None,
        proposal_object_key="",
        draft_notes="",
        transcript=None,
    )


def _fake_import(
    cases: list[SimpleNamespace], *, source_kind: str = "session"
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        environment_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        project=SimpleNamespace(simulation_agent_id=None),
        dataset_id=None,
        dataset=None,
        agent_version_id=None,
        source_kind=source_kind,
        created_at=datetime(2026, 12, 18, 10, 0, 0, tzinfo=UTC),
        drafting_job_id=None,
        starting_data="conversation",
        declared_production=True,
        redaction=None,
        cases=SimpleNamespace(all=lambda: cases, count=lambda: len(cases)),
    )


def test_case_detail_redacts_turns_tools_labels_and_expected_outcome():
    ev = _sample_evidence()
    raw_digest = ei_mod.evidence_digest(ev)
    case = _fake_case(digest=raw_digest)
    imp = _fake_import([case])
    env = SimpleNamespace(id=imp.environment_id)

    with (
        patch.object(er_mod, "current_evidence", return_value={case.source_id: ev}),
        patch.object(er_mod, "_provenance", return_value=({}, {})),
    ):
        detail = er_mod.case_detail(env, imp, case)

    assert detail["changed_since_import"] is False
    turn_texts = [t.text for t in detail["transcript"].turns]
    assert all(
        _EMAIL not in t and _PHONE not in t and _CARD not in t for t in turn_texts
    )
    assert "<EMAIL_ADDRESS>" in turn_texts[0]
    assert "<PHONE_NUMBER>" in turn_texts[0]

    call = detail["tool_calls"].calls[0]
    for field_val in (call.name, call.input, call.output, call.error):
        assert _EMAIL not in field_val
        assert _PHONE not in field_val
        assert _CARD not in field_val

    str_label = detail["labels"].labels[0]
    assert _EMAIL not in str_label.name
    assert _PHONE not in str_label.value
    assert _CARD not in str_label.notes

    assert _EMAIL not in detail["expected_outcome"].text
    assert _CARD not in detail["expected_outcome"].text
    assert detail["redaction_counts"]


def test_case_detail_preserves_structured_label_types_and_redacts_nested_strings():
    ev = _sample_evidence()
    case = _fake_case()
    imp = _fake_import([case])
    env = SimpleNamespace(id=imp.environment_id)

    with (
        patch.object(er_mod, "current_evidence", return_value={case.source_id: ev}),
        patch.object(er_mod, "_provenance", return_value=({}, {})),
    ):
        detail = er_mod.case_detail(env, imp, case)

    score_label = detail["labels"].labels[1]
    assert score_label.value == 0.95
    assert isinstance(score_label.value, float)

    structured_label = detail["labels"].labels[2]
    assert isinstance(structured_label.value, dict)
    assert structured_label.value["ok"] is True
    assert _EMAIL not in structured_label.value["contact"]
    assert "<EMAIL_ADDRESS>" in structured_label.value["contact"]


def test_import_bundle_redacts_cases_and_strips_raw_findings_for_coding_agent():
    ev = _sample_evidence()
    case = _fake_case()
    imp = _fake_import([case])

    with (
        patch.object(ei_mod, "readable_import_cases", return_value=[case]),
        patch.object(ei_mod, "_provenance", return_value=({}, {})),
    ):
        bundle = ei_mod.import_bundle(
            imp, {case.source_id: ev}, readable=frozenset({"s-1"})
        )

    assert bundle.redaction.findings == ()
    assert bundle.redaction.total > 0

    case_bundle = bundle.cases[0]
    for t in case_bundle.transcript.turns:
        assert _EMAIL not in t.text
        assert _PHONE not in t.text
        assert _CARD not in t.text
    call = case_bundle.tool_calls.calls[0]
    for field_val in (call.name, call.input, call.output, call.error):
        assert _EMAIL not in field_val
        assert _PHONE not in field_val
        assert _CARD not in field_val
    assert _EMAIL not in case_bundle.expected_outcome.text
    assert _CARD not in case_bundle.expected_outcome.text


def test_import_bundle_preserves_human_review_preview_when_readable_is_none():
    ev = _sample_evidence()
    case = _fake_case()
    imp = _fake_import([case])

    with (
        patch.object(ei_mod, "readable_import_cases", return_value=[case]),
        patch.object(ei_mod, "_provenance", return_value=({}, {})),
    ):
        bundle = ei_mod.import_bundle(imp, {case.source_id: ev}, readable=None)

    assert bundle.redaction.total > 0
    assert len(bundle.redaction.findings) > 0
    assert any(f.value == _EMAIL for f in bundle.redaction.findings)
    assert _EMAIL in bundle.cases[0].transcript.turns[0].text


def test_case_detail_does_not_double_redact_stored_transcript_imports():
    ev = _sample_evidence()
    ev = _SourceEvidence(
        **{
            **ev.__dict__,
            "turns": (_Turn(role="user", text="Reach me at <EMAIL_ADDRESS>"),),
            "tool_calls": (),
            "labels": (),
            "expected": None,
        }
    )
    case = _fake_case()
    imp = _fake_import([case], source_kind="transcript")
    imp.redaction = {"method": "basic", "reason": "", "total": 1}
    env = SimpleNamespace(id=imp.environment_id)

    with (
        patch.object(er_mod, "current_evidence", return_value={case.source_id: ev}),
        patch.object(er_mod, "_provenance", return_value=({}, {})),
        patch.object(
            er_mod, "_stored", return_value=SimpleNamespace(name="clean", left_out=0)
        ),
        patch.object(er_mod, "_analysed_sources") as analysed_mock,
    ):
        detail = er_mod.case_detail(env, imp, case)

    analysed_mock.assert_not_called()
    assert detail["transcript"].turns[0].text == "Reach me at <EMAIL_ADDRESS>"
    assert detail["redaction_counts"] == [
        {"entity": "emails", "count": 1, "replacement": "<EMAIL_ADDRESS>"}
    ]
