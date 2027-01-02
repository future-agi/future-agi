import pytest

from agentic_eval.core_evals.fi_evals.tool_call_error_recovery import (
    ToolCallErrorRecovery,
    score_tool_call_recovery,
)


def _span(span_id, status, *, retry_of=None, tool="search"):
    evidence = {"tool.name": tool}
    if retry_of is not None:
        evidence["fi.tool.retry_of"] = retry_of
    return {
        "id": span_id,
        "name": tool,
        "observation_type": "tool",
        "status": status,
        "tool_call_evidence": evidence,
    }


def test_explicit_error_to_ok_retry_scores_one():
    score, reason = score_tool_call_recovery(
        {"spans": [_span("failed", "ERROR"), _span("retry", "OK", retry_of="failed")]}
    )

    assert score == 1.0
    assert "1/1" in reason


def test_failed_retry_chain_counts_original_failure_once():
    score, reason = score_tool_call_recovery(
        {
            "spans": [
                _span("first", "ERROR"),
                _span("second", "ERROR", retry_of="first"),
                _span("third", "OK", retry_of="second"),
            ]
        }
    )

    assert score == 1.0
    assert "1/1" in reason


def test_failed_retry_chain_without_success_scores_zero():
    score, _ = score_tool_call_recovery(
        {
            "spans": [
                _span("first", "ERROR"),
                _span("second", "ERROR", retry_of="first"),
            ]
        }
    )

    assert score == 0.0


@pytest.mark.parametrize(
    "context",
    [
        None,
        {},
        {"spans": []},
        {"spans_truncated": True, "spans": [_span("a", "ERROR")]},
        {"spans": [_span("retry", "OK", retry_of="missing")]},
        {
            "spans": [
                _span("failed", "ERROR"),
                _span("retry", "OK", retry_of="failed", tool="different"),
            ]
        },
        {
            "spans": [
                _span("failed", "UNSET"),
                _span("retry", "OK", retry_of="failed"),
            ]
        },
    ],
)
def test_insufficient_or_ambiguous_evidence_is_unscored(context):
    score, reason = score_tool_call_recovery(context)

    assert score is None
    assert reason.startswith("Unscored:")


def test_duplicate_span_ids_are_unscored():
    score, reason = score_tool_call_recovery(
        {
            "spans": [
                _span("failed", "ERROR"),
                _span("failed", "ERROR"),
                _span("retry", "OK", retry_of="failed"),
            ]
        }
    )

    assert score is None
    assert reason.startswith("Unscored:")


def test_one_failure_cannot_have_multiple_retry_successors():
    score, reason = score_tool_call_recovery(
        {
            "spans": [
                _span("failed", "ERROR"),
                _span("retry-a", "OK", retry_of="failed"),
                _span("retry-b", "OK", retry_of="failed"),
            ]
        }
    )

    assert score is None
    assert reason.startswith("Unscored:")


def test_evaluator_returns_empty_metrics_when_unscored():
    result = ToolCallErrorRecovery()._evaluate(trace_context={"spans": []})

    assert result["failure"] is None
    assert result["metrics"] == []
    assert result["reason"].startswith("Unscored:")


def test_evaluator_emits_score_metric():
    result = ToolCallErrorRecovery()._evaluate(
        trace_context={
            "spans": [
                _span("failed", "ERROR"),
                _span("retry", "OK", retry_of="failed"),
            ]
        }
    )

    assert result["failure"] is False
    assert result["metrics"] == [{"id": "score", "value": 1.0}]


def test_unavailable_span_evidence_is_unscored():
    score, reason = score_tool_call_recovery(
        {
            "span_evidence_available": False,
            "spans": [
                _span("failed", "ERROR"),
                _span("retry", "OK", retry_of="failed"),
            ],
        }
    )

    assert score is None
    assert reason.startswith("Unscored:")


def test_conflicting_tool_name_attributes_are_unscored():
    failed = _span("failed", "ERROR")
    retry = _span("retry", "OK", retry_of="failed")
    retry["tool_call_evidence"]["gen_ai.tool.name"] = "different"

    score, reason = score_tool_call_recovery({"spans": [failed, retry]})

    assert score is None
    assert reason.startswith("Unscored:")


def test_span_name_alone_does_not_establish_tool_identity():
    failed = _span("failed", "ERROR")
    retry = _span("retry", "OK", retry_of="failed")
    failed["tool_call_evidence"] = {}
    retry["tool_call_evidence"] = {"fi.tool.retry_of": "failed"}

    score, reason = score_tool_call_recovery({"spans": [failed, retry]})

    assert score is None
    assert reason.startswith("Unscored:")


def test_disconnected_cycle_makes_entire_trace_unscored():
    spans = [
        _span("failed", "ERROR"),
        _span("retry", "OK", retry_of="failed"),
        _span("cycle-a", "ERROR", retry_of="cycle-b"),
        _span("cycle-b", "ERROR", retry_of="cycle-a"),
    ]

    score, reason = score_tool_call_recovery({"spans": spans})

    assert score is None
    assert reason.startswith("Unscored:")
    assert "cycle" in reason.lower()


def test_multiple_independent_retry_chains_are_scored():
    spans = [
        _span("failed-a", "ERROR"),
        _span("retry-a", "OK", retry_of="failed-a"),
        _span("failed-b", "ERROR"),
        _span("retry-b", "ERROR", retry_of="failed-b"),
    ]

    score, reason = score_tool_call_recovery({"spans": spans})

    assert score == 0.5
    assert "1/2" in reason


def test_non_tool_previous_span_is_unscored():
    failed = _span("failed", "ERROR")
    failed["observation_type"] = "llm"

    score, reason = score_tool_call_recovery(
        {"spans": [failed, _span("retry", "OK", retry_of="failed")]}
    )

    assert score is None
    assert reason.startswith("Unscored:")


def test_non_tool_retry_span_is_unscored():
    retry = _span("retry", "OK", retry_of="failed")
    retry["observation_type"] = "llm"

    score, reason = score_tool_call_recovery(
        {"spans": [_span("failed", "ERROR"), retry]}
    )

    assert score is None
    assert reason.startswith("Unscored:")


def test_retry_link_with_surrounding_whitespace_is_unscored():
    score, reason = score_tool_call_recovery(
        {
            "spans": [
                _span("failed", "ERROR"),
                _span("retry", "OK", retry_of=" failed "),
            ]
        }
    )

    assert score is None
    assert reason.startswith("Unscored:")
