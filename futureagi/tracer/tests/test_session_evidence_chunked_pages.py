"""Regression tests for chunked session-page recording evidence reads."""

from __future__ import annotations

import uuid

import pytest

from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2.query_builders.session_trace_evidence import (
    MAX_PAGE_SESSIONS,
    session_trace_evidence_query,
)
from tracer.services.simulation_recordings import (
    STRICT_OVERFLOW,
    SpanEvidence,
    TraceEvidence,
    TraceEvidenceUnavailable,
    trace_evidence_key,
)
from tracer.views import trace_session as trace_session_view

pytestmark = pytest.mark.unit

PROJECT_ID = str(uuid.UUID("00000000-0000-4000-8000-000000000001"))


class _FakeGate:
    def __init__(self, organization, rows, keys, *, evidence=None, memo=None):
        self.evidence = evidence

    def withholds(self, _attributes):
        return False

    def withholds_trace(self, key):
        return key in (self.evidence.strict if self.evidence else {})


def _make_candidates(count: int) -> list[tuple[str, str]]:
    return [
        (PROJECT_ID, str(uuid.uuid5(uuid.NAMESPACE_DNS, f"s-{i}")))
        for i in range(count)
    ]


def _setup_env(
    monkeypatch, *, strict_sessions: set[str], strict_trace_sessions: set[str]
):
    chunk_sizes: list[int] = []

    def fake_query(**kwargs):
        pairs = kwargs["candidates"]
        assert len(pairs) <= MAX_PAGE_SESSIONS
        chunk_sizes.append(len(pairs))
        return pairs

    def fake_read(scope, **kwargs):
        session_traces = {}
        strict = {}
        chunk_strict_sessions = set()
        for project_id, session_id in scope:
            key = trace_evidence_key(project_id, session_id)
            session_traces[session_id] = frozenset({key})
            if session_id in strict_sessions:
                chunk_strict_sessions.add(session_id)
            if session_id in strict_trace_sessions:
                strict[key] = STRICT_OVERFLOW
        return TraceEvidence(
            elements={},
            strict=strict,
            session_traces=session_traces,
            strict_sessions=frozenset(chunk_strict_sessions),
        )

    monkeypatch.setattr(
        trace_session_view, "request_organization", lambda _req: object()
    )
    monkeypatch.setattr(trace_session_view, "request_recording_memo", lambda _req: {})
    monkeypatch.setattr(
        trace_session_view, "spans_may_link_a_call", lambda *a, **k: True
    )
    monkeypatch.setattr(trace_session_view, "session_trace_evidence_query", fake_query)
    monkeypatch.setattr(trace_session_view, "read_trace_evidence", fake_read)
    monkeypatch.setattr(trace_session_view, "TracePageRecordingGate", _FakeGate)
    return chunk_sizes


@pytest.mark.parametrize(
    ("total", "expected_chunks"),
    [
        (200, [200]),
        (250, [200, 50]),
        (500, [200, 200, 100]),
    ],
)
def test_withheld_page_sessions_chunks_pages_over_200(
    monkeypatch, total, expected_chunks
):
    candidates = _make_candidates(total)
    first_sid = candidates[0][1]
    last_sid = candidates[-1][1]
    chunk_sizes = _setup_env(
        monkeypatch,
        strict_sessions={first_sid},
        strict_trace_sessions={last_sid},
    )

    withheld = trace_session_view._withheld_page_sessions(
        object(),
        attribute_rows=[{"session_id": sid} for _, sid in candidates],
        candidates=candidates,
        project_id=PROJECT_ID,
        project_ids=None,
        filters=[],
        window=None,
        read_deadline=ReadDeadline.start(60_000),
    )

    assert chunk_sizes == expected_chunks
    assert withheld == {first_sid, last_sid}


def test_withheld_page_sessions_refuses_above_500_without_querying(monkeypatch):
    candidates = _make_candidates(501)
    chunk_sizes = _setup_env(
        monkeypatch,
        strict_sessions=set(),
        strict_trace_sessions=set(),
    )

    with pytest.raises(TraceEvidenceUnavailable):
        trace_session_view._withheld_page_sessions(
            object(),
            attribute_rows=[{"session_id": sid} for _, sid in candidates],
            candidates=candidates,
            project_id=PROJECT_ID,
            project_ids=None,
            filters=[],
            window=None,
            read_deadline=ReadDeadline.start(60_000),
        )
    assert chunk_sizes == []


def test_single_query_builder_keeps_200_session_bound():
    with pytest.raises(TraceEvidenceUnavailable):
        session_trace_evidence_query(
            project_id=PROJECT_ID,
            project_ids=None,
            filters=[],
            candidates=_make_candidates(MAX_PAGE_SESSIONS + 1),
        )


def test_merge_trace_evidence_prefers_strict_over_elements():
    key = trace_evidence_key(PROJECT_ID, "trace-1")
    span = SpanEvidence()
    part_a = TraceEvidence(
        elements={key: (span,)},
        strict={},
        session_traces={"s1": frozenset({key})},
        strict_sessions=frozenset(),
    )
    part_b = TraceEvidence(
        elements={},
        strict={key: STRICT_OVERFLOW},
        session_traces={"s2": frozenset({key})},
        strict_sessions=frozenset({"s2"}),
    )

    merged = trace_session_view._merge_trace_evidence([part_a, part_b])

    assert key in merged.strict
    assert key not in merged.elements
    assert merged.strict_sessions == frozenset({"s2"})
    assert merged.session_traces == {"s1": frozenset({key}), "s2": frozenset({key})}
