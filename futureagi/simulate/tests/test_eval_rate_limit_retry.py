"""Short evaluation rate-limit refusals are retried in process, then recorded."""

from __future__ import annotations

import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from model_hub.models.choices import StatusType
from simulate.services import eval_rate_limit_retry as retry
from tfc.utils.evaluation_denials import EvaluationDenied, EvaluationRateLimited


def _denial(reset_in_seconds: float | None, window: str = "minute"):
    details = {"window": window, "limit": 10}
    if reset_in_seconds is not None:
        details["reset_at"] = (
            timezone.now() + timedelta(seconds=reset_in_seconds)
        ).isoformat()
    return EvaluationRateLimited(details=details)


def test_delay_follows_a_short_reset_with_jitter():
    delay = retry.rate_limit_retry_delay(_denial(5))
    assert delay is not None
    assert 4 <= delay <= 6.1


def test_delay_has_a_floor_when_the_window_already_reset():
    delay = retry.rate_limit_retry_delay(_denial(-10))
    assert delay is not None
    assert 1 <= delay <= 2.1


@pytest.mark.parametrize(
    "make_denial",
    [
        lambda: _denial(None),
        lambda: _denial(retry.MAX_WAIT_SECONDS + 60, window="hour"),
        lambda: _denial(86400, window="day"),
        lambda: EvaluationRateLimited(details={"reset_at": "not-a-time"}),
    ],
    ids=["no-reset", "long-reset", "day-window", "bad-reset"],
)
def test_no_retry_when_the_reset_is_unknown_or_far(make_denial):
    # Built in the test, not at collection: a reset_at stamped at collection
    # time drifts closer by the time a long parallel run reaches this test.
    denial = make_denial()
    assert retry.rate_limit_retry_delay(denial) is None
    run_once = MagicMock(side_effect=denial)
    sleep = MagicMock()
    with pytest.raises(EvaluationRateLimited) as raised:
        retry.run_with_rate_limit_retry(run_once, sleep=sleep)
    assert raised.value is denial
    run_once.assert_called_once()
    sleep.assert_not_called()


def test_recovers_when_a_later_attempt_is_allowed():
    result = {"output": 0.9, "reason": "ok"}
    run_once = MagicMock(side_effect=[_denial(2), result])
    sleep = MagicMock()
    before_retry = MagicMock(return_value=True)
    assert (
        retry.run_with_rate_limit_retry(
            run_once, sleep=sleep, before_retry=before_retry
        )
        is result
    )
    assert run_once.call_count == 2
    sleep.assert_called_once()
    before_retry.assert_called_once()


def test_exhausted_attempts_raise_the_last_refusal():
    denials = [_denial(2) for _ in range(retry.MAX_ATTEMPTS)]
    run_once = MagicMock(side_effect=denials)
    sleep = MagicMock()
    with pytest.raises(EvaluationRateLimited) as raised:
        retry.run_with_rate_limit_retry(run_once, sleep=sleep)
    assert raised.value is denials[-1]
    assert run_once.call_count == retry.MAX_ATTEMPTS
    assert sleep.call_count == retry.MAX_ATTEMPTS - 1
    assert all(
        0 < call.args[0] <= retry.MAX_WAIT_SECONDS + 1 for call in sleep.call_args_list
    )


def test_a_reset_or_cancel_while_waiting_stops_retrying():
    denial = _denial(2)
    run_once = MagicMock(side_effect=[denial, {"output": 1}])
    with pytest.raises(EvaluationRateLimited) as raised:
        retry.run_with_rate_limit_retry(
            run_once, sleep=MagicMock(), before_retry=lambda: False
        )
    assert raised.value is denial
    run_once.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        EvaluationDenied("Budget paused", code="budget_paused"),
        ValueError("API call not allowed : rate limit 429"),
        RuntimeError("engine failed"),
    ],
    ids=["policy-denial", "untyped-429-text", "internal"],
)
def test_other_errors_are_never_retried(error):
    run_once = MagicMock(side_effect=error)
    sleep = MagicMock()
    with pytest.raises(type(error)):
        retry.run_with_rate_limit_retry(run_once, sleep=sleep)
    run_once.assert_called_once()
    sleep.assert_not_called()


