"""Trace explorer summaries report full-trace aggregates, not capped lists."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.utils.eval import build_span_context, build_trace_context


class _TraceReader:
    def __init__(self, spans):
        self.spans = spans

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def list_by_trace(self, trace_id, *, project_id=None):
        return list(self.spans)


def _ch_span(index, **overrides):
    span = {
        "id": f"span-{index}",
        "name": f"step-{index}",
        "observation_type": "chain",
        "status": "OK",
        "parent_span_id": "",
        "total_tokens": 0,
        "latency_ms": 5,
        "attrs_string": {},
    }
    span.update(overrides)
    return SimpleNamespace(**span)


def _trace_context(monkeypatch, spans):
    reader = _TraceReader(spans)
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)
    return build_trace_context(
        SimpleNamespace(
            id="trace-1", project_id="project-1", name="checkout", created_at=None
        )
    )


def _summary(root, data):
    from ai_tools.base import ToolContext
    from ai_tools.tools.web.trace_explorer import (
        TraceExploreInput,
        TraceExplorerTool,
        clear_context_data,
        load_context_data,
    )

    eval_id = str(uuid4())
    load_context_data(eval_id, root, data)
    try:
        return TraceExplorerTool().execute(
            TraceExploreInput(eval_id=eval_id, root=root, action="summary"),
            ToolContext(user=None, organization=None, workspace=None),
        )
    finally:
        clear_context_data(eval_id)


@pytest.mark.unit
def test_trace_summary_reports_metered_tokens_from_trace_context(monkeypatch):
    context = _trace_context(
        monkeypatch, [_ch_span(0, observation_type="llm", total_tokens=37)]
    )
    assert context["total_tokens"] == 37
    assert "total_tokens" not in context["spans"][0]

    result = _summary("trace", context)

    assert not result.is_error
    assert "**Total tokens:** 37" in result.content
    assert result.data["total_tokens"] == 37
    assert result.data["span_count"] == 1
    assert "**Span list:**" in result.content


@pytest.mark.unit
def test_trace_summary_counts_errors_beyond_inline_span_cap(monkeypatch):
    spans = [_ch_span(i) for i in range(200)]
    spans.append(_ch_span(200, status="ERROR"))
    context = _trace_context(monkeypatch, spans)
    assert context["span_count"] == 201
    assert context["error_count"] == 1
    assert len(context["spans"]) == 200

    result = _summary("trace", context)

    assert not result.is_error
    assert "**Status:** error" in result.content
    assert "**Total spans:** 201" in result.content
    assert "**Errors:** 1" in result.content
    assert "**Span list (partial: first 200 of 201):**" in result.content
    assert result.data["span_count"] == 201
    assert result.data["error_count"] == 1
    assert result.data["status"] == "error"
    assert result.data["spans_listed"] == 200


@pytest.mark.unit
def test_trace_summary_keeps_supplied_zero_aggregates():
    data = {
        "name": "checkout",
        "span_count": 1,
        "error_count": 0,
        "total_tokens": 0,
        "spans": [
            {
                "id": "span-0",
                "observation_type": "llm",
                "status": "ERROR",
                "total_tokens": 50,
            }
        ],
    }

    result = _summary("trace", data)

    assert "**Total tokens:** 0" in result.content
    assert "**Status:** ok" in result.content
    assert result.data["total_tokens"] == 0
    assert result.data["error_count"] == 0


@pytest.mark.unit
def test_span_summary_without_trace_aggregates_still_uses_span_fields():
    context = build_span_context(
        SimpleNamespace(
            id="span-1",
            name="llm-call",
            observation_type="llm",
            status="ERROR",
            total_tokens=12,
            latency_ms=7,
            cost=None,
        )
    )

    result = _summary("span", context)

    assert "**Total tokens:** 12" in result.content
    assert "**Status:** error" in result.content
    assert result.data["span_count"] == 1
    assert result.data["error_count"] == 1
