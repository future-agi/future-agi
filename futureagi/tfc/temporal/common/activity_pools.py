"""Thread pools per activity class on one worker process.

Every async activity runs its sync body through ``sync_to_async(...,
thread_sensitive=False)``, which uses the event loop's default executor. On one
shared, unsized executor a slow background class (the Error Feed sweeps, the
integration polls) takes every thread, and the eval control steps queue behind
it for minutes while their heartbeats, which beat from the loop, report them
healthy.

``install`` makes the loop's default executor route each call to the pool of
the activity that made it, so eval work runs on threads no other activity can
take. Background pools also have an admission cap: when the threads already
submitted to the pool (including ones whose activity timed out but whose
thread is still running) reach the cap, a new activity of that class fails at
once with a retryable ``ActivityPoolSaturated`` error, instead of holding a
Temporal slot in a queue. Activities not listed here keep using the default
pool, sized as before. Same routing mechanism as
``tfc.temporal.embedded._QueueRoutingExecutor``.

The default pool has no admission cap unless ``TEMPORAL_POOL_DEFAULT_CAP`` is
set. With it set, unlisted activities running at once are counted per task
queue (each queue's worker has its own activity slots), and one over the cap
fails with the same retryable error. An activity that the rejection would end
rather than delay is always admitted: a local activity, one with no retry
policy, one on its last attempt, or one whose policy makes that error
non-retryable.
"""

import asyncio
import concurrent.futures
import contextvars
import os
import threading
import time
from typing import NamedTuple, cast, overload

import structlog
from django.core.exceptions import ImproperlyConfigured
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import (
    ActivityInboundInterceptor,
    ExecuteActivityInput,
    Interceptor,
)

from tfc.utils.env import env_int

logger = structlog.get_logger(__name__)

SATURATED_ERROR_TYPE = "ActivityPoolSaturated"


class PoolSpec(NamedTuple):
    threads: int
    # None: never reject. Eval pools must never fail an activity.
    admission_cap: int | None


POOLS: dict[str, PoolSpec] = {
    "eval_control": PoolSpec(threads=8, admission_cap=None),
    # One reconcile per eval task at a time (a 3 h ClickHouse read at worst);
    # room for that many tasks reconciling on one worker at once.
    "eval_reconcile": PoolSpec(threads=8, admission_cap=None),
    # Twice one task's default ``max_concurrent`` (10), so two tasks draining
    # at full width on one worker do not wait for each other's threads.
    "eval_run": PoolSpec(threads=20, admission_cap=None),
    "eval_batch": PoolSpec(threads=2, admission_cap=None),
    # The scheduled sweep and the per-workspace policy-save wakes only.
    "feed_sweeps": PoolSpec(threads=3, admission_cap=6),
    # Per-issue wakes, one per published issue: a burst of them fails fast
    # here instead of using up the admission budget the sweep needs. The
    # sweep picks up any issue whose wake was rejected.
    "feed_wakes": PoolSpec(threads=2, admission_cap=4),
    # The 30 s alert drain (no retries, 120 s limit): one run plus one
    # orphaned thread of a timed-out run, each with its own thread.
    "feed_alerts": PoolSpec(threads=2, admission_cap=2),
    "integrations": PoolSpec(threads=2, admission_cap=4),
    # A blind test trial holds its thread for the whole episode (up to 35 min).
    # Sized to one org's test-trial cap (RL_TEST_EVALUATION_ORG_SANDBOXES). No
    # cap: the activity has no retry, so a rejection would strand the trial
    # until it is found lost. A trial queued here past its last start goes back
    # to pending by itself (rl_test_trials._last_start).
    "rl_test_trials": PoolSpec(threads=8, admission_cap=None),
    # The Topics read-ahead: pure-Python map, Explore and topic-page builds
    # for every project whose landing was read lately, about every 5 minutes
    # each. A dozen of them at once held the interpreter lock for most of
    # every second, and every other activity and workflow task on the worker
    # (an Ask run's control steps among them) slowed down in step. One runs
    # at a time and one more waits for it; any other is refused at once and
    # skipped (the warm has a single attempt and is read on request instead),
    # and the sweep starts it again on a later pass while it is still due.
    "topics_warm": PoolSpec(threads=1, admission_cap=2),
}

