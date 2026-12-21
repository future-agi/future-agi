"""Eval activities get threads no background activity can take."""

import asyncio
import dataclasses
import threading
import time
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from tfc.temporal.common import activity_pools as ap
from tfc.temporal.common.activity_pools import PoolSpec

pytestmark = pytest.mark.unit

# Kept before the autouse fixtures below replace them.
_real_activity_type = ap._activity_type
_real_admission_info = ap._admission_info


def _admission(queue="q", attempt=1, max_attempts=0, is_local=False, non_retryable=()):
    return ap._Admission(
        task_queue=queue,
        attempt=attempt,
        max_attempts=max_attempts,
        is_local=is_local,
        non_retryable_types=tuple(non_retryable),
    )


@pytest.fixture(autouse=True)
def activity_type_from_input(monkeypatch):
    # Outside a worker there is no activity context; name the call directly.
    monkeypatch.setattr(ap, "_activity_type", lambda input: input.name)
    monkeypatch.setattr(
        ap,
        "_admission_info",
        lambda input: getattr(input, "admission", None) or _admission(),
    )


class _Next:
    """Innermost inbound: runs the call on the loop's default executor, as
    ``sync_to_async(thread_sensitive=False)`` does inside an activity."""

    async def execute_activity(self, input):
        return await asyncio.get_running_loop().run_in_executor(None, input.work)


class _AsgirefNext:
    """Innermost inbound that runs the call as the drop-in wrapper does."""

    async def execute_activity(self, input):
        return await sync_to_async(input.work, thread_sensitive=False)()


def _call(name, work, admission=None):
    return SimpleNamespace(name=name, work=work, admission=admission)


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
            inbound.execute_activity(_call("sweep_feed_escalations", release.wait))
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


def test_every_pooled_name_is_a_registered_activity():
    from temporalio import activity

    from tfc.temporal.common import registry

    # Some activities (the Topics drain's among them) are registered with
    # their workflows, as the worker does before it asks for activities.
    for queue in ("tasks_s", "tasks_l"):
        registry.get_workflows_for_queue(queue)
    registered = {
        activity._Definition.must_from_callable(fn).name
        for queue in ("tasks_s", "tasks_l")
        for fn in registry.get_activities_for_queue(queue)
    }
    # A rename must fail here rather than silently leave its pool.
    assert sorted(set(ap.ACTIVITY_POOL) - registered) == []
    assert set(ap.ACTIVITY_POOL.values()) <= set(ap.POOLS)


def test_pool_sizes_follow_env_and_eval_pools_never_get_a_cap():
    specs = ap.load_specs(
        {
            "TEMPORAL_POOL_FEED_SWEEPS_THREADS": "5",
            "TEMPORAL_POOL_INTEGRATIONS_CAP": " 3 ",
            "TEMPORAL_POOL_EVAL_RUN_CAP": "3",
        }
    )
    assert specs["feed_sweeps"] == PoolSpec(
        threads=5, admission_cap=ap.POOLS["feed_sweeps"].admission_cap
    )
    assert specs["integrations"].admission_cap == 3
    assert specs["eval_run"] == ap.POOLS["eval_run"]
    assert specs["eval_control"] == ap.POOLS["eval_control"]
    assert ap.default_threads({}) is None
    assert ap.default_threads({"TEMPORAL_DEFAULT_ACTIVITY_THREADS": "16"}) == 16


@pytest.mark.parametrize("bad", ["abc", "0", "-2", "1.5", "true", "100000"])
def test_a_malformed_size_is_logged_and_its_default_kept(bad):
    from structlog.testing import capture_logs

    env = {
        "TEMPORAL_POOL_FEED_SWEEPS_THREADS": bad,
        "TEMPORAL_POOL_FEED_SWEEPS_CAP": bad,
        "TEMPORAL_POOL_EVAL_RUN_THREADS": bad,
        "TEMPORAL_DEFAULT_ACTIVITY_THREADS": bad,
    }
    with capture_logs() as records:
        specs = ap.load_specs(env)
        default = ap.default_threads(env)

    assert specs == dict(ap.POOLS)
    assert default is None
    assert sorted(
        r["setting"] for r in records if r["event"] == "activity_pools_setting_invalid"
    ) == sorted(env)


