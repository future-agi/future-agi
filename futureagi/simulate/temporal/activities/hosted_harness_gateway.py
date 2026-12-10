from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import threading
from typing import Any

from asgiref.sync import sync_to_async
from django.db import DatabaseError, close_old_connections
from django.utils import timezone
from temporalio import activity
from temporalio.exceptions import ApplicationError

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.constants import HOSTED_HARNESS_LAUNCH_HEARTBEAT_INTERVAL_SECONDS
from simulate.temporal.types.hosted_harness_gateway import (
    DeferredHostedHarnessCancelInput,
    HostedHarnessAttemptInput,
    HostedHarnessGatewayInput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessPollOutput,
)

_LAUNCH_HEARTBEAT_INTERVAL_SECONDS = float(
    HOSTED_HARNESS_LAUNCH_HEARTBEAT_INTERVAL_SECONDS
)
_LAUNCH_CANCEL_UNWIND_SECONDS = 5.0
_CANCEL_POLL_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="harness-cancel-poll",
)


async def _run_db_unshared(fn, /, *args, **kwargs):
    """Run a blocking DB/provider call on its own thread so heartbeat checks stay responsive."""

    def _call():
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    return await sync_to_async(_call, thread_sensitive=False)()


def _consume_background_launch_exception(task: asyncio.Task[HostedHarnessLaunchOutput]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        activity.logger.warning(
            "hosted harness background launch unwind failed: %s", exc
        )


def _consume_background_poll_exception(future: asyncio.Future[bool]) -> None:
    if future.cancelled():
        return
    exc = future.exception()
    if exc is not None:
        activity.logger.warning("hosted harness background cancel poll failed: %s", exc)


def _is_job_cancel_requested(job_id: str) -> bool:
    from simulate.models import HostedHarnessJob

    return bool(
        HostedHarnessJob.no_workspace_objects.filter(
            id=job_id, cancel_requested_at__isnull=False
        ).exists()
    )


def _run_cancel_poll_sync(job_id: str) -> bool:
    close_old_connections()
    try:
        return _is_job_cancel_requested(job_id)
    finally:
        close_old_connections()


def _start_cancel_poll(job_id: str) -> asyncio.Future[bool]:
    """Run cancel check on a dedicated executor isolated from blocking launch threads."""
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(_CANCEL_POLL_EXECUTOR, _run_cancel_poll_sync, job_id)


async def _heartbeat_launch(stop_watcher: threading.Event) -> None:
    """Emit launch heartbeats on the event loop independent of DB polls and thread pools."""
    while not stop_watcher.is_set():
        if activity.in_activity():
            try:
                activity.heartbeat("launching")
            except Exception:  # noqa: BLE001 - best-effort activity heartbeat loop
                activity.logger.warning(
                    "hosted harness launch heartbeat failed; retrying",
                    exc_info=True,
                )
        await asyncio.sleep(_LAUNCH_HEARTBEAT_INTERVAL_SECONDS)


async def _watch_launch_cancel(
    job_id: str,
    cancel_event: threading.Event,
    stop_watcher: threading.Event,
) -> bool:
    """Watch DB cancellation with at most one in-flight query on a dedicated executor."""
    while not stop_watcher.is_set() and not cancel_event.is_set():
        poll_future = _start_cancel_poll(job_id)
        try:
            if await asyncio.shield(poll_future):
                cancel_event.set()
                return True
        except asyncio.CancelledError:
            if not poll_future.done():
                if not poll_future.cancel():
                    poll_future.add_done_callback(_consume_background_poll_exception)
            elif not poll_future.cancelled():
                poll_future.exception()
            raise
        except Exception:  # noqa: BLE001 - best-effort cancel watcher poll loop
            activity.logger.warning(
                "hosted harness launch cancel watcher query failed; retrying job_id=%s",
                job_id,
                exc_info=True,
            )
        if not stop_watcher.is_set() and not cancel_event.is_set():
            await asyncio.sleep(_LAUNCH_HEARTBEAT_INTERVAL_SECONDS)
    return cancel_event.is_set()


async def _cancel_task(task: asyncio.Task[Any] | None) -> None:
    if task is None:
        return
    if not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    elif not task.cancelled():
        task.exception()


@activity.defn(name="launch_hosted_harness_job")
async def launch_hosted_harness_job(
    input: HostedHarnessGatewayInput,
) -> HostedHarnessLaunchOutput:
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.harness_versioning.assembly import CertifyWaitRequired
    from simulate.services.hosted_harness import HostedHarnessError, LaunchStopped
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        LaunchCancelledError,
        launch_cancellation_scope,
    )

    def _launch(cancel_event: threading.Event) -> HostedHarnessLaunchOutput:
        job = HostedHarnessJob.no_workspace_objects.select_related("organization").get(
            id=input.job_id
        )
        try:
            with launch_cancellation_scope(cancel_event):
                attempt = HostedHarnessGateway().launch(
                    job, endpoint_base_url=input.endpoint_base_url
                )
        except CertifyWaitRequired as wait:
            return HostedHarnessLaunchOutput(wait_seconds=wait.wait_seconds)
        except LaunchCancelledError:
            return HostedHarnessLaunchOutput(attempt_id="", canceled=True)
        except LaunchStopped:
            if cancel_event.is_set() or _is_job_cancel_requested(input.job_id):
                return HostedHarnessLaunchOutput(attempt_id="", canceled=True)
            raise
        except Exception:
            if cancel_event.is_set() or _is_job_cancel_requested(input.job_id):
                activity.logger.warning(
                    "hosted harness launch cancel cleanup pending; handing off to cancel loop job_id=%s",
                    input.job_id,
                    exc_info=True,
                )
                current_attempt_id = (
                    HostedHarnessAttempt.no_workspace_objects.filter(job=job)
                    .order_by("-attempt_number")
                    .values_list("id", flat=True)
                    .first()
                )
                return HostedHarnessLaunchOutput(
                    attempt_id=str(current_attempt_id or ""), canceled=True
                )
            raise
        canceled = (
            attempt.state == HostedHarnessAttempt.State.CANCELED
            or attempt.job.state == HostedHarnessJob.State.CANCELED
            or attempt.job.cancel_requested_at is not None
            or cancel_event.is_set()
        )
        return HostedHarnessLaunchOutput(
            attempt_id=str(attempt.id), canceled=canceled
        )

    cancel_event = threading.Event()
    stop_watcher = threading.Event()
    launch_task = asyncio.create_task(_run_db_unshared(_launch, cancel_event))
    heartbeat_task: asyncio.Task[None] | None = asyncio.create_task(
        _heartbeat_launch(stop_watcher)
    )
    heartbeat_restart_task: asyncio.Task[None] | None = None
    watcher_task: asyncio.Task[bool] | None = asyncio.create_task(
        _watch_launch_cancel(input.job_id, cancel_event, stop_watcher)
    )
    watcher_restart_task: asyncio.Task[None] | None = None
    try:
        while True:
            wait_tasks: set[asyncio.Task[Any]] = {launch_task}
            if heartbeat_task is not None:
                wait_tasks.add(heartbeat_task)
            if heartbeat_restart_task is not None:
                wait_tasks.add(heartbeat_restart_task)
            if watcher_task is not None:
                wait_tasks.add(watcher_task)
            if watcher_restart_task is not None:
                wait_tasks.add(watcher_restart_task)
            done, _ = await asyncio.wait(
                wait_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if launch_task in done:
                launch_result = launch_task.result()
                if launch_result.attempt_id is None and not (
                    launch_result.canceled or cancel_event.is_set()
                ):
                    return HostedHarnessLaunchOutput(
                        wait_seconds=launch_result.wait_seconds
                    )
                return HostedHarnessLaunchOutput(
                    attempt_id=launch_result.attempt_id or "",
                    canceled=launch_result.canceled or cancel_event.is_set(),
                    wait_seconds=launch_result.wait_seconds,
                )
            if heartbeat_task is not None and heartbeat_task in done:
                try:
                    heartbeat_task.result()
                except Exception:  # noqa: BLE001 - best-effort heartbeat task supervisor
                    activity.logger.warning(
                        "hosted harness launch heartbeat loop failed; restarting job_id=%s",
                        input.job_id,
                        exc_info=True,
                    )
                heartbeat_task = None
                heartbeat_restart_task = asyncio.create_task(
                    asyncio.sleep(_LAUNCH_HEARTBEAT_INTERVAL_SECONDS)
                )
            if heartbeat_restart_task is not None and heartbeat_restart_task in done:
                heartbeat_restart_task.result()
                heartbeat_restart_task = None
                heartbeat_task = asyncio.create_task(_heartbeat_launch(stop_watcher))
            if watcher_task is not None and watcher_task in done:
                watcher_canceled = False
                try:
                    watcher_canceled = bool(watcher_task.result())
                except Exception:  # noqa: BLE001 - best-effort cancel watcher supervisor
                    activity.logger.warning(
                        "hosted harness launch cancel watcher failed; restarting job_id=%s",
                        input.job_id,
                        exc_info=True,
                    )
                if watcher_canceled or cancel_event.is_set():
                    break
                watcher_task = None
                watcher_restart_task = asyncio.create_task(
                    asyncio.sleep(_LAUNCH_HEARTBEAT_INTERVAL_SECONDS)
                )
            if watcher_restart_task is not None and watcher_restart_task in done:
                watcher_restart_task.result()
                watcher_restart_task = None
                watcher_task = asyncio.create_task(
                    _watch_launch_cancel(input.job_id, cancel_event, stop_watcher)
                )
        cancel_event.set()
        try:
            launch_result = await asyncio.wait_for(
                asyncio.shield(launch_task),
                timeout=_LAUNCH_CANCEL_UNWIND_SECONDS,
            )
            return HostedHarnessLaunchOutput(
                attempt_id=launch_result.attempt_id or "", canceled=True
            )
        except TimeoutError:
            launch_task.add_done_callback(_consume_background_launch_exception)
            return HostedHarnessLaunchOutput(attempt_id="", canceled=True)
        except Exception:  # noqa: BLE001 - activity cancellation unwind boundary
            activity.logger.warning(
                "hosted harness launch errored while unwinding cancellation; job_id=%s",
                input.job_id,
                exc_info=True,
            )
            return HostedHarnessLaunchOutput(attempt_id="", canceled=True)
    except asyncio.CancelledError:
        if not launch_task.done():
            launch_task.add_done_callback(_consume_background_launch_exception)
        if not cancel_event.is_set():
            cancel_requested = False
            poll_future = _start_cancel_poll(input.job_id)
            try:
                cancel_requested = bool(
                    await asyncio.wait_for(
                        asyncio.shield(poll_future),
                        timeout=_LAUNCH_CANCEL_UNWIND_SECONDS,
                    )
                )
            except Exception:  # noqa: BLE001 - best-effort cancel check on activity cancellation
                if not poll_future.done():
                    poll_future.add_done_callback(_consume_background_poll_exception)
                activity.logger.warning(
                    "hosted harness launch cancel check failed on activity cancel; job_id=%s",
                    input.job_id,
                    exc_info=True,
                )
            except asyncio.CancelledError:
                if not poll_future.done():
                    poll_future.add_done_callback(_consume_background_poll_exception)
                raise
            if cancel_requested:
                cancel_event.set()
        raise
    except HostedHarnessError as exc:
        # A refusal no retry can change (a missing repository or ref, an unreadable
        # source) ends the launch now, and its cause reaches the job instead of a
        # generic launch failure.
        raise ApplicationError(
            exc.message,
            {
                "code": exc.code,
                "message": exc.message,
                "domain": "infrastructure"
                if exc.retryable
                else _refusal_domain(exc.code),
                "retryable": exc.retryable,
            },
            type=exc.code,
            non_retryable=not exc.retryable,
        ) from exc
    finally:
        stop_watcher.set()
        await _cancel_task(heartbeat_task)
        await _cancel_task(heartbeat_restart_task)
        await _cancel_task(watcher_task)
        await _cancel_task(watcher_restart_task)


def _refusal_domain(code: str) -> str:
    """Whose to fix: the user's source setup, or the platform's."""
    if code.startswith(("github_", "archive_", "source_")):
        return "environment"
    return "infrastructure"


@activity.defn(name="record_hosted_harness_launch_failure")
async def record_hosted_harness_launch_failure(
    input: HostedHarnessLaunchFailureInput,
) -> HostedHarnessLaunchRecoveryOutput:
    """Make exhausted pre-attempt launch failures visible instead of leaving jobs queued."""
    from django.db import transaction
    from django.db.models import Q

    from simulate.models import CallExecution, HostedHarnessJob
    from simulate.services.harness_versioning.assembly import (
        release_certify_claim_best_effort,
    )
    from simulate.services.hosted_harness import project_terminal_job_onto_run

    def _fail(job: HostedHarnessJob) -> HostedHarnessLaunchRecoveryOutput:
        job.state = HostedHarnessJob.State.FAILED
        job.current_stage = "failed"
        job.failure = {
            "domain": input.domain or "infrastructure",
            "stage": "acquiring_source",
            "code": input.code or "hosted_launch_failed",
            "message": (
                f"The hosted run could not launch: {input.message}"
                if input.message
                else "The hosted run could not launch after its bounded retries; "
                "no call was attempted."
            ),
        }
        if input.code and not input.retryable:
            # A refusal reads in its own words, not as a stop to run again.
            job.failure["retryable"] = False
        job.terminal_at = timezone.now()
        job.save(
            update_fields=[
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "updated_at",
            ]
        )
        # Keep the launch diagnostic on a person's open calls, independently
        # of the retry guidance that the projection writes to ended_reason.
        metadata = (job.payload or {}).get("metadata") or {}
        if job.test_execution_id and not metadata.get("coding_agent_key_id"):
            CallExecution.no_workspace_objects.filter(
                Q(error_message__isnull=True) | Q(error_message=""),
                test_execution_id=job.test_execution_id,
                status__in=(
                    CallExecution.CallStatus.PENDING,
                    CallExecution.CallStatus.REGISTERED,
                    CallExecution.CallStatus.ONGOING,
                ),
            ).update(error_message=job.failure["message"])
        release_certify_claim_best_effort(job)
        project_terminal_job_onto_run(job, job.terminal_at)
        return HostedHarnessLaunchRecoveryOutput(state=job.state)

    def _recover() -> HostedHarnessLaunchRecoveryOutput:
        from simulate.services.hosted_harness_gateway import HostedHarnessGateway

        with transaction.atomic():
            job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=input.job_id
            )
            if job.state in {
                HostedHarnessJob.State.COMPLETED,
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            }:
                return HostedHarnessLaunchRecoveryOutput(state=job.state)
            # A launch response can be lost with the sandbox still live. Let its
            # attempt protocol finish cleanup before projecting a terminal state.
            attempt = job.attempts.order_by("-attempt_number").first()
            if attempt and attempt.provider_ref and attempt.cleanup_verified_at is None:
                return HostedHarnessLaunchRecoveryOutput(
                    state=job.state, attempt_id=str(attempt.id)
                )
            if job.cancel_requested_at is None:
                return _fail(job)
        # No live sandbox: finish the stop outside the row lock.
        job = HostedHarnessGateway(require_provider=False).cancel(
            job, reason=job.cancel_reason or "user_canceled"
        )
        return HostedHarnessLaunchRecoveryOutput(state=job.state)

    result: HostedHarnessLaunchRecoveryOutput = await _run_db(_recover)
    return result


