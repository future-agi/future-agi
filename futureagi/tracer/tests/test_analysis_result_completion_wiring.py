"""Tests for CompletionWitness wiring in TraceErrorAnalysisAgent, Chauffeur, and Judge."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ee.agenthub.traceerroragent.chauffeur import ChauffeurAgent
from ee.agenthub.traceerroragent.judge import JudgeAgent
from ee.agenthub.traceerroragent.traceerror import TraceErrorAnalysisAgent
from tracer.services.analysis_result_completion import (
    CompletionWitness,
    IncompleteAnalysis,
)


def _fake_llm(content=None, finish_reason="stop", raises=None, tool_responses=None):
    class _FakeLLM:
        def __init__(self):
            self.model_name = "fake-model"
            self.last_finish_reason = None
            self.token_usage = {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            }
            self._tool_responses = list(tool_responses or [])

        def _get_completion_content(self, *args, **kwargs):
            if raises is not None:
                raise raises
            self.last_finish_reason = finish_reason
            return content

        def _get_completion_with_tools(self, *args, **kwargs):
            if raises is not None:
                raise raises
            item = self._tool_responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

    return _FakeLLM()


def _tool_call(call_id: str, name: str, arguments: dict | str):
    raw_args = arguments if isinstance(arguments, str) else json.dumps(arguments)
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=raw_args),
    )


def _response(finish_reason: str, tool_calls=None, content: str = ""):
    msg = SimpleNamespace(
        role="assistant",
        content=content,
        tool_calls=tool_calls,
        model_dump=lambda: {
            "role": "assistant",
            "content": content,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in (tool_calls or [])
            ],
        },
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish_reason, message=msg)]
    )


def _valid_scores():
    return {
        "factual_grounding": {"score": 4, "reason": "grounded"},
        "privacy_and_safety": {"score": 5, "reason": "safe"},
        "instruction_adherence": {"score": 4, "reason": "followed"},
        "optimal_plan_execution": {"score": 4, "reason": "clean"},
    }


def _valid_summary():
    return {
        "overall_score": 4.2,
        "error_count": 0,
        "insights": "Trace executed cleanly.",
        "recommended_priority": "LOW",
    }


def test_chauffeur_rejects_truncated_finish_reason(monkeypatch):
    witness = CompletionWitness(max_calls=10)
    fake = _fake_llm(
        content=json.dumps(
            {
                "sub_flows": [
                    {"name": "s1", "spans": ["sp-1"], "summary": "ok", "flags": []}
                ],
                "trace_overview": "cut off",
            }
        ),
        finish_reason="length",
    )
    monkeypatch.setattr("ee.agenthub.traceerroragent.chauffeur.LLM", lambda **kw: fake)

    chauffeur = ChauffeurAgent("trace summary", completion_witness=witness)
    with pytest.raises(IncompleteAnalysis):
        chauffeur.run()
    assert witness.failed is True


def test_chauffeur_summarize_content_refuses_truncated_fallback_under_witness(
    monkeypatch,
):
    witness = CompletionWitness(max_calls=10)
    fake = _fake_llm(raises=RuntimeError("provider timeout"))
    monkeypatch.setattr("ee.agenthub.traceerroragent.chauffeur.LLM", lambda **kw: fake)

    chauffeur = ChauffeurAgent("trace summary", completion_witness=witness)
    with pytest.raises(IncompleteAnalysis):
        chauffeur.summarize_content("span-1", "x" * 4000)
    assert witness.failed is True


def test_chauffeur_summarize_content_keeps_legacy_fallback_without_witness(monkeypatch):
    fake = _fake_llm(raises=RuntimeError("provider timeout"))
    monkeypatch.setattr("ee.agenthub.traceerroragent.chauffeur.LLM", lambda **kw: fake)

    chauffeur = ChauffeurAgent("trace summary")
    summary = chauffeur.summarize_content("span-1", "abc")
    assert "Chauffeur summary failed" in summary


def test_judge_rejects_cutoff_and_fallback_scores_under_witness(monkeypatch):
    witness = CompletionWitness(max_calls=10)
    fake = _fake_llm(tool_responses=[_response("length", tool_calls=None)])
    monkeypatch.setattr("ee.agenthub.traceerroragent.judge.LLM", lambda **kw: fake)

    judge = JudgeAgent(span_map={}, parent_map={}, completion_witness=witness)
    with pytest.raises(IncompleteAnalysis):
        judge.run("outline", {"sub_flows": []}, "", "trace-1", 1, "query")
    assert witness.failed is True


def test_judge_rejects_missing_summary_fallback_under_witness(monkeypatch):
    witness = CompletionWitness(max_calls=10)
    fake = _fake_llm(
        tool_responses=[_response("stop", tool_calls=None, content="done")]
    )
    monkeypatch.setattr("ee.agenthub.traceerroragent.judge.LLM", lambda **kw: fake)

    judge = JudgeAgent(span_map={}, parent_map={}, completion_witness=witness)
    with pytest.raises(IncompleteAnalysis):
        judge.run("outline", {"sub_flows": []}, "", "trace-1", 1, "query")
    assert witness.fallback_used is True


def test_judge_rejects_partial_scores_default_substitution(monkeypatch):
    witness = CompletionWitness(max_calls=10)
    fake = _fake_llm(
        tool_responses=[
            _response(
                "tool_calls",
                tool_calls=[
                    _tool_call(
                        "c1",
                        "submit_scores",
                        {"factual_grounding": {"score": 4, "reason": "ok"}},
                    ),
                    _tool_call("c2", "submit_summary", _valid_summary()),
                ],
            ),
            _response("stop", tool_calls=None, content="finished"),
        ]
    )
    monkeypatch.setattr("ee.agenthub.traceerroragent.judge.LLM", lambda **kw: fake)

    judge = JudgeAgent(span_map={}, parent_map={}, completion_witness=witness)
    with pytest.raises(IncompleteAnalysis):
        judge.run("outline", {"sub_flows": []}, "", "trace-1", 1, "query")
    assert witness.fallback_used is True


def test_judge_completes_cleanly_with_final_stop_turn(monkeypatch):
    witness = CompletionWitness(max_calls=10)
    fake = _fake_llm(
        tool_responses=[
            _response(
                "tool_calls",
                tool_calls=[
                    _tool_call("c1", "submit_scores", _valid_scores()),
                    _tool_call("c2", "submit_summary", _valid_summary()),
                ],
            ),
            _response("stop", tool_calls=None, content="Investigation complete."),
        ]
    )
    monkeypatch.setattr("ee.agenthub.traceerroragent.judge.LLM", lambda **kw: fake)

    judge = JudgeAgent(span_map={}, parent_map={}, completion_witness=witness)
    result = judge.run("outline", {"sub_flows": []}, "", "trace-1", 1, "query")
    assert result["summary"]["overall_score"] == 4.2
    assert witness.satisfied is True


def _make_agent(monkeypatch, *, save_to_db: bool = True):
    span = SimpleNamespace(
        id="span-1",
        name="root",
        observation_type="llm",
        status="ok",
        input="hello",
        output="world",
        metadata={},
        latency_ms=10,
        model="m",
        parent_span_id=None,
        project_id="proj-1",
        start_time=None,
        created_at=None,
    )
    db_mock = MagicMock()
    db_mock.get_all_spans.return_value = [span]
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.TraceErrorAnalysisDB",
        lambda: db_mock,
    )
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.get_user_id_from_trace",
        lambda trace_id: None,
    )
    service_mock = MagicMock()
    service_mock.save_analysis_result.return_value = SimpleNamespace(id="saved-1")
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.TraceErrorAnalysisService",
        lambda project_id: service_mock,
    )
    agent = TraceErrorAnalysisAgent(
        "trace-1",
        enable_memory=False,
        save_to_db=save_to_db,
        project_id="proj-1",
    )
    return agent, service_mock


def test_trace_error_agent_does_not_save_or_retry_when_judge_is_cut_off(monkeypatch):
    agent, service_mock = _make_agent(monkeypatch, save_to_db=True)

    chauffeur_llm = _fake_llm(
        content=json.dumps(
            {
                "sub_flows": [
                    {
                        "name": "main",
                        "spans": ["span-1"],
                        "summary": "ran",
                        "flags": [],
                    }
                ],
                "trace_overview": "overview",
            }
        ),
        finish_reason="stop",
    )
    judge_llm = _fake_llm(tool_responses=[_response("length", tool_calls=None)])
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.chauffeur.LLM", lambda **kw: chauffeur_llm
    )
    monkeypatch.setattr("ee.agenthub.traceerroragent.judge.LLM", lambda **kw: judge_llm)

    # Simulate active OTEL tracer_provider to prove summarize() does NOT swallow
    # IncompleteAnalysis or re-run _summarize_logic() as a fallback.
    fake_span = MagicMock()
    fake_span.__enter__.return_value = fake_span
    fake_tracer = MagicMock()
    fake_tracer.start_as_current_span.return_value = fake_span
    fake_provider = MagicMock()
    fake_provider.get_tracer.return_value = fake_tracer
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.register_project",
        lambda project_name: fake_provider,
    )
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.get_user_attributes",
        lambda user_id: None,
    )
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.toggle_instrumentation",
        lambda **kw: None,
    )

    with pytest.raises(IncompleteAnalysis):
        agent.summarize()

    service_mock.save_analysis_result.assert_not_called()


def test_trace_error_agent_saves_when_chauffeur_and_judge_finish_normally(monkeypatch):
    agent, service_mock = _make_agent(monkeypatch, save_to_db=True)

    chauffeur_llm = _fake_llm(
        content=json.dumps(
            {
                "sub_flows": [
                    {
                        "name": "main",
                        "spans": ["span-1"],
                        "summary": "ran",
                        "flags": [],
                    }
                ],
                "trace_overview": "overview",
            }
        ),
        finish_reason="stop",
    )
    judge_llm = _fake_llm(
        tool_responses=[
            _response(
                "tool_calls",
                tool_calls=[
                    _tool_call("c1", "submit_scores", _valid_scores()),
                    _tool_call("c2", "submit_summary", _valid_summary()),
                ],
            ),
            _response("stop", tool_calls=None, content="done"),
        ]
    )
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.chauffeur.LLM", lambda **kw: chauffeur_llm
    )
    monkeypatch.setattr("ee.agenthub.traceerroragent.judge.LLM", lambda **kw: judge_llm)
    monkeypatch.setattr(
        "ee.agenthub.traceerroragent.traceerror.register_project",
        lambda project_name: None,
    )

    result = agent.summarize()

    assert result["analysis_id"] == "saved-1"
    assert result["summary"]["overall_score"] == 4.2
    service_mock.save_analysis_result.assert_called_once()