def test_a_worker_with_malformed_sizes_still_gets_its_pools():
    loop = _SpyLoop()
    interceptor = ap.install_from_env(
        loop,
        env={
            "TEMPORAL_POOL_EVAL_RUN_THREADS": "twenty",
            "TEMPORAL_DEFAULT_ACTIVITY_THREADS": "-1",
        },
    )
    try:
        assert interceptor is not None
        assert interceptor.pools["eval_run"].spec == ap.POOLS["eval_run"]
        assert len(loop.installed) == 1
    finally:
        loop.installed[0].shutdown(wait=False)


def test_a_failed_set_up_leaves_the_stock_executor_and_no_interceptor(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("cannot build pools")

    monkeypatch.setattr(ap, "RoutingExecutor", broken)
    loop = _SpyLoop()

    assert ap.install_from_env(loop, env={}) is None
    assert loop.installed == []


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


def test_a_pool_reports_running_queued_and_the_longest_wait():
    release = threading.Event()
    pool = ap.CountingPool("eval_run", PoolSpec(threads=1, admission_cap=None))
    try:
        first = pool.submit(release.wait)
        second = pool.submit(lambda: "done")
        time.sleep(0.05)
        busy = pool.snapshot()
        release.set()
        assert second.result(timeout=5) == "done"
        first.result(timeout=5)
    finally:
        release.set()
        pool.shutdown(wait=True)
    # After the join: a done callback can still be running when result()
    # returns.
    idle = pool.snapshot()

    assert busy["in_flight"] == 2
    assert busy["running"] == 1
    assert busy["queued"] == 1
    assert busy["threads"] == 1
    # The queued call has waited about 50 ms so far, and the pool is full.
    assert busy["max_wait_s"] >= 0.04
    assert busy["full_for_s"] >= 0
    assert pool._full_since is None
    assert idle["in_flight"] == idle["running"] == idle["queued"] == 0
    assert idle["full_for_s"] == 0


def test_a_cancelled_queued_call_stops_counting_as_waiting():
    release = threading.Event()
    pool = ap.CountingPool("feed_sweeps", PoolSpec(threads=1, admission_cap=2))
    try:
        first = pool.submit(release.wait)
        queued = pool.submit(lambda: None)
        assert queued.cancel()
        snapshot = pool.snapshot()
    finally:
        release.set()
        first.result(timeout=5)
        pool.shutdown(wait=True)

    assert snapshot["in_flight"] == 1
    assert snapshot["queued"] == 0


def test_every_pool_is_reported_and_a_long_full_one_warned_about():
    from structlog.testing import capture_logs

    release = threading.Event()
    eval_run = ap.CountingPool("eval_run", PoolSpec(threads=1, admission_cap=None))
    default = ap.CountingPool("default", PoolSpec(threads=2, admission_cap=None))
    interceptor = ap.PoolInterceptor({"eval_run": eval_run}, default=default)
    try:
        blocked = eval_run.submit(release.wait)
        # A second call waits for the only thread.
        waiting = eval_run.submit(lambda: None)
        # Full for two minutes, as if the threads had been taken that long.
        eval_run._full_since = time.monotonic() - 120
        with capture_logs() as records:
            snapshots = interceptor.report(saturated_after=60)
    finally:
        release.set()
        blocked.result(timeout=5)
        waiting.result(timeout=5)
        eval_run.shutdown(wait=True)
        default.shutdown(wait=True)

    assert [s["pool"] for s in snapshots] == ["eval_run", "default"]
    occupancy = [r for r in records if r["event"] == "activity_pool_occupancy"]
    assert [r["pool"] for r in occupancy] == ["eval_run", "default"]
    saturated = [r for r in records if r["event"] == "activity_pool_saturated"]
    assert [(r["pool"], r["log_level"]) for r in saturated] == [("eval_run", "warning")]
    assert saturated[0]["threads"] == 1
    assert saturated[0]["queued"] == 1


def test_the_worker_gets_a_standalone_reporter_that_survives_a_failed_report():
    from structlog.testing import capture_logs

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install_from_env(loop, env={})
        interceptor.reporter.cancel()
        reports = []

        def failing_report(saturated_after):
            reports.append(saturated_after)
            raise RuntimeError("report failed")

        interceptor.report = failing_report
        task = asyncio.ensure_future(ap._report_forever(interceptor, 0.01, 60))
        assert await _until(lambda: len(reports) >= 3)
        alive = not task.done()
        task.cancel()
        return alive, isinstance(interceptor.reporter, asyncio.Task)

    with capture_logs() as records:
        alive, has_reporter = asyncio.run(run())
    assert alive
    assert has_reporter
    assert "activity_pool_report_failed" in [r["event"] for r in records]


def test_eval_pools_fit_the_default_task_width():
    from tfc.temporal.eval_tasks.types import (
        ContinuousDrainState,
        EvalTaskWorkflowInput,
    )

    widest = max(
        ContinuousDrainState.max_concurrent, EvalTaskWorkflowInput.max_concurrent
    )
    # Two tasks draining at their default width never queue for eval threads.
    assert ap.POOLS["eval_run"].threads >= 2 * widest
    assert ap.POOLS["eval_reconcile"].threads == 8
    assert ap.POOLS["eval_run"].admission_cap is None
    assert ap.POOLS["eval_reconcile"].admission_cap is None


def test_feed_alerts_and_issue_wakes_do_not_share_the_sweep_pool():
    assert ap.ACTIVITY_POOL["drain_feed_alerts"] == "feed_alerts"
    assert ap.ACTIVITY_POOL["evaluate_feed_issue"] == "feed_wakes"
    in_sweep_pool = [
        name for name, pool in ap.ACTIVITY_POOL.items() if pool == "feed_sweeps"
    ]
    assert in_sweep_pool == ["sweep_feed_escalations"]
    assert ap.POOLS["feed_alerts"].threads >= 1
    assert ap.POOLS["feed_alerts"].admission_cap <= 4


def test_a_burst_of_issue_wakes_leaves_the_sweep_its_admission():
    release = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=2)
        wakes = interceptor.pools["feed_wakes"]
        inbound = interceptor.intercept_activity(_Next())
        cap = ap.POOLS["feed_wakes"].admission_cap
        blocked = [
            asyncio.ensure_future(
                inbound.execute_activity(_call("evaluate_feed_issue", release.wait))
            )
            for _ in range(cap)
        ]
        try:
            assert await _until(lambda: wakes.admitted == cap)
            with pytest.raises(ApplicationError) as caught:
                await inbound.execute_activity(
                    _call("evaluate_feed_issue", lambda: None)
                )
            sweep = await asyncio.wait_for(
                inbound.execute_activity(_call("sweep_feed_escalations", _thread_name)),
                timeout=5,
            )
            drain = await asyncio.wait_for(
                inbound.execute_activity(_call("drain_feed_alerts", _thread_name)),
                timeout=5,
            )
            return caught.value, sweep, drain, interceptor.pools["feed_sweeps"]
        finally:
            release.set()
            await asyncio.gather(*blocked)

    try:
        error, sweep, drain, sweeps = asyncio.run(run())
    finally:
        release.set()
    assert error.type == ap.SATURATED_ERROR_TYPE
    assert sweep.startswith("activity-feed_sweeps")
    assert drain.startswith("activity-feed_alerts")
    assert sweeps.rejected_total == 0


