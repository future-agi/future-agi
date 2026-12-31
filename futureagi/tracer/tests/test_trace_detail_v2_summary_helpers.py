"""Unit tests for flat-span tree linking and summary helpers."""

from __future__ import annotations

from types import SimpleNamespace

from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    link_span_entries,
    trace_summary_from_spans,
)
from tracer.services.clickhouse.v2.span_reader import SpanScalarMetrics

TRACE_ID = "00000000-0000-0000-0000-000000000001"


def make_span(**overrides):
    defaults = {
        "id": "span-1",
        "trace_id": TRACE_ID,
        "parent_span_id": "",
        "name": "span",
        "observation_type": "span",
        "latency_ms": 0,
        "cost": 0.0,
        "total_tokens": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "status": "OK",
        "status_message": "",
        "model": "",
        "input": "",
        "output": "",
        "attrs_string": {},
        "start_time": None,
        "end_time": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_trace_summary_nested_chain():
    spans = [
        make_span(
            id="A",
            parent_span_id="",
            name="agent",
            observation_type="agent",
            latency_ms=100,
            total_tokens=0,
        ),
        make_span(
            id="B",
            parent_span_id="A",
            name="llm",
            observation_type="llm",
            latency_ms=80,
            total_tokens=30,
        ),
        make_span(
            id="C",
            parent_span_id="B",
            name="tool",
            observation_type="tool",
            latency_ms=50,
            total_tokens=20,
        ),
    ]

    summary = trace_summary_from_spans(spans)

    assert summary is not None
    assert summary["total_spans"] == 3
    assert summary["total_duration_ms"] == 100
    assert summary["total_tokens"] == 50


def test_trace_summary_orphan_is_top_level():
    spans = [
        make_span(
            id="A",
            parent_span_id="",
            observation_type="agent",
            latency_ms=100,
            total_tokens=0,
        ),
        make_span(
            id="D",
            parent_span_id="missing-parent",
            observation_type="tool",
            latency_ms=300,
            total_tokens=5,
        ),
    ]

    summary = trace_summary_from_spans(spans)

    assert summary is not None
    assert summary["total_spans"] == 2
    assert summary["total_duration_ms"] == 300
    assert summary["total_tokens"] == 5


def test_trace_summary_two_span_cycle_and_link_cuts():
    spans = [
        make_span(
            id="X",
            parent_span_id="Y",
            observation_type="agent",
            latency_ms=40,
            total_tokens=7,
        ),
        make_span(
            id="Y",
            parent_span_id="X",
            observation_type="tool",
            latency_ms=60,
            total_tokens=3,
        ),
    ]

    summary = trace_summary_from_spans(spans)

    assert summary is not None
    assert summary["total_spans"] == 2
    assert summary["total_duration_ms"] == 40
    assert summary["total_tokens"] == 10

    span_map = {
        s.id: {
            "observation_span": {**vars(s), "span_attributes": s.attrs_string},
            "children": [],
            "_parent_id": s.parent_span_id or None,
        }
        for s in spans
    }
    roots, orphans, cycle_cuts = link_span_entries(span_map)
    assert roots == []
    assert [e["observation_span"]["id"] for e in orphans] == ["X"]
    assert cycle_cuts == {"X"}


def test_trace_summary_duplicate_span_id_returns_none():
    spans = [
        make_span(id="dup", latency_ms=10, total_tokens=1),
        make_span(id="dup", latency_ms=20, total_tokens=2),
    ]

    assert trace_summary_from_spans(spans) is None


def test_trace_summary_accepts_span_scalar_metrics():
    spans = [
        SpanScalarMetrics(
            id="root",
            trace_id=TRACE_ID,
            parent_span_id="",
            latency_ms=500,
            cost=None,
            total_tokens=0,
            name="agent",
            observation_type="agent",
            status="OK",
        ),
        SpanScalarMetrics(
            id="child",
            trace_id=TRACE_ID,
            parent_span_id="root",
            latency_ms=450,
            cost=0.01,
            total_tokens=42,
            name="llm",
            observation_type="llm",
            status="OK",
        ),
    ]

    summary = trace_summary_from_spans(spans)

    assert summary is not None
    assert summary["total_spans"] == 2
    assert summary["total_duration_ms"] == 500
    assert summary["total_tokens"] == 42


def test_trace_summary_respects_nonadditive_usage_contribution():
    spans = [
        make_span(
            id="root",
            parent_span_id="",
            observation_type="agent",
            latency_ms=120,
            total_tokens=100,
            attrs_string={"fi.usage.contribution": "none"},
        ),
        make_span(
            id="llm-1",
            parent_span_id="root",
            observation_type="llm",
            latency_ms=100,
            total_tokens=100,
        ),
    ]

    summary = trace_summary_from_spans(spans)

    assert summary is not None
    assert summary["total_spans"] == 2
    assert summary["total_duration_ms"] == 120
    assert summary["total_tokens"] == 100
