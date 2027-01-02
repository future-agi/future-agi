"""
Django management command to start a Temporal worker.

For local development, use --all-queues to run a single worker process
that polls all queues (creates multiple workers internally).
"""

import asyncio
import os
import signal
import threading
from concurrent.futures import ThreadPoolExecutor

from django.core.management.base import BaseCommand, CommandError

from tfc.temporal.common.activity_thread import OwnThreadActivityInterceptor
from tfc.temporal.common.media_tool_interceptor import MediaToolActivityInterceptor

# Queues in this set have their own workload-level concurrency boundary. A
# generic local ``--all-queues`` worker must not also poll them, otherwise its
# much higher concurrency silently defeats that admission control.
_DEDICATED_TASK_QUEUES = frozenset(
    {
        "exact_aggregation",
        "sql_workbench",
        "simulation_runner_launch",
        "simulation_runner_poll",
    }
)

# On hosted, these run only on their own deployment (webhooks: egress policy and NAT).
_HOSTED_DEDICATED_TASK_QUEUES = frozenset({"webhooks"})

# Blocking provider calls share these queues with the short polls that must keep running.
_OWN_THREAD_ACTIVITY_QUEUES = frozenset(
    {
        "simulation_runner",
        "simulation_runner_launch",
        "simulation_runner_poll",
    }
)


def _generic_all_queues(
    registered_queues: list[str], *, hosted: bool = False
) -> list[str]:
    """Return queues safe for the generic all-queues worker to poll."""

    dedicated = _DEDICATED_TASK_QUEUES | (
        _HOSTED_DEDICATED_TASK_QUEUES if hosted else set()
    )
    return [queue for queue in registered_queues if queue not in dedicated]


def _activity_thread_kwargs(queue_name: str) -> dict[str, list]:
    """Return the interceptors that give a queue's activities their own thread."""

    if queue_name in _OWN_THREAD_ACTIVITY_QUEUES:
        return {"interceptors": [OwnThreadActivityInterceptor()]}
    return {}


def _worker_interceptors(queue_name: str, pool_interceptor=None) -> list:
    """Every queue maps a missing ffmpeg to a non-retryable failure; some
    queues also run each activity on its own thread. The activity-pool
    interceptor, when given, comes first so admission runs before the rest."""

    return [
        *([pool_interceptor] if pool_interceptor is not None else []),
        MediaToolActivityInterceptor(),
        *_activity_thread_kwargs(queue_name).get("interceptors", []),
    ]


def _workflow_cache_kwargs(queue_name: str) -> dict[str, int]:
    """Return queue-specific Temporal workflow cache settings.

    Exact aggregation uses a single workflow-task slot as part of its strict
    admission boundary. Temporal requires at least two workflow-task slots
    when sticky workflow caching is enabled. These workflows are one-shot
    activity runners, so caching them has no reuse benefit; disabling the
    cache also keeps new work on the normal queue instead of waiting behind
    sticky long polls.
    """

    if queue_name == "exact_aggregation":
        return {"max_cached_workflows": 0}
    return {}


_TRANSIENT_CONNECT_ERROR_TOKENS = (
    "failed client connect",
    "transport error",
    "connection refused",
    "connection reset",
    "timed out",
    "timeout",
    "unavailable",
    "dns",
)


def _is_transient_connect_error(exc: RuntimeError) -> bool:
    message = str(exc).lower()
    return any(token in message for token in _TRANSIENT_CONNECT_ERROR_TOKENS)


async def _connect_temporal_client(
    temporal_host,
    *,
    namespace,
    interceptors,
    runtime,
    shutdown_event,
    log,
    retry_seconds=5,
):
    """Connect to Temporal, retrying transient startup errors until ready or stopped."""
    from temporalio.client import Client

    while not shutdown_event.is_set():
        try:
            return await Client.connect(
                temporal_host,
                namespace=namespace,
                interceptors=interceptors,
                runtime=runtime,
            )
        except RuntimeError as exc:
            if not _is_transient_connect_error(exc):
                raise
            log.warning(
                "temporal_connect_unavailable",
                host=temporal_host,
                error=str(exc),
            )
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=retry_seconds)
        except TimeoutError:
            pass
    return None


