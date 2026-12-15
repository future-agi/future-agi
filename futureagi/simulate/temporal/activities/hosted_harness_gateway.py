from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
import threading
from typing import Any

from django.db import DatabaseError, close_old_connections
from django.utils import timezone
from temporalio import activity
from temporalio.exceptions import ApplicationError

from simulate.temporal.activities.hosted_runner import _run_db
from simulate.temporal.constants import HOSTED_HARNESS_LAUNCH_HEARTBEAT_FACTOR
from simulate.temporal.types.hosted_harness_gateway import (
    DEFAULT_POLL_INTERVAL_SECONDS,
    DEFAULT_STEADY_POLL_MAX_SECONDS,
    MAX_POLL_CAP_SECONDS,
    MAX_POLL_INITIAL_SECONDS,
    HostedHarnessAttemptInput,
    HostedHarnessGatewayInput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessOfflineRecoveryInput,
    HostedHarnessOfflineRecoveryOutput,
    HostedHarnessPollOutput,
)
from tfc.temporal.common.heartbeat import Heartbeater


@activity.defn(name="launch_hosted_harness_job")
async def launch_hosted_harness_job(
    input: HostedHarnessGatewayInput,
) -> HostedHarnessLaunchOutput:
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_versioning.assembly import CertifyWaitRequired
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _LaunchCancelled,
    )

    cancel_event = threading.Event()
    in_temporal_activity = activity.in_activity()

    def _launch() -> str:
        try:
            job = HostedHarnessJob.no_workspace_objects.select_related(
                "organization"
            ).get(id=input.job_id)
            gateway = HostedHarnessGateway()
            if "cancel_event" in inspect.signature(gateway.launch).parameters:
                attempt = gateway.launch(
                    job,
                    endpoint_base_url=input.endpoint_base_url,
                    cancel_event=cancel_event,
                )
            else:
                attempt = gateway.launch(job, endpoint_base_url=input.endpoint_base_url)
            return str(attempt.id)
        finally:
            close_old_connections()

    async def _watch_cancel() -> None:
        # Trip cancel_event from Temporal's cancellation event as well as CancelledError
        # / finally below so the worker thread stops even if task cancellation wins first.
        await activity.wait_for_cancelled()
        cancel_event.set()

    watcher: asyncio.Task[None] | None = None
    try:
        async with contextlib.AsyncExitStack() as stack:
            if in_temporal_activity:
                await stack.enter_async_context(
                    Heartbeater(factor=HOSTED_HARNESS_LAUNCH_HEARTBEAT_FACTOR)
                )
                watcher = asyncio.create_task(_watch_cancel())
            try:
                attempt_id = await _run_db(_launch)
            except asyncio.CancelledError:
                cancel_event.set()
                raise
            finally:
                if in_temporal_activity and activity.is_cancelled():
                    cancel_event.set()
                if watcher is not None:
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher
    except CertifyWaitRequired as wait:
        if in_temporal_activity and activity.is_cancelled():
            raise asyncio.CancelledError from None
        return HostedHarnessLaunchOutput(wait_seconds=wait.wait_seconds)
    except _LaunchCancelled:
        if in_temporal_activity and activity.is_cancelled():
            raise asyncio.CancelledError from None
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
    if in_temporal_activity and activity.is_cancelled():
        raise asyncio.CancelledError
    return HostedHarnessLaunchOutput(attempt_id=attempt_id)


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
    from simulate.services.hosted_harness_gateway import (
        _release_remote_browser_semaphore_best_effort,
    )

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
        checkpoint_fields: list[str] = []
        if input.code and not input.retryable:
            # A refusal reads in its own words, not as a stop to run again.
            job.failure["retryable"] = False
            from simulate.services.harness_build_checkpoint import (
                clear_build_checkpoint_on_commit,
            )

            checkpoint_fields = clear_build_checkpoint_on_commit(job)
        job.terminal_at = timezone.now()
        job.save(
            update_fields=[
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "updated_at",
                *checkpoint_fields,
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
        _release_remote_browser_semaphore_best_effort(job)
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

    return await _run_db(_recover)


def _bounded_poll_seconds(
    raw: object, default: float, *, low: float, high: float
) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return min(max(value, low), high)


@activity.defn(name="poll_hosted_harness_attempt")
async def poll_hosted_harness_attempt(
    input: HostedHarnessAttemptInput,
) -> HostedHarnessPollOutput:
    from django.conf import settings

    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.harness_versioning import assembly as bundle_cache
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _OfflineRecoveryDeferred,
        is_fast_simulation_poll_job,
    )

    def _poll() -> HostedHarnessPollOutput:
        attempt = HostedHarnessAttempt.no_workspace_objects.select_related(
            "job", "job__organization"
        ).get(id=input.attempt_id)
        try:
            job, active = HostedHarnessGateway().reconcile_completed_poll(
                attempt,
                defer_offline_recovery=input.defer_offline_recovery,
                skip_offline_recovery=input.skip_offline_recovery,
            )
        except _OfflineRecoveryDeferred:
            return HostedHarnessPollOutput(
                done=False,
                state=attempt.job.state,
                retryable=False,
                active=True,
                event_watermark=int(attempt.event_watermark or 0),
                needs_offline_recovery=True,
            )
        watermark = int(attempt.event_watermark or 0)
        if job is None:
            attempt.refresh_from_db(fields=["terminal_event_received"])
            attempt.job.refresh_from_db(fields=["payload"])
            steady_state = is_fast_simulation_poll_job(
                attempt.job
            ) and not bundle_cache.wants_fill(attempt.job, attempt.attempt_number)
            poll_initial: float | None = None
            poll_max: float | None = None
            if steady_state:
                poll_initial = _bounded_poll_seconds(
                    getattr(
                        settings,
                        "HOSTED_HARNESS_SIM_POLL_INITIAL_SECONDS",
                        DEFAULT_POLL_INTERVAL_SECONDS,
                    ),
                    DEFAULT_POLL_INTERVAL_SECONDS,
                    low=1.0,
                    high=MAX_POLL_INITIAL_SECONDS,
                )
                poll_max = _bounded_poll_seconds(
                    getattr(
                        settings,
                        "HOSTED_HARNESS_SIM_POLL_MAX_SECONDS",
                        DEFAULT_STEADY_POLL_MAX_SECONDS,
                    ),
                    max(poll_initial, DEFAULT_STEADY_POLL_MAX_SECONDS),
                    low=poll_initial,
                    high=MAX_POLL_CAP_SECONDS,
                )
            return HostedHarnessPollOutput(
                done=False,
                state=attempt.job.state,
                retryable=False,
                active=active,
                event_watermark=watermark,
                steady_state=steady_state,
                terminal_pending=bool(attempt.terminal_event_received),
                poll_initial_seconds=poll_initial,
                poll_max_seconds=poll_max,
                needs_offline_recovery=False,
            )
        retryable = job.state in (
            HostedHarnessJob.State.RETRY_WAIT,
            HostedHarnessJob.State.QUEUED,
        )
        return HostedHarnessPollOutput(
            done=not retryable,
            state=job.state,
            retryable=retryable,
            active=active,
            event_watermark=watermark,
            needs_offline_recovery=False,
        )

    result: HostedHarnessPollOutput = await _run_db(_poll)
    return result


@activity.defn(name="recover_hosted_harness_offline_delivery")
async def recover_hosted_harness_offline_delivery(
    input: HostedHarnessOfflineRecoveryInput,
) -> HostedHarnessOfflineRecoveryOutput:
    from simulate.models import HostedHarnessAttempt
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import (
        _OFFLINE_RECOVERY_CHUNK_ENTRIES,
        HostedHarnessGateway,
    )

    loop = asyncio.get_running_loop()
    stop_event = threading.Event()
    wakeup = asyncio.Event()
    latest_progress: list[dict[str, Any]] = [{"phase": "starting"}]

    def _on_progress(details: dict[str, Any]) -> None:
        latest_progress[0] = dict(details)
        loop.call_soon_threadsafe(wakeup.set)

    async def _heartbeat_loop() -> None:
        while True:
            activity.heartbeat(latest_progress[0])
            wakeup.clear()
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=15.0)
            except TimeoutError:
                continue

    def _recover() -> tuple[bool, bool]:
        attempt = HostedHarnessAttempt.no_workspace_objects.select_related(
            "job", "job__organization"
        ).get(id=input.attempt_id)
        chunk_limit = (
            max(1, int(input.max_entries))
            if input.max_entries is not None
            else _OFFLINE_RECOVERY_CHUNK_ENTRIES
        )
        return HostedHarnessGateway().recover_offline_delivery_chunk(
            attempt,
            heartbeat=_on_progress,
            max_entries=chunk_limit,
            stop_event=stop_event,
        )

    heartbeater = asyncio.create_task(_heartbeat_loop())
    try:
        completed, has_more = await _run_db(_recover)
    except asyncio.CancelledError:
        stop_event.set()
        raise
    except HostedHarnessError as exc:
        if not exc.retryable:
            raise ApplicationError(
                exc.message,
                type=exc.code,
                non_retryable=True,
            ) from exc
        raise
    finally:
        stop_event.set()
        heartbeater.cancel()
        try:
            await heartbeater
        except asyncio.CancelledError:
            pass
    return HostedHarnessOfflineRecoveryOutput(completed=completed, has_more=has_more)


