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
"""

import concurrent.futures
import contextvars
import os
import threading
from typing import NamedTuple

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
    "eval_reconcile": PoolSpec(threads=4, admission_cap=None),
    "eval_run": PoolSpec(threads=8, admission_cap=None),
    "eval_batch": PoolSpec(threads=2, admission_cap=None),
    "feed_sweeps": PoolSpec(threads=3, admission_cap=6),
    "integrations": PoolSpec(threads=2, admission_cap=4),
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
    "evaluate_feed_issue": "feed_sweeps",
    "drain_feed_alerts": "feed_sweeps",
    "poll_active_integrations": "integrations",
    "check_integration_error_alerts": "integrations",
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
    """

    def __init__(self, name: str, spec: PoolSpec):
        super().__init__(
            max_workers=spec.threads, thread_name_prefix=f"activity-{name}"
        )
        self.name = name
        self.spec = spec
        self.admitted = 0
        self.rejected_total = 0
        self._in_flight = 0
        self._count_lock = threading.Lock()

    @property
    def in_flight(self) -> int:
        with self._count_lock:
            return self._in_flight

    def _release(self, _future) -> None:
        with self._count_lock:
            self._in_flight -= 1

    def submit(self, fn, /, *args, **kwargs):
        with self._count_lock:
            self._in_flight += 1
        try:
            future = super().submit(fn, *args, **kwargs)
        except BaseException:
            self._release(None)
            raise
        future.add_done_callback(self._release)
        return future


class RoutingExecutor(concurrent.futures.ThreadPoolExecutor):
    """Default executor of the worker loop.

    ``run_in_executor(None, ...)`` made inside a pooled activity runs on that
    activity's pool; anything else (unlisted activities, SDK internals,
    registration, a nested call of a pooled activity) runs on this executor's
    own threads.
    """

    def __init__(self, pools: dict[str, CountingPool], max_workers: int | None):
        super().__init__(max_workers=max_workers, thread_name_prefix="asyncio")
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


class PoolInbound(ActivityInboundInterceptor):
    def __init__(self, next: ActivityInboundInterceptor, pools: dict):
        super().__init__(next)
        self._pools = pools

    async def execute_activity(self, input: ExecuteActivityInput):
        name = _activity_type(input)
        pool = self._pools.get(ACTIVITY_POOL.get(name, ""))
        if pool is None:
            return await super().execute_activity(input)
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


class PoolInterceptor(Interceptor):
    def __init__(self, pools: dict[str, CountingPool]):
        self.pools = pools

    def intercept_activity(self, next):
        return PoolInbound(next, self.pools)


# A thread count or cap outside this range is a typo, not a size.
MAX_POOL_SETTING = 256


def _env_count(env, name: str, default: int | None) -> int | None:
    """``name`` as a whole number from 1 to ``MAX_POOL_SETTING``; unset or
    blank gives ``default``. Anything else (not a whole number, out of range)
    is logged and also gives ``default``: a bad override must never stop the
    worker from starting."""
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return env_int(name, 1, env=env, minimum=1, maximum=MAX_POOL_SETTING)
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
        return install(
            loop, specs=load_specs(env), default_max_workers=default_threads(env)
        )
    except Exception:
        logger.exception("activity_pools_install_failed")
        return None


def install(
    loop,
    *,
    specs: dict[str, PoolSpec] | None = None,
    default_max_workers: int | None = None,
) -> PoolInterceptor:
    """Give ``loop`` the routing default executor; return the interceptor."""
    specs = load_specs() if specs is None else specs
    if default_max_workers is None:
        default_max_workers = default_threads()
    pools = {name: CountingPool(name, spec) for name, spec in specs.items()}
    executor = RoutingExecutor(pools, default_max_workers)
    interceptor = PoolInterceptor(pools)
    # Last, so a failure above leaves the stock executor in place.
    loop.set_default_executor(executor)
    logger.info(
        "activity_pools_installed",
        default_threads=default_max_workers,
        pools={name: spec._asdict() for name, spec in specs.items()},
    )
    return interceptor