async def _wait_for_namespace(client, shutdown_event, log, *, retry_seconds=5):
    """Wait for persistence readiness before starting SDK worker validation.

    A reachable Temporal frontend is not enough: its namespace lookup also
    needs PostgreSQL. SDK validation is fatal after its bounded RPC retries,
    unlike ordinary polling, so do not start workers during that outage.
    A refused persistence connection surfaces as UNAVAILABLE, but a hung one
    trips this probe's client timeout, which the SDK reports as CANCELLED
    ("Timeout expired"); both are the same outage and both keep waiting.
    """
    from datetime import timedelta

    from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest
    from temporalio.service import RPCError, RPCStatusCode

    while not shutdown_event.is_set():
        try:
            await client.workflow_service.describe_namespace(
                DescribeNamespaceRequest(namespace=client.namespace),
                retry=False,
                timeout=timedelta(seconds=5),
            )
            return not shutdown_event.is_set()
        except RPCError as exc:
            if exc.status not in (
                RPCStatusCode.UNAVAILABLE,
                RPCStatusCode.DEADLINE_EXCEEDED,
                RPCStatusCode.RESOURCE_EXHAUSTED,
                RPCStatusCode.CANCELLED,
            ):
                raise
            log.warning(
                "temporal_namespace_unavailable",
                status=exc.status.name,
                message=exc.message,
            )
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=retry_seconds)
        except TimeoutError:
            pass
    return False


# Upper bound on the exit-time analytics flush. Well below the pod's 30 s
# grace margin after the graceful drain, so a slow or unreachable PostHog
# cannot hold the worker until it is SIGKILLed and reported as 137.
_ANALYTICS_FLUSH_TIMEOUT_SECONDS = 10.0


def _flush_product_analytics(log) -> None:
    """Send the product events the PostHog client still has queued.

    The command ends with ``os._exit``, which skips atexit handlers, so
    nothing else sends the client's queue before the process ends. Imported
    here, not at module load, so importing the command has no analytics side
    effects.

    Never raises and never holds exit for more than
    ``_ANALYTICS_FLUSH_TIMEOUT_SECONDS``: the flush runs on a daemon thread,
    and a flush that fails or is still running at the deadline is logged and
    the worker exits anyway (events not yet sent by then are lost).
    """
    timeout = _ANALYTICS_FLUSH_TIMEOUT_SECONDS
    errors: list[Exception] = []

    def flush() -> None:
        try:
            from analytics.posthog_util import posthog_tracker

            posthog_tracker.shutdown()
        except Exception as e:  # noqa: BLE001 - analytics must never block exit
            errors.append(e)

    flusher = threading.Thread(
        target=flush,
        name="product-analytics-flush",
        daemon=True,
    )
    flusher.start()
    flusher.join(timeout)
    if flusher.is_alive():
        log.warning("product_analytics_flush_timed_out", timeout_seconds=timeout)
    elif errors:
        log.warning("product_analytics_flush_failed", error=str(errors[0]))


def _send_unsent_usage(log) -> None:
    """Send the usage that waits for Redis, or report it as lost: ``os._exit``
    skips the exit handler that does it elsewhere. Waits a few seconds at most
    and never raises."""
    try:
        from ee.usage.services.emitter import close_unsent_usage

        close_unsent_usage()
    except ImportError:
        pass  # a build without billing
    except Exception as e:  # noqa: BLE001 - metering must never block exit
        log.warning("unsent_usage_close_failed", error=str(e))


def disable_litellm_logging_worker() -> None:
    """Disable litellm's async logging worker to prevent event loop crashes.

    The worker creates asyncio Queue/Task objects on temporary event loops
    (from asyncio.run() in thread pool threads), which get destroyed when
    those loops close — causing "Task was destroyed but it is pending".
    Since we don't use litellm's callback system, disabling is safe.
    Patch at BOTH class and instance level to cover all code paths.
    """
    try:
        from litellm.litellm_core_utils.logging_worker import (
            GLOBAL_LOGGING_WORKER,
            LoggingWorker,
        )
    except ImportError:
        return

    def _noop(*_args, **_kwargs):
        return None

    async def _noop_worker_loop(self):
        return

    # Class-level
    LoggingWorker.start = _noop
    LoggingWorker.enqueue = _noop
    LoggingWorker.ensure_initialized_and_enqueue = _noop
    LoggingWorker._worker_loop = _noop_worker_loop

    # Instance-level for the global singleton
    GLOBAL_LOGGING_WORKER.start = _noop
    GLOBAL_LOGGING_WORKER.enqueue = _noop
    GLOBAL_LOGGING_WORKER.ensure_initialized_and_enqueue = _noop