def test_a_pool_full_at_capacity_with_nothing_waiting_is_not_warned_about():
    from structlog.testing import capture_logs

    release = threading.Event()
    eval_run = ap.CountingPool("eval_run", PoolSpec(threads=1, admission_cap=None))
    interceptor = ap.PoolInterceptor({"eval_run": eval_run})
    try:
        blocked = eval_run.submit(release.wait)
        eval_run._full_since = time.monotonic() - 120
        with capture_logs() as records:
            snapshots = interceptor.report(saturated_after=60)
    finally:
        release.set()
        blocked.result(timeout=5)
        eval_run.shutdown(wait=True)

    assert snapshots[0]["in_flight"] == snapshots[0]["threads"] == 1
    assert snapshots[0]["queued"] == 0
    assert [r["event"] for r in records] == ["activity_pool_occupancy"]


def test_without_a_default_cap_unlisted_activities_skip_admission(monkeypatch):
    def no_activity_info(_input):
        raise AssertionError("admission read without a default cap")

    monkeypatch.setattr(ap, "_admission_info", no_activity_info)

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=2)
        inbound = interceptor.intercept_activity(_Next())
        result = await inbound.execute_activity(_call("unlisted", lambda: "ok"))
        return result, interceptor.default.snapshot()

    result, snapshot = asyncio.run(run())
    assert result == "ok"
    assert snapshot["admission_cap"] is None
    assert snapshot["admitted"] == snapshot["rejected_total"] == 0


