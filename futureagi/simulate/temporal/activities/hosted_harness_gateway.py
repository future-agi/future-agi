from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
import threading
from typing import Any

import structlog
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
    DeferredHostedHarnessCancelInput,
    HostedHarnessAttemptInput,
    HostedHarnessCancelWaitingInput,
    HostedHarnessGatewayInput,
    HostedHarnessGatewayOutput,
    HostedHarnessLaunchFailureInput,
    HostedHarnessLaunchOutput,
    HostedHarnessLaunchRecoveryInput,
    HostedHarnessLaunchRecoveryOutput,
    HostedHarnessOfflineRecoveryInput,
    HostedHarnessOfflineRecoveryOutput,
    HostedHarnessPollOutput,
    HostedHarnessSlotAcquireInput,
    HostedHarnessSlotAcquireOutput,
)
from tfc.temporal.common.heartbeat import Heartbeater

logger = structlog.get_logger(__name__)

_OFFLINE_RECOVERY_HEARTBEAT_INTERVAL_SECONDS: float = 15.0


@activity.defn(name="acquire_hosted_harness_slot")
async def acquire_hosted_harness_slot(
    input: HostedHarnessSlotAcquireInput,
) -> HostedHarnessSlotAcquireOutput:
    from simulate.services.sandbox_admission import try_acquire_hosted_job_slot
    from simulate.services.sandbox_limits import OrgSandboxLimitDisabled

    def _acquire() -> HostedHarnessSlotAcquireOutput:
        decision = try_acquire_hosted_job_slot(
            input.job_id,
            create_timeout_seconds=input.create_timeout_seconds,
        )
        return HostedHarnessSlotAcquireOutput(
            admitted=decision.admitted,
            slot_id=decision.slot_id,
            canceled=decision.canceled,
            settled=decision.settled,
            attempt_id=decision.attempt_id,
            retry_after_seconds=decision.retry_after_seconds,
        )

    try:
        result: HostedHarnessSlotAcquireOutput = await _run_db(_acquire)
        return result
    except OrgSandboxLimitDisabled as exc:
        raise ApplicationError(
            exc.message,
            {
                "code": exc.code,
                "message": exc.message,
                "domain": "environment",
                "retryable": False,
            },
            type="OrgSandboxLimitDisabled",
            non_retryable=True,
        ) from exc


@activity.defn(name="cancel_waiting_hosted_harness_job")
async def cancel_waiting_hosted_harness_job(
    input: HostedHarnessCancelWaitingInput,
) -> HostedHarnessGatewayOutput:
    from simulate.models import HostedHarnessJob, SandboxSlot
    from simulate.services.hosted_harness import (
        TERMINAL_JOB_STATES,
        request_cancellation,
    )
    from simulate.services.sandbox_admission import release_pending_slots

    def _cancel_waiting() -> HostedHarnessGatewayOutput:
        job = HostedHarnessJob._base_manager.filter(id=input.job_id).first()
        if job is None or job.deleted:
            release_pending_slots(
                SandboxSlot.Kind.HOSTED_JOB, input.job_id, reason="canceled"
            )
            return HostedHarnessGatewayOutput(
                job_id=input.job_id, state=HostedHarnessJob.State.CANCELED
            )
        if job.state in TERMINAL_JOB_STATES:
            release_pending_slots(
                SandboxSlot.Kind.HOSTED_JOB, input.job_id, reason="canceled"
            )
            return HostedHarnessGatewayOutput(job_id=input.job_id, state=job.state)
        canceled = request_cancellation(job, input.reason)
        if canceled.state != HostedHarnessJob.State.CANCELED:
            from simulate.services.hosted_harness_gateway import HostedHarnessGateway

            canceled = HostedHarnessGateway(require_provider=False).cancel(
                canceled, reason=canceled.cancel_reason or input.reason
            )
        release_pending_slots(
            SandboxSlot.Kind.HOSTED_JOB, input.job_id, reason="canceled"
        )
        return HostedHarnessGatewayOutput(job_id=input.job_id, state=canceled.state)

    result: HostedHarnessGatewayOutput = await _run_db(_cancel_waiting)
    return result


