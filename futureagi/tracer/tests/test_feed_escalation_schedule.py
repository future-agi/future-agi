"""The periodic recovery runs on the queue that registers its activity."""

import pytest

pytestmark = pytest.mark.unit


def test_feed_sweep_is_registered_on_five_minute_schedule_and_tasks_queue():
    from tfc.temporal.common import registry
    from tfc.temporal.drop_in.decorator import _ACTIVITY_WRAPPERS, get_activity_by_name
    from tfc.temporal.drop_in.workflow import TaskRunnerWorkflow
    from tfc.temporal.schedules.tracer import TRACER_SCHEDULES
    from tracer.services.feed_escalation import sweep_feed_escalations

    schedule = next(
        row for row in TRACER_SCHEDULES if row.schedule_id == "sweep-feed-escalations"
    )
    assert schedule.interval_seconds == 300
    assert schedule.queue == "tasks_s"
    assert schedule.activity_name == "sweep_feed_escalations"
    activities = registry.get_activities_for_queue(schedule.queue)
    wrapper = _ACTIVITY_WRAPPERS[sweep_feed_escalations.name]
    assert wrapper in activities
    assert TaskRunnerWorkflow in registry.get_workflows_for_queue(schedule.queue)
    assert get_activity_by_name(sweep_feed_escalations.name)["queue"] == schedule.queue
    assert wrapper not in registry.get_activities_for_queue("exact_aggregation")


def test_feed_sweep_is_never_retried():
    from tracer.services.feed_escalation import sweep_feed_escalations

    # A retried attempt left its timed-out thread running beside the retry.
    assert sweep_feed_escalations._metadata["max_retries"] == 0


def test_policy_save_wake_joins_the_running_workspace_sweep(monkeypatch):
    from temporalio.common import WorkflowIDConflictPolicy

    from tracer.services import feed_escalation_settings
    from tracer.services.feed_escalation import sweep_feed_escalations

    calls = []
    monkeypatch.setattr(
        sweep_feed_escalations, "apply_async", lambda **kw: calls.append(kw)
    )
    feed_escalation_settings._wake_workspace("ws-1")
    assert calls == [
        {
            "kwargs": {"workspace_id": "ws-1"},
            "task_id": "sweep_feed_escalations-ws-ws-1",
            "id_conflict_policy": WorkflowIDConflictPolicy.USE_EXISTING,
        }
    ]


def test_sweep_budget_counts_from_activity_start_not_thread_start():
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from temporalio.testing import ActivityEnvironment

    from tracer.services.feed_escalation import (
        _activity_cancelled,
        _activity_seconds_left,
    )

    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        start_to_close_timeout=timedelta(seconds=300),
        started_time=datetime.now(UTC) - timedelta(seconds=100),
    )
    # 100 s spent waiting for a thread are gone from this attempt.
    assert 190 <= env.run(_activity_seconds_left, 999) <= 200
    assert _activity_seconds_left(999) == 999
    assert env.run(_activity_cancelled) is False
    cancelled = ActivityEnvironment()
    cancelled.cancel()
    assert cancelled.run(_activity_cancelled) is True
    assert _activity_cancelled() is False


def test_sweep_budget_ignores_a_pinned_evaluation_clock(monkeypatch):
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta

    from temporalio.testing import ActivityEnvironment

    from tracer.services.feed_escalation import _activity_seconds_left

    env = ActivityEnvironment()
    env.info = replace(
        env.info,
        start_to_close_timeout=timedelta(seconds=120),
        started_time=datetime.now(UTC),
    )
    # A sweep evaluated at a later boundary still has its real time left.
    pinned = datetime.now(UTC) + timedelta(minutes=55)
    monkeypatch.setattr("django.utils.timezone.now", lambda: pinned)
    assert 110 <= env.run(_activity_seconds_left, 999) <= 120
