"""Unit tests for human-readable Ask "Why" reason formatting."""

from __future__ import annotations

import json

import pytest

from simulate.services.ask_engine import format_ask_reason


@pytest.mark.unit
def test_choice_reason_with_borderline_distribution_omits_internal_name() -> None:
    metadata = json.dumps(
        {
            "jev": {
                "question_type": "choice",
                "distribution": {"Yes": 0.54, "No": 0.46},
                "confidence": 0.54,
            }
        }
    )
    formatted = format_ask_reason(
        'Jev chose "Yes" (probability 0.54)',
        label="Yes",
        metadata=metadata,
    )
    assert formatted == (
        'The evaluator selected "Yes" (54%, borderline confidence: Yes 54%, No 46%). '
        "No text rationale is returned for typed questions."
    )
    assert "Jev" not in formatted


@pytest.mark.unit
def test_choice_reason_high_and_moderate_confidence_bands() -> None:
    high = format_ask_reason(
        'Jev chose "Resolved" (probability 1.00)',
        label="Resolved",
        metadata={"jev": {"distribution": {"Resolved": 1.0, "Escalated": 0.0}}},
    )
    assert high == (
        'The evaluator selected "Resolved" '
        "(100%, high confidence: Resolved 100%, Escalated 0%). "
        "No text rationale is returned for typed questions."
    )

    moderate = format_ask_reason(
        'Jev chose "Tech" (probability 0.78)',
        label="Tech",
    )
    assert moderate == (
        'The evaluator selected "Tech" (78%, moderate confidence). '
        "No text rationale is returned for typed questions."
    )


@pytest.mark.unit
def test_noul_and_score_reasons_formatted_human_readably() -> None:
    assert format_ask_reason("Jev probability 0.98 vs threshold 0.50 → Pass") == (
        "The evaluator scored 98% (high confidence) against the 50% threshold → Pass."
    )
    assert format_ask_reason("Jev probability 0.02 vs threshold 0.50 → Fail") == (
        "The evaluator scored 2% (high confidence) against the 50% threshold → Fail."
    )
    assert (
        format_ask_reason("Jev probability 0.98 vs threshold 0.50 → Fail (reversed)")
        == "The evaluator scored 98% (high confidence) "
        "against the 50% threshold → Fail (reversed)."
    )
    assert (
        format_ask_reason('Jev scored level 3 of 4 "Excellent" (normalized 1.00)')
        == 'The evaluator scored level 3 of 4 "Excellent" (100% normalized).'
    )


@pytest.mark.unit
def test_other_model_labels_are_formatted_without_leaking_model_name() -> None:
    choice = format_ask_reason(
        'DecisionModel chose "Yes" (probability 0.85)',
        label="Yes",
    )
    assert choice == (
        'The evaluator selected "Yes" (85%, moderate confidence). '
        "No text rationale is returned for typed questions."
    )
    assert "DecisionModel" not in choice

    noul = format_ask_reason("CustomModel probability 0.02 vs threshold 0.50 → Fail")
    assert noul == (
        "The evaluator scored 2% (high confidence) against the 50% threshold → Fail."
    )
    assert "CustomModel" not in noul

    scored = format_ask_reason(
        'CustomModel scored level 2 of 4 "Good" (normalized 0.67)'
    )
    assert scored == 'The evaluator scored level 2 of 4 "Good" (67% normalized).'
    assert "CustomModel" not in scored


@pytest.mark.unit
def test_llm_judge_prose_and_empty_reasons_pass_through_unchanged() -> None:
    prose = "No: the final reply is a paragraph explaining the duplicate search."
    assert format_ask_reason(prose, label="No") == prose
    assert format_ask_reason("Because Yes", label="Yes") == "Because Yes"
    assert format_ask_reason(None) is None
    assert format_ask_reason("") == ""
