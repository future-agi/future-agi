"""Start a stopped first build again, from its approved design and whatever it froze."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog
from django.db import transaction
from django.utils import timezone

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import HostedHarnessJob
from simulate.services.harness_build_checkpoint import (
    BUILD_CHECKPOINT_KEY,
    BUILD_RESUME_KEY,
    ResumePoint,
    build_checkpoint_of,
    build_parked,
    normalize_resume_point,
    parked_build_attempt_stopping,
)
from simulate.services.harness_design_review import (
    APPROVED,
    READING_FAILED,
    fail_design_reading,
    fail_stale_reading,
    reopen_reading,
    stored_review,
)
from simulate.services.harness_reviewed_builds import sourced
from simulate.services.hosted_harness import HostedHarnessError

if TYPE_CHECKING:
    from accounts.models.user import User
    from simulate.services.harness_build_inputs import AppliedBuildInputs

logger = structlog.get_logger(__name__)


def retryable(job: HostedHarnessJob) -> bool:
    """A failed environment build, not one of its runs, unless reading its agent
    failed in a way trying again won't fix; or a build the user stopped after its
    design was approved, or that had no design to approve."""
    return (
        job.environment_id is None
        and _stopped(job)
        and not _read_for_good(job)
        and not _sources_unaccepted(job)
        and not _design_unapproved(job)
    )


def _stopped(job: HostedHarnessJob) -> bool:
    if job.state == HostedHarnessJob.State.FAILED:
        return True
    if build_parked(job):
        return True
    return job.state == HostedHarnessJob.State.CANCELED and _stopped_by_user(job)


def _stopped_by_user(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    return (
        job.cancel_reason == USER_CANCELED
        and not job.deleted
        and (review is None or review.get("status") == APPROVED)
    )


def _reading_failed(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    return review is not None and review.get("status") == READING_FAILED


def _design_unapproved(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    return review is not None and review.get("status") not in (
        APPROVED,
        READING_FAILED,
    )


def _read_for_good(job: HostedHarnessJob) -> bool:
    return _reading_failed(job) and (job.failure or {}).get("retryable") is False


def _sources_unaccepted(job: HostedHarnessJob) -> bool:
    metadata = (job.payload or {}).get("metadata") or {}
    return (
        sourced(job)
        and not metadata.get("build_source_pin")
        and not _reading_failed(job)
    )


def _read_sources_again(request: Any, job: HostedHarnessJob) -> None:
    from rest_framework.exceptions import PermissionDenied

    from simulate.services.harness_design_review_sources import read_sources_again

    if not sourced(job):
        return
    if request is None:
        raise _sources_unreadable("no_request")
    try:
        read_sources_again(request, job)
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        raise _sources_unreadable(exc.code) from exc
    except PermissionDenied as exc:
        raise _sources_unreadable("source_access_denied") from exc
    job.refresh_from_db()


def _sources_unreadable(cause: str) -> HostedHarnessError:
    return HostedHarnessError(
        "build_retry_sources_unreadable",
        "This build's files or Knowledge Base can't be read again; "
        "build again and choose its sources",
        status_code=409,
        details={"cause": cause},
    )


def _checked_agent(job: HostedHarnessJob) -> bool:
    """Refuse, naming the version, a stored LiveKit or phone agent its pinned version
    can't complete; put a completed one on the job. Whether the job changed."""
    from simulate.services.connected_agent_config import stored_job_agent

    stored = (job.payload or {}).get("agent")
    agent = stored_job_agent(job)
    if agent is None or agent == stored:
        return False
    job.payload = {**job.payload, "agent": agent}
    return True


def resume_point(job: HostedHarnessJob) -> ResumePoint:
    """Where a retry or resume starts: the release checks once the world and scenarios were
    frozen; otherwise the verified partial checkpoint stage (world, scenarios, or
    validation) if one was captured; otherwise the start of the build."""
    metadata = (job.payload or {}).get("metadata") or {}
    if metadata.get("authoring_object_key"):
        return "checks"
    checkpoint = build_checkpoint_of(job)
    if checkpoint and checkpoint.get("object_key"):
        stage = normalize_resume_point(checkpoint.get("resume_stage"))
        if stage in ("world", "scenarios", "validation", "checks"):
            return stage
    return "start"


