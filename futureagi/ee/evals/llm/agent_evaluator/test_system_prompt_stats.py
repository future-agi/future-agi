"""Tests ensuring dataset row fields never leak into agent evaluator system-prompt stats."""

from unittest.mock import patch

from ee.evals.llm.agent_evaluator.evaluator import (
    AgentEvaluator,
    _format_root_quick_stats,
    _is_numeric_stat,
)


def test_row_root_with_span_count_column_emits_no_system_stats():
    row_data = {
        "span_count": "qa-row-marker",
        "error_count": "injected-error",
        "total_latency_ms": "9999",
        "trace_count": "also-injected",
    }
    stats = _format_root_quick_stats("row", row_data)
    assert stats == ""
    assert "qa-row-marker" not in stats
    assert "injected-error" not in stats


def test_trace_root_with_numeric_span_count_emits_stats():
    trace_data = {
        "span_count": 4,
        "error_count": 1,
        "total_latency_ms": 250,
        "spans": [
            {"observation_type": "llm"},
            {"observation_type": "tool"},
            {"observation_type": "llm"},
        ],
    }
    stats = _format_root_quick_stats("trace", trace_data)
    assert "Spans: 4, Errors: 1, Latency: 250ms" in stats
    assert '"llm": 2' in stats


def test_trace_root_rejects_non_numeric_stat_values():
    trace_data = {
        "span_count": "not-a-number",
        "error_count": "bad",
        "total_latency_ms": "bad",
    }
    assert _format_root_quick_stats("trace", trace_data) == ""


def test_session_root_with_numeric_trace_count_emits_stats():
    session_data = {
        "trace_count": 3,
        "total_spans": 12,
        "error_count": 0,
        "duration_seconds": 4.5,
    }
    stats = _format_root_quick_stats("session", session_data)
    assert "Traces: 3, Total spans: 12, Errors: 0, Duration: 4.5s" in stats


def test_is_numeric_stat_rejects_non_finite_floats():
    assert _is_numeric_stat(float("inf")) is False
    assert _is_numeric_stat(float("-inf")) is False
    assert _is_numeric_stat(float("nan")) is False
    assert _is_numeric_stat(True) is False
    assert _is_numeric_stat(0) is True
    assert _is_numeric_stat(1.5) is True


def test_trace_root_replaces_unstructured_observation_type_values():
    trace_data = {
        "span_count": 2,
        "error_count": 0,
        "total_latency_ms": 100,
        "spans": [
            {"observation_type": "llm"},
            {"observation_type": "freeform text with spaces"},
        ],
    }
    stats = _format_root_quick_stats("trace", trace_data)
    assert '"llm": 1' in stats
    assert '"?": 1' in stats
    assert "freeform text with spaces" not in stats


def test_explicit_context_scaffolding_legacy_rejects_non_numeric_stats():
    evaluator = AgentEvaluator(
        rule_prompt="Evaluate the supplied context.",
        model="turing_large",
        output_type="Pass/Fail",
        data_injection={"trace_context": True, "session_context": True},
    )
    evaluator._current_eval_id = "eval-test-1"
    with patch("ai_tools.tools.web.trace_explorer.load_context_data"):
        scaffolding = evaluator._explicit_context_scaffolding_legacy(
            {
                "trace_context": {
                    "span_count": "untrusted-trace-text",
                    "error_count": "untrusted-error-text",
                },
                "session_context": {
                    "trace_count": "untrusted-session-text",
                    "total_spans": "untrusted-span-text",
                },
            }
        )
    assert "untrusted-trace-text" not in scaffolding
    assert "untrusted-error-text" not in scaffolding
    assert "untrusted-session-text" not in scaffolding
    assert "untrusted-span-text" not in scaffolding


def test_explicit_context_scaffolding_legacy_keeps_numeric_stats():
    evaluator = AgentEvaluator(
        rule_prompt="Evaluate the supplied context.",
        model="turing_large",
        output_type="Pass/Fail",
        data_injection={"trace_context": True, "session_context": True},
    )
    evaluator._current_eval_id = "eval-test-2"
    with patch("ai_tools.tools.web.trace_explorer.load_context_data"):
        scaffolding = evaluator._explicit_context_scaffolding_legacy(
            {
                "trace_context": {"span_count": 5, "error_count": "bad"},
                "session_context": {"trace_count": 2, "total_spans": "bad"},
            }
        )
    assert "Spans: 5, Errors: 0" in scaffolding
    assert "Traces: 2, Spans: 0" in scaffolding
    assert "bad" not in scaffolding
