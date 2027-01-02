"""
Scheduled sweep activities keep real room under their start-to-close limit, and
a cancelled or failed pass leaves one stable event.

A sync activity runs in a thread that cannot be stopped once Temporal gives up
on it, so an internal budget (or a bounded run) has to finish well before the
limit, and a retry would run beside the thread that is still working.
"""

import asyncio
import dataclasses
import threading
from unittest.mock import MagicMock, patch

import pytest

# Every module that registers a swept activity, imported up front so the registry
# holds them whatever order or shard the tests run in.
import integrations.temporal.activities  # noqa: F401
import tracer.services.feed_alerts.events  # noqa: F401
import tracer.services.feed_escalation  # noqa: F401
import tracer.sql_workbench.tasks  # noqa: F401
import tracer.tasks.derived_metric  # noqa: F401
from tfc.temporal.drop_in.decorator import (
    _ACTIVITY_REGISTRY,
    _create_real_activity,
    temporal_activity,
)
from tfc.temporal.schedules.manager import _build_schedule_for_config

pytestmark = pytest.mark.unit


def _limits():
    """(activity name, smallest acceptable time_limit) for each swept activity."""
    from integrations.temporal import activities as integration_activities
    from tracer.services import feed_escalation
    from tracer.services.derived_metrics import admission
    from tracer.services.feed_alerts import events

    return [
        (
            "sweep_feed_escalations",
            # The sweep shortens its own budget to the attempt's time left.
            feed_escalation.SWEEP_BUDGET_SECONDS
            + feed_escalation.SWEEP_TIMEOUT_MARGIN_SECONDS,
        ),
        (
            "tracer.dispatch_derived_metrics",
            admission.DISPATCH_TICK_SECONDS + 30,
        ),
        ("tracer.sql_workbench.reconcile_expired", 30),
        ("drain_feed_alerts", events.DRAIN_BUDGET_SECONDS + 60),
        (
            "poll_active_integrations",
            integration_activities.POLL_BUDGET_SECONDS + 60,
        ),
        (
            "check_integration_error_alerts",
            integration_activities.ERROR_ALERT_BUDGET_SECONDS + 60,
        ),
    ]


def _all_schedules():
    from tfc.temporal.schedules.integrations import INTEGRATION_SCHEDULES
    from tfc.temporal.schedules.sql_workbench import SQL_WORKBENCH_SCHEDULES
    from tfc.temporal.schedules.tracer import TRACER_SCHEDULES

    return [*TRACER_SCHEDULES, *SQL_WORKBENCH_SCHEDULES, *INTEGRATION_SCHEDULES]


class TestSweepActivityLimits:
    def test_every_limit_leaves_room_over_the_work_budget(self):
        for name, floor in _limits():
            assert _ACTIVITY_REGISTRY[name]["time_limit"] >= floor, name

    def test_none_of_them_retries_beside_a_thread_that_is_still_running(self):
        # The next tick is the retry; Temporal's default of three attempts would
        # start a second pass while the cancelled one is still working.
        for name, _ in _limits():
            assert _ACTIVITY_REGISTRY[name]["max_retries"] == 0, name

    def test_the_scheduled_run_carries_the_limit_and_the_no_retry_setting(self):
        by_activity = {row.activity_name: row for row in _all_schedules()}
        for name, floor in _limits():
            run_input = _build_schedule_for_config(by_activity[name]).action.args[0]
            assert run_input.time_limit >= floor, name
            assert run_input.max_retries == 0, name


def _wrapper(name, func, **decorator_args):
    temporal_activity(name=name, **decorator_args)(func)
    return _create_real_activity(name, func)


@pytest.fixture(autouse=True)
def _isolate_registry():
    snapshot = dict(_ACTIVITY_REGISTRY)
    try:
        yield
    finally:
        _ACTIVITY_REGISTRY.clear()
        _ACTIVITY_REGISTRY.update(snapshot)


def _logged(get_logger):
    log = get_logger.return_value
    return list(log.warning.call_args_list)


