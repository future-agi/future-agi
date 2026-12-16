"""Tests ensuring dataset row fields never leak into agent evaluator system-prompt stats."""

from ee.evals.llm.agent_evaluator.evaluator import (
    _format_root_quick_stats,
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