# Activity type name -> pool. Drop-in activities are named after their
# function; eval-task activities use @activity.defn without a name, so theirs
# is the function name too. Anything not listed runs on the default pool.
ACTIVITY_POOL: dict[str, str] = {
    "get_eval_task_state_activity": "eval_control",
    "claim_eval_batch_activity": "eval_control",
    "set_eval_task_status_activity": "eval_control",
    "finalize_eval_task_activity": "eval_control",
    "requeue_eval_entries_activity": "eval_control",
    "requeue_lost_eval_entry_activity": "eval_control",
    "reap_stale_running_activity": "eval_control",
    "fail_eval_entry_activity": "eval_control",
    "get_workflow_labels_activity": "eval_control",
    # Slow ClickHouse reads must not hold up state, claim and status writes.
    "reconcile_eval_task_activity": "eval_reconcile",
    # Timed-out evals keep their threads; keep them away from control steps.
    "run_eval_entry_activity": "eval_run",
    "run_evals_on_spans": "eval_batch",
    "process_in_line_evals": "eval_batch",
    "sweep_feed_escalations": "feed_sweeps",
    "evaluate_feed_issue": "feed_wakes",
    "drain_feed_alerts": "feed_alerts",
    "poll_active_integrations": "integrations",
    "check_integration_error_alerts": "integrations",
    # tasks_l: long trials must not take the threads every other activity on
    # the worker shares.
    "play_rl_test_trial": "rl_test_trials",
    "topics_warm_explore": "topics_warm",
}


class _Route:
    """One activity's claim on its pool: one unfinished call at a time.

    asgiref copies the activity's context into its thread, and ``async_to_sync``
    from that thread runs its coroutine on the worker loop with that context.
    An executor call made there while the activity's own call still holds a
    thread would queue behind it on the same small pool and, with every thread
    in that state, never start. Such a call, and any parallel call of the same
    activity, runs on the default threads instead, as it did before pools.
    """

    __slots__ = ("pool", "_busy", "_lock")

    def __init__(self, pool: "CountingPool"):
        self.pool = pool
        self._busy = False
        self._lock = threading.Lock()

    def claim(self) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            return True

    def release(self, _future=None) -> None:
        with self._lock:
            self._busy = False


# Route of the activity running in the current task. temporalio runs each
# activity in its own asyncio task, so the interceptor scopes it to one
# activity; asgiref submits from inside that task, so the executor sees it.
_current_route: contextvars.ContextVar["_Route | None"] = contextvars.ContextVar(
    "fi_activity_pool_route", default=None
)