def test_the_eval_task_is_still_not_retried_as_a_whole():
    # A task retry would grade (and bill) every sibling evaluation again.
    from simulate.services import test_executor

    meta = test_executor._run_simulate_evaluations_task._metadata
    assert meta["max_retries"] == 0


def _call_and_config():
    template = SimpleNamespace(
        config={"output": "score"}, output_type_normalized="score"
    )
    config = SimpleNamespace(
        id="fixture-eval",
        name="Fixture evaluation",
        eval_template=template,
        mapping={},
        config={},
        model=None,
        kb_id=None,
        error_localizer=False,
        save=MagicMock(),
    )
    run_test = SimpleNamespace(
        organization=SimpleNamespace(id="fixture-org"), workspace=None
    )
    call = SimpleNamespace(
        id="fixture-call",
        test_execution_id="fixture-run",
        test_execution=SimpleNamespace(scenario_ids=[], run_test=run_test),
        agent_version=SimpleNamespace(id="fixture-version"),
        call_metadata={},
        eval_outputs={},
        save=MagicMock(),
    )
    return config, call


@pytest.mark.parametrize("implementation", ["service", "temporal"])
def test_grading_records_the_denial_after_short_retries_run_out(implementation):
    from simulate.services import test_executor
    from simulate.temporal.activities import xl

    module = test_executor if implementation == "service" else xl
    target = (
        "simulate.services.test_executor.run_eval_func"
        if implementation == "service"
        else "model_hub.views.utils.evals.run_eval_func"
    )
    config, call = _call_and_config()
    denials = [_denial(2) for _ in range(retry.MAX_ATTEMPTS)]
    with (
        patch.object(module, "close_old_connections"),
        patch.object(module, "effective_simulation_mapping", return_value={}),
        patch.object(module, "build_simulation_context_map", return_value=({}, {})),
        patch("simulate.models.Scenarios.objects.filter") as scenarios,
        patch.object(module, "eval_source", return_value="simulate"),
        patch(target, side_effect=denials) as run_eval,
        patch.object(retry.time, "sleep") as sleep,
        patch.object(module, "logger"),
    ):
        scenarios.return_value.select_related.return_value.values_list.return_value = []
        with pytest.raises(EvaluationRateLimited):
            if implementation == "service":
                test_executor.TestExecutor._run_single_simulate_evaluation(
                    None, config, call, {}
                )
            else:
                xl._run_single_evaluation(config, call, {})
    assert run_eval.call_count == retry.MAX_ATTEMPTS
    assert sleep.call_count == retry.MAX_ATTEMPTS - 1
    result = call.eval_outputs[config.id]
    assert result["status"] == StatusType.FAILED.value
    assert result["output"] is None
    assert result["denial"]["code"] == denials[-1].code
    assert result["denial"]["reset_at"] == denials[-1].details["reset_at"]
    call.save.assert_called_once()
    config.save.assert_called_once()


def test_temporal_grading_stops_waiting_when_the_call_is_cancelled():
    from simulate.temporal.activities import xl

    config, call = _call_and_config()
    cancel_event = threading.Event()

    def refused_then_cancelled(*_args, **_kwargs):
        cancel_event.set()
        raise _denial(2)

    with (
        patch.object(xl, "close_old_connections"),
        patch.object(xl, "effective_simulation_mapping", return_value={}),
        patch.object(xl, "build_simulation_context_map", return_value=({}, {})),
        patch("simulate.models.Scenarios.objects.filter") as scenarios,
        patch.object(xl, "eval_source", return_value="simulate"),
        patch(
            "model_hub.views.utils.evals.run_eval_func",
            side_effect=refused_then_cancelled,
        ) as run_eval,
        patch.object(retry.time, "sleep") as sleep,
        patch.object(xl, "logger"),
        patch.object(xl, "record_evaluation_denial") as record,
    ):
        scenarios.return_value.select_related.return_value.values_list.return_value = []
        with pytest.raises(EvaluationRateLimited):
            xl._run_single_evaluation(config, call, {}, cancel_event=cancel_event)
    run_eval.assert_called_once()
    sleep.assert_not_called()
    record.assert_called_once()
