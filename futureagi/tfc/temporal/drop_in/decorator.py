"""
Drop-in replacement decorator for Celery tasks.

Usage:
    # Before (Celery)
    @celery_app.task(bind=True, time_limit=3600, queue="tasks_l")
    def my_task(self, arg1, arg2):
        ...

    # After (Temporal)
    @temporal_activity(time_limit=3600, queue="tasks_l")
    def my_task(arg1, arg2):
        ...
"""

import asyncio
import functools
import smtplib
from collections.abc import Callable
from typing import Any

from django.db import close_old_connections

# Global registry of activities
_ACTIVITY_REGISTRY: dict[str, dict[str, Any]] = {}

# Flag to track if temporalio activity decorator has been applied
_ACTIVITY_WRAPPERS: dict[str, Callable] = {}

# Used when a caller inside an activity gives no dispatch_timeout_seconds.
DEFAULT_IN_ACTIVITY_DISPATCH_TIMEOUT_SECONDS = 60


def _default_dispatch_timeout() -> float | None:
    """None outside an activity (web callers keep their behaviour). Inside
    one, a start that never answers would otherwise hold the activity's
    thread for ever, past the activity's own timeout. 0 or less: no limit."""
    from temporalio import activity

    if not activity.in_activity():
        return None
    from django.conf import settings

    seconds = getattr(
        settings,
        "TEMPORAL_IN_ACTIVITY_DISPATCH_TIMEOUT_SECONDS",
        DEFAULT_IN_ACTIVITY_DISPATCH_TIMEOUT_SECONDS,
    )
    return float(seconds) if seconds and seconds > 0 else None


class AsyncResult:
    """
    Celery-compatible AsyncResult class for Temporal workflows.
    Mimics Celery's AsyncResult so code using task.id continues to work.
    """

    def __init__(self, workflow_id: str):
        self._id = workflow_id

    @property
    def id(self) -> str:
        return self._id

    def __str__(self) -> str:
        return self._id

    def __repr__(self) -> str:
        return f"AsyncResult(id={self._id!r})"


