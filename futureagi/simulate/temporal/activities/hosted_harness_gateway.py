from __future__ import annotations

import asyncio
import contextlib
import threading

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


async def _run_db_unshared(fn, /, *args, **kwargs):
    """Run a blocking DB/provider call on its own thread so heartbeat checks stay responsive."""

    def _call():
        close_old_connections()
        try:
            return fn(*args, **kwargs)
        finally:
            close_old_connections()

    return await sync_to_async(_call, thread_sensitive=False)()


def _consume_background_launch_exception(task: asyncio.Task[tuple[str, bool]]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        activity.logger.warning(
            "hosted harness background launch unwind failed: %s", exc
        )


def _is_job_cancel_requested(job_id: str) -> bool:
    from simulate.models import HostedHarnessJob

    return bool(
        HostedHarnessJob.no_workspace_objects.filter(
            id=job_id, cancel_requested_at__isnull=False
        ).exists()
    )


async def _wait_for_launch_or_delay(
    launch_task: asyncio.Task[tuple[str, bool]],
    delay_seconds: float,
) -> bool:
    sleep_task = asyncio.create_task(asyncio.sleep(delay_seconds))
    try:
        await asyncio.wait(
            {launch_task, sleep_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if not sleep_task.done():
            sleep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sleep_task
    return launch_task.done()


async def _heartbeat_and_watch_cancel(
    job_id: str,
    cancel_event: threading.Event,
    stop_watcher: threading.Event,
) -> bool:
    """Heartbeat launch_hosted_harness_job and watch DB cancellation within the 15s bound."""
    while not stop_watcher.is_set() and not cancel_event.is_set():
        if activity.in_activity():
            activity.heartbeat("launching")
        try:
            if await _run_db_unshared(_is_job_cancel_requested, job_id):
                cancel_event.set()
                return True
        except Exception:
            activity.logger.warning(
                "hosted harness launch cancel watcher query failed; retrying job_id=%s",
                job_id,
                exc_info=True,
            )
        await asyncio.sleep(_LAUNCH_HEARTBEAT_INTERVAL_SECONDS)
    return cancel_event.is_set()


@activity.defn(name="launch_hosted_harness_job")
async def launch_hosted_harness_job(
    input: HostedHarnessGatewayInput,
) -> HostedHarnessLaunchOutput:
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        LaunchCancelledError,
        launch_cancellation_scope,
    )

    def _launch(cancel_event: threading.Event) -> tuple[str, bool]:
        job = HostedHarnessJob.no_workspace_objects.select_related("organization").get(
            id=input.job_id
        )
        try:
            with launch_cancellation_scope(cancel_event):
                attempt = HostedHarnessGateway().launch(
                    job, endpoint_base_url=input.endpoint_base_url
                )
        except LaunchCancelledError:
            return "", True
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
                return str(current_attempt_id or ""), True
            raise
        canceled = (
            attempt.state == HostedHarnessAttempt.State.CANCELED
            or attempt.job.state == HostedHarnessJob.State.CANCELED
            or attempt.job.cancel_requested_at is not None
            or cancel_event.is_set()
        )
        return str(attempt.id), canceled

    cancel_event = threading.Event()
    stop_watcher = threading.Event()
    launch_task = asyncio.create_task(_run_db_unshared(_launch, cancel_event))
    watcher_task = asyncio.create_task(
        _heartbeat_and_watch_cancel(input.job_id, cancel_event, stop_watcher)
    )
    try:
        while True:
            done, _ = await asyncio.wait(
                {launch_task, watcher_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if launch_task in done:
                attempt_id, canceled = launch_task.result()
                return HostedHarnessLaunchOutput(
                    attempt_id=attempt_id, canceled=canceled
                )
            watcher_canceled = False
            try:
                watcher_canceled = bool(watcher_task.result())
            except Exception:
                activity.logger.warning(
                    "hosted harness launch cancel watcher failed; restarting job_id=%s",
                    input.job_id,
                    exc_info=True,
                )
            if watcher_canceled or cancel_event.is_set():
                break
            if launch_task.done():
                attempt_id, canceled = launch_task.result()
                return HostedHarnessLaunchOutput(
                    attempt_id=attempt_id, canceled=canceled
                )
            if activity.in_activity():
                activity.heartbeat("launching")
            try:
                if await _run_db_unshared(_is_job_cancel_requested, input.job_id):
                    cancel_event.set()
                    break
            except Exception:
                activity.logger.warning(
                    "hosted harness launch cancel fallback query failed; retrying job_id=%s",
                    input.job_id,
                    exc_info=True,
                )
            if await _wait_for_launch_or_delay(
                launch_task, _LAUNCH_HEARTBEAT_INTERVAL_SECONDS
            ):
                attempt_id, canceled = launch_task.result()
                return HostedHarnessLaunchOutput(
                    attempt_id=attempt_id, canceled=canceled
                )
            watcher_task = asyncio.create_task(
                _heartbeat_and_watch_cancel(input.job_id, cancel_event, stop_watcher)
            )
        cancel_event.set()
        try:
            attempt_id, _ = await asyncio.wait_for(
                asyncio.shield(launch_task),
                timeout=_LAUNCH_CANCEL_UNWIND_SECONDS,
            )
            return HostedHarnessLaunchOutput(attempt_id=attempt_id, canceled=True)
        except TimeoutError:
            launch_task.add_done_callback(_consume_background_launch_exception)
            return HostedHarnessLaunchOutput(attempt_id="", canceled=True)
        except Exception:
            activity.logger.warning(
                "hosted harness launch errored while unwinding cancellation; job_id=%s",
                input.job_id,
                exc_info=True,
            )
            return HostedHarnessLaunchOutput(attempt_id="", canceled=True)
    except asyncio.CancelledError:
        cancel_event.set()
        if not launch_task.done():
            launch_task.add_done_callback(_consume_background_launch_exception)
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
        if not watcher_task.done():
            watcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher_task
        elif not watcher_task.cancelled():
            watcher_task.exception()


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
    from simulate.services.hosted_harness import project_terminal_job_onto_run

    def _record() -> HostedHarnessLaunchRecoveryOutput:
        job = HostedHarnessJob.no_workspace_objects.get(id=input.job_id)
        if job.state in {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }:
            return HostedHarnessLaunchRecoveryOutput(state=job.state)
        # If a launch created an attempt, its provider cleanup belongs to the
        # gateway's attempt protocol.  Do not turn an active call into a false
        # terminal job just because the Temporal activity response was lost.
        # An attempt whose sandbox is already verified gone (an earlier attempt of a
        # re-run job) is not that call.
        attempt = job.attempts.order_by("-attempt_number").first()
        if (
            attempt is not None
            and attempt.provider_ref
            and attempt.cleanup_verified_at is None
        ):
            return HostedHarnessLaunchRecoveryOutput(
                state=job.state, attempt_id=str(attempt.id)
            )
        job.state = HostedHarnessJob.State.FAILED
        job.current_stage = "failed"
        job.failure = {
            "domain": input.domain or "infrastructure",
            "stage": "acquiring_source",
            "code": input.code or "hosted_launch_failed",
            "message": (
                f"The hosted run could not launch: {input.message}"
                if input.message
                else "The hosted run could not launch after its bounded retries; no call was attempted."
            ),
        }
        if input.code and not input.retryable:
            # A refusal reads in its own words, not as a stop to run again.
            job.failure["retryable"] = False
        job.terminal_at = timezone.now()
        with transaction.atomic():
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
            if job.test_execution_id and not (
                (job.payload or {}).get("metadata") or {}
            ).get("coding_agent_key_id"):
                CallExecution.no_workspace_objects.filter(
                    Q(error_message__isnull=True) | Q(error_message=""),
                    test_execution_id=job.test_execution_id,
                    status__in=(
                        CallExecution.CallStatus.PENDING,
                        CallExecution.CallStatus.REGISTERED,
                        CallExecution.CallStatus.ONGOING,
                    ),
                ).update(error_message=job.failure["message"])
            project_terminal_job_onto_run(job, job.terminal_at)
        return HostedHarnessLaunchRecoveryOutput(state=job.state)

    result: HostedHarnessLaunchRecoveryOutput = await _run_db(_record)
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
            state="cleaning_up",
        )
    return HostedHarnessPollOutput(done=True, state=state)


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
