"""Model-free native cost context regressions; integration cases use owned CH25."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

import model_hub.tasks  # noqa: F401 -- break the existing eval/task import cycle
from tracer.models.trace import Trace
from tracer.serializers.usage_coverage import CostCoverageSerializer
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader as CHSpanReader
from tracer.utils.eval import (
    build_session_context,
    build_span_context,
    build_trace_context,
)
from tracer.utils.normalization import normalize_attributes

START = datetime(2026, 10, 20, 12, tzinfo=UTC)
SCOPE = {"name": "github.copilot", "version": "1.0.98"}
NATIVE = normalize_attributes({"gen_ai.operation.name": "chat"}, SCOPE)
# Stored compact flags after native pricing qualification; normalize_attributes
# alone only identifies the producer/operation, it does not assign cost kinds.
UNKNOWN = {**NATIVE, "fi.cost.kind": "unknown"}
KNOWN = {**NATIVE, "fi.cost.kind": "provider_reported"}
ZERO = {**KNOWN}  # genuine USD zero uses the same kind, never "unknown"


class _TraceQuery:
    def __init__(self, traces=()):
        self.traces = list(traces)

    def order_by(self, *_args):
        return self

    def __getitem__(self, key):
        return self.traces[key]

    def count(self):
        return len(self.traces)

    def values_list(self, *_args, **_kwargs):
        return [t.id for t in self.traces]


def _context(monkeypatch, spans):
    trace_ids = list(dict.fromkeys(span.trace_id for span in spans))
    # Spec the REAL backend so a renamed/nonexistent reader method fails tests.
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.session_trace_ids.return_value = trace_ids
    reader.list_by_session.return_value = spans
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)

    def scoped_traces(**kwargs):
        assert kwargs == {
            "project_id": "project-1",
            "id__in": trace_ids,
            "deleted": False,
        }
        return _TraceQuery(
            SimpleNamespace(id=tid, name=tid, created_at=START, error=False)
            for tid in trace_ids
        )

    monkeypatch.setattr(Trace.objects, "filter", scoped_traces)
    result = build_session_context(
        SimpleNamespace(
            id="session-1",
            project_id="project-1",
            name="session",
            bookmarked=False,
            created_at=START,
        )
    )
    assert result is not None
    reader.session_trace_ids.assert_called_once_with("project-1", "session-1")
    reader.list_by_session.assert_called_once_with("session-1", project_id="project-1")
    return result


def _assert_coverage(context, status, subtotal, known, unknown):
    assert context["cost_coverage"] == {
        "status": status,
        "known_subtotal": subtotal,
        "known_fact_count": known,
        "unknown_fact_count": unknown,
    }
    # Pin the shared typed contract, including numeric/non-null fields.
    serializer = CostCoverageSerializer(data=context["cost_coverage"])
    assert serializer.is_valid(), serializer.errors
    json.dumps(context, allow_nan=False)


@pytest.mark.unit
def test_trace_context_marks_failed_span_read_unavailable(monkeypatch):
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.list_by_trace.side_effect = TimeoutError("synthetic timeout")
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)

    trace = build_trace_context(SimpleNamespace(id="trace-1", project_id="project-1"))

    assert trace["span_evidence_available"] is False
    assert trace["spans_truncated"] is False
    assert trace["spans"] == []


@pytest.mark.unit
def test_failed_span_read_omits_context_not_complete_zero(monkeypatch):
    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.session_trace_ids.return_value = []
    reader.list_by_session.side_effect = TimeoutError("synthetic timeout")
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)
    monkeypatch.setattr(Trace.objects, "filter", lambda **_kwargs: _TraceQuery())
    assert (
        build_session_context(SimpleNamespace(id="session-1", project_id="project-1"))
        is None
    )
    assert build_session_context(None) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "cost,expected",
    [(0.0, 0.0), (Decimal("0"), 0.0), (None, None), (Decimal("1.25"), 1.25)],
)
def test_span_context_preserves_explicit_zero_baseline_bug(cost, expected):
    assert build_span_context(SimpleNamespace(cost=cost))["cost"] == expected


# Match the existing owned-database CH25 regression harness; do not touch the
# shared spans table or the ch_rehearsal baseline used by the Slice D suite.
@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