def temporal_activity(
    time_limit: int = 3600,
    queue: str = "default",
    max_retries: int | None = None,
    retry_delay: int | None = None,
    rate_limit: str | None = None,
    name: str | None = None,
    schedule_to_start_timeout: int | None = None,
    workflow_run_timeout: int | None = None,
    workflow_execution_timeout: int | None = None,
    workflow_class: type | None = None,
):
    """
    Drop-in replacement decorator for @celery_app.task.

    Args:
        time_limit: Maximum execution time in seconds (maps to start_to_close_timeout)
        queue: Task queue name (maps to Temporal task queue)
        max_retries: Maximum retry attempts. None (default) means use the
            workflow-level DEFAULT_RETRY_POLICY. Set explicitly (e.g. 0) to
            override per-activity.
        retry_delay: Delay between retries in seconds. None (default) means
            use the workflow-level default. Only consulted when
            max_retries is set explicitly.
        rate_limit: Rate limit string (e.g., "100/s") - stored for reference
        name: Activity name (defaults to function name)
        workflow_class: Optional dedicated workflow instead of TaskRunnerWorkflow.
        schedule_to_start_timeout: Optional activity queue wait ceiling in seconds.
        workflow_run_timeout: Optional workflow-run ceiling in seconds. When set,
            it must exceed the activity queue wait plus activity execution ceiling.
        workflow_execution_timeout: Optional total workflow execution ceiling in
            seconds. When set, it must exceed ``workflow_run_timeout``.

    Example:
        @temporal_activity(time_limit=3600, queue="tasks_l")
        def process_data(data_id: str):
            # Your existing sync code
            ...
    """

    def decorator(func: Callable) -> Callable:
        activity_name = name or func.__name__

        # These overrides are intentionally opt-in so existing activities retain
        # the drop-in runner's historical 12h/13h/24h timeout contract.  A caller
        # that opts in cannot create a workflow run that expires before Temporal
        # has exhausted both the queue-wait and activity-execution budgets.
        effective_workflow_run_timeout = workflow_run_timeout or 13 * 60 * 60
        if schedule_to_start_timeout is not None or workflow_run_timeout is not None:
            effective_schedule_to_start = schedule_to_start_timeout or 12 * 60 * 60
            if (
                effective_workflow_run_timeout
                <= effective_schedule_to_start + time_limit
            ):
                raise ValueError(
                    "workflow_run_timeout must exceed "
                    "schedule_to_start_timeout + time_limit"
                )
        if (
            workflow_execution_timeout is not None
            and workflow_execution_timeout <= effective_workflow_run_timeout
        ):
            raise ValueError(
                "workflow_execution_timeout must exceed workflow_run_timeout"
            )

        # Store metadata for later use
        _ACTIVITY_REGISTRY[activity_name] = {
            "func": func,
            "workflow_class": workflow_class,
            "time_limit": time_limit,
            "queue": queue,
            "max_retries": max_retries,
            "retry_delay": retry_delay,
            "rate_limit": rate_limit,
            "schedule_to_start_timeout": schedule_to_start_timeout,
            "workflow_run_timeout": workflow_run_timeout,
            "workflow_execution_timeout": workflow_execution_timeout,
        }

        # Log registration for debugging (using structlog - safe for async)
        from tfc.logging.temporal import get_logger

        get_logger(__name__).debug(
            "temporal_activity_registered", activity_name=activity_name, queue=queue
        )

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            """Sync wrapper that handles DB connections."""
            close_old_connections()
            try:
                return func(*args, **kwargs)
            finally:
                close_old_connections()

        # Create a placeholder wrapper that will be converted to a real activity
        # when the worker starts (lazy initialization to avoid protobuf conflicts)
        @functools.wraps(func)
        def activity_placeholder(*args, **kwargs):
            """Placeholder that runs sync when called directly."""
            return sync_wrapper(*args, **kwargs)

        # Store references
        activity_placeholder._original_func = func
        activity_placeholder._sync_wrapper = sync_wrapper
        activity_placeholder._activity_name = activity_name
        activity_placeholder._metadata = _ACTIVITY_REGISTRY[activity_name]
        activity_placeholder._is_temporal_activity = True

        # Add helper methods to mimic Celery interface
        def apply_async(args=None, kwargs=None, queue=None, **options):
            """
            Mimic Celery's apply_async. Starts a Temporal workflow to run this activity.
            Returns an AsyncResult object with .id attribute for Celery compatibility.
            """
            from tfc.logging.temporal import get_logger

            log = get_logger(__name__)

            try:
                from tfc.temporal.drop_in.runner import start_activity

                target_queue = queue or _ACTIVITY_REGISTRY[activity_name]["queue"]
                log.info(
                    "apply_async_called",
                    activity_name=activity_name,
                    args_count=len(args) if args else 0,
                    queue=target_queue,
                )

                workflow_id = start_activity(
                    activity_name,
                    args=args or (),
                    kwargs=kwargs or {},
                    queue=target_queue,
                    task_id=options.get("task_id"),
                    id_conflict_policy=options.get("id_conflict_policy"),
                    start_delay=options.get("start_delay"),
                    dispatch_timeout_seconds=(
                        options["dispatch_timeout_seconds"]
                        if "dispatch_timeout_seconds" in options
                        else _default_dispatch_timeout()
                    ),
                )
                log.info(
                    "apply_async_completed",
                    activity_name=activity_name,
                    workflow_id=workflow_id,
                )
                # Wrap in AsyncResult for Celery compatibility (task.id works)
                return AsyncResult(workflow_id)
            except Exception as e:
                from tfc.temporal.drop_in.runner import is_workflow_already_started

                if is_workflow_already_started(e):
                    log.info(
                        "apply_async_already_started",
                        activity_name=activity_name,
                        task_id=options.get("task_id"),
                    )
                else:
                    log.exception(
                        "apply_async_failed", activity_name=activity_name, error=str(e)
                    )
                raise

        def delay(*args, **kwargs):
            """Mimic Celery's delay. Shortcut for apply_async."""
            return apply_async(args=args, kwargs=kwargs)

        # Attach methods to the wrapper
        activity_placeholder.apply_async = apply_async
        activity_placeholder.delay = delay
        activity_placeholder.name = activity_name

        # Also allow direct sync call (for testing or direct execution)
        activity_placeholder.run_sync = sync_wrapper

        return activity_placeholder

    return decorator


