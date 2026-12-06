"""Eval activities get threads no background activity can take."""

import asyncio
import dataclasses
import threading
import time
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from tfc.temporal.common import activity_pools as ap
from tfc.temporal.common.activity_pools import PoolSpec

pytestmark = pytest.mark.unit

# Kept before the autouse fixture below replaces it.
_real_activity_type = ap._activity_type


@pytest.fixture(autouse=True)
def activity_type_from_input(monkeypatch):
    # Outside a worker there is no activity context; name the call directly.
    monkeypatch.setattr(ap, "_activity_type", lambda input: input.name)


class _Next:
    """Innermost inbound: runs the call on the loop's default executor, as
    ``sync_to_async(thread_sensitive=False)`` does inside an activity."""

    async def execute_activity(self, input):
        return await asyncio.get_running_loop().run_in_executor(None, input.work)


class _AsgirefNext:
    """Innermost inbound that runs the call as the drop-in wrapper does."""

    async def execute_activity(self, input):
        return await sync_to_async(input.work, thread_sensitive=False)()


def _call(name, work):
    return SimpleNamespace(name=name, work=work)


async def _until(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    return predicate()


def _thread_name():
    return threading.current_thread().name


def test_pooled_activities_run_on_their_pool_and_the_rest_on_the_default():
    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=2)
        inbound = interceptor.intercept_activity(_Next())
        pooled = await inbound.execute_activity(
            _call("get_eval_task_state_activity", _thread_name)
        )
        unlisted = await inbound.execute_activity(_call("unlisted", _thread_name))
        outside = await loop.run_in_executor(None, _thread_name)
        return pooled, unlisted, outside

    pooled, unlisted, outside = asyncio.run(run())
    assert pooled.startswith("activity-eval_control")
    assert unlisted.startswith("asyncio")
    assert outside.startswith("asyncio")


def test_eval_control_runs_while_feed_sweeps_and_the_default_pool_are_full():
    release = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=4)
        inbound = interceptor.intercept_activity(_Next())
        sweeps = ap.POOLS["feed_sweeps"].threads
        blocked = [
            asyncio.ensure_future(
                inbound.execute_activity(_call("sweep_feed_escalations", release.wait))
            )
            for _ in range(sweeps)
        ] + [
            asyncio.ensure_future(
                inbound.execute_activity(_call("unlisted", release.wait))
            )
            for _ in range(40)
        ]
        try:
            assert await _until(
                lambda: interceptor.pools["feed_sweeps"].in_flight == sweeps
            )
            started = time.perf_counter()
            result = await asyncio.wait_for(
                inbound.execute_activity(
                    _call("get_eval_task_state_activity", lambda: "ok")
                ),
                timeout=5,
            )
            return result, time.perf_counter() - started
        finally:
            release.set()
            await asyncio.gather(*blocked)

    try:
        result, elapsed = asyncio.run(run())
    finally:
        release.set()
    assert result == "ok"
    # On one shared pool this call would wait for a blocked thread.
    assert elapsed < 1


def test_a_saturated_background_pool_rejects_without_submitting():
    release = threading.Event()
    ran = []

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(
            loop,
            specs={"feed_sweeps": PoolSpec(threads=1, admission_cap=1)},
            default_max_workers=1,
        )
        pool = interceptor.pools["feed_sweeps"]
        inbound = interceptor.intercept_activity(_Next())
        first = asyncio.ensure_future(
            inbound.execute_activity(_call("drain_feed_alerts", release.wait))
        )
        try:
            assert await _until(lambda: pool.in_flight == 1)
            with pytest.raises(ApplicationError) as caught:
                await inbound.execute_activity(
                    _call("sweep_feed_escalations", lambda: ran.append(1))
                )
            return caught.value, pool.rejected_total, pool.in_flight
        finally:
            release.set()
            await first

    try:
        error, rejected, in_flight = asyncio.run(run())
    finally:
        release.set()
    assert error.type == ap.SATURATED_ERROR_TYPE
    assert error.non_retryable is False
    assert rejected == 1
    assert in_flight == 1
    assert ran == []


def test_a_cancelled_activity_keeps_counting_until_its_thread_ends():
    release = threading.Event()
    running = threading.Event()

    def work():
        running.set()
        release.wait()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(
            loop,
            specs={"feed_sweeps": PoolSpec(threads=1, admission_cap=1)},
            default_max_workers=1,
        )
        pool = interceptor.pools["feed_sweeps"]
        inbound = interceptor.intercept_activity(_Next())
        task = asyncio.ensure_future(
            inbound.execute_activity(_call("sweep_feed_escalations", work))
        )
        try:
            assert await _until(running.is_set)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert pool.admitted == 0
            # The orphaned thread still holds the pool.
            assert pool.in_flight == 1
            with pytest.raises(ApplicationError):
                await inbound.execute_activity(
                    _call("sweep_feed_escalations", lambda: None)
                )
        finally:
            release.set()
        return await _until(lambda: pool.in_flight == 0)

    try:
        drained = asyncio.run(run())
    finally:
        release.set()
    assert drained