def test_unlisted_activities_over_the_default_cap_are_rejected_per_queue():
    from structlog.testing import capture_logs

    release = threading.Event()
    ran = []

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(
            loop, specs=dict(ap.POOLS), default_max_workers=4, default_cap=2
        )
        inbound = interceptor.intercept_activity(_Next())
        blocked = [
            asyncio.ensure_future(
                inbound.execute_activity(_call("unlisted", release.wait))
            )
            for _ in range(2)
        ]
        try:
            assert await _until(lambda: interceptor.default_admitted == {"q": 2})
            with pytest.raises(ApplicationError) as caught:
                await inbound.execute_activity(_call("unlisted", lambda: ran.append(1)))
            started = time.perf_counter()
            control = await asyncio.wait_for(
                inbound.execute_activity(
                    _call("get_eval_task_state_activity", lambda: "ok")
                ),
                timeout=5,
            )
            elapsed = time.perf_counter() - started
            other_queue = await asyncio.wait_for(
                inbound.execute_activity(
                    _call("unlisted", lambda: "other", _admission(queue="other"))
                ),
                timeout=5,
            )
            busy = interceptor.default.snapshot()
        finally:
            release.set()
            await asyncio.gather(*blocked)
        return SimpleNamespace(
            error=caught.value,
            control=control,
            elapsed=elapsed,
            other_queue=other_queue,
            busy=busy,
            counts=dict(interceptor.default_admitted),
            admitted=interceptor.default.admitted,
        )

    try:
        with capture_logs() as records:
            outcome = asyncio.run(run())
    finally:
        release.set()
    assert outcome.error.type == ap.SATURATED_ERROR_TYPE
    assert outcome.error.non_retryable is False
    assert ran == []
    # Eval control steps and other queues are not held back by the cap.
    assert outcome.control == "ok"
    assert outcome.elapsed < 1
    assert outcome.other_queue == "other"
    assert outcome.busy["admission_cap"] == 2
    assert outcome.busy["admitted"] == 2
    assert outcome.busy["rejected_total"] == 1
    assert outcome.counts == {}
    assert outcome.admitted == 0
    rejected = [
        (r["pool"], r["task_queue"], r["activity_type"])
        for r in records
        if r["event"] == "activity_pool_rejected"
    ]
    assert rejected == [("default", "q", "unlisted")]


@pytest.mark.parametrize(
    "admission",
    [
        _admission(attempt=3, max_attempts=3),
        _admission(is_local=True),
        _admission(max_attempts=None),
        _admission(non_retryable=[ap.SATURATED_ERROR_TYPE]),
    ],
    ids=["last-attempt", "local", "no-retry-policy", "saturation-not-retryable"],
)
def test_an_activity_a_rejection_would_end_is_admitted_over_the_cap(admission):
    release = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(
            loop, specs=dict(ap.POOLS), default_max_workers=2, default_cap=1
        )
        inbound = interceptor.intercept_activity(_Next())
        blocked = asyncio.ensure_future(
            inbound.execute_activity(_call("unlisted", release.wait))
        )
        try:
            assert await _until(lambda: interceptor.default_admitted == {"q": 1})
            result = await asyncio.wait_for(
                inbound.execute_activity(_call("unlisted", lambda: "ran", admission)),
                timeout=5,
            )
            after = dict(interceptor.default_admitted)
        finally:
            release.set()
            await blocked
        return result, after, interceptor.default.rejected_total

    try:
        result, after, rejected = asyncio.run(run())
    finally:
        release.set()
    assert result == "ran"
    assert after == {"q": 1}
    assert rejected == 0


