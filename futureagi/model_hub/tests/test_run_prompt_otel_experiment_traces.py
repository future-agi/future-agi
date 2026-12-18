"""Unit tests for RunPrompt OTel spans and experiment row trace/span ID linking."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from agentic_eval.core_evals.run_prompt.otel_spans import (
    NATIVE_PROMPT_TRIAL_SPAN,
    RUN_PROMPT_SPAN,
    canonical_span_id,
    canonical_trace_id,
    record_run_prompt_result_on_span,
    run_prompt_span,
)


def _install_memory_tracer(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.otel_spans._get_otel_tracer",
        lambda: provider.get_tracer("agentic_eval.run_prompt.test"),
    )
    return exporter, provider


def test_run_prompt_span_emits_experiment_attributes_and_links_two_distinct_rows(
    monkeypatch,
):
    exporter, provider = _install_memory_tracer(monkeypatch)
    run_id = str(uuid.uuid4())
    exp_id = str(uuid.uuid4())
    row_results = []

    try:
        for idx in range(2):
            row_id = str(uuid.uuid4())
            cfg = {
                "trace_id": str(uuid.uuid4()),
                "run_id": run_id,
                "experiment_id": exp_id,
                "row_id": row_id,
                "example_id": f"ex-{idx}",
                "column_id": "col-1",
                "trial_number": 1,
            }
            with run_prompt_span(
                model="acme/test-chat-model",
                organization_id="org-1",
                workspace_id="ws-1",
                run_prompt_config=cfg,
                streaming=False,
                run_type="experiment",
            ) as span_ctx:
                value_info = {
                    "data": {"response": f"answer-{idx}"},
                    "metadata": {
                        "prompt_tokens": 12,
                        "completion_tokens": 8,
                        "total_tokens": 20,
                        "cost": 0.0001,
                    },
                }
                record_run_prompt_result_on_span(span_ctx, value_info)
                row_results.append(value_info)
    finally:
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 2
    for idx, span in enumerate(spans):
        assert span.name == NATIVE_PROMPT_TRIAL_SPAN
        attrs = dict(span.attributes or {})
        assert attrs["fi.experiment.run_id"] == run_id
        assert attrs["fi.experiment.id"] == exp_id
        assert attrs["fi.experiment.example_id"] == f"ex-{idx}"
        assert attrs["fi.experiment.column_id"] == "col-1"
        assert attrs["fi.experiment.trial_number"] == 1
        assert attrs["gen_ai.request.model"] == "acme/test-chat-model"
        assert attrs["gen_ai.usage.total_tokens"] == 20
        assert attrs["fi.llm.cost_usd"] == 0.0001

        expected_tid = str(uuid.UUID(int=span.context.trace_id))
        expected_sid = f"{span.context.span_id:016x}"
        assert row_results[idx]["trace_id"] == expected_tid
        assert row_results[idx]["root_span_id"] == expected_sid
        assert row_results[idx]["metadata"]["trace_id"] == expected_tid
        assert row_results[idx]["metadata"]["root_span_id"] == expected_sid

    assert row_results[0]["trace_id"] != row_results[1]["trace_id"]
    assert row_results[0]["root_span_id"] != row_results[1]["root_span_id"]


def test_run_prompt_span_uses_generic_name_outside_experiments_and_records_errors(
    monkeypatch,
):
    exporter, provider = _install_memory_tracer(monkeypatch)
    try:
        with pytest.raises(RuntimeError, match="upstream boom"):
            with run_prompt_span(
                model="acme/test-chat-model",
                organization_id="org-2",
                run_prompt_config={},
                streaming=True,
            ):
                raise RuntimeError("upstream boom")
    finally:
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == RUN_PROMPT_SPAN
    assert spans[0].attributes["fi.run_prompt.streaming"] is True
    assert any(ev.name == "exception" for ev in spans[0].events)


def test_run_prompt_span_preserves_fallback_trace_id_when_otel_disabled(monkeypatch):
    monkeypatch.setattr(
        "agentic_eval.core_evals.run_prompt.otel_spans._get_otel_tracer",
        lambda: otel_trace.NoOpTracer(),
    )
    fallback_tid = str(uuid.uuid4())
    with run_prompt_span(
        model="acme/test-chat-model",
        run_prompt_config={"trace_id": fallback_tid, "experiment_id": "exp-9"},
    ) as span_ctx:
        value_info = {"metadata": {}}
        record_run_prompt_result_on_span(span_ctx, value_info)

    assert span_ctx.trace_id == fallback_tid
    assert span_ctx.root_span_id is None
    assert value_info["trace_id"] == fallback_tid
    assert value_info["metadata"]["trace_id"] == fallback_tid


def test_run_prompt_span_works_across_async_await(monkeypatch):
    exporter, provider = _install_memory_tracer(monkeypatch)

    async def _execute():
        with run_prompt_span(
            model="acme/test-chat-model",
            run_prompt_config={"run_id": "run-async-1", "row_id": "row-1"},
        ) as span_ctx:
            await asyncio.sleep(0)
            value_info = {"metadata": {"total_tokens": 5}}
            record_run_prompt_result_on_span(span_ctx, value_info)
            return value_info

    try:
        out = asyncio.run(_execute())
    finally:
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].attributes["fi.experiment.run_id"] == "run-async-1"
    assert out["trace_id"] == str(uuid.UUID(int=spans[0].context.trace_id))
    assert out["root_span_id"] == f"{spans[0].context.span_id:016x}"


def test_canonical_trace_and_span_id_helpers():
    raw_hex = "a" * 32
    assert canonical_trace_id(raw_hex) == str(uuid.UUID(raw_hex))
    assert canonical_trace_id("  ") is None
    assert canonical_span_id(0x1234) == "0000000000001234"
    assert canonical_span_id(0) is None
    assert canonical_span_id("deadbeef00000001") == "deadbeef00000001"