@activity.defn(name="recover_or_release_hosted_harness_launch")
async def recover_or_release_hosted_harness_launch(
    input: HostedHarnessLaunchRecoveryInput,
) -> HostedHarnessLaunchRecoveryOutput:
    """Resume any live attempt after a worker crash, or release the orphaned ACQUIRING slot
    without prematurely failing the job."""
    from django.db import transaction

    from simulate.models import HostedHarnessAttempt, HostedHarnessJob, SandboxSlot
    from simulate.services.hosted_harness import (
        TERMINAL_JOB_STATES,
        attempt_displaced,
    )
    from simulate.services.hosted_harness_gateway import (
        _release_remote_browser_semaphore_best_effort,
    )
    from simulate.services.sandbox_admission import (
        _reconcile_provider,
        delete_provider_sandbox_confirm_gone,
        release_slot,
    )

    def _inspect() -> tuple[
        HostedHarnessLaunchRecoveryOutput,
        str | None,
        str | None,
        HostedHarnessJob | None,
    ]:
        with transaction.atomic():
            job = (
                HostedHarnessJob._base_manager.select_for_update()
                .filter(id=input.job_id)
                .first()
            )
            terminal_job: HostedHarnessJob | None = None
            target_state: str
            if job is None or job.deleted:
                target_state = HostedHarnessJob.State.CANCELED
                release_reason = "canceled"
                terminal_job = job
            elif job.state in TERMINAL_JOB_STATES:
                target_state = job.state
                release_reason = "terminal"
                terminal_job = job
            else:
                attempt = job.attempts.order_by("-attempt_number").first()
                if (
                    attempt
                    and attempt.provider_ref
                    and attempt.cleanup_verified_at is None
                    and not attempt_displaced(attempt, job)
                ):
                    return (
                        HostedHarnessLaunchRecoveryOutput(
                            state=job.state, attempt_id=str(attempt.id)
                        ),
                        None,
                        None,
                        None,
                    )
                target_state = job.state
                release_reason = "pre_attempt_retry"

            if input.slot_id:
                slot = (
                    SandboxSlot._base_manager.filter(id=input.slot_id)
                    .values("state", "provider_ref")
                    .first()
                )
                if (
                    slot is not None
                    and slot["state"] == SandboxSlot.State.ACTIVE
                    and slot["provider_ref"]
                    and not HostedHarnessAttempt.no_workspace_objects.filter(
                        provider_ref=slot["provider_ref"]
                    ).exists()
                ):
                    return (
                        HostedHarnessLaunchRecoveryOutput(state=target_state),
                        str(slot["provider_ref"]),
                        release_reason,
                        terminal_job,
                    )

            release_slot(
                input.slot_id,
                reason=release_reason,
                fence_expired=True,
                allow_active=False,
            )
            return (
                HostedHarnessLaunchRecoveryOutput(state=target_state),
                None,
                None,
                terminal_job,
            )

    def _cleanup_orphan(provider_ref: str, release_reason: str) -> None:
        provider = _reconcile_provider()
        if provider is None:
            return
        try:
            gone = delete_provider_sandbox_confirm_gone(provider, provider_ref)
        except Exception:
            logger.exception(
                "hosted_harness_orphan_sandbox_delete_failed",
                slot_id=input.slot_id,
                provider_ref=provider_ref,
            )
            return
        if gone:
            release_slot(input.slot_id, reason=release_reason, fence_expired=True)

    outcome: HostedHarnessLaunchRecoveryOutput
    orphan_ref: str | None
    release_reason: str | None
    terminal_job: HostedHarnessJob | None
    outcome, orphan_ref, release_reason, terminal_job = await _run_db(_inspect)
    if orphan_ref and release_reason:
        await _run_db(_cleanup_orphan, orphan_ref, release_reason)
    if terminal_job is not None:
        await _run_db(_release_remote_browser_semaphore_best_effort, terminal_job)
    return outcome


