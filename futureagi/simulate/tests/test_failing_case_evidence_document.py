"""Unit tests for including failure reasons in failing-case evidence documents."""

from __future__ import annotations

import importlib.util
import sys
import types
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def _ensure_futureagi_on_path() -> None:
    repo_futureagi = str(Path(__file__).resolve().parents[2])
    if repo_futureagi not in sys.path:
        sys.path.insert(0, repo_futureagi)


_ensure_futureagi_on_path()


def _has_real_django() -> bool:
    existing = sys.modules.get("django")
    if existing is not None:
        return getattr(existing, "__spec__", None) is not None
    return importlib.util.find_spec("django") is not None


def _load_evidence_import():
    cached = sys.modules.get("simulate.selectors.evidence_import")
    if cached is not None:
        return cached
    if _has_real_django():
        from simulate.selectors import evidence_import

        return evidence_import

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "django" not in sys.modules:
        _mod("django")
        _mod("django.db")
        _mod(
            "django.db.models",
            Count=MagicMock(),
            OuterRef=MagicMock(),
            Q=MagicMock(),
            QuerySet=MagicMock(),
            Subquery=MagicMock(),
        )
        _mod("django.db.models.fields")
        _mod("django.db.models.fields.json", KeyTextTransform=MagicMock())
    if "structlog" not in sys.modules:
        _mod("structlog", get_logger=lambda *a, **kw: MagicMock())
    if "model_hub" not in sys.modules:
        _mod("model_hub")
        _mod("model_hub.models")
        _mod("model_hub.models.develop_dataset", Dataset=MagicMock())
    if "simulate" not in sys.modules:
        _mod("simulate")
    if "simulate.models" not in sys.modules:
        _mod(
            "simulate.models",
            EvidenceImport=SimpleNamespace(
                SourceKind=SimpleNamespace(
                    OBSERVE="observe",
                    SESSION="session",
                    CALL="call",
                    TRACE="trace",
                    TRANSCRIPT="transcript",
                    DATASET="dataset",
                    FAILING_CASE="failing_case",
                    ERROR_FEED="error_feed",
                )
            ),
            EvidenceImportCase=SimpleNamespace(
                Status=SimpleNamespace(
                    PENDING="pending",
                    QUEUED="queued",
                    DRAFTED="drafted",
                    BLOCKED="blocked",
                    ADDED="added",
                    DISCARDED="discarded",
                    DUPLICATE="duplicate",
                    MERGED="merged",
                    UNAVAILABLE="unavailable",
                )
            ),
            HostedHarnessJob=MagicMock(),
        )
    if "simulate.pydantic_schemas" not in sys.modules:
        _mod("simulate.pydantic_schemas")
        _mod("simulate.pydantic_schemas.agent_fix", FixEvidence=MagicMock())
        _mod(
            "simulate.pydantic_schemas.evidence_import",
            DatasetColumns=MagicMock(),
            ImportKind=MagicMock(),
            RedactionMethod=MagicMock(),
            StoredRedaction=SimpleNamespace(model_validate=lambda x: x),
            StoredTranscript=MagicMock(),
            StoredTurn=MagicMock(),
        )
    if "simulate.selectors" not in sys.modules:
        _mod("simulate.selectors")
    if "simulate.selectors.dataset_evidence" not in sys.modules:
        _mod(
            "simulate.selectors.dataset_evidence",
            dataset_evidence=MagicMock(),
            text_evidence=MagicMock(),
        )
    if "simulate.utils" not in sys.modules:
        _mod("simulate.utils")
    if "simulate.utils.transcript_parse" not in sys.modules:
        _mod(
            "simulate.utils.transcript_parse",
            ParsedTranscript=MagicMock(),
            ParsedTurn=MagicMock(),
        )
    if "tracer" not in sys.modules:
        _mod("tracer")
    if "tracer.models" not in sys.modules:
        _mod("tracer.models")
        _mod("tracer.models.project", Project=MagicMock())
        _mod("tracer.models.trace_error_analysis", TraceErrorGroup=MagicMock())
    if "tracer.selectors" not in sys.modules:
        _mod("tracer.selectors")
        _mod(
            "tracer.selectors.observe_evidence",
            Label=SimpleNamespace,
            SourceEvidence=SimpleNamespace,
            SourceKind=SimpleNamespace,
            ToolCall=SimpleNamespace,
            Turn=SimpleNamespace,
            observe_evidence=MagicMock(),
            traces_in_sessions=MagicMock(),
        )
    if "tracer.utils" not in sys.modules:
        _mod("tracer.utils")
    if "tracer.utils.pii_scrubber" not in sys.modules:
        _mod(
            "tracer.utils.pii_scrubber",
            STRADDLE_CHARS=64,
            PiiFinding=SimpleNamespace,
            cut_clear=lambda text, n: text[:n],
            find_pii=MagicMock(),
            find_pii_basic=MagicMock(),
            redact=lambda text, hits: text,
        )

    target = Path(__file__).resolve().parents[1] / "selectors" / "evidence_import.py"
    spec = importlib.util.spec_from_file_location(
        "simulate.selectors.evidence_import", target
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["simulate.selectors.evidence_import"] = module
    spec.loader.exec_module(module)
    return module


def _make_failing_import_and_source(ei, expected_text: str):
    case_id = uuid.uuid4()
    source_id = f"fail-{case_id}"
    case = SimpleNamespace(
        id=case_id,
        source_id=source_id,
        status=ei.EvidenceImportCase.Status.DRAFTED,
        position=0,
        title="Refund verification failure",
        scenario_id=None,
        source_scenario_key="refund_scenario",
        variant=1,
        source_run_id=uuid.uuid4(),
    )
    evidence_import = SimpleNamespace(
        id=uuid.uuid4(),
        source_kind=ei.EvidenceImport.SourceKind.FAILING_CASE,
        dataset_id=None,
        project_id=None,
        redaction=None,
        cases=SimpleNamespace(all=lambda: [case]),
    )
    source = ei.SourceEvidence(
        trace_ids=(),
        started_at=None,
        ended_at=None,
        source_id=source_id,
        turns=(
            SimpleNamespace(
                role="user", text="Please refund order 1234", truncated=False
            ),
            SimpleNamespace(role="assistant", text="Refund issued!", truncated=False),
        ),
        tool_calls=(),
        labels=(),
        expected=expected_text,
        expected_truncated=False,
        transcript_unreadable=False,
        turns_omitted=0,
        turns_truncated=False,
        tool_calls_truncated=False,
        labels_truncated=False,
    )
    return evidence_import, case, source


def test_evidence_document_includes_failing_case_reasons():
    ei = _load_evidence_import()
    expected = (
        "Parent verdict: failed (1/3 trials failed)\n"
        "- refund_policy: agent promised refund without verifying order"
    )
    evidence_import, case, source = _make_failing_import_and_source(ei, expected)
    slots = {
        (case.source_id, part, idx, field): (text, [])
        for part, idx, field, text in ei._source_texts(source)
    }

    with (
        patch.object(ei, "_analysed_sources", return_value=(slots, "none", "")),
        patch.object(ei, "redact", side_effect=lambda text, _hits: text),
    ):
        doc = ei.evidence_document(
            evidence_import,
            [str(case.id)],
            evidence={case.source_id: source},
        )

    assert "-- failure: present" in doc
    assert "[failure]" in doc
    assert "refund_policy" in doc
    assert "agent promised refund without verifying order" in doc


def test_evidence_document_redacts_pii_in_failing_case_failure_reason():
    ei = _load_evidence_import()
    raw_expected = "Failed check contact_privacy: disclosed alice@example.com"
    evidence_import, case, source = _make_failing_import_and_source(ei, raw_expected)
    slots = {
        (case.source_id, part, idx, field): (text, ["EMAIL"])
        for part, idx, field, text in ei._source_texts(source)
    }

    with (
        patch.object(ei, "_analysed_sources", return_value=(slots, "presidio", "")),
        patch.object(
            ei,
            "redact",
            side_effect=lambda text, _hits: text.replace(
                "alice@example.com", "<EMAIL_ADDRESS>"
            ),
        ),
    ):
        doc = ei.evidence_document(
            evidence_import,
            [str(case.id)],
            evidence={case.source_id: source},
        )

    assert "contact_privacy" in doc
    assert "<EMAIL_ADDRESS>" in doc
    assert "alice@example.com" not in doc
