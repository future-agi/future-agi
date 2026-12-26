"""Tests for harness grading_error ingestion and inconclusive call outcome."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from simulate.models import CallExecution
from simulate.services.alk_simulate_ingestion import _apply_harness_evaluation_outputs
from simulate.services.harness_eval_suggestions import REQUIRED_KEY
from simulate.services.run_results_v3 import _eval_outcome, call_outcome
from simulate.services.run_results_v3_scoring import (
    EvalJudgement,
    EvalScoringSpec,
    judge_stored_eval,
)


def _fake_call(
    evaluations: list[dict],
    *,
    harness_outcome_status: str = "passed",
) -> Any:
    run_test = SimpleNamespace(
        id=uuid.uuid4(),
        organization=None,
        workspace=None,
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=CallExecution.CallStatus.COMPLETED,
        test_execution_id=uuid.uuid4(),
        test_execution=SimpleNamespace(run_test=run_test),
        call_metadata={
            "harness_evaluations": evaluations,
            "harness_outcome_status": harness_outcome_status,
        },
        eval_outputs={},
    )


def test_grading_error_checked_before_score_and_passed_and_skips_localizer() -> None:
    call = _fake_call(
        [
            {
                "name": "policy_adherence",
                "kind": "eval",
                "platform_template": "policy_adherence",
                "passed": False,
                "score": 0.0,
                "result": "fail",
                "grading_error": True,
                "reason": "judge API timed out",
            }
        ]
    )
    fake_template = SimpleNamespace(id=uuid.uuid4(), name="policy_adherence")
    fake_config: Any = SimpleNamespace(
        id=uuid.uuid4(),
        name="policy_adherence",
        error_localizer=True,
    )

    with (
        patch(
            "simulate.services.alk_simulate_ingestion._resolve_harness_eval_template",
            return_value=fake_template,
        ),
        patch(
            "simulate.services.alk_simulate_ingestion._get_or_create_harness_eval_config",
            return_value=fake_config,
        ),
        patch(
            "model_hub.tasks.user_evaluation.trigger_error_localization_for_simulate"
        ) as trigger_localizer,
    ):
        _apply_harness_evaluation_outputs(
            call,
            transcript_segments=[{"role": "assistant", "content": "Hello"}],
        )

    trigger_localizer.assert_not_called()
    row = call.eval_outputs[str(fake_config.id)]
    assert row["status"] == "failed"
    assert row["output"] is None
    assert row["grading_error"] is True
    assert row["reason"] == "judge API timed out"
    assert row["source"] == "harness"
    assert row["kind"] == "eval"
    assert row["platform_template"] == "policy_adherence"
    assert _eval_outcome(row) == "error"
    assert judge_stored_eval(
        row,
        EvalScoringSpec(
            output_type="boolean",
            threshold=None,
            reverse_output=False,
            choice_scores={},
        ),
    ) == EvalJudgement("error", None)


def test_grading_error_turns_call_outcome_inconclusive_not_failed() -> None:
    call = _fake_call(
        [
            {
                "name": "tool_check",
                "kind": "checkpoint",
                "passed": True,
                "result": "pass",
            },
            {
                "name": "tone_check",
                "kind": "checkpoint",
                "passed": False,
                "result": "fail",
                "grading_error": True,
                "reason": "evaluator unavailable",
            },
        ],
        harness_outcome_status="",
    )
    _apply_harness_evaluation_outputs(call)

    assert call_outcome(call, {}) == "inconclusive"


def test_required_grading_error_eval_makes_passed_harness_call_inconclusive() -> None:
    call = _fake_call(
        [
            {
                "name": "safety_eval",
                "kind": "eval",
                "platform_template": "safety_eval",
                "passed": False,
                "score": 0.0,
                "grading_error": True,
                "reason": "upstream 503",
            }
        ],
        harness_outcome_status="passed",
    )
    fake_template = SimpleNamespace(id=uuid.uuid4(), name="safety_eval")
    fake_config: Any = SimpleNamespace(
        id=uuid.uuid4(),
        name="safety_eval",
        error_localizer=False,
        config={REQUIRED_KEY: True},
    )

    with (
        patch(
            "simulate.services.alk_simulate_ingestion._resolve_harness_eval_template",
            return_value=fake_template,
        ),
        patch(
            "simulate.services.alk_simulate_ingestion._get_or_create_harness_eval_config",
            return_value=fake_config,
        ),
    ):
        _apply_harness_evaluation_outputs(call)

    live_configs = {str(fake_config.id): fake_config}
    specs = {
        str(fake_config.id): EvalScoringSpec(
            output_type="boolean",
            threshold=None,
            reverse_output=False,
            choice_scores={},
        )
    }
    assert call_outcome(call, live_configs, specs) == "inconclusive"


def test_genuine_failure_alongside_grading_error_remains_failed() -> None:
    call = _fake_call(
        [
            {
                "name": "real_check",
                "kind": "checkpoint",
                "passed": False,
                "result": "fail",
                "grading_error": False,
                "reason": "agent missed refund policy",
            },
            {
                "name": "errored_check",
                "kind": "checkpoint",
                "passed": False,
                "grading_error": True,
                "reason": "judge timeout",
            },
        ],
        harness_outcome_status="",
    )
    _apply_harness_evaluation_outputs(call)

    by_name = {row["name"]: row for row in call.eval_outputs.values()}
    assert by_name["real_check"]["status"] == "completed"
    assert by_name["real_check"]["output"] == "Failed"
    assert by_name["errored_check"]["status"] == "failed"
    assert by_name["errored_check"]["output"] is None
    assert call_outcome(call, {}) == "failed"


def test_worker_grading_error_preserves_subject_and_marks_errored() -> None:
    call = _fake_call(
        [
            {
                "name": "worker_check",
                "kind": "checkpoint",
                "subject": "worker:billing",
                "passed": False,
                "grading_error": True,
                "reason": "worker judge failed",
            }
        ],
        harness_outcome_status="passed",
    )
    _apply_harness_evaluation_outputs(call)

    [row] = list(call.eval_outputs.values())
    assert row["subject"] == "worker:billing"
    assert row["status"] == "failed"
    assert row["output"] is None
    assert row["grading_error"] is True
    assert row["reason"] == "worker judge failed"
    assert call_outcome(call, {}) == "passed"
