"""Unit tests for trace eval context cost_coverage and explorer summary."""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.utils.eval import build_trace_context


class _TraceReader:
    def __init__(self, spans):
        self.spans = spans

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def list_by_trace(self, trace_id, *, project_id=None):
        return list(self.spans)


def _span(index, **overrides):
    data = {
        "id": f"span-{index}",
        "name": f"step-{index}",
        "observation_type": "llm",
        "status": "OK",
        "parent_span_id": "",
        "total_tokens": 120,
        "prompt_tokens": 100,
        "completion_tokens": 20,
        "latency_ms": 10,
        "cost": 0.0,
        "attrs_string": {},
        "attrs_number": {},
        "attrs_bool": {},
        "attributes_extra": "{}",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _build(monkeypatch, spans):
    reader = _TraceReader(spans)
    monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", lambda: reader)
    return build_trace_context(
        SimpleNamespace(
            id="trace-1", project_id="project-1", name="checkout", created_at=None
        )
    )


def _explore_summary(context):
    from ai_tools.base import ToolContext
    from ai_tools.tools.web.trace_explorer import (
        TraceExploreInput,
        TraceExplorerTool,
        clear_context_data,
        load_context_data,
    )

    eval_id = str(uuid4())
    load_context_data(eval_id, "trace", context)
    try:
        return TraceExplorerTool().execute(
            TraceExploreInput(eval_id=eval_id, root="trace", action="summary"),
            ToolContext(user=None, organization=None, workspace=None),
        )
    finally:
        clear_context_data(eval_id)


@pytest.mark.unit
def test_trace_context_and_explorer_mark_partial_cost_coverage(monkeypatch):
    context = _build(
        monkeypatch,
        [
            _span(0, cost=1.25, attrs_string={"fi.cost.kind": "provider_reported"}),
            _span(1, cost=None, attrs_string={"fi.cost.kind": "unknown"}),
        ],
    )

    assert context["total_cost"] == 1.25
    assert context["cost_coverage"] == {
        "status": "partial",
        "known_subtotal": 1.25,
        "known_fact_count": 1,
        "unknown_fact_count": 1,
    }
    assert "NOT a complete total" in context["cost_note"]
    assert "Unknown price is not free" in json.dumps(context)

    result = _explore_summary(context)
    assert not result.is_error
    assert "$1.2500 (partial" in result.content
    assert "NOT a complete total" in result.content
    assert "**Cost coverage:**" in result.content


@pytest.mark.unit
def test_trace_context_and_explorer_do_not_report_unknown_spans_as_zero(monkeypatch):
    context = _build(
        monkeypatch,
        [
            _span(0, cost=None, attrs_string={"fi.cost.kind": "unknown"}),
            _span(1, cost=None, attrs_string={"fi.cost.kind": "unknown"}),
        ],
    )

    assert context["cost_coverage"] == {
        "status": "unknown",
        "known_subtotal": 0.0,
        "known_fact_count": 0,
        "unknown_fact_count": 2,
    }
    assert "NOT a complete total" in context["cost_note"]

    result = _explore_summary(context)
    assert not result.is_error
    assert "**Total cost:** unknown (2 unpriced span(s); NOT a complete total)" in (
        result.content
    )
    assert "**Total cost:** $0.0000" not in result.content


@pytest.mark.unit
def test_trace_context_and_explorer_report_complete_cost_cleanly(monkeypatch):
    context = _build(
        monkeypatch,
        [
            _span(0, cost=0.5, attrs_string={"fi.cost.kind": "provider_reported"}),
            _span(
                1,
                cost=9.99,
                attrs_string={
                    "fi.usage.contribution": "none",
                    "fi.cost.kind": "unknown",
                },
            ),
        ],
    )

    assert context["total_cost"] == 0.5
    assert context["cost_coverage"] == {
        "status": "complete",
        "known_subtotal": 0.5,
        "known_fact_count": 1,
        "unknown_fact_count": 0,
    }
    assert "NOT a complete total" not in context["cost_note"]

    result = _explore_summary(context)
    assert not result.is_error
    assert "**Total cost:** $0.5000" in result.content
