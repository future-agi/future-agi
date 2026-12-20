"""A refused run item is its own outcome, never a failed one.

Refusal is read from FA's own structured marker (status "refused" or an error
object with type "refusal"), never from error text.
"""

from model_hub.services.experiment_analysis import (
    NOT_ASSESSED,
    RunItemRecord,
    compare_run_items,
    summarize_run_items,
)

REFUSAL_ERROR = {
    "type": "refusal",
    "kind": "setup",
    "code": "SANDBOX_NOT_READY",
    "cause": "The code sandbox is not ready for this workspace.",
    "next": "Turn on the code sandbox in workspace settings, then run again.",
}


def _items():
    return [
        RunItemRecord("ok-1", score=0.9),
        RunItemRecord("ok-2", score=0.5),
        RunItemRecord("broken", status="failed", error="Timeout after 30s"),
        RunItemRecord("refused-status", status="refused"),
        RunItemRecord("refused-marker", status="failed", error=REFUSAL_ERROR),
        RunItemRecord(
            "refused-body",
            status="error",
            error={"status": False, "error": dict(REFUSAL_ERROR)},
        ),
    ]


def test_refused_items_have_their_own_bucket_outside_failed():
    summary = summarize_run_items(_items())

    assert summary.item_count == 6
    assert summary.completed_count == 2
    assert summary.failed_count == 1
    assert summary.refused_count == 3
    assert summary.status_counts == {"completed": 2, "failed": 1, "refused": 3}


def test_error_rate_leaves_refused_items_out_of_the_failure_side():
    summary = summarize_run_items(_items())

    # failed / (succeeded + failed): 1 / (2 + 1); refused never adds to either side.
    assert summary.error_rate == 1 / 3
    assert (
        summarize_run_items([RunItemRecord("r", status="refused")]).error_rate is None
    )


def test_refused_items_are_not_assessed_rather_than_invalid_or_error():
    summary = summarize_run_items(_items())

    assert summary.score_status_counts["not_assessed"] == 3
    assert summary.score_status_counts["error"] == 1
    assert "invalid" not in summary.score_status_counts
    assert summary.score_count == 2


def test_mapping_records_read_the_refusal_marker_too():
    summary = summarize_run_items(
        [
            {"example_id": "a", "status": "failed", "error": REFUSAL_ERROR},
            {"example_id": "b", "status": "failed", "error": {"message": "boom"}},
        ]
    )

    assert summary.refused_count == 1
    assert summary.failed_count == 1


def test_comparison_of_a_refused_candidate_is_not_an_error_case():
    result = compare_run_items(
        [RunItemRecord("x", score=0.4)],
        [RunItemRecord("x", status="failed", error=REFUSAL_ERROR)],
    )

    (case,) = result.cases
    assert case.status == NOT_ASSESSED
    assert case.candidate_status == NOT_ASSESSED
    assert result.candidate.refused_count == 1
    assert result.candidate.failed_count == 0