def _fresh_deadline(job: HostedHarnessJob) -> Any:
    runtime = (job.payload or {}).get("runtime") or {}
    duration = int(runtime.get("max_duration_seconds") or 3600)
    return timezone.now() + timedelta(seconds=max(duration, 600))


def _prepare_resume_metadata(
    locked: HostedHarnessJob,
    *,
    point: ResumePoint,
    start_over: bool,
) -> tuple[dict[str, Any], str | None]:
    """Update build_resume / attempt_cycle_start metadata and return ``(payload, orphan_key)``."""
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    orphan_key: str | None = None
    now = timezone.now()
    if start_over:
        existing_cp = metadata.pop(BUILD_CHECKPOINT_KEY, None)
        if isinstance(existing_cp, dict) and existing_cp.get("object_key"):
            orphan_key = str(existing_cp["object_key"])
        metadata.pop(BUILD_RESUME_KEY, None)
    else:
        metadata[BUILD_RESUME_KEY] = {
            "resume_stage": point,
            "resumed_at": now.isoformat(),
        }
        existing_cp = metadata.get(BUILD_CHECKPOINT_KEY)
        if isinstance(existing_cp, dict):
            metadata[BUILD_CHECKPOINT_KEY] = {
                **existing_cp,
                "input_request": None,
                "resume_stage": point,
            }
    metadata["attempt_cycle_start"] = int(locked.current_attempt_number or 0) + 1
    payload["metadata"] = metadata
    return payload, orphan_key