def test_every_pooled_name_is_a_registered_tasks_s_activity():
    from temporalio import activity

    from tfc.temporal.common import registry

    registered = {
        activity._Definition.must_from_callable(fn).name
        for fn in registry.get_activities_for_queue("tasks_s")
    }
    # A rename must fail here rather than silently leave its pool.
    assert sorted(set(ap.ACTIVITY_POOL) - registered) == []
    assert set(ap.ACTIVITY_POOL.values()) <= set(ap.POOLS)


def test_pool_sizes_follow_env_and_never_drop_below_one():
    specs = ap.load_specs(
        {
            "TEMPORAL_POOL_FEED_SWEEPS_THREADS": "5",
            "TEMPORAL_POOL_INTEGRATIONS_CAP": "0",
            "TEMPORAL_POOL_EVAL_RUN_THREADS": "0",
            "TEMPORAL_POOL_EVAL_RUN_CAP": "3",
        }
    )
    assert specs["feed_sweeps"] == PoolSpec(threads=5, admission_cap=6)
    assert specs["integrations"].admission_cap == 1
    assert specs["eval_run"] == PoolSpec(threads=1, admission_cap=None)
    assert specs["eval_control"] == ap.POOLS["eval_control"]
    assert ap.default_threads({}) is None
    assert ap.default_threads({"TEMPORAL_DEFAULT_ACTIVITY_THREADS": "16"}) == 16


def test_sequential_calls_of_one_activity_all_run_on_its_pool():
    class _TwoCalls:
        async def execute_activity(self, input):
            loop = asyncio.get_running_loop()
            first = await loop.run_in_executor(None, _thread_name)
            second = await loop.run_in_executor(None, _thread_name)
            return first, second

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=2)
        inbound = interceptor.intercept_activity(_TwoCalls())
        return await inbound.execute_activity(
            _call("reconcile_eval_task_activity", None)
        )

    first, second = asyncio.run(run())
    # The route frees when a call ends, so a retry loop stays on its pool.
    assert first.startswith("activity-eval_reconcile")
    assert second.startswith("activity-eval_reconcile")


def test_the_pool_is_chosen_by_the_activity_type_temporalio_reports():
    env = ActivityEnvironment()
    env.info = dataclasses.replace(env.info, activity_type="drain_feed_alerts")
    assert env.run(_real_activity_type, None) == "drain_feed_alerts"


def test_a_nested_call_from_a_pooled_thread_does_not_wait_for_its_own_pool():
    def inner():
        return _thread_name()

    def outer():
        # async_to_sync from an asgiref thread runs on the worker loop with the
        # activity's context; its executor call must not queue behind outer.
        return async_to_sync(sync_to_async(inner, thread_sensitive=False))()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(
            loop,
            specs={"eval_batch": PoolSpec(threads=1, admission_cap=None)},
            default_max_workers=2,
        )
        inbound = interceptor.intercept_activity(_AsgirefNext())
        nested = await asyncio.wait_for(
            inbound.execute_activity(_call("run_evals_on_spans", outer)), timeout=5
        )
        # The route is free again: the next call of an activity uses its pool.
        pooled = await inbound.execute_activity(
            _call("run_evals_on_spans", _thread_name)
        )
        return nested, pooled

    nested, pooled = asyncio.run(run())
    assert nested.startswith("asyncio")
    assert pooled.startswith("activity-eval_batch")


class _SpyLoop:
    """Stands in for the worker loop: records any executor installed on it."""

    def __init__(self):
        self.installed = []

    def set_default_executor(self, executor):
        self.installed.append(executor)

    def create_task(self, coro, **_kwargs):
        coro.close()
        return None


@pytest.mark.parametrize("value", ["false", "0", "off", " No "])
def test_the_kill_switch_keeps_the_stock_executor_and_adds_no_interceptor(value):
    loop = _SpyLoop()

    assert ap.install_from_env(loop, env={ap.ENABLED_SETTING: value}) is None
    assert loop.installed == []


@pytest.mark.parametrize(
    "env", [{}, {ap.ENABLED_SETTING: ""}, {ap.ENABLED_SETTING: "true"}]
)
def test_pools_are_on_unless_switched_off(env):
    assert ap.pools_enabled(env) is True


def test_an_unreadable_kill_switch_is_logged_and_keeps_the_default():
    from structlog.testing import capture_logs

    with capture_logs() as records:
        assert ap.pools_enabled({ap.ENABLED_SETTING: "maybe"}) is True
    assert [r["event"] for r in records] == ["activity_pools_setting_invalid"]