class CountingPool(concurrent.futures.ThreadPoolExecutor):
    """Thread pool that counts submitted calls whose thread has not finished.

    A concurrent future finishes only when its thread returns, or when a still
    queued call is cancelled. Cancelling the asyncio side of a running call
    does neither, so an orphaned thread keeps counting until it really ends.

    It also keeps what the occupancy report needs, all under one lock and
    O(1) per call: calls running, calls still waiting for a thread (and since
    when), the longest wait for a thread since the last report, and since when
    every thread has been taken.
    """

    def __init__(
        self, name: str, spec: PoolSpec, *, thread_name_prefix: str | None = None
    ):
        super().__init__(
            max_workers=spec.threads,
            thread_name_prefix=thread_name_prefix or f"activity-{name}",
        )
        self.name = name
        # ``threads`` None (the stdlib default) is resolved to the real size.
        self.spec = PoolSpec(self._max_workers, spec.admission_cap)
        self.admitted = 0
        self.rejected_total = 0
        self._in_flight = 0
        self._running = 0
        self._count_lock = threading.Lock()
        self._next_call = 0
        # Call number -> when it was submitted, for calls not started yet.
        # Insertion order is submit order, and the pool is FIFO, so the first
        # value is the oldest wait.
        self._waiting_since: dict[int, float] = {}
        self._max_wait = 0.0
        self._full_since: float | None = None

    @property
    def in_flight(self) -> int:
        with self._count_lock:
            return self._in_flight

    def _release(self, call: int) -> None:
        with self._count_lock:
            # Still here only if a queued call was cancelled before it ran.
            self._waiting_since.pop(call, None)
            self._in_flight -= 1
            if self._in_flight < self.spec.threads:
                self._full_since = None

    def _run(self, call: int, fn, args, kwargs):
        with self._count_lock:
            submitted = self._waiting_since.pop(call, None)
            if submitted is not None:
                self._max_wait = max(self._max_wait, time.monotonic() - submitted)
            self._running += 1
        try:
            return fn(*args, **kwargs)
        finally:
            with self._count_lock:
                self._running -= 1

    def submit(self, fn, /, *args, **kwargs):
        with self._count_lock:
            call = self._next_call
            self._next_call += 1
            self._waiting_since[call] = time.monotonic()
            self._in_flight += 1
            if self._in_flight >= self.spec.threads and self._full_since is None:
                self._full_since = time.monotonic()
        try:
            future = super().submit(self._run, call, fn, args, kwargs)
        except BaseException:
            self._release(call)
            raise
        future.add_done_callback(lambda _future: self._release(call))
        return future

    def snapshot(self) -> dict:
        """Occupancy now; resets the longest wait for the next report."""
        now = time.monotonic()
        with self._count_lock:
            oldest = next(iter(self._waiting_since.values()), None)
            max_wait = max(self._max_wait, 0.0 if oldest is None else now - oldest)
            self._max_wait = 0.0
            full_for = 0.0 if self._full_since is None else now - self._full_since
            return {
                "pool": self.name,
                "threads": self.spec.threads,
                "in_flight": self._in_flight,
                "running": self._running,
                "queued": len(self._waiting_since),
                "admission_cap": self.spec.admission_cap,
                "admitted": self.admitted,
                "rejected_total": self.rejected_total,
                "max_wait_s": round(max_wait, 3),
                "full_for_s": round(full_for, 1),
            }


class RoutingExecutor(CountingPool):
    """Default executor of the worker loop.

    ``run_in_executor(None, ...)`` made inside a pooled activity runs on that
    activity's pool; anything else (unlisted activities, SDK internals,
    registration, a nested call of a pooled activity) runs on this executor's
    own threads, which are counted and reported as the ``default`` pool.
    ``admission_cap`` None (the default) never rejects an unlisted activity.
    """

    def __init__(
        self,
        pools: dict[str, CountingPool],
        max_workers: int | None,
        admission_cap: int | None = None,
    ):
        super().__init__(
            "default",
            # None keeps the stdlib default; CountingPool resolves it.
            PoolSpec(cast(int, max_workers), admission_cap),
            thread_name_prefix="asyncio",
        )
        self.pools = pools

    def submit(self, fn, /, *args, **kwargs):
        route = _current_route.get()
        if route is not None and route.claim():
            try:
                future = route.pool.submit(fn, *args, **kwargs)
            except BaseException:
                route.release()
                raise
            future.add_done_callback(route.release)
            return future
        return super().submit(fn, *args, **kwargs)

    def shutdown(self, wait=True, *, cancel_futures=False):
        for pool in self.pools.values():
            pool.shutdown(wait=wait, cancel_futures=cancel_futures)
        super().shutdown(wait=wait, cancel_futures=cancel_futures)


def _activity_type(_input: ExecuteActivityInput) -> str:
    # The activity context is set before the interceptor chain runs.
    return activity.info().activity_type