def _create_real_activity(activity_name: str, sync_wrapper: Callable) -> Callable:
    """
    Create the real temporalio activity wrapper.
    Called when worker starts to register activities.
    """
    from temporalio import activity

    from tfc.telemetry import otel_sync_to_async
    from tfc.temporal.common.evaluation_denials import terminal_evaluation_denial
    from tfc.temporal.common.heartbeat import Heartbeater
    from tfc.utils.email import sanitize_smtp_exception
    from tfc.utils.evaluation_denials import is_final_usage_refusal

    @activity.defn(name=activity_name)
    async def activity_wrapper(input_data: dict) -> Any:
        """Async activity wrapper with automatic heartbeating."""
        args = input_data.get("args", ())
        kwargs = input_data.get("kwargs", {})

        activity.logger.info(
            f"Activity '{activity_name}' starting: args_count={len(args)}, kwargs_keys={list(kwargs.keys())}"
        )

        try:
            # Use Heartbeater to automatically send periodic heartbeats
            # This prevents timeout for long-running sync activities
            async with Heartbeater(
                details=(activity_name, "processing")
            ) as heartbeater:
                # Use otel_sync_to_async to propagate OTel context to the sync thread.
                # This uses attach/detach (not copy_context) to avoid the
                # "Token was created in a different Context" error.
                # LLM spans will now appear as children of the activity span.
                result = await otel_sync_to_async(sync_wrapper, thread_sensitive=False)(
                    *args, **kwargs
                )
                heartbeater.details = (activity_name, "completed")

            activity.logger.info(f"Activity '{activity_name}' completed successfully")
            return {"result": result, "status": "completed"}

        except asyncio.CancelledError:
            # Timeout, worker shutdown or a cancel request lands here. It is not
            # an Exception, so without this branch the pass ends with no event
            # of ours. Nothing is awaited and no payload or message is logged.
            _log_activity_event(activity, activity_name, "temporal_activity_cancelled")
            raise
        except smtplib.SMTPException as e:
            sanitized_smtp_error = sanitize_smtp_exception(e)
            activity.logger.error(
                "Activity '%s' FAILED: %s",
                activity_name,
                sanitized_smtp_error,
                extra={
                    "tfc_failed_activity": activity_name,
                    "tfc_error_type": sanitized_smtp_error.smtp_error_type,
                },
            )
            _log_activity_event(
                activity,
                activity_name,
                "temporal_activity_failed",
                error_type=sanitized_smtp_error.smtp_error_type,
            )
        except Exception as e:
            refused = is_final_usage_refusal(e)
            # A refusal is an answer the user has seen, not a fault. Logged as an
            # error, every paused organization would open an incident.
            log = activity.logger.warning if refused else activity.logger.error
            # Preserve the local error reason. The Sentry projection reads only
            # the code-owned fields, not the message or adapter-supplied context.
            log(
                f"Activity '{activity_name}' FAILED: {str(e)}",
                extra={
                    "tfc_failed_activity": activity_name,
                    "tfc_error_type": type(e).__name__,
                },
            )
            _log_activity_event(
                activity,
                activity_name,
                "temporal_activity_failed",
                final=refused,
                error_type=type(e).__name__,
            )
            if refused:
                # A retry after the limit is lifted would run and bill work the
                # user saw refused.
                raise terminal_evaluation_denial(e) from e
            raise

        raise sanitized_smtp_error

    return activity_wrapper


def _max_attempts(activity_name: str) -> int:
    """Attempts Temporal allows, mirroring the workflow's retry policy."""
    from tfc.temporal.drop_in.workflow import DEFAULT_RETRY_POLICY

    max_retries = _ACTIVITY_REGISTRY.get(activity_name, {}).get("max_retries")
    if max_retries is None:
        return int(DEFAULT_RETRY_POLICY.maximum_attempts)
    return max(1, int(max_retries) + 1)


def _cancel_reason(activity_module) -> str:
    """Names of the cancellation flags the SDK reports; never raises."""
    try:
        details = activity_module.cancellation_details()
    except Exception:  # noqa: BLE001 - best-effort cancel reason lookup
        return "unknown"
    if details is None:
        return "unknown"
    names = (
        "timed_out",
        "worker_shutdown",
        "cancel_requested",
        "not_found",
        "paused",
        "reset",
    )
    return ",".join(n for n in names if getattr(details, n, False)) or "unknown"