@activity.defn(name="poll_hosted_harness_attempt")
async def poll_hosted_harness_attempt(
    input: HostedHarnessAttemptInput,
) -> HostedHarnessPollOutput:
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    def _poll() -> tuple[bool, str, bool, bool]:
        attempt = HostedHarnessAttempt.no_workspace_objects.select_related(
            "job", "job__organization"
        ).get(id=input.attempt_id)
        if (
            attempt.job.cancel_requested_at is not None
            and attempt.job.state == HostedHarnessJob.State.CLEANING_UP
        ):
            return False, attempt.job.state, False, True
        job = HostedHarnessGateway().reconcile_completed(attempt)
        if job is None:
            return False, attempt.job.state, False, False
        retryable = job.state == HostedHarnessJob.State.RETRY_WAIT
        return (not retryable), job.state, retryable, False

    done, state, retryable, cancel_requested = await _run_db(_poll)
    return HostedHarnessPollOutput(
        done=done,
        state=state,
        retryable=retryable,
        cancel_requested=cancel_requested,
    )


@activity.defn(name="cancel_hosted_harness_attempt")
async def cancel_hosted_harness_attempt(
    input: HostedHarnessAttemptInput,
) -> HostedHarnessPollOutput:
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.harness_cancel import (
        cleanup_retry_exhausted,
        cleanup_retry_exhausted_for_job,
        record_overdue_cleanup_failure,
        record_overdue_cleanup_failure_for_job,
    )
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    def _cancel() -> str:
        if input.attempt_id:
            attempt = HostedHarnessAttempt.no_workspace_objects.select_related(
                "job", "job__organization"
            ).get(id=input.attempt_id)
            job = attempt.job
        else:
            job = HostedHarnessJob.no_workspace_objects.select_related(
                "organization"
            ).get(id=input.job_id)
        reason = job.cancel_reason or "user_canceled"
        canceled = HostedHarnessGateway(require_provider=False).cancel(
            job, reason=reason, await_seal=True
        )
        return str(canceled.state)

    try:
        state = await _run_db(_cancel)
    except Exception:
        activity.logger.exception(
            "hosted harness cancellation cleanup is still pending; attempt_id=%s job_id=%s",
            input.attempt_id,
            input.job_id,
        )
        exhausted = False
        try:
            if input.attempt_id:
                await _run_db(record_overdue_cleanup_failure, input.attempt_id)
                exhausted = await _run_db(cleanup_retry_exhausted, input.attempt_id)
            elif input.job_id:
                await _run_db(record_overdue_cleanup_failure_for_job, input.job_id)
                exhausted = await _run_db(cleanup_retry_exhausted_for_job, input.job_id)
        except DatabaseError:
            activity.logger.exception(
                "hosted harness cleanup failure not recorded; attempt_id=%s job_id=%s",
                input.attempt_id,
                input.job_id,
            )
        return HostedHarnessPollOutput(
            done=exhausted,
            state=(
                HostedHarnessJob.State.CANCELED
                if exhausted
                else HostedHarnessJob.State.CLEANING_UP
            ),
        )
    done = state in {
        HostedHarnessJob.State.CANCELED,
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
    }
    return HostedHarnessPollOutput(done=done, state=state)


@activity.defn(name="deferred_cancel_hosted_harness_attempt")
async def deferred_cancel_hosted_harness_attempt(
    input: DeferredHostedHarnessCancelInput,
) -> HostedHarnessPollOutput:
    from simulate.tasks.hosted_harness_cancel import (
        run_deferred_cancel_hosted_harness_job,
    )

    result = await _run_db(
        run_deferred_cancel_hosted_harness_job, input.job_id, input.reason
    )
    return HostedHarnessPollOutput(
        done=bool(result.get("done")),
        state=str(result.get("state") or "cleaning_up"),
    )