class Command(BaseCommand):
    help = "Start a Temporal worker for processing workflows and activities"

    def add_arguments(self, parser):
        parser.add_argument(
            "--task-queue",
            type=str,
            default=os.getenv("TEMPORAL_TASK_QUEUE", "default"),
            help="Task queue to poll (default: from TEMPORAL_TASK_QUEUE env var or 'default')",
        )
        parser.add_argument(
            "--all-queues",
            action="store_true",
            default=os.getenv("TEMPORAL_ALL_QUEUES", "").lower()
            in ("true", "1", "yes"),
            help="Poll ALL queues with a single worker process (for local development)",
        )
        parser.add_argument(
            "--temporal-host",
            type=str,
            default=os.getenv("TEMPORAL_HOST", "localhost:7233"),
            help="Temporal server host:port (default: localhost:7233)",
        )
        parser.add_argument(
            "--namespace",
            type=str,
            default=os.getenv("TEMPORAL_NAMESPACE", "default"),
            help="Temporal namespace (default: default)",
        )
        parser.add_argument(
            "--graceful-timeout",
            type=int,
            default=int(os.getenv("TEMPORAL_GRACEFUL_SHUTDOWN_TIMEOUT") or "300"),
            help="Graceful shutdown timeout in seconds (default: 300 or TEMPORAL_GRACEFUL_SHUTDOWN_TIMEOUT env var)",
        )
        parser.add_argument(
            "--max-concurrent-activities",
            type=int,
            default=int(os.getenv("TEMPORAL_MAX_CONCURRENT_ACTIVITIES") or "100"),
            help="Maximum concurrent activity task executions (default: 100 or TEMPORAL_MAX_CONCURRENT_ACTIVITIES env var)",
        )
        parser.add_argument(
            "--max-concurrent-workflow-tasks",
            type=int,
            default=int(os.getenv("TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS") or "100"),
            help="Maximum concurrent workflow task executions (default: 100 or TEMPORAL_MAX_CONCURRENT_WORKFLOW_TASKS env var)",
        )
        parser.add_argument(
            "--target-memory-usage",
            type=float,
            default=(
                float(os.getenv("TEMPORAL_TARGET_MEMORY_USAGE"))
                if os.getenv("TEMPORAL_TARGET_MEMORY_USAGE")
                else None
            ),
            help="Target memory usage (0.0-1.0) for resource-based tuning. "
            "When set, worker dynamically adjusts concurrency based on memory. "
            "Example: 0.8 means target 80%% memory usage. (default: disabled)",
        )
        parser.add_argument(
            "--target-cpu-usage",
            type=float,
            default=float(os.getenv("TEMPORAL_TARGET_CPU_USAGE") or "1.0"),
            help="Target CPU usage (0.0-1.0) for resource-based tuning. "
            "Only used when --target-memory-usage is set. (default: 1.0)",
        )
        parser.add_argument(
            "--reload-dispatcher",
            action="store_true",
            default=os.getenv("TEMPORAL_RELOAD_DISPATCHER_ON_START", "true").lower()
            in ("true", "1", "yes"),
            help="Send reload signal to CallDispatcherWorkflow on startup to pick up new code. "
            "Useful for development. (default: true, set TEMPORAL_RELOAD_DISPATCHER_ON_START=false to disable)",
        )
        parser.add_argument(
            "--metrics-prometheus-bind-address",
            type=str,
            default=os.getenv("TEMPORAL_METRICS_PROMETHEUS_BIND_ADDRESS", ""),
            help="Host:port for Temporal SDK Prometheus metrics exporter (disabled when empty).",
        )

    def handle(self, *args, **options):
        # Initialize OpenTelemetry FIRST (before other imports)
        # This ensures all activities, DB queries, Redis, and HTTP calls are traced
        from tfc.telemetry.temporal import init_otel_for_temporal

        task_queue_for_name = options.get("task_queue", "worker")
        init_otel_for_temporal(task_queue_for_name)

        # Lazy imports to avoid loading temporalio at Django startup
        from django.db import close_old_connections
        from temporalio.worker import UnsandboxedWorkflowRunner, Worker

        from tfc.logging.temporal import configure_temporal_logging, get_logger
        from tfc.temporal import (
            TASK_QUEUES,
            get_workflows_and_activities_for_queue,
        )
        from tfc.temporal.common.registry import (
            get_all_activities,
            get_all_queues,
            get_all_workflows,
        )
        from webhooks.temporal.boot import (
            is_hosted_install,
            start_dispatchers_if_polled,
        )

        # Configure structured logging for Temporal workers
        configure_temporal_logging()

        disable_litellm_logging_worker()

        task_queue = options["task_queue"]
        all_queues_mode = options["all_queues"]
        temporal_host = options["temporal_host"]
        namespace = options["namespace"]
        graceful_timeout = options["graceful_timeout"]
        max_concurrent_activities = options["max_concurrent_activities"]
        max_concurrent_workflow_tasks = options["max_concurrent_workflow_tasks"]
        target_memory_usage = options["target_memory_usage"]
        target_cpu_usage = options["target_cpu_usage"]
        reload_dispatcher = options["reload_dispatcher"]
        metrics_bind_address = options.get(
            "metrics_prometheus_bind_address",
            os.getenv("TEMPORAL_METRICS_PROMETHEUS_BIND_ADDRESS", ""),
        )

        # Clean up stale DB connections
        close_old_connections()

        log = get_logger(__name__)

        # Determine which queues to poll
        if all_queues_mode:
            excluded_queues = {
                queue.strip()
                for queue in os.getenv("TEMPORAL_EXCLUDED_QUEUES", "").split(",")
                if queue.strip()
            }
            queues_to_poll = [
                queue
                for queue in _generic_all_queues(
                    get_all_queues(), hosted=is_hosted_install()
                )
                if queue not in excluded_queues
            ]
            # Get all unique workflows and activities across all queues
            workflows = get_all_workflows()
            activities = get_all_activities()
            log.info(
                "all_queues_mode",
                queue_count=len(queues_to_poll),
                queues=queues_to_poll,
                excluded_queues=sorted(excluded_queues),
            )
        else:
            # Map Celery-style queue names to Temporal queue names
            if task_queue in TASK_QUEUES:
                task_queue = TASK_QUEUES[task_queue]
            # backfill is dedicated-only: sync activities need activity_executor
            # and a single process-wide Vapi rate-limit slot.
            if task_queue == "backfill":
                raise CommandError(
                    "backfill queue is not supported by start_temporal_worker; "
                    "use start_vapi_backfill_worker / start_backfill_worker"
                )
            queues_to_poll = [task_queue]
            workflows, activities = get_workflows_and_activities_for_queue(task_queue)

        log.info(
            "temporal_worker_initializing",
            queues=queues_to_poll,
            host=temporal_host,
            namespace=namespace,
            graceful_timeout=graceful_timeout,
            max_activities=max_concurrent_activities,
            max_workflows=max_concurrent_workflow_tasks,
        )
        resource_tuning_enabled = os.getenv(
            "TEMPORAL_RESOURCE_TUNING_ENABLED", "false"
        ).lower() in ("true", "1", "yes")

        if target_memory_usage and resource_tuning_enabled:
            log.info(
                "worker_tuning_mode",
                mode="resource_based",
                target_memory=f"{target_memory_usage * 100:.0f}%",
                target_cpu=f"{target_cpu_usage * 100:.0f}%",
            )
        elif target_memory_usage:
            log.warning(
                "resource_tuning_disabled",
                target_memory=f"{target_memory_usage * 100:.0f}%",
                reason="Set TEMPORAL_RESOURCE_TUNING_ENABLED=true to enable",
            )
            log.info("worker_tuning_mode", mode="fixed_concurrency")
        else:
            log.info("worker_tuning_mode", mode="fixed_concurrency")

        log.info(
            "worker_configuration",
            workflows=[w.__name__ for w in workflows],
            activities=[a.__name__ for a in activities],
        )

        # Run worker with graceful shutdown handling
        runner = asyncio.Runner()
        shutdown_event = asyncio.Event()

        def signal_handler(signum, frame):
            log.info("signal_received", signal=signum, action="graceful_shutdown")
            try:
                loop = runner.get_loop()
                if not loop.is_closed():
                    loop.call_soon_threadsafe(shutdown_event.set)
            except RuntimeError:
                pass

        signal.signal(signal.SIGTERM, signal_handler)
        signal.signal(signal.SIGINT, signal_handler)

        async def run_worker():
            """Run the Temporal worker(s) with graceful shutdown support."""
            from tfc.temporal.common.lookup_threads import give_lookups_own_threads

            # Before anything connects by name, with activity pools on or off.
            give_lookups_own_threads(asyncio.get_running_loop())

            from datetime import timedelta

            from temporalio.worker import ResourceBasedSlotConfig, WorkerTuner

            # Get OpenTelemetry tracing interceptors (handles logging internally)
            from tfc.telemetry.temporal import get_interceptors_for_client
            from tfc.temporal.common.metrics import build_temporal_runtime

            interceptors = get_interceptors_for_client()
            runtime = build_temporal_runtime(metrics_bind_address)

            client = await _connect_temporal_client(
                temporal_host,
                namespace=namespace,
                interceptors=interceptors,
                runtime=runtime,
                shutdown_event=shutdown_event,
                log=log,
            )
            if client is None:
                return

            if not await _wait_for_namespace(client, shutdown_event, log):
                return

            # Eval work gets threads no other activity can take, and the
            # background sweeps get capped pools (see activity_pools).
            # TEMPORAL_ACTIVITY_POOLS_ENABLED=false keeps the stock executor
            # and adds no interceptor. Never fatal: a worker without pools
            # still drains every queue, as it did before them.
            pool_interceptor = None
            try:
                from tfc.temporal.common import activity_pools

                pool_interceptor = activity_pools.install_from_env(
                    asyncio.get_running_loop()
                )
            except Exception:
                log.exception("activity_pools_unavailable")

            # Send reload signal to dispatcher if enabled
            if reload_dispatcher:
                try:
                    from simulate.temporal.constants import (
                        DISPATCHER_WORKFLOW_ID,
                        PHONE_NUMBER_DISPATCHER_WORKFLOW_ID,
                    )

                    call_dispatcher_workflow_handle = client.get_workflow_handle(
                        DISPATCHER_WORKFLOW_ID
                    )
                    phone_number_dispatcher_workflow_handle = (
                        client.get_workflow_handle(PHONE_NUMBER_DISPATCHER_WORKFLOW_ID)
                    )

                    reload_results = await asyncio.gather(
                        call_dispatcher_workflow_handle.signal("reload"),
                        phone_number_dispatcher_workflow_handle.signal("reload"),
                        return_exceptions=True,
                    )
                    call_dispatcher_result: object = reload_results[0]
                    phone_number_dispatcher_result: object = reload_results[1]

                    if isinstance(call_dispatcher_result, Exception):
                        log.warning(
                            f"Failed to reload the call dispatcher singleton workflow: {str(call_dispatcher_result)}"
                        )
                    if isinstance(phone_number_dispatcher_result, Exception):
                        log.warning(
                            f"Failed to reload the call phone number dispatcher singleton workflow: {str(phone_number_dispatcher_result)}"
                        )

                    log.info(
                        "dispatcher_reload_signal_sent",
                        workflow_id=DISPATCHER_WORKFLOW_ID,
                    )
                except Exception as e:
                    # Don't fail worker startup if dispatcher doesn't exist yet
                    log.warning(
                        "dispatcher_reload_signal_failed",
                        error=str(e),
                        hint="Dispatcher may not be running yet, will pick up new code on next start",
                    )

            await start_dispatchers_if_polled(client, queues_to_poll)

            if "default" in queues_to_poll:
                try:
                    from ee.usage.services.consumer_startup import (
                        ensure_usage_consumer_started_async,
                    )

                    await ensure_usage_consumer_started_async(client)
                except Exception as exc:  # noqa: BLE001 - optional billing consumer startup must not fail worker boot
                    log.warning(
                        "billing_consumer_worker_auto_start_failed",
                        error=str(exc),
                    )
            from tfc.temporal.common.worker import prewarm_workflow_input_types

            prewarm_workflow_input_types(workflows)

            def create_worker_kwargs(queue_name: str) -> dict:
                """Create worker configuration for a specific queue."""
                kwargs = {
                    "client": client,
                    "task_queue": queue_name,
                    "workflows": workflows,
                    "activities": activities,
                    "activity_executor": ThreadPoolExecutor(
                        max_workers=max_concurrent_activities,
                        thread_name_prefix=f"temporal-{queue_name}",
                    ),
                    "workflow_runner": UnsandboxedWorkflowRunner(),
                    "graceful_shutdown_timeout": timedelta(seconds=graceful_timeout),
                    "max_heartbeat_throttle_interval": timedelta(seconds=5),
                }
                kwargs.update(_workflow_cache_kwargs(queue_name))
                kwargs["interceptors"] = _worker_interceptors(
                    queue_name, pool_interceptor
                )

                # Resource-based tuning is disabled by default due to a known
                # bug where workers stop polling queues.
                # See: https://github.com/temporalio/sdk-python/issues/1268
                if target_memory_usage and resource_tuning_enabled:
                    kwargs["tuner"] = WorkerTuner.create_resource_based(
                        target_memory_usage=target_memory_usage,
                        target_cpu_usage=target_cpu_usage or 1.0,
                        workflow_config=ResourceBasedSlotConfig(
                            maximum_slots=max_concurrent_workflow_tasks,
                        ),
                        activity_config=ResourceBasedSlotConfig(
                            maximum_slots=max_concurrent_activities,
                        ),
                    )
                else:
                    kwargs["max_concurrent_activities"] = max_concurrent_activities
                    kwargs["max_concurrent_workflow_tasks"] = (
                        max_concurrent_workflow_tasks
                    )

                return kwargs

            # Create workers for each queue
            workers = []
            for queue_name in queues_to_poll:
                worker_kwargs = create_worker_kwargs(queue_name)
                workers.append(Worker(**worker_kwargs))
                log.info("worker_created", queue=queue_name)

            # Freeze long-lived Django/activity-registry objects out of cyclic GC
            # so worker generation-2 collections do not stall the GIL.
            import gc as _gc

            if hasattr(_gc, "freeze"):
                _gc.collect()
                _gc.freeze()

            log.info(
                "starting_workers",
                worker_count=len(workers),
                queues=queues_to_poll,
            )

            # Supervise runs directly. A fatal SDK validation/poller failure
            # must reach the command, not leave a live process waiting forever
            # on a shutdown signal with no task-queue pollers. TaskGroup also
            # cancels sibling runs if one fails during startup or execution.
            async with asyncio.TaskGroup() as group:
                for worker in workers:
                    group.create_task(worker.run())
                await shutdown_event.wait()
                log.info("shutdown_signal_received")
                await asyncio.gather(*(worker.shutdown() for worker in workers))

            log.info("all_workers_shutdown_complete")

        # Any exit other than a clean shutdown must reach the supervisor as a
        # failure (on-failure restart policies, crash alerts). Default to
        # failure so an unexpected BaseException cannot be reported as clean.
        exit_code = 1
        try:
            runner.run(run_worker())
            exit_code = 0
        except KeyboardInterrupt:
            log.info("worker_interrupted", reason="keyboard")
            exit_code = 0
        except Exception as e:
            log.exception("worker_error", error=str(e))
            raise
        finally:
            runner.close()

            # Log active threads during shutdown
            active_threads = [t.name for t in threading.enumerate() if t.is_alive()]
            log.info("shutdown_threads", active_threads=active_threads)

            # os._exit skips atexit handlers, including the PostHog client's,
            # so send the waiting usage and its queued product events first
            # (time-bounded). Nothing raised while flushing (for example a second
            # SIGTERM reaching the handler on the closed runner) may skip the
            # forced exit below.
            try:
                _send_unsent_usage(log)
                _flush_product_analytics(log)
            finally:
                # Force exit to avoid hanging on any remaining threads
                os._exit(exit_code)