def _log_activity_event(
    activity_module,
    activity_name: str,
    event: str,
    *,
    final: bool = False,
    **fields: Any,
) -> None:
    """One stable event per cancelled or failed pass.

    Carries the activity name, attempt, whether Temporal will retry it and, for
    a cancel, the reported reason. Never the arguments, result or message.
    """
    from tfc.logging.temporal import get_logger

    try:
        info = activity_module.info()
        attempt = info.attempt
        timeout = info.start_to_close_timeout
        extra = {
            "attempt": attempt,
            "final": final or attempt >= _max_attempts(activity_name),
            "start_to_close_seconds": (
                timeout.total_seconds() if timeout is not None else None
            ),
        }
        if event == "temporal_activity_cancelled":
            extra["reason"] = _cancel_reason(activity_module)
        get_logger(__name__).warning(
            event, activity_name=activity_name, **extra, **fields
        )
    except Exception:  # noqa: BLE001 - best-effort activity event logging
        return


def _make_db_safe_wrapper(func: Callable) -> Callable:
    """Create a wrapper that handles DB connections properly."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        close_old_connections()
        try:
            return func(*args, **kwargs)
        finally:
            close_old_connections()

    return wrapper


def get_temporal_activities(*, queue: str | None = None) -> list[Callable]:
    """
    Get all registered activities as real temporalio activity functions.
    Call this from the worker to get activities for registration.

    This lazily creates the real @activity.defn wrappers to avoid
    protobuf conflicts at import time. When ``queue`` is supplied, return only
    activities whose decorator metadata targets that queue.
    """
    from tfc.logging.temporal import get_logger

    log = get_logger(__name__)

    activities = []
    for activity_name, info in _ACTIVITY_REGISTRY.items():
        if queue is not None and info["queue"] != queue:
            continue
        if activity_name not in _ACTIVITY_WRAPPERS:
            original_func = info["func"]
            # Create wrapper that handles DB connections
            safe_wrapper = _make_db_safe_wrapper(original_func)
            _ACTIVITY_WRAPPERS[activity_name] = _create_real_activity(
                activity_name, safe_wrapper
            )
            log.debug("temporal_activity_wrapper_created", activity_name=activity_name)
        activities.append(_ACTIVITY_WRAPPERS[activity_name])

    log.info(
        "get_temporal_activities_complete",
        activity_count=len(activities),
        activities=[
            activity_name
            for activity_name, info in _ACTIVITY_REGISTRY.items()
            if queue is None or info["queue"] == queue
        ],
        queue=queue,
    )
    return activities


def get_registered_activities() -> list[Callable]:
    """Get all registered activity functions for worker registration."""
    return [
        info["func"]._activity_wrapper
        for info in _ACTIVITY_REGISTRY.values()
        if hasattr(info["func"], "_activity_wrapper")
    ]


def get_activity_by_name(name: str) -> dict | None:
    """Get activity metadata by name."""
    return _ACTIVITY_REGISTRY.get(name)


def get_all_activity_functions() -> list[Callable]:
    """
    Get all activity wrapper functions for worker registration.
    Call this after all modules with @temporal_activity are imported.
    """
    activities = []
    for activity_name, info in _ACTIVITY_REGISTRY.items():
        # The activity_wrapper is stored during decoration
        # We need to find it - it should be the decorated function
        func = info["func"]
        # Look for the activity wrapper in the module
        import sys

        for module in sys.modules.values():
            try:
                if not module or not hasattr(module, func.__name__):
                    continue
                attr = getattr(module, func.__name__)
                if (
                    hasattr(attr, "_activity_name")
                    and attr._activity_name == activity_name
                ):
                    activities.append(attr)
                    break
            except Exception:
                # Some imported modules implement dynamic __getattr__ hooks
                # that raise for unknown names (for example torch custom
                # classes). They are unrelated to Temporal activity discovery.
                continue
    return activities


__all__ = [
    "temporal_activity",
    "get_temporal_activities",
    "get_registered_activities",
    "get_activity_by_name",
    "get_all_activity_functions",
    "_ACTIVITY_REGISTRY",
]
