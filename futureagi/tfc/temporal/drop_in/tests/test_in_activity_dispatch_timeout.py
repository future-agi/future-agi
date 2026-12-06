"""A .delay() made inside an activity cannot wait for ever to start its
workflow; callers outside an activity keep their behaviour."""

import asyncio
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
from temporalio.testing import ActivityEnvironment

from tfc.temporal.drop_in.decorator import temporal_activity

pytestmark = pytest.mark.unit

_START = "tfc.temporal.drop_in.runner.start_activity"


@pytest.fixture
def probe():
    @temporal_activity(queue="default")
    def dispatch_timeout_probe(value):
        return value

    return dispatch_timeout_probe


def _timeout_passed(call):
    with patch(_START, return_value="wf-1") as start:
        call()
    assert start.call_count == 1
    return start.call_args.kwargs["dispatch_timeout_seconds"]


def test_outside_an_activity_no_timeout_is_added(probe):
    assert _timeout_passed(lambda: probe.delay("x")) is None


def test_inside_an_activity_a_delay_gets_the_default_timeout(probe):
    env = ActivityEnvironment()
    assert _timeout_passed(lambda: env.run(probe.delay, "x")) == 60.0


@pytest.mark.parametrize("configured, expected", [(5, 5.0), (0, None)])
def test_the_in_activity_timeout_follows_settings(
    probe, settings, configured, expected
):
    settings.TEMPORAL_IN_ACTIVITY_DISPATCH_TIMEOUT_SECONDS = configured
    env = ActivityEnvironment()
    assert _timeout_passed(lambda: env.run(probe.delay, "x")) == expected


@pytest.mark.parametrize("given", [2.0, None])
def test_a_timeout_the_caller_gives_wins(probe, given):
    env = ActivityEnvironment()

    def call():
        env.run(
            lambda: probe.apply_async(args=("x",), dispatch_timeout_seconds=given)
        )

    assert _timeout_passed(call) == given


def test_start_activity_also_bounds_its_own_wait_for_the_bridge():
    from tfc.temporal.drop_in.runner import _BRIDGE_WAIT_GRACE_SECONDS, start_activity

    bridge = MagicMock(return_value="task-wf")
    with patch("tfc.temporal.common.client._run_async_in_sync_context", bridge):
        start_activity("bridge-wait-probe", dispatch_timeout_seconds=2)
        start_activity("bridge-wait-probe")

    bounded, unbounded = bridge.call_args_list
    assert bounded.kwargs == {"timeout": 2.0 + _BRIDGE_WAIT_GRACE_SECONDS}
    assert unbounded.kwargs == {}


def test_a_bounded_bridge_wait_raises_and_cancels_the_queued_work():
    from tfc.temporal.common.client import _run_async_in_sync_context

    cancelled = threading.Event()

    async def never_answers():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        _run_async_in_sync_context(never_answers, timeout=0.05)
    assert time.monotonic() - started < 2
    assert cancelled.wait(5)
