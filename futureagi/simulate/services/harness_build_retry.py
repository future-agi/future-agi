"""Start a stopped first build again, from its approved design and whatever it froze."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import structlog
from django.db import transaction
from django.utils import timezone

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import HostedHarnessJob
from simulate.services.harness_build_checkpoint import (
    BUILD_CHECKPOINT_KEY,
    BUILD_RESUME_KEY,
    MAX_BUILD_INPUT_ROUNDS,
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
from simulate.services.harness_held_builds import ended_at_hold
from simulate.services.harness_reviewed_builds import sourced
from simulate.services.hosted_harness import (
    HOSTED_JOB_SCHEMA_VERSION,
    HostedHarnessError,
    next_run_cycle,
    revoke_prior_attempt_credentials,
)

_NON_HARNESS_JOB_SCHEMAS = frozenset({"futureagi.skills-native-run.v1"})


def _is_harness_build_schema(job: HostedHarnessJob) -> bool:
    schema = getattr(job, "schema_version", HOSTED_JOB_SCHEMA_VERSION)
    return schema not in _NON_HARNESS_JOB_SCHEMAS


if TYPE_CHECKING:
    from accounts.models.user import User
    from simulate.services.harness_build_inputs import (
        AppliedBuildInputs,
        ProbedBuildInputs,
    )

logger = structlog.get_logger(__name__)

_FROZEN_SOURCE_CODES = (
    "github_repository_invalid",
    "github_ref_invalid",
    "github_commit_mismatch",
)


def is_build_parked(job: HostedHarnessJob) -> bool:
    """Whether ``job`` is paused waiting on a typed build question."""
    return job.state == HostedHarnessJob.State.PARKED and bool(
        ((job.payload or {}).get("metadata") or {}).get("build_parked")
    )


def resumable_parked_build(job: HostedHarnessJob) -> bool:
    """Whether a parked build can be resumed once its open build question is answered."""
    return (
        job.environment_id is None
        and is_build_parked(job)
        and not job.deleted
        and job.cancel_requested_at is None
    )


def retryable(job: HostedHarnessJob) -> bool:
    """A failed environment build, not one of its runs, unless reading its agent
    failed in a way trying again won't fix; or a build the user stopped after its
    design was approved, or that had no design to approve. A build parked for a
    typed question is resumable, not retryable."""
    return (
        _is_harness_build_schema(job)
        and job.environment_id is None
        and _stopped(job)
        and not _read_for_good(job)
        and not _frozen_source_refused(job)
        and not _sources_unaccepted(job)
        and not _design_unapproved(job)
        and not is_build_parked(job)
        and not ended_at_hold(job)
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


def _failure_details(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _read_for_good(job: HostedHarnessJob) -> bool:
    return (
        _reading_failed(job) and _failure_details(job.failure).get("retryable") is False
    )


def _frozen_source_refused(job: HostedHarnessJob) -> bool:
    failure = _failure_details(job.failure)
    if (
        job.state != HostedHarnessJob.State.FAILED
        or failure.get("retryable") is not False
    ):
        return False
    code = failure.get("code")
    if code != "source_archive_too_large":
        return code in _FROZEN_SOURCE_CODES

    source = (job.payload or {}).get("source") or {}
    if source.get("kind") != "github" or source.get("commit_sha"):
        return True
    ref_kind = failure.get("source_ref_kind")
    if ref_kind:
        return str(ref_kind) != "branch"
    # Older failures did not keep the resolved kind of a short name.
    ref = source.get("ref") or "HEAD"
    if ref.startswith("refs/"):
        return not ref.startswith("refs/heads/")
    return re.fullmatch(r"[0-9a-fA-F]{40}", ref) is not None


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
    except Exception as exc:  # noqa: BLE001 - Temporal client errors vary by transport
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
            retryable=True,
        )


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
    metadata.update(next_run_cycle(locked))
    payload["metadata"] = metadata
    return payload, orphan_key


def _require_retryable_job(
    job: HostedHarnessJob,
    *,
    for_resume: bool = False,
    start_over: bool = False,
) -> None:
    if job.environment_id is not None or not _is_harness_build_schema(job):
        if for_resume:
            raise HostedHarnessError(
                "build_resume_not_a_build",
                "Only an environment build can be resumed with inputs.",
                status_code=409,
            )
        raise HostedHarnessError(
            "build_retry_not_a_build",
            "Only an environment's build can be tried again; start a new run instead",
            status_code=409,
        )
    if not _stopped(job):
        if for_resume:
            raise HostedHarnessError(
                "build_resume_not_paused",
                f"Only a paused or stopped build can be resumed; this one is {job.state}.",
                status_code=409,
            )
        raise HostedHarnessError(
            "build_retry_not_failed",
            f"Only a stopped build can be tried again; this one is {job.state}",
            status_code=409,
        )
    if parked_build_attempt_stopping(job):
        raise HostedHarnessError(
            "build_still_stopping",
            "The previous build attempt is still stopping. Try again in a moment.",
            status_code=409,
            retryable=True,
        )
    if _read_for_good(job):
        raise HostedHarnessError(
            "build_retry_not_retryable",
            "Reading the agent failed in a way trying again won't fix; "
            "change the agent and build again",
            status_code=409,
        )
    if _sources_unaccepted(job):
        raise HostedHarnessError(
            "build_retry_sources_unaccepted",
            "This build's sources were never accepted; build again and "
            "review them with the design",
            status_code=409,
        )
    if ended_at_hold(job):
        raise HostedHarnessError(
            "build_retry_version_not_checked",
            "This build's agent version never passed its check; build again"
            " from a version that passed",
            status_code=409,
        )
    if _design_unapproved(job):
        raise HostedHarnessError(
            "build_retry_design_not_approved",
            "This build's design was never approved; build again and "
            "approve its design",
            status_code=409,
        )
    if _frozen_source_refused(job):
        raise HostedHarnessError(
            "build_retry_not_retryable",
            "Change the source inputs and start a new build",
            status_code=409,
        )
    checkpoint = build_checkpoint_of(job) or {}
    if not start_over and int(checkpoint.get("rounds") or 0) > MAX_BUILD_INPUT_ROUNDS:
        raise HostedHarnessError(
            "build_input_rounds_exceeded",
            f"The build paused for missing inputs more than {MAX_BUILD_INPUT_ROUNDS} times.",
            status_code=409,
        )


def _read_again(
    job: HostedHarnessJob, previous_failure: dict[str, Any], *, user: User
) -> tuple[HostedHarnessJob, ResumePoint]:
    from simulate.tasks.harness_agent_versions import schedule_design_reading

    try:
        schedule_design_reading(str(job.id))
    except Exception as exc:  # noqa: BLE001 - scheduler/broker failures surface as 503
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


def _queue_and_start(
    job: HostedHarnessJob,
    *,
    user: User,
    base_url: str,
    request: Any = None,
    start_over: bool = False,
    probed: ProbedBuildInputs | None = None,
) -> tuple[HostedHarnessJob, ResumePoint, AppliedBuildInputs | None]:
    """Lock the job, optionally persist validated inputs, verify readiness, queue, and launch.

    Input persistence, readiness checks (``refuse_unready_pin``), and queueing run inside
    ONE ``transaction.atomic()`` block so a 409 rolls back any newly created
    ``AgentVersion`` and re-pin. Any ``start_over`` checkpoint object is deleted only
    after the workflow launch succeeds, so a 503 revert never leaves a dangling reference.
    """
    from simulate.services.connected_agent_config import refuse_unready_pin
    from simulate.services.harness_agent_versions import browser_gate, version_runtime
    from simulate.services.harness_build_inputs import persist_build_inputs
    from simulate.services.harness_releases import _remove
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    for_resume = probed is not None
    applied: AppliedBuildInputs | None = None
    orphan_key: str | None = None

    if job.environment_id is None:
        from simulate.services.hosted_harness import _refuse_if_saved_telephony_paused

        # Before any write: a re-queued Vapi or phone build would only fail at launch.
        _refuse_if_saved_telephony_paused(job.payload or {})
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("agent_version__agent_definition")
            .get(id=job.id)
        )
        _require_retryable_job(locked, for_resume=for_resume, start_over=start_over)
        browser_gate(
            version_runtime(locked.agent_version_id)
            if locked.agent_version_id
            else None
        )
        if probed is not None:
            applied = persist_build_inputs(locked, probed, user=user)

        # A LiveKit or phone version whose check never passed is built again
        # by no retry or resume, as no new build of it is. Checked inside the
        # same transaction so 409 rolls back any newly created AgentVersion.
        refuse_unready_pin(locked)
        revoke_prior_attempt_credentials(locked)

        previous = {
            "state": locked.state,
            "current_stage": locked.current_stage,
            "cancel_requested_at": locked.cancel_requested_at,
            "cancel_reason": locked.cancel_reason,
        }
        previous_payload = copy.deepcopy(locked.payload or {})
        previous_failure, previous_end = locked.failure, locked.terminal_at
        reread = _reading_failed(locked)
        point: ResumePoint = "start" if (reread or start_over) else resume_point(locked)
        if reread:
            reopen_reading(locked)
            _read_sources_again(request, locked)
        else:
            from simulate.services.harness_build_questions import (
                clear_unanswered_build_questions,
            )

            # Asked before the job turns Queued, so a refusal leaves it stopped.
            _refuse_while_workflow_exits(locked)
            # The stored job is sent again as it is: check its agent the way a
            # new build is checked, completing it only from its pinned version.
            _checked_agent(locked)
            updated_payload, orphan_key = _prepare_resume_metadata(
                locked, point=point, start_over=start_over
            )
            updated_meta = dict((updated_payload or {}).get("metadata") or {})
            if clear_unanswered_build_questions(updated_meta):
                updated_payload = {
                    **(updated_payload or {}),
                    "metadata": updated_meta,
                }
            locked.payload = updated_payload
            # A retry starts a new attempt: a lapse left by the old one must not hand it a place.
            from simulate.services.sandbox_admission import (
                fence_lapsed_hosted_job_slots,
            )

            fence_lapsed_hosted_job_slots(locked.id)
            from simulate.services.hosted_harness import ensure_live_stop_record

            ensure_live_stop_record(locked)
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
                    "payload",
                    "updated_at",
                ]
            )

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
    except Exception as exc:  # noqa: BLE001 - Temporal client errors revert & surface 503
        with transaction.atomic():
            reverted = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=locked.id
            )
            if reverted.state == HostedHarnessJob.State.QUEUED:
                for field_name, value in previous.items():
                    setattr(reverted, field_name, value)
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
            "hosted_build_resume_not_started"
            if for_resume
            else "hosted_build_retry_not_started",
            environment_id=str(locked.id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "scheduler_unavailable",
            (
                "The build could not resume right now; your validated inputs were saved. "
                "Try again in a moment."
                if for_resume
                else "The build could not start again; try again in a moment"
            ),
            status_code=503,
        ) from exc

    if orphan_key:
        _remove(orphan_key)

    if for_resume and applied is not None:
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
    else:
        logger.info(
            "hosted_build_retried",
            environment_id=str(locked.id),
            user_id=str(user.pk or ""),
            resume_from=point,
            start_over=start_over,
        )
    return locked, point, applied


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
    from simulate.services.harness_agent_versions import browser_gate, version_runtime
    from simulate.services.harness_usage import require_harness_authoring

    require_harness_authoring(str(job.organization_id))
    if job.environment_id is None:
        from simulate.services.hosted_harness import _refuse_if_saved_telephony_paused

        # Before any write: a re-queued Vapi or phone build would only fail at launch.
        _refuse_if_saved_telephony_paused(job.payload or {})
    # A version read as a browser agent would fail its sandbox the same way again.
    browser_gate(
        version_runtime(job.agent_version_id) if job.agent_version_id else None
    )
    fail_stale_reading(job)
    from simulate.services.harness_versioning.first_build import rebase_moved_build

    rebased = rebase_moved_build(job, request=request, start_over=start_over)
    if rebased is not None:
        if rebased.redesigned:
            job.refresh_from_db()
            return job, "start"
        start_over = rebased.start_over
    locked, point, _ = _queue_and_start(
        job,
        user=user,
        base_url=base_url,
        request=request,
        start_over=start_over,
    )
    return locked, point


def resume_build_with_inputs(
    job: HostedHarnessJob,
    *,
    inputs: Mapping[str, Any],
    user: User,
    base_url: str,
    request: Any = None,
    start_over: bool = False,
    validate_live: bool = True,
) -> tuple[HostedHarnessJob, ResumePoint, AppliedBuildInputs]:
    """Validate user inputs (including live credential probes outside any DB tx),
    refuse unprobed changes on LiveKit/phone agents before mutating DB state, then
    persist (creating a new ``AgentVersion`` when agent credentials/config changed)
    and resume the build from the exact stopped stage in one atomic transaction."""
    from simulate.services.harness_agent_versions import browser_gate, version_runtime
    from simulate.services.harness_build_inputs import (
        probe_build_inputs,
        require_live_preflight_coverage,
        validate_build_inputs,
    )
    from simulate.services.harness_usage import require_harness_authoring

    require_harness_authoring(str(job.organization_id))
    parent_runtime = (
        version_runtime(job.agent_version_id) if job.agent_version_id else None
    )
    browser_gate(parent_runtime)
    fail_stale_reading(job)
    _require_retryable_job(job, for_resume=True, start_over=start_over)
    _refuse_while_workflow_exits(job)

    validated = validate_build_inputs(job, inputs=inputs)
    probed = probe_build_inputs(validated, validate_live=validate_live)
    require_live_preflight_coverage(job, probed, parent_runtime=parent_runtime)
    locked, point, applied = _queue_and_start(
        job,
        user=user,
        base_url=base_url,
        request=request,
        start_over=start_over,
        probed=probed,
    )
    if applied is None:  # pragma: no cover - probed is always non-None here
        raise RuntimeError("persist_build_inputs did not return AppliedBuildInputs")
    return locked, point, applied


def _parked_attempt_stopping(job: HostedHarnessJob) -> bool:
    """Whether the attempt that parked this build has not yet verified sandbox cleanup."""
    from simulate.models import HostedHarnessAttempt

    parked = ((job.payload or {}).get("metadata") or {}).get("build_parked") or {}
    attempt_number = parked.get("attempt_number", job.current_attempt_number)
    return HostedHarnessAttempt._base_manager.filter(
        job_id=job.id,
        attempt_number=attempt_number,
        cleanup_verified_at__isnull=True,
    ).exists()


def resume_parked_build(
    job: HostedHarnessJob,
    *,
    base_url: str | None = None,
    from_workflow: bool = False,
) -> HostedHarnessJob:
    """Resume a build paused on a typed build question (PLAT-3 §6.4).

    Modelled on ``harness_releases.continue_customization``: locks the row, requires
    ``PARKED`` with ``metadata.build_parked``, refuses while the parked attempt's
    sandbox cleanup is still in flight, and enqueues the gateway workflow with
    ``resume_point="checks"`` so ``/work/authoring.tar.gz`` and ``build_inputs`` are
    uploaded on relaunch.

    Before anything changes it also asks, as a retry does, whether the previous
    attempt's gateway workflow is still returning: starting that workflow id again
    while it is would attach to the exiting run and launch nothing. It refuses then
    with 409 ``build_still_stopping``, and with a retryable 503
    ``scheduler_unavailable`` when Temporal can't be asked. ``from_workflow`` is passed
    only by the gateway's own poll activity, which resumes from inside that workflow
    and so is never asked.
    """
    from simulate.models import HostedHarnessConversation
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.services.hosted_harness_ingress import _public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    require_harness_authoring(str(job.organization_id))
    resolved_base_url = base_url or _public_base_url(None)
    if not from_workflow:
        # Asked before the job turns Queued, so a refusal leaves it parked.
        _refuse_while_workflow_exits(job)
    previous_blocking: dict[str, Any] | None = None
    previous_conv_state: str | None = None
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if locked.environment_id is not None or not _is_harness_build_schema(locked):
            raise HostedHarnessError(
                "build_resume_not_a_build",
                "Only an environment's build can be resumed.",
                status_code=409,
            )
        metadata = dict((locked.payload or {}).get("metadata") or {})
        if (
            locked.state != HostedHarnessJob.State.PARKED
            or not metadata.get("build_parked")
            or locked.deleted
            or locked.cancel_requested_at is not None
        ):
            raise HostedHarnessError(
                "build_not_parked",
                "This build is not paused waiting for an answer.",
                status_code=409,
            )
        if _parked_attempt_stopping(locked):
            raise HostedHarnessError(
                "build_still_stopping",
                "This build is still pausing. Try again in a moment.",
                status_code=409,
                retryable=True,
            )

        previous_payload = dict(locked.payload or {})
        previous_stage = locked.current_stage
        revoke_prior_attempt_credentials(locked)
        point: ResumePoint = resume_point(locked)
        metadata.pop("build_parked", None)
        metadata.update(next_run_cycle(locked))
        metadata["resume_point"] = point
        locked.payload = {**previous_payload, "metadata": metadata}
        # A retry starts a new attempt: a lapse left by the old one must not hand it a place.
        from simulate.services.sandbox_admission import (
            fence_lapsed_hosted_job_slots,
        )

        fence_lapsed_hosted_job_slots(locked.id)
        locked.state = HostedHarnessJob.State.QUEUED
        locked.current_stage = "queued"
        locked.failure = None
        locked.terminal_at = None
        locked.cancel_requested_at = None
        locked.cancel_reason = None
        locked.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "cancel_requested_at",
                "cancel_reason",
                "updated_at",
            ]
        )
        conv = (
            HostedHarnessConversation._base_manager.select_for_update()
            .filter(job=locked)
            .first()
        )
        if conv is not None:
            previous_blocking = (
                dict(conv.blocking_input)
                if isinstance(conv.blocking_input, dict)
                else None
            )
            previous_conv_state = conv.state
            conv.blocking_input = None
            conv.state = HostedHarnessConversation.State.RESPONDING
            conv.save(update_fields=["blocking_input", "state", "updated_at"])

    retry = (locked.payload or {}).get("retry") or {}
    try:
        start_hosted_harness_gateway_workflow(
            str(locked.id),
            resolved_base_url,
            int(retry.get("max_infrastructure_attempts", 3)),
            float(retry.get("initial_backoff_seconds", 5)),
            float(retry.get("max_backoff_seconds", 60)),
        )
    except Exception as exc:
        with transaction.atomic():
            reverted = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=locked.id
            )
            if reverted.state == HostedHarnessJob.State.QUEUED:
                reverted.payload = previous_payload
                reverted.state = HostedHarnessJob.State.PARKED
                reverted.current_stage = previous_stage
                reverted.save(
                    update_fields=["payload", "state", "current_stage", "updated_at"]
                )
                if previous_blocking is not None or previous_conv_state is not None:
                    HostedHarnessConversation.no_workspace_objects.filter(
                        job=reverted
                    ).update(
                        blocking_input=previous_blocking,
                        state=previous_conv_state
                        or HostedHarnessConversation.State.WAITING_FOR_USER,
                        updated_at=timezone.now(),
                    )
        logger.warning(
            "hosted_parked_build_resume_not_started",
            environment_id=str(locked.id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "scheduler_unavailable",
            "The build could not resume; try again in a moment",
            status_code=503,
        ) from exc

    for attr in ("payload", "state", "current_stage", "failure", "terminal_at"):
        setattr(job, attr, getattr(locked, attr))
    logger.info(
        "hosted_parked_build_resumed",
        environment_id=str(locked.id),
        resume_from=point,
    )
    return locked