class _Admission(NamedTuple):
    task_queue: str
    attempt: int
    # None: the activity has no retry policy. 0: attempts are unlimited.
    max_attempts: int | None
    is_local: bool
    non_retryable_types: tuple[str, ...]


def _admission_info(_input: ExecuteActivityInput) -> _Admission:
    # Read only when the default pool has a cap.
    info = activity.info()
    policy = getattr(info, "retry_policy", None)
    return _Admission(
        task_queue=info.task_queue,
        attempt=info.attempt,
        max_attempts=None if policy is None else policy.maximum_attempts,
        is_local=bool(getattr(info, "is_local", False)),
        non_retryable_types=tuple(
            getattr(policy, "non_retryable_error_types", None) or ()
        ),
    )


def _must_admit(admission: _Admission) -> bool:
    """Whether a rejection would end this activity instead of delaying it."""
    if admission.is_local or admission.max_attempts is None:
        return True
    if 0 < admission.max_attempts <= admission.attempt:
        return True
    return SATURATED_ERROR_TYPE in admission.non_retryable_types


class PoolInbound(ActivityInboundInterceptor):
    def __init__(
        self,
        next: ActivityInboundInterceptor,
        pools: dict,
        interceptor: "PoolInterceptor | None" = None,
    ):
        super().__init__(next)
        self._pools = pools
        self._interceptor = interceptor

    async def execute_activity(self, input: ExecuteActivityInput):
        name = _activity_type(input)
        pool = self._pools.get(ACTIVITY_POOL.get(name, ""))
        if pool is None:
            return await self._execute_unlisted(name, input)
        cap = pool.spec.admission_cap
        # ``admitted`` covers activities admitted but not yet submitted;
        # ``in_flight`` covers threads that outlive a timed-out activity.
        if cap is not None and max(pool.admitted, pool.in_flight) >= cap:
            pool.rejected_total += 1
            logger.warning(
                "activity_pool_rejected",
                pool=pool.name,
                activity_type=name,
                in_flight=pool.in_flight,
                admission_cap=cap,
                rejected_total=pool.rejected_total,
            )
            raise ApplicationError(
                f"activity pool {pool.name} saturated", type=SATURATED_ERROR_TYPE
            )
        pool.admitted += 1
        token = _current_route.set(_Route(pool))
        try:
            return await super().execute_activity(input)
        finally:
            _current_route.reset(token)
            pool.admitted -= 1

    async def _execute_unlisted(self, name: str, input: ExecuteActivityInput):
        """An unlisted activity runs on the default pool, as before; with a
        default cap it is also admitted per task queue."""
        interceptor = self._interceptor
        default = None if interceptor is None else interceptor.default
        cap = None if default is None else default.spec.admission_cap
        if interceptor is None or default is None or cap is None:
            return await super().execute_activity(input)
        admission = _admission_info(input)
        queue = admission.task_queue
        counts = interceptor.default_admitted
        if counts.get(queue, 0) >= cap and not _must_admit(admission):
            default.rejected_total += 1
            logger.warning(
                "activity_pool_rejected",
                pool=default.name,
                task_queue=queue,
                activity_type=name,
                admission_cap=cap,
                rejected_total=default.rejected_total,
            )
            raise ApplicationError(
                f"activity pool {default.name} saturated", type=SATURATED_ERROR_TYPE
            )
        # Only the worker loop changes these counts, as with ``pool.admitted``.
        counts[queue] = counts.get(queue, 0) + 1
        default.admitted += 1
        try:
            return await super().execute_activity(input)
        finally:
            default.admitted -= 1
            counts[queue] -= 1
            if not counts[queue]:
                del counts[queue]