def _read_again(
    job: HostedHarnessJob, previous_failure: dict[str, Any], *, user: User
) -> tuple[HostedHarnessJob, ResumePoint]:
    from simulate.tasks.harness_agent_versions import schedule_design_reading

    try:
        schedule_design_reading(str(job.id))
    except Exception as exc:
        fail_design_reading(
            str(job.id),
            code=str(previous_failure.get("code") or "scheduler_unavailable"),
            message=str(
                previous_failure.get("message")
                or "Reading the agent couldn't start. Build again."
            ),
            retryable=True,
        )
        logger.warning(
            "hosted_build_reading_retry_not_started",
            environment_id=str(job.id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "scheduler_unavailable",
            "The build could not start again; try again in a moment",
            status_code=503,
        ) from exc
    logger.info(
        "hosted_build_retried",
        environment_id=str(job.id),
        user_id=str(user.pk or ""),
        resume_from="start",
        reading=True,
    )
    return job, "start"


def retry_failed_build(
    job: HostedHarnessJob,
    *,
    user: User,
    base_url: str,
    request: Any = None,
    start_over: bool = False,
) -> tuple[HostedHarnessJob, ResumePoint]:
    """Queue a stopped or parked build again and start its workflow. A build whose agent could
    not be read reads it again, and waits for its design to be approved. Refused
    with 409 for a run, a build that is not stopped, a reading that failed for good, or
    a version read as a browser agent, and with 503 when the workflow could not start,
    in which case the build is reverted to its previous state."""
    from simulate.services.harness_agent_versions import _side_row, browser_gate
    from simulate.services.harness_releases import _remove
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    require_harness_authoring(str(job.organization_id))
    # A version read as a browser agent would fail its sandbox the same way again.
    browser_gate(_side_row(job.agent_version_id) if job.agent_version_id else None)
    fail_stale_reading(job)
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if locked.environment_id is not None:
            raise HostedHarnessError(
                "build_retry_not_a_build",
                "Only an environment's build can be tried again; start a new run instead",
                status_code=409,
            )
        if not _stopped(locked):
            raise HostedHarnessError(
                "build_retry_not_failed",
                f"Only a stopped build can be tried again; this one is {locked.state}",
                status_code=409,
            )
        if parked_build_attempt_stopping(locked):
            raise HostedHarnessError(
                "build_still_stopping",
                "The previous build attempt is still stopping. Try again in a moment.",
                status_code=409,
            )
        previous = {
            "state": locked.state,
            "current_stage": locked.current_stage,
            "cancel_requested_at": locked.cancel_requested_at,
            "cancel_reason": locked.cancel_reason,
            "deadline_at": locked.deadline_at,
        }
        previous_payload = dict(locked.payload or {})
        previous_failure, previous_end = locked.failure, locked.terminal_at
        if _read_for_good(locked):
            raise HostedHarnessError(
                "build_retry_not_retryable",
                "Reading the agent failed in a way trying again won't fix; "
                "change the agent and build again",
                status_code=409,
            )
        if _sources_unaccepted(locked):
            raise HostedHarnessError(
                "build_retry_sources_unaccepted",
                "This build's sources were never accepted; build again and "
                "review them with the design",
                status_code=409,
            )
        if _design_unapproved(locked):
            raise HostedHarnessError(
                "build_retry_design_not_approved",
                "This build's design was never approved; build again and "
                "approve its design",
                status_code=409,
            )
        from simulate.services.connected_agent_config import refuse_unready_pin

        # A LiveKit or phone version whose check never passed is built again
        # by no retry, as no new build of it is.
        refuse_unready_pin(locked)
        reread = _reading_failed(locked)
        point: ResumePoint = (
            "start" if (reread or start_over) else resume_point(locked)
        )
        if reread:
            reopen_reading(locked)
            _read_sources_again(request, locked)
        else:
            # The stored job is sent again as it is: check its agent the way a
            # new build is checked, completing it only from its pinned version.
            _checked_agent(locked)
            updated_payload, orphan_key = _prepare_resume_metadata(
                locked, point=point, start_over=start_over
            )
            locked.payload = updated_payload
            locked.state = HostedHarnessJob.State.QUEUED
            locked.current_stage = "queued"
            locked.failure = None
            locked.terminal_at = None
            locked.cancel_requested_at = None
            locked.cancel_reason = None
            locked.deadline_at = _fresh_deadline(locked)
            locked.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "failure",
                    "terminal_at",
                    "cancel_requested_at",
                    "cancel_reason",
                    "deadline_at",
                    "payload",
                    "updated_at",
                ]
            )
            if orphan_key:
                transaction.on_commit(lambda key=orphan_key: _remove(key))
    if reread:
        return _read_again(locked, previous_failure or {}, user=user)
    retry = locked.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(locked.id),
            base_url,
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception as exc:
        with transaction.atomic():
            reverted = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=locked.id
            )
            if reverted.state == HostedHarnessJob.State.QUEUED:
                for field, value in previous.items():
                    setattr(reverted, field, value)
                reverted.payload = previous_payload
                reverted.failure = previous_failure
                reverted.terminal_at = previous_end
                reverted.save(
                    update_fields=[
                        *previous,
                        "payload",
                        "failure",
                        "terminal_at",
                        "updated_at",
                    ]
                )
        logger.warning(
            "hosted_build_retry_not_started",
            environment_id=str(locked.id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "scheduler_unavailable",
            "The build could not start again; try again in a moment",
            status_code=503,
        ) from exc
    logger.info(
        "hosted_build_retried",
        environment_id=str(locked.id),
        user_id=str(user.pk or ""),
        resume_from=point,
        start_over=start_over,
    )
    return locked, point


def _require_resumable(job: HostedHarnessJob) -> None:
    if not _stopped(job):
        raise HostedHarnessError(
            "build_resume_not_paused",
            f"Only a paused or stopped build can be resumed; this one is {job.state}.",
            status_code=409,
        )
    if parked_build_attempt_stopping(job):
        raise HostedHarnessError(
            "build_still_stopping",
            "The previous build attempt is still stopping. Try again in a moment.",
            status_code=409,
        )


def resume_build_with_inputs(
    job: HostedHarnessJob,
    *,
    inputs: dict[str, Any],
    user: User,
    base_url: str,
    request: Any = None,
    start_over: bool = False,
    validate_live: bool = True,
) -> tuple[HostedHarnessJob, ResumePoint, AppliedBuildInputs]:
    """Validate user inputs (including live credential probes), persist them (creating
    a new ``AgentVersion`` when agent credentials/config changed), and resume the build
    from the exact stopped stage."""
    from simulate.services.harness_agent_versions import _side_row, browser_gate
    from simulate.services.harness_build_inputs import validate_and_apply_build_inputs
    from simulate.services.harness_releases import _remove
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    require_harness_authoring(str(job.organization_id))
    browser_gate(_side_row(job.agent_version_id) if job.agent_version_id else None)
    fail_stale_reading(job)

    if job.environment_id is not None:
        raise HostedHarnessError(
            "build_resume_not_a_build",
            "Only an environment build can be resumed with inputs.",
            status_code=409,
        )
    _require_resumable(job)
    if _read_for_good(job):
        raise HostedHarnessError(
            "build_retry_not_retryable",
            "Reading the agent failed in a way resuming won't fix; change the agent and build again.",
            status_code=409,
        )
    if _sources_unaccepted(job):
        raise HostedHarnessError(
            "build_retry_sources_unaccepted",
            "This build's sources were never accepted; build again and review them with the design.",
            status_code=409,
        )
    if _design_unapproved(job):
        raise HostedHarnessError(
            "build_retry_design_not_approved",
            "This build's design was never approved; build again and approve its design.",
            status_code=409,
        )

    applied = validate_and_apply_build_inputs(
        job,
        inputs=inputs,
        user=user,
        validate_live=validate_live,
        guard=_require_resumable,
    )

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        _require_resumable(locked)
        from simulate.services.connected_agent_config import refuse_unready_pin

        refuse_unready_pin(locked)
        reread = _reading_failed(locked)
        previous = {
            "state": locked.state,
            "current_stage": locked.current_stage,
            "cancel_requested_at": locked.cancel_requested_at,
            "cancel_reason": locked.cancel_reason,
            "deadline_at": locked.deadline_at,
        }
        previous_payload = dict(locked.payload or {})
        previous_failure, previous_end = locked.failure, locked.terminal_at

        point: ResumePoint = "start" if (reread or start_over) else resume_point(locked)
        if reread:
            reopen_reading(locked)
            _read_sources_again(request, locked)
        else:
            _checked_agent(locked)
            updated_payload, orphan_key = _prepare_resume_metadata(
                locked, point=point, start_over=start_over
            )
            locked.payload = updated_payload
            locked.state = HostedHarnessJob.State.QUEUED
            locked.current_stage = "queued"
            locked.failure = None
            locked.terminal_at = None
            locked.cancel_requested_at = None
            locked.cancel_reason = None
            locked.deadline_at = _fresh_deadline(locked)
            locked.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "failure",
                    "terminal_at",
                    "cancel_requested_at",
                    "cancel_reason",
                    "deadline_at",
                    "payload",
                    "updated_at",
                ]
            )
            if orphan_key:
                transaction.on_commit(lambda key=orphan_key: _remove(key))

    if reread:
        reread_job, reread_point = _read_again(
            locked, previous_failure or {}, user=user
        )
        return reread_job, reread_point, applied
    retry = locked.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(locked.id),
            base_url,
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception as exc:
        with transaction.atomic():
            reverted = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=locked.id
            )
            if reverted.state == HostedHarnessJob.State.QUEUED:
                for field, value in previous.items():
                    setattr(reverted, field, value)
                reverted.payload = previous_payload
                reverted.failure = previous_failure
                reverted.terminal_at = previous_end
                reverted.save(
                    update_fields=[
                        *previous,
                        "payload",
                        "failure",
                        "terminal_at",
                        "updated_at",
                    ]
                )
        logger.warning(
            "hosted_build_resume_not_started",
            environment_id=str(locked.id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "scheduler_unavailable",
            "The build could not resume right now; your validated inputs were saved. Try again in a moment.",
            status_code=503,
        ) from exc

    logger.info(
        "hosted_build_resumed",
        environment_id=str(locked.id),
        user_id=str(user.pk or ""),
        resume_from=point,
        start_over=start_over,
        new_agent_version_id=applied.new_agent_version_id,
        configured_env_names=list(applied.configured_env_names),
        configured_file_names=list(applied.configured_file_names),
        updated_config_keys=list(applied.updated_config_keys),
    )
    return locked, point, applied