def test_a_cancelled_unlisted_activity_gives_back_its_admission():
    release = threading.Event()
    running = threading.Event()

    def work():
        running.set()
        release.wait()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(
            loop, specs=dict(ap.POOLS), default_max_workers=2, default_cap=1
        )
        inbound = interceptor.intercept_activity(_Next())
        task = asyncio.ensure_future(inbound.execute_activity(_call("unlisted", work)))
        try:
            assert await _until(running.is_set)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            counts = dict(interceptor.default_admitted)
            admitted = interceptor.default.admitted
            # The cap counts slots, not threads: the orphaned thread does not
            # hold the next activity back.
            result = await asyncio.wait_for(
                inbound.execute_activity(_call("unlisted", lambda: "next")),
                timeout=5,
            )
        finally:
            release.set()
        return counts, admitted, result

    try:
        counts, admitted, result = asyncio.run(run())
    finally:
        release.set()
    assert counts == {}
    assert admitted == 0
    assert result == "next"


def test_the_default_cap_follows_env():
    assert ap.default_cap({}) is None
    assert ap.default_cap({ap.DEFAULT_CAP_SETTING: ""}) is None
    assert ap.default_cap({ap.DEFAULT_CAP_SETTING: " 3 "}) == 3


@pytest.mark.parametrize("bad", ["abc", "0", "-1"])
def test_a_malformed_default_cap_is_logged_and_leaves_no_cap(bad):
    from structlog.testing import capture_logs

    with capture_logs() as records:
        assert ap.default_cap({ap.DEFAULT_CAP_SETTING: bad}) is None
    assert [
        r["setting"] for r in records if r["event"] == "activity_pools_setting_invalid"
    ] == [ap.DEFAULT_CAP_SETTING]


@pytest.mark.parametrize(
    ("env", "cap"), [({}, None), ({"TEMPORAL_POOL_DEFAULT_CAP": "5"}, 5)]
)
def test_the_worker_default_pool_reports_its_cap(env, cap):
    loop = _SpyLoop()
    interceptor = ap.install_from_env(loop, env=env)
    try:
        assert interceptor is not None
        assert interceptor.default.snapshot()["admission_cap"] == cap
    finally:
        loop.installed[0].shutdown(wait=False)


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (
            SimpleNamespace(
                task_queue="tasks_s",
                attempt=2,
                is_local=False,
                retry_policy=SimpleNamespace(
                    maximum_attempts=3, non_retryable_error_types=["SomeError"]
                ),
            ),
            ap._Admission("tasks_s", 2, 3, False, ("SomeError",)),
        ),
        (
            SimpleNamespace(
                task_queue="tasks_s",
                attempt=1,
                is_local=True,
                retry_policy=SimpleNamespace(
                    maximum_attempts=0, non_retryable_error_types=None
                ),
            ),
            ap._Admission("tasks_s", 1, 0, True, ()),
        ),
        (
            SimpleNamespace(task_queue="tasks_s", attempt=1, retry_policy=None),
            ap._Admission("tasks_s", 1, None, False, ()),
        ),
    ],
    ids=["policy", "local-unlimited", "no-policy"],
)
def test_admission_is_read_from_the_activity_info(monkeypatch, info, expected):
    monkeypatch.setattr(ap, "activity", SimpleNamespace(info=lambda: info))
    assert _real_admission_info(None) == expected


def test_admission_reads_fields_the_real_activity_info_has():
    # dataclasses.replace raises TypeError on a field temporalio's Info lacks,
    # so this pins the field names to the installed temporalio.
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info,
        task_queue="tasks_s",
        attempt=2,
        retry_policy=RetryPolicy(maximum_attempts=3, non_retryable_error_types=["X"]),
    )
    assert env.info.is_local is False
    assert env.run(_real_admission_info, None) == ap._Admission(
        "tasks_s", 2, 3, False, ("X",)
    )


