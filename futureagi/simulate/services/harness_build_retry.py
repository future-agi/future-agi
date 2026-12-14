"""Start a stopped first build again, from its approved design and whatever it froze."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

import structlog
from django.db import transaction
from django.utils import timezone

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import HostedHarnessJob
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

logger = structlog.get_logger(__name__)

ResumePoint = Literal["start", "checks"]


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


def _refuse_while_workflow_exits(job: HostedHarnessJob) -> None:
    """Refuse while the stopped build's gateway workflow is still returning. Its job
    turns terminal before the workflow returns, and starting the same id again then
    attaches to the exiting run, which launches nothing and leaves the build Queued."""
    from simulate.temporal.client import hosted_harness_gateway_workflow_running

    try:
        workflow_running = hosted_harness_gateway_workflow_running(str(job.id))
    except Exception as exc:
        raise HostedHarnessError(
            "scheduler_unavailable",
            "The build could not start again; try again in a moment",
            status_code=503,
            retryable=True,
        ) from exc
    if workflow_running:
        raise HostedHarnessError(
            "build_still_stopping",
            "This build is still stopping; try again in a moment",
            status_code=409,
        )


def resume_point(job: HostedHarnessJob) -> ResumePoint:
    """Where a retry starts: the release checks once the world and scenarios were
    frozen, since the next launch reuses them; otherwise the start of the build."""
    metadata = (job.payload or {}).get("metadata") or {}
    return "checks" if metadata.get("authoring_object_key") else "start"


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
    job: HostedHarnessJob, *, user: User, base_url: str, request: Any = None
) -> tuple[HostedHarnessJob, ResumePoint]:
    """Queue a failed build again and start its workflow. A build whose agent could
    not be read reads it again, and waits for its design to be approved. Refused
    with 409 for a run, a build that is not stopped, a reading that failed for good, a
    build whose previous workflow is still returning, or a version read as a browser
    agent, and with 503 when Temporal can't be asked or the workflow could not start,
    in which case the build is failed again with the failure it had."""
    from simulate.services.harness_agent_versions import _side_row, browser_gate
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    require_harness_authoring(str(job.organization_id))
    if job.environment_id is None:
        from simulate.services.hosted_harness import _refuse_if_saved_telephony_paused

        # Before any write: a re-queued Vapi or phone build would only fail at launch.
        _refuse_if_saved_telephony_paused(job.payload or {})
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
        previous = {
            "state": locked.state,
            "current_stage": locked.current_stage,
            "cancel_requested_at": locked.cancel_requested_at,
            "cancel_reason": locked.cancel_reason,
        }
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
        point: ResumePoint = "start" if reread else resume_point(locked)
        if reread:
            reopen_reading(locked)
            _read_sources_again(request, locked)
        else:
            # Asked before the job turns Queued, so a refusal leaves it stopped.
            _refuse_while_workflow_exits(locked)
            # The stored job is sent again as it is: check its agent the way a
            # new build is checked, completing it only from its pinned version.
            changed = _checked_agent(locked)
            locked.state = HostedHarnessJob.State.QUEUED
            locked.current_stage = "queued"
            locked.failure = None
            locked.terminal_at = None
            locked.cancel_requested_at = None
            locked.cancel_reason = None
            locked.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "failure",
                    "terminal_at",
                    "cancel_requested_at",
                    "cancel_reason",
                    *(["payload"] if changed else []),
                    "updated_at",
                ]
            )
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
                reverted.failure = previous_failure
                reverted.terminal_at = previous_end or timezone.now()
                reverted.save(
                    update_fields=[
                        *previous,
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
    )
    return locked, point