@activity.defn(name="launch_hosted_harness_job")
async def launch_hosted_harness_job(
    input: HostedHarnessGatewayInput,
) -> HostedHarnessLaunchOutput:
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_versioning.assembly import CertifyWaitRequired
    from simulate.services.hosted_harness import HostedHarnessError, check_launch_cycle
    from simulate.services.hosted_harness_gateway import (
        HostedHarnessGateway,
        _LaunchCancelled,
    )
    from simulate.services.sandbox_admission import (
        SandboxCapacityDeferred,
        release_slot,
    )

    cancel_event = threading.Event()
    in_temporal_activity = activity.in_activity()

    def _launch() -> HostedHarnessLaunchOutput:
        try:
            job = (
                HostedHarnessJob._base_manager.select_related("organization")
                .filter(id=input.job_id)
                .first()
            )
            if job is None or job.deleted:
                release_slot(
                    input.slot_id,
                    reason="deleted",
                    fence_expired=True,
                    allow_active=False,
                )
                raise ApplicationError(
                    "Hosted harness job was deleted before launch",
                    {
                        "code": "job_deleted",
                        "message": "Hosted harness job was deleted before launch",
                        "domain": "infrastructure",
                        "retryable": False,
                    },
                    type="HostedHarnessNonRetryableError",
                    non_retryable=True,
                )
            check_launch_cycle(job, input.cycle_start)
            gateway = HostedHarnessGateway()
            params = inspect.signature(gateway.launch).parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            launch_kwargs: dict[str, Any] = {
                "endpoint_base_url": input.endpoint_base_url,
            }
            if accepts_var_kw or "slot_id" in params:
                launch_kwargs["slot_id"] = input.slot_id
            if accepts_var_kw or "supports_capacity_deferral" in params:
                launch_kwargs["supports_capacity_deferral"] = (
                    input.supports_capacity_deferral
                )
            if accepts_var_kw or "cancel_event" in params:
                launch_kwargs["cancel_event"] = cancel_event
            try:
                attempt = gateway.launch(job, **launch_kwargs)
            except SandboxCapacityDeferred as deferred:
                return HostedHarnessLaunchOutput(
                    attempt_id=None,
                    capacity_deferred=True,
                    retry_after_seconds=deferred.retry_after_seconds,
                )
            return HostedHarnessLaunchOutput(attempt_id=str(attempt.id))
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
                result: HostedHarnessLaunchOutput = await _run_db(_launch)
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
        # End a refused launch without an automatic retry. Keep the source kind
        # so the build can separately decide whether to offer a manual retry.
        cause: dict[str, Any] = {
            "code": exc.code,
            "message": exc.message,
            "domain": "infrastructure" if exc.retryable else _refusal_domain(exc.code),
            "retryable": exc.retryable,
        }
        if exc.code == "source_archive_too_large" and exc.details:
            cause["source_ref_kind"] = exc.details.get("source_ref_kind", "")
        raise ApplicationError(
            exc.message,
            cause,
            type=exc.code,
            non_retryable=not exc.retryable,
        ) from exc
    if in_temporal_activity and activity.is_cancelled():
        raise asyncio.CancelledError
    return result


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
    from simulate.services.hosted_harness import (
        launch_cycle,
        project_terminal_job_onto_run,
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
            if input.source_ref_kind:
                job.failure["source_ref_kind"] = input.source_ref_kind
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
        from simulate.services.hosted_harness_key_retirement import (
            schedule_job_sandbox_key_retirement,
        )

        schedule_job_sandbox_key_retirement(job.id)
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
        # No launch of the job goes on from here, so a claim it still holds is released.
        release_certify_claim_best_effort(job)
        if metadata.get("benchmark_job"):
            from simulate.services.public_benchmark_runtime.e2b_jobs import (
                reconcile_benchmark_job_failure,
            )

            reconcile_benchmark_job_failure(job)
        project_terminal_job_onto_run(job, job.terminal_at)
        return HostedHarnessLaunchRecoveryOutput(state=job.state)

    def _recover() -> HostedHarnessLaunchRecoveryOutput:
        from simulate.services.hosted_harness import (
            attempt_displaced,
            attempt_replaced,
            later_launch_pending,
        )
        from simulate.services.hosted_harness_gateway import (
            HostedHarnessGateway,
            _release_remote_browser_semaphore_best_effort,
        )
        from simulate.services.sandbox_admission import release_slot

        terminal_job: HostedHarnessJob | None = None
        outcome: HostedHarnessLaunchRecoveryOutput | None = None
        with transaction.atomic():
            job = (
                HostedHarnessJob._base_manager.select_for_update()
                .filter(id=input.job_id)
                .first()
            )
            if job is None or job.deleted:
                release_slot(
                    input.slot_id,
                    reason="canceled",
                    fence_expired=True,
                    allow_active=False,
                )
                terminal_job = job
                outcome = HostedHarnessLaunchRecoveryOutput(
                    state=HostedHarnessJob.State.CANCELED
                )
            elif (
                input.cycle_start is not None and launch_cycle(job) != input.cycle_start
            ):
                from django.core.exceptions import ValidationError

                with contextlib.suppress(ValueError, ValidationError):
                    release_slot(
                        input.slot_id,
                        reason="superseded",
                        fence_expired=True,
                        allow_active=False,
                    )
                return HostedHarnessLaunchRecoveryOutput(state="superseded")
            elif job.state in {
                HostedHarnessJob.State.COMPLETED,
                HostedHarnessJob.State.FAILED,
                HostedHarnessJob.State.CANCELED,
            }:
                release_slot(
                    input.slot_id,
                    reason="terminal",
                    fence_expired=True,
                    allow_active=False,
                )
                terminal_job = job
                outcome = HostedHarnessLaunchRecoveryOutput(state=job.state)
            else:
                # A launch response can be lost with the sandbox still live. Let its
                # attempt protocol finish cleanup before projecting a terminal state.
                attempt = job.attempts.order_by("-attempt_number").first()
                moved_on = attempt_displaced
                if job.cancel_requested_at is not None:
                    # No launch follows a Stop: it ends a superseded attempt as well.
                    moved_on = attempt_replaced
                if (
                    attempt
                    and attempt.provider_ref
                    and attempt.cleanup_verified_at is None
                    and not moved_on(attempt, job)
                ):
                    return HostedHarnessLaunchRecoveryOutput(
                        state=job.state, attempt_id=str(attempt.id)
                    )
                if job.cancel_requested_at is None and later_launch_pending(
                    job.id, input.slot_id
                ):
                    # The job, its claim and its browser slot are a later launch's by
                    # now, which has its own recovery. Only this launch's slot ends.
                    release_slot(
                        input.slot_id,
                        reason="superseded",
                        fence_expired=True,
                        allow_active=False,
                    )
                    return HostedHarnessLaunchRecoveryOutput(state="superseded")
                release_slot(
                    input.slot_id,
                    reason="launch_failed",
                    fence_expired=True,
                    allow_active=False,
                )
                if job.cancel_requested_at is None:
                    outcome = _fail(job)
                    terminal_job = job
        if outcome is not None:
            if terminal_job is not None:
                _release_remote_browser_semaphore_best_effort(terminal_job)
            return outcome
        # No live sandbox: finish the stop outside the row lock.
        assert job is not None
        job = HostedHarnessGateway(require_provider=False).cancel(
            job, reason=job.cancel_reason or "user_canceled"
        )
        return HostedHarnessLaunchRecoveryOutput(state=job.state)

    result: HostedHarnessLaunchRecoveryOutput = await _run_db(_recover)
    return result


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
        if stop_event.is_set():
            return
        latest_progress[0] = dict(details)
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(wakeup.set)

    async def _heartbeat_loop() -> None:
        while not stop_event.is_set():
            activity.heartbeat(latest_progress[0])
            wakeup.clear()
            try:
                async with asyncio.timeout(
                    _OFFLINE_RECOVERY_HEARTBEAT_INTERVAL_SECONDS
                ):
                    await wakeup.wait()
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
        wakeup.set()
        heartbeater.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeater
    return HostedHarnessOfflineRecoveryOutput(completed=completed, has_more=has_more)


@activity.defn(name="cancel_hosted_harness_attempt")
async def cancel_hosted_harness_attempt(
    input: HostedHarnessAttemptInput,
) -> HostedHarnessPollOutput:
    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.harness_cancel import record_overdue_cleanup_failure
    from simulate.services.hosted_harness import attempt_replaced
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
        if attempt_replaced(attempt, job) or (
            attempt.cleanup_verified_at is not None
            and job.cancel_requested_at is None
            and job.state not in ended_states
        ):
            # A stale cancel activity must not stop a job that was already resumed onto
            # a newer attempt or cleared cancellation after cleanup completed. One for a
            # superseded attempt, with none registered after it, is not stale.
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
