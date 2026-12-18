"""Tests for bounded backoff retry when simulate judge calls hit rate limits."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from agentic_eval.core_evals.fi_utils.exceptions import EvalConfigError
from django.utils import timezone
from model_hub.models.choices import StatusType
from tfc.utils.error_codes import UsageLimitDeclined
from tfc.utils.evaluation_denials import EvaluationDenied, EvaluationRateLimited

from simulate.services import test_executor as te


def _make_fake_call_and_config():
    eval_config_id = uuid4()
    run_test = SimpleNamespace(
        id=uuid4(),
        organization=SimpleNamespace(id=uuid4()),
        workspace=SimpleNamespace(id=uuid4()),
        agent_definition=None,
        enable_tool_evaluation=False,
    )
    test_execution = SimpleNamespace(
        id=uuid4(),
        run_test=run_test,
        scenario_ids=[],
        agent_definition=None,
        status="evaluating",
        refresh_from_db=MagicMock(),
    )
    call_execution = SimpleNamespace(
        id=uuid4(),
        pk=1,
        _state=SimpleNamespace(adding=False),
        test_execution=test_execution,
        test_execution_id=test_execution.id,
        agent_version=None,
        call_metadata={},
        eval_outputs={str(eval_config_id): {"status": "pending"}},
        status="analyzing",
        call_type="chat",
        simulation_call_type="chat",
        phone_number=None,
        started_at=None,
        ended_at=None,
        duration_seconds=10,
        recording_url=None,
        call_summary=None,
        ended_reason=None,
        error_message=None,
        message_count=2,
        overall_score=None,
        refresh_from_db=MagicMock(),
    )
    eval_template = SimpleNamespace(
        id=uuid4(),
        name="Helpfulness",
        config={"output": "float"},
        eval_type="llm",
    )
    eval_config = SimpleNamespace(
        id=eval_config_id,
        name="Helpfulness",
        eval_template=eval_template,
        mapping={"output": "transcript"},
        config={},
        model="gpt-4o-mini",
        error_localizer=False,
        status=StatusType.PENDING.value,
        save=MagicMock(),
    )
    transcript_data = {"transcript": "User: Hi\nAssistant: Hello!"}
    return call_execution, eval_config, transcript_data


def _patch_single_eval_deps(run_eval_mock, stored_rows=None):
    if stored_rows is None:
        stored_rows = []

    def _fake_locked_store(call_exec, config_id, row, expected_reset=None):
        stored_rows.append((str(config_id), dict(row)))
        call_exec.eval_outputs[str(config_id)] = dict(row)
        return True

    return (
        patch.object(te, "close_old_connections"),
        patch.object(
            te,
            "effective_simulation_mapping",
            return_value={"output": "transcript"},
        ),
        patch.object(te, "build_simulation_context_map", return_value=({}, {})),
        patch.object(te, "assert_recording_slot_available"),
        patch.object(te, "eval_source", return_value="simulate"),
        patch.object(te, "resolve_eval_config_kb_id", return_value=None),
        patch.object(te, "run_eval_func", run_eval_mock),
        patch("simulate.services.scoring_status.mark_eval_progress"),
        patch(
            "simulate.services.harness_call_context.is_harness_call",
            return_value=False,
        ),
        patch(
            "simulate.services.scoring_status.locked_store_eval_row",
            side_effect=_fake_locked_store,
        ),
        patch(
            "model_hub.services.error_localizer_service.error_localizer_enabled",
            return_value=False,
        ),
    )


def test_rate_limited_string_retries_with_bounded_backoff_and_succeeds():
    call_execution, eval_config, transcript_data = _make_fake_call_and_config()
    executor = te.TestExecutor(initialize_voice_service=False)
    stored_rows: list[tuple[str, dict]] = []
    run_eval_mock = MagicMock(
        side_effect=[
            "Rate limit reached",
            "Rate limit reached",
            {"output": 1.0, "reason": "Helpful reply", "output_type": "float"},
        ]
    )
    sleeps: list[float] = []

    patches = _patch_single_eval_deps(run_eval_mock, stored_rows)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patches[8],
        patches[9],
        patches[10],
        patch.object(te.random, "uniform", return_value=0.25),
        patch.object(te.time, "sleep", side_effect=sleeps.append),
    ):
        executor._run_single_simulate_evaluation(
            eval_config, call_execution, transcript_data
        )

    assert run_eval_mock.call_count == 3
    assert len(sleeps) == 2
    assert all(0 < delay <= te._EVAL_RATE_LIMIT_MAX_BACKOFF_SECONDS for delay in sleeps)
    assert sleeps[1] > sleeps[0]
    assert len(stored_rows) == 1
    assert stored_rows[0][1]["status"] == StatusType.COMPLETED.value
    assert stored_rows[0][1]["output"] == 1.0
    assert eval_config.status == StatusType.COMPLETED.value


def test_rate_limited_429_exhausted_leaves_slot_pending_and_raises_retryable():
    class RateLimitError(Exception):
        def __init__(self):
            super().__init__("429 Too Many Requests")
            self.status_code = 429
            self.response = SimpleNamespace(
                status_code=429, headers={"Retry-After": "4"}
            )

    call_execution, eval_config, transcript_data = _make_fake_call_and_config()
    executor = te.TestExecutor(initialize_voice_service=False)
    stored_rows: list[tuple[str, dict]] = []
    run_eval_mock = MagicMock(side_effect=RateLimitError())
    sleeps: list[float] = []

    patches = _patch_single_eval_deps(run_eval_mock, stored_rows)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patches[8],
        patches[9],
        patches[10],
        patch.object(te, "record_evaluation_denial") as record_denial_mock,
        patch.object(te.random, "uniform", return_value=0.5),
        patch.object(te.time, "sleep", side_effect=sleeps.append),
    ):
        with pytest.raises(te.SimulateEvalRateLimitedError) as exc_info:
            executor._run_single_simulate_evaluation(
                eval_config, call_execution, transcript_data
            )

    assert run_eval_mock.call_count == te._EVAL_RATE_LIMIT_MAX_ATTEMPTS
    assert len(sleeps) == te._EVAL_RATE_LIMIT_MAX_ATTEMPTS - 1
    assert sleeps[0] == pytest.approx(4.5)
    assert exc_info.value.retry_after == pytest.approx(4.0)
    assert stored_rows == []
    assert record_denial_mock.call_count == 0
    assert call_execution.eval_outputs[str(eval_config.id)] == {"status": "pending"}
    assert eval_config.status == StatusType.PENDING.value
    assert eval_config.save.call_count == 0


def test_evaluation_rate_limited_stays_pending_while_policy_denial_records_denial():
    call_execution, eval_config, transcript_data = _make_fake_call_and_config()
    executor = te.TestExecutor(initialize_voice_service=False)
    stored_rows: list[tuple[str, dict]] = []
    reset_at = (timezone.now() + timedelta(seconds=5)).isoformat()
    run_eval_mock = MagicMock(
        side_effect=EvaluationRateLimited(
            details={"window": "minute", "reset_at": reset_at}
        )
    )
    sleeps: list[float] = []

    patches = _patch_single_eval_deps(run_eval_mock, stored_rows)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patches[8],
        patches[9],
        patches[10],
        patch.object(te, "record_evaluation_denial") as record_denial_mock,
        patch.object(te.random, "uniform", return_value=0.0),
        patch.object(te.time, "sleep", side_effect=sleeps.append),
    ):
        with pytest.raises(te.SimulateEvalRateLimitedError):
            executor._run_single_simulate_evaluation(
                eval_config, call_execution, transcript_data
            )

    assert run_eval_mock.call_count == te._EVAL_RATE_LIMIT_MAX_ATTEMPTS
    assert record_denial_mock.call_count == 0
    assert call_execution.eval_outputs[str(eval_config.id)] == {"status": "pending"}

    # Permanent policy denial (not rate-limited) must not retry and must record denial.
    call_execution2, eval_config2, transcript_data2 = _make_fake_call_and_config()
    policy_denial = EvaluationDenied("Budget paused", code="BUDGET_PAUSED")
    run_eval_mock2 = MagicMock(side_effect=policy_denial)
    sleeps2: list[float] = []
    patches2 = _patch_single_eval_deps(run_eval_mock2)
    with (
        patches2[0],
        patches2[1],
        patches2[2],
        patches2[3],
        patches2[4],
        patches2[5],
        patches2[6],
        patches2[7],
        patches2[8],
        patches2[9],
        patches2[10],
        patch.object(te, "record_evaluation_denial") as record_denial_mock2,
        patch.object(te.time, "sleep", side_effect=sleeps2.append),
    ):
        with pytest.raises(EvaluationDenied):
            executor._run_single_simulate_evaluation(
                eval_config2, call_execution2, transcript_data2
            )

    assert run_eval_mock2.call_count == 1
    assert sleeps2 == []
    assert record_denial_mock2.call_count == 1


@pytest.mark.parametrize(
    ("side_effect", "expected_exc"),
    [
        (["insufficient_credits"], EvalConfigError),
        (RuntimeError("unexpected parser crash"), RuntimeError),
        (EvalConfigError("invalid mapping"), EvalConfigError),
    ],
)
def test_permanent_errors_do_not_retry_and_store_failed_verdict(
    side_effect, expected_exc
):
    call_execution, eval_config, transcript_data = _make_fake_call_and_config()
    executor = te.TestExecutor(initialize_voice_service=False)
    stored_rows: list[tuple[str, dict]] = []
    run_eval_mock = MagicMock(side_effect=side_effect)
    sleeps: list[float] = []

    patches = _patch_single_eval_deps(run_eval_mock, stored_rows)
    with (
        patches[0],
        patches[1],
        patches[2],
        patches[3],
        patches[4],
        patches[5],
        patches[6],
        patches[7],
        patches[8],
        patches[9],
        patches[10],
        patch.object(te.time, "sleep", side_effect=sleeps.append),
    ):
        with pytest.raises(expected_exc):
            executor._run_single_simulate_evaluation(
                eval_config, call_execution, transcript_data
            )

    assert run_eval_mock.call_count == 1
    assert sleeps == []
    assert len(stored_rows) == 1
    assert stored_rows[0][1]["status"] == StatusType.FAILED.value
    assert eval_config.status == StatusType.FAILED.value


def test_run_simulate_evaluations_reraises_rate_limit_after_grading_siblings():
    call_execution, eval_config_1, transcript_data = _make_fake_call_and_config()
    eval_config_2 = SimpleNamespace(
        id=uuid4(),
        name="Clarity",
        eval_template=eval_config_1.eval_template,
        mapping={"output": "transcript"},
        config={},
        model="gpt-4o-mini",
        error_localizer=False,
        status=StatusType.PENDING.value,
        save=MagicMock(),
    )
    executor = te.TestExecutor(initialize_voice_service=False)
    graded: list[str] = []

    def _fake_single(cfg, call_exec, tx, **extra):
        graded.append(cfg.name)
        if cfg.id == eval_config_1.id:
            raise te.SimulateEvalRateLimitedError("Rate limit reached")

    fake_qs = MagicMock()
    fake_qs.exists.return_value = True
    fake_qs.__iter__.return_value = iter([eval_config_1, eval_config_2])

    with (
        patch.object(te, "close_old_connections"),
        patch("simulate.services.scoring_status.mark_eval_started", return_value=True),
        patch("simulate.services.scoring_status.mark_eval_progress"),
        patch("simulate.services.scoring_status.call_errored", return_value=False),
        patch.object(
            te.SimulateEvalConfig.objects,
            "filter",
            return_value=fake_qs,
        ),
        patch.object(
            executor,
            "_get_conversation_presence_signals",
            return_value=(2, True, True),
        ),
        patch.object(
            te,
            "decide_processing_skip",
            return_value=SimpleNamespace(
                processing_skipped=False, processing_skip_reason=None
            ),
        ),
        patch.object(
            executor, "_get_call_transcript_data", return_value=transcript_data
        ),
        patch.object(
            executor, "_run_single_simulate_evaluation", side_effect=_fake_single
        ),
        patch.object(executor, "_check_and_update_eval_completion") as check_done_mock,
    ):
        with pytest.raises(te.SimulateEvalRateLimitedError):
            executor._run_simulate_evaluations(call_execution)

    assert graded == ["Helpfulness", "Clarity"]
    assert check_done_mock.call_count == 1


def test_run_simulate_evaluations_task_retries_rate_limit_only():
    meta = te._run_simulate_evaluations_task._metadata
    assert meta["max_retries"] >= 1
    assert meta["retry_delay"] > 0

    fake_call = SimpleNamespace(id=uuid4())
    fake_qs = MagicMock()
    fake_qs.get.return_value = fake_call

    with (
        patch.object(te, "close_old_connections"),
        patch.object(te.CallExecution.objects, "select_related", return_value=fake_qs),
        patch.object(
            te.TestExecutor,
            "_run_simulate_evaluations",
            side_effect=te.SimulateEvalRateLimitedError("Rate limit reached"),
        ),
    ):
        with pytest.raises(te.SimulateEvalRateLimitedError):
            te._run_simulate_evaluations_task._original_func(str(fake_call.id))

    with (
        patch.object(te, "close_old_connections"),
        patch.object(te.CallExecution.objects, "select_related", return_value=fake_qs),
        patch.object(
            te.TestExecutor,
            "_run_simulate_evaluations",
            side_effect=RuntimeError("permanent failure"),
        ),
    ):
        assert (
            te._run_simulate_evaluations_task._original_func(str(fake_call.id)) is False
        )


def test_rate_limit_classification_and_bounded_backoff_helpers():
    assert te._is_rate_limit_error(UsageLimitDeclined("rate_limited")) is True
    assert te._is_rate_limit_error(EvaluationRateLimited()) is True
    assert (
        te._is_rate_limit_error(EvaluationDenied("Paused", code="BUDGET_PAUSED"))
        is False
    )
    assert te._is_rate_limit_error(EvalConfigError("429")) is False

    with patch.object(te.random, "uniform", return_value=0.5):
        d0 = te._rate_limit_backoff_seconds(0)
        d1 = te._rate_limit_backoff_seconds(1)
        d_cap = te._rate_limit_backoff_seconds(10, retry_after=9999.0)
        d_hint = te._rate_limit_backoff_seconds(0, retry_after=5.0)

    assert d0 == pytest.approx(1.5)
    assert d1 == pytest.approx(2.5)
    assert d_hint == pytest.approx(5.5)
    assert d_cap == pytest.approx(te._EVAL_RATE_LIMIT_MAX_BACKOFF_SECONDS)