@activity.defn(name="cancel_hosted_harness_attempt")
async def cancel_hosted_harness_attempt(
    input: HostedHarnessAttemptInput,
) -> HostedHarnessPollOutput:
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.harness_cancel import record_overdue_cleanup_failure
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    def _cancel() -> str:
        attempt = HostedHarnessAttempt.no_workspace_objects.select_related(
            "job", "job__organization"
        ).get(id=input.attempt_id)
        job = attempt.job
        ended_states = {
            HostedHarnessJob.State.CANCELED,
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
        }
        if attempt.attempt_number < job.current_attempt_number or (
            attempt.cleanup_verified_at is not None
            and job.cancel_requested_at is None
            and job.state not in ended_states
        ):
            # A stale cancel activity must not stop a job that was already resumed onto
            # a newer attempt or cleared cancellation after cleanup completed.
            return str(HostedHarnessJob.State.CANCELED)
        reason = job.cancel_reason or "user_canceled"
        job = HostedHarnessGateway(require_provider=False).cancel(
            job, reason=reason, await_seal=True, attempt_id=attempt.id
        )
        return str(job.state)

    try:
        state = await _run_db(_cancel)
    except Exception:
        activity.logger.exception(
            "hosted harness cancellation cleanup is still pending; attempt_id=%s",
            input.attempt_id,
        )
        try:
            await _run_db(record_overdue_cleanup_failure, input.attempt_id)
        except DatabaseError:
            activity.logger.exception(
                "hosted harness cleanup failure not recorded; attempt_id=%s",
                input.attempt_id,
            )
        return HostedHarnessPollOutput(
            done=False,
            state="cleaning_up",
        )
    done = state in {
        HostedHarnessJob.State.CANCELED,
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
    }
    return HostedHarnessPollOutput(done=done, state=state)