class PoolInterceptor(Interceptor):
    def __init__(
        self, pools: dict[str, CountingPool], default: CountingPool | None = None
    ):
        self.pools = pools
        self.default = default
        # Unlisted activities running under the default pool's cap, per task
        # queue. One interceptor serves every queue's worker, and each worker
        # has its own activity slots. temporalio builds a new inbound chain
        # for every activity, so the counts live here.
        self.default_admitted: dict[str, int] = {}
        # The running occupancy reporter, held so it is not collected.
        self.reporter: asyncio.Task | None = None

    def intercept_activity(self, next):
        return PoolInbound(next, self.pools, self)

    def report(self, saturated_after: float) -> list[dict]:
        """Log one ``activity_pool_occupancy`` line per pool, the default
        included, and a WARNING for each pool whose threads have all been
        taken for longer than ``saturated_after`` seconds while work is
        waiting for them. A pool that is merely at its designed capacity,
        with nothing waiting, is reported but not warned about."""
        pools = [*self.pools.values(), *([self.default] if self.default else [])]
        snapshots = [pool.snapshot() for pool in pools]
        for snapshot in snapshots:
            logger.info("activity_pool_occupancy", **snapshot)
            waiting = (
                snapshot["queued"] > 0
                or snapshot["max_wait_s"] > SATURATED_WAIT_WARN_SECONDS
            )
            if snapshot["full_for_s"] > saturated_after and waiting:
                logger.warning(
                    "activity_pool_saturated",
                    saturated_after_s=saturated_after,
                    **snapshot,
                )
        return snapshots


REPORT_SECONDS_SETTING = "TEMPORAL_ACTIVITY_POOL_REPORT_SECONDS"
SATURATED_SECONDS_SETTING = "TEMPORAL_ACTIVITY_POOL_SATURATED_WARN_SECONDS"
DEFAULT_REPORT_SECONDS = 30
DEFAULT_SATURATED_SECONDS = 60
# A full pool is warned about only if some call waited longer than this for a
# thread since the last report, or calls are waiting now.
SATURATED_WAIT_WARN_SECONDS = 1.0


async def _report_forever(
    interceptor: PoolInterceptor, every: float, saturated_after: float
) -> None:
    # A standalone task, not part of the worker's TaskGroup: it must neither
    # hold up shutdown nor take the workers down if a report fails.
    while True:
        await asyncio.sleep(every)
        try:
            interceptor.report(saturated_after)
        except Exception:
            logger.exception("activity_pool_report_failed")


# A thread count or cap outside this range is a typo, not a size.
MAX_POOL_SETTING = 256


@overload
def _env_count(
    env, name: str, default: int, *, maximum: int = MAX_POOL_SETTING
) -> int: ...


@overload
def _env_count(
    env, name: str, default: None, *, maximum: int = MAX_POOL_SETTING
) -> int | None: ...


def _env_count(
    env, name: str, default: int | None, *, maximum: int = MAX_POOL_SETTING
) -> int | None:
    """``name`` as a whole number from 1 to ``maximum``; unset or
    blank gives ``default``. Anything else (not a whole number, out of range)
    is logged and also gives ``default``: a bad override must never stop the
    worker from starting."""
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return env_int(name, 1, env=env, minimum=1, maximum=maximum)
    except ImproperlyConfigured as exc:
        logger.error("activity_pools_setting_invalid", setting=name, reason=str(exc))
        return default


def load_specs(env=None) -> dict[str, PoolSpec]:
    """``POOLS`` with ``TEMPORAL_POOL_<NAME>_THREADS`` / ``_CAP`` overrides.

    A malformed or out-of-range value is logged and that setting keeps its
    default. A cap can only be overridden on a pool that has one: the eval
    pools never reject.
    """
    env = os.environ if env is None else env
    specs = {}
    for name, spec in POOLS.items():
        prefix = f"TEMPORAL_POOL_{name.upper()}"
        threads = _env_count(env, f"{prefix}_THREADS", spec.threads)
        cap = spec.admission_cap
        if cap is not None:
            cap = _env_count(env, f"{prefix}_CAP", cap)
        specs[name] = PoolSpec(threads=threads, admission_cap=cap)
    return specs