class TestCancelAndFailureEvents:
    @pytest.mark.asyncio
    async def test_a_cancelled_pass_logs_one_event_and_still_cancels(self):
        from temporalio.testing import ActivityEnvironment

        started, release = threading.Event(), threading.Event()

        def blocker(**kwargs):
            started.set()
            release.wait(10)

        wrapper = _wrapper("fixture_cancelled_sweep", blocker, max_retries=2)
        env = ActivityEnvironment()
        env.info = dataclasses.replace(env.info, attempt=3)

        with patch("tfc.logging.temporal.get_logger", MagicMock()) as get_logger:
            task = asyncio.ensure_future(
                env.run(wrapper, {"args": [], "kwargs": {"secret": "do-not-log"}})
            )
            while not started.is_set():
                await asyncio.sleep(0.01)
            env.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()

        calls = _logged(get_logger)
        assert len(calls) == 1
        event, fields = calls[0].args[0], calls[0].kwargs
        assert event == "temporal_activity_cancelled"
        assert fields["activity_name"] == "fixture_cancelled_sweep"
        assert fields["attempt"] == 3
        # max_retries=2 allows three attempts, so this was the last one.
        assert fields["final"] is True
        assert "do-not-log" not in repr(calls[0])

    @pytest.mark.asyncio
    async def test_a_cancel_before_the_last_attempt_is_not_marked_final(self):
        from temporalio.testing import ActivityEnvironment

        started, release = threading.Event(), threading.Event()

        def blocker():
            started.set()
            release.wait(10)

        wrapper = _wrapper("fixture_cancelled_early", blocker, max_retries=2)
        env = ActivityEnvironment()
        env.info = dataclasses.replace(env.info, attempt=1)

        with patch("tfc.logging.temporal.get_logger", MagicMock()) as get_logger:
            task = asyncio.ensure_future(env.run(wrapper, {"args": [], "kwargs": {}}))
            while not started.is_set():
                await asyncio.sleep(0.01)
            env.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()

        assert _logged(get_logger)[0].kwargs["final"] is False

    @pytest.mark.asyncio
    async def test_a_failed_final_attempt_logs_the_event_without_the_message(self):
        from temporalio.testing import ActivityEnvironment

        def boom():
            raise ValueError("payload-in-the-message")

        wrapper = _wrapper("fixture_failed_sweep", boom, max_retries=0)
        env = ActivityEnvironment()

        with patch("tfc.logging.temporal.get_logger", MagicMock()) as get_logger:
            with pytest.raises(ValueError):
                await env.run(wrapper, {"args": [], "kwargs": {}})

        calls = _logged(get_logger)
        assert len(calls) == 1
        assert calls[0].args[0] == "temporal_activity_failed"
        assert calls[0].kwargs["error_type"] == "ValueError"
        assert calls[0].kwargs["final"] is True
        assert "payload-in-the-message" not in repr(calls[0])

    @pytest.mark.asyncio
    async def test_a_final_usage_refusal_is_non_retryable_and_logged_as_warning(self):
        from temporalio.exceptions import ApplicationError
        from temporalio.testing import ActivityEnvironment

        from tfc.utils.evaluation_denials import UsageRefused

        def refuse():
            raise UsageRefused("Usage is paused", code="BUDGET_PAUSED")

        def crash():
            raise RuntimeError("boom")

        refused_wrapper = _wrapper("fixture_refused_eval", refuse, max_retries=2)
        crashed_wrapper = _wrapper("fixture_crashed_eval", crash, max_retries=2)
        env = ActivityEnvironment()
        env.info = dataclasses.replace(env.info, attempt=1)

        with (
            patch("tfc.logging.temporal.get_logger", MagicMock()) as get_logger,
            patch("temporalio.activity.logger", MagicMock()) as activity_logger,
        ):
            with pytest.raises(ApplicationError) as exc_info:
                await env.run(refused_wrapper, {"args": [], "kwargs": {}})

        assert exc_info.value.non_retryable is True
        assert exc_info.value.type == "EvaluationDenied"
        calls = _logged(get_logger)
        assert len(calls) == 1
        assert calls[0].args[0] == "temporal_activity_failed"
        assert calls[0].kwargs["attempt"] == 1
        assert calls[0].kwargs["final"] is True
        assert calls[0].kwargs["error_type"] == "UsageRefused"
        activity_logger.warning.assert_called_once()
        activity_logger.error.assert_not_called()

        with (
            patch("tfc.logging.temporal.get_logger", MagicMock()),
            patch("temporalio.activity.logger", MagicMock()) as crash_logger,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await env.run(crashed_wrapper, {"args": [], "kwargs": {}})

        crash_logger.error.assert_called_once()
        crash_logger.warning.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "make_error",
        [
            lambda: _usage_refused("BUDGET_CHECK_UNAVAILABLE"),
            lambda: _usage_refused("RATE_LIMITED"),
            lambda: ValueError("plain value error"),
        ],
        ids=["budget_check_unavailable", "rate_limited", "plain_value_error"],
    )
    async def test_passing_usage_refusals_and_plain_value_errors_stay_retryable(
        self, make_error
    ):
        from temporalio.testing import ActivityEnvironment

        error = make_error()

        def fail():
            raise error

        wrapper = _wrapper("fixture_retryable_failure", fail, max_retries=2)
        env = ActivityEnvironment()
        env.info = dataclasses.replace(env.info, attempt=1)

        with patch("tfc.logging.temporal.get_logger", MagicMock()) as get_logger:
            with pytest.raises(ValueError) as exc_info:
                await env.run(wrapper, {"args": [], "kwargs": {}})

        assert exc_info.value is error
        calls = _logged(get_logger)
        assert len(calls) == 1
        assert calls[0].args[0] == "temporal_activity_failed"
        assert calls[0].kwargs["final"] is False


def _usage_refused(code: str):
    from tfc.utils.evaluation_denials import UsageRefused

    return UsageRefused("temporarily refused", code=code)