def test_blind_test_trials_hold_their_own_threads_and_leave_advance_running():
    """A test trial holds its thread for a whole episode. With an org's trials
    all running on one worker, and more queued, the advance and sweep steps
    on the default pool still start at once, and no trial is rejected."""
    release = threading.Event()
    trials = ap.POOLS["rl_test_trials"].threads

    async def run():
        loop = asyncio.get_running_loop()
        # Default pool as small as one org's trials: shared, they would fill it.
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=trials)
        pool = interceptor.pools["rl_test_trials"]
        inbound = interceptor.intercept_activity(_AsgirefNext())
        held = [
            asyncio.ensure_future(
                inbound.execute_activity(_call("play_rl_test_trial", release.wait))
            )
            for _ in range(trials + 2)
        ]
        try:
            assert await _until(lambda: pool.in_flight == trials + 2)
            started = time.perf_counter()
            result = await asyncio.wait_for(
                inbound.execute_activity(
                    _call("advance_rl_test_evaluations", _thread_name)
                ),
                timeout=5,
            )
            return result, time.perf_counter() - started, pool.rejected_total
        finally:
            release.set()
            await asyncio.gather(*held)

    try:
        thread, elapsed, rejected = asyncio.run(run())
    finally:
        release.set()
    assert thread.startswith("asyncio")
    assert elapsed < 1
    assert rejected == 0
    assert ap.ACTIVITY_POOL["play_rl_test_trial"] == "rl_test_trials"
    assert ap.POOLS["rl_test_trials"].admission_cap is None


def test_the_trial_pool_is_sized_to_one_orgs_test_trial_cap():
    from django.conf import settings

    assert (
        ap.POOLS["rl_test_trials"].threads == settings.RL_TEST_EVALUATION_ORG_SANDBOXES
    )


def test_one_topics_warm_runs_at_a_time_and_the_eval_steps_never_wait_for_it():
    """A dozen projects come due for their read-ahead together. One warm
    runs, one waits for it, the rest are refused without running, and an Ask
    run's control and answer steps start at once meanwhile."""
    release = threading.Event()
    ran = []

    def hold():
        ran.append(_thread_name())
        release.wait()

    async def run():
        loop = asyncio.get_running_loop()
        interceptor = ap.install(loop, specs=dict(ap.POOLS), default_max_workers=4)
        pool = interceptor.pools["topics_warm"]
        inbound = interceptor.intercept_activity(_AsgirefNext())
        held = [
            asyncio.ensure_future(
                inbound.execute_activity(_call("topics_warm_explore", hold))
            )
            for _ in range(2)
        ]
        try:
            assert await _until(lambda: pool.admitted == 2 and len(ran) == 1)
            refused = []
            for _ in range(10):
                with pytest.raises(ApplicationError) as caught:
                    await inbound.execute_activity(
                        _call("topics_warm_explore", lambda: ran.append("late"))
                    )
                refused.append(caught.value.type)
            started = time.perf_counter()
            control = await asyncio.wait_for(
                inbound.execute_activity(
                    _call("claim_eval_batch_activity", _thread_name)
                ),
                timeout=5,
            )
            answer = await asyncio.wait_for(
                inbound.execute_activity(
                    _call("run_eval_entry_activity", _thread_name)
                ),
                timeout=5,
            )
            elapsed = time.perf_counter() - started
            running, queued = pool.snapshot()["running"], pool.snapshot()["queued"]
            return refused, control, answer, elapsed, running, queued, pool
        finally:
            release.set()
            await asyncio.gather(*held)

    try:
        refused, control, answer, elapsed, running, queued, pool = asyncio.run(run())
    finally:
        release.set()
    assert refused == [ap.SATURATED_ERROR_TYPE] * 10
    assert pool.rejected_total == 10
    assert (running, queued) == (1, 1)
    # Both held warms ran, one after the other, on the warm pool's one thread;
    # no refused warm ever ran.
    assert len(ran) == 2 and "late" not in ran
    assert all(name.startswith("activity-topics_warm") for name in ran)
    assert control.startswith("activity-eval_control")
    assert answer.startswith("activity-eval_run")
    assert elapsed < 1
    assert ap.ACTIVITY_POOL["topics_warm_explore"] == "topics_warm"
    assert ap.POOLS["topics_warm"] == PoolSpec(threads=1, admission_cap=2)


def test_the_topics_warm_pool_size_and_cap_follow_env():
    specs = ap.load_specs(
        {
            "TEMPORAL_POOL_TOPICS_WARM_THREADS": "2",
            "TEMPORAL_POOL_TOPICS_WARM_CAP": "3",
        }
    )
    assert specs["topics_warm"] == PoolSpec(threads=2, admission_cap=3)