def default_threads(env=None) -> int | None:
    """None keeps the stdlib default, ``min(32, cpu_count + 4)``, as today;
    so does a ``TEMPORAL_DEFAULT_ACTIVITY_THREADS`` that cannot be read."""
    env = os.environ if env is None else env
    return _env_count(env, "TEMPORAL_DEFAULT_ACTIVITY_THREADS", None)


DEFAULT_CAP_SETTING = "TEMPORAL_POOL_DEFAULT_CAP"


def default_cap(env=None) -> int | None:
    """Unlisted activities admitted at once per task queue. None, the
    default, never rejects one; so does a value that cannot be read. Set it
    below the worker's activity slot limit."""
    env = os.environ if env is None else env
    return _env_count(env, DEFAULT_CAP_SETTING, None)


ENABLED_SETTING = "TEMPORAL_ACTIVITY_POOLS_ENABLED"
_OFF = frozenset({"0", "false", "no", "off"})
_ON = frozenset({"1", "true", "yes", "on"})


def pools_enabled(env=None) -> bool:
    """The runtime kill switch. Unset or blank means on; a value that is
    neither on nor off is logged and keeps the default, on."""
    env = os.environ if env is None else env
    raw = (env.get(ENABLED_SETTING) or "").strip().lower()
    if not raw or raw in _ON:
        return True
    if raw in _OFF:
        return False
    logger.error("activity_pools_setting_invalid", setting=ENABLED_SETTING)
    return True


def install_from_env(loop, env=None) -> "PoolInterceptor | None":
    """What the worker calls. With the switch off this returns None and never
    touches ``loop``: no routing executor and no interceptor, so every
    activity runs on the loop's stock default executor exactly as before.

    It never raises: bad sizes fall back to defaults in ``load_specs``, and
    any other failure to set up is logged and leaves the pools off."""
    env = os.environ if env is None else env
    if not pools_enabled(env):
        logger.warning("activity_pools_disabled", setting=ENABLED_SETTING)
        return None
    try:
        interceptor = install(
            loop,
            specs=load_specs(env),
            default_max_workers=default_threads(env),
            default_cap=default_cap(env),
        )
    except Exception:
        logger.exception("activity_pools_install_failed")
        return None
    try:
        every = _env_count(
            env, REPORT_SECONDS_SETTING, DEFAULT_REPORT_SECONDS, maximum=3600
        )
        after = _env_count(
            env, SATURATED_SECONDS_SETTING, DEFAULT_SATURATED_SECONDS, maximum=86400
        )
        interceptor.reporter = loop.create_task(
            _report_forever(interceptor, every, after), name="activity-pool-report"
        )
    except Exception:
        # The pools work without their report.
        logger.exception("activity_pool_report_unavailable")
    return interceptor


def install(
    loop,
    *,
    specs: dict[str, PoolSpec] | None = None,
    default_max_workers: int | None = None,
    default_cap: int | None = None,
) -> PoolInterceptor:
    """Give ``loop`` the routing default executor; return the interceptor.

    ``default_cap`` None leaves unlisted activities uncapped; only
    ``install_from_env`` reads it from the environment."""
    specs = load_specs() if specs is None else specs
    if default_max_workers is None:
        default_max_workers = default_threads()
    pools = {name: CountingPool(name, spec) for name, spec in specs.items()}
    executor = RoutingExecutor(pools, default_max_workers, default_cap)
    interceptor = PoolInterceptor(pools, default=executor)
    # Last, so a failure above leaves the stock executor in place.
    loop.set_default_executor(executor)
    logger.info(
        "activity_pools_installed",
        default_threads=default_max_workers,
        default_cap=default_cap,
        pools={name: spec._asdict() for name, spec in specs.items()},
    )
    return interceptor
