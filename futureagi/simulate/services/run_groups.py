"""Idempotent multi-environment simulation run groups (create and live summary read)."""

from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, NoReturn, TypedDict

import structlog
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from simulate.constants.live_view import (
    TERMINAL_LIVE_RUN_STATUSES,
    LiveRunStatus,
    RunGroupMemberStatus,
    RunSubmitOutcomeCode,
)
from simulate.models import (
    CallExecution,
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    RunStopRecord,
    SimulationRunGroup,
    SimulationRunGroupMember,
    TestExecution,
)
from simulate.models.run_group import MAX_RUN_GROUP_ENVIRONMENTS
from simulate.selectors.agent_environments import in_scope
from simulate.selectors.held_back import held_back
from simulate.selectors.live_run_status import derive_canceled_live_run_status
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_cancel import cancel_status
from simulate.services.harness_environment import environment_name
from simulate.services.harness_submit import (
    RUN_NOT_CREATED_DETAIL,
    classify_dispatch_error,
    delete_unstarted_run,
)
from simulate.services.harness_usage import (
    require_harness_call_usage,
    usage_limit_error,
)
from simulate.services.harness_verify import require_default_suite
from simulate.services.hosted_harness import (
    RERUN_EXECUTION_KEYS,
    HostedHarnessError,
    VersionPicks,
    all_run_keys,
    canonical_digest,
    create_selected_harness_run,
    current_receipt_filter,
    run_idempotency_key,
)
from simulate.services.hosted_harness_ingress import _public_base_url
from simulate.services.run_compare import trial_passed
from simulate.services.run_results_v3_scoring import (
    HARNESS_ERROR,
    SKIPPED_HARNESS_STATUSES,
)
from simulate.temporal.client import start_hosted_harness_gateway_workflow

logger = structlog.get_logger(__name__)

# Strictly shorter than harness_submit.ORPHAN_QUEUED_RUN_GRACE (2m) so an owner
# lease expires before the orphan sweeper can consider re-dispatching the child.
_MEMBER_CLAIM_TTL = timedelta(seconds=90)
_FINAL_LAUNCH_STATES = (
    SimulationRunGroupMember.LaunchState.QUEUED,
    SimulationRunGroupMember.LaunchState.FAILED,
)
_RUN_GROUP_IN_PROGRESS_MESSAGE = "This run group is currently being submitted. Retry shortly with the same Idempotency-Key."

_INTERRUPTED_FAILURE_DOMAINS = frozenset(
    {
        "connectivity",
        "infrastructure",
        "environment",
        "simulator",
        "platform_sync",
    }
)
_UNSCORED_DONE_FAILURE_DOMAINS = frozenset({"grading", "artifact"})
_LIVE_TRIAL_EVENT_TYPES = (
    "scenario_started",
    "call_connected",
    "scenario_turn",
    "scenario_grading",
)
_RUNNING_EVENT_TYPES = frozenset(
    {"scenario_started", "call_connected", "scenario_turn"}
)
_QUEUED_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.RECEIVED,
        HostedHarnessJob.State.QUEUED,
        HostedHarnessJob.State.ADMITTED,
    }
)
_ACTIVE_ATTEMPT_STATES = frozenset(
    {
        HostedHarnessAttempt.State.REGISTERED,
        HostedHarnessAttempt.State.PROVISIONING,
        HostedHarnessAttempt.State.RUNNING,
        HostedHarnessAttempt.State.FINALIZING,
        HostedHarnessAttempt.State.CLEANING_UP,
    }
)


class RunGroupMemberError(TypedDict):
    code: str
    message: str


class RunGroupCreatedRun(TypedDict):
    environment_id: uuid.UUID
    run_test_id: uuid.UUID | None
    test_execution_id: uuid.UUID | None
    status: str
    error: RunGroupMemberError | None


class RunGroupCreateResult(TypedDict):
    group_id: uuid.UUID
    runs: list[RunGroupCreatedRun]


class LiveRunCounts(TypedDict):
    total: int
    queued: int
    running: int
    grading: int
    done: int
    passed: int
    failed: int
    not_scored: int
    interrupted: int
    not_started: int


class RunGroupMemberSummary(TypedDict):
    environment_id: uuid.UUID
    environment_name: str
    position: int
    run_test_id: uuid.UUID | None
    test_execution_id: uuid.UUID | None
    status: str
    counts: LiveRunCounts | None
    error: RunGroupMemberError | None


class RunGroupDetailResult(TypedDict):
    group_id: uuid.UUID
    created_at: datetime
    member_count: int
    members: list[RunGroupMemberSummary]


def _raise_in_progress() -> NoReturn:
    raise HostedHarnessError(
        "run_group_in_progress",
        _RUN_GROUP_IN_PROGRESS_MESSAGE,
        status_code=409,
        retryable=True,
    )


def _is_claim_held(
    member: SimulationRunGroupMember,
    claim_token: uuid.UUID,
    now: datetime,
) -> bool:
    return (
        member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING
        and member.claim_token == claim_token
        and member.claim_expires_at is not None
        and member.claim_expires_at > now
    )


class _RunGroupFenceLost(Exception):
    def __init__(self, member: SimulationRunGroupMember) -> None:
        super().__init__("run group member lease lost")
        self.member = member


def _resolve_fence_lost(
    member: SimulationRunGroupMember,
) -> SimulationRunGroupMember:
    if member.launch_status in _FINAL_LAUNCH_STATES:
        return member
    _raise_in_progress()


def _stored_idempotency_key(cleaned_key: str, coding_agent_key: Any) -> str:
    if coding_agent_key is None:
        return cleaned_key
    digest = hashlib.sha256(cleaned_key.encode()).hexdigest()
    return f"coding-agent:{coding_agent_key.id}:{digest}"


def _find_replayed_group(
    organization: Organization,
    stored_key: str,
    *,
    workspace: Workspace | None,
    request_digest: str,
    lock: bool = False,
) -> SimulationRunGroup | None:
    queryset = SimulationRunGroup._base_manager.filter(
        organization=organization,
        idempotency_key=stored_key,
    )
    existing = (queryset.select_for_update() if lock else queryset).first()
    if existing is None:
        return None
    if existing.workspace_id != getattr(workspace, "id", None):
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key was already used in a different workspace",
            status_code=409,
        )
    if existing.deleted:
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key is reserved",
            status_code=409,
        )
    if existing.request_digest != request_digest:
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key was already used for a different request",
            status_code=409,
        )
    return existing


def _serialize_created_group(group: SimulationRunGroup) -> RunGroupCreateResult:
    members = list(
        SimulationRunGroupMember.no_workspace_objects.filter(group=group, deleted=False)
        .select_related("job")
        .order_by("position")
    )
    if len(members) != group.member_count or any(
        member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING
        for member in members
    ):
        _raise_in_progress()

    runs: list[RunGroupCreatedRun] = []
    for member in members:
        if (
            member.launch_status == SimulationRunGroupMember.LaunchState.QUEUED
            and member.job is not None
        ):
            runs.append(
                {
                    "environment_id": member.requested_environment_id,
                    "run_test_id": member.job.run_test_id,
                    "test_execution_id": member.job.test_execution_id,
                    "status": RunGroupMemberStatus.QUEUED.value,
                    "error": None,
                }
            )
        else:
            runs.append(
                {
                    "environment_id": member.requested_environment_id,
                    "run_test_id": None,
                    "test_execution_id": None,
                    "status": RunGroupMemberStatus.FAILED.value,
                    "error": {
                        "code": member.error_code or "run_launch_failed",
                        "message": member.error_message
                        or "Could not start a run for this environment.",
                    },
                }
            )
    return {"group_id": group.id, "runs": runs}


def _reset_unscheduled_child_if_needed(child: HostedHarnessJob) -> bool:
    if (
        child.state != HostedHarnessJob.State.FAILED
        or (child.failure or {}).get("code") != "scheduler_unavailable"
    ):
        return False
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=child.id
        )
        if (
            locked.state != HostedHarnessJob.State.FAILED
            or (locked.failure or {}).get("code") != "scheduler_unavailable"
        ):
            return False
        from simulate.services.hosted_harness import revoke_prior_attempt_credentials

        revoke_prior_attempt_credentials(locked)
        now = timezone.now()
        locked.state = HostedHarnessJob.State.QUEUED
        locked.current_stage = "queued"
        locked.completed_count = 0
        locked.failed_count = 0
        locked.uploaded_artifact_bytes = 0
        locked.terminal_at = None
        locked.failure = None
        locked.content_updated_at = now
        locked.save(
            update_fields=[
                "state",
                "current_stage",
                "completed_count",
                "failed_count",
                "uploaded_artifact_bytes",
                "terminal_at",
                "failure",
                "content_updated_at",
                "updated_at",
            ]
        )
        if locked.test_execution_id is not None:
            TestExecution.no_workspace_objects.filter(
                id=locked.test_execution_id
            ).update(
                status=TestExecution.ExecutionStatus.PENDING,
                started_at=now,
                completed_at=None,
                completed_calls=0,
                failed_calls=0,
                error_reason=None,
            )
        return True


def _find_existing_member_child(
    *,
    organization: Organization,
    environment: HostedHarnessJob,
    member_idempotency_key: str,
    coding_agent_key: Any,
) -> HostedHarnessJob | None:
    """Recover an already-created member child before evaluating mutable prerequisites."""
    effective_key = (
        f"coding-agent:{coding_agent_key.id}:{member_idempotency_key}"
        if coding_agent_key is not None
        else member_idempotency_key
    )
    child_key = run_idempotency_key(environment, effective_key)
    return HostedHarnessJob.no_workspace_objects.filter(
        organization=organization,
        environment=environment,
        idempotency_key=child_key,
        deleted=False,
    ).first()


def _claim_group_member(
    *,
    group: SimulationRunGroup,
    environment: HostedHarnessJob,
    position: int,
) -> tuple[SimulationRunGroupMember, uuid.UUID | None]:
    """Acquire a Postgres-backed fenced lease for one group member slot."""
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{position}")
        now = timezone.now()
        member = (
            SimulationRunGroupMember.no_workspace_objects.select_for_update()
            .filter(group=group, position=position, deleted=False)
            .first()
        )
        if member is None:
            token = uuid.uuid4()
            member = SimulationRunGroupMember.no_workspace_objects.create(
                group=group,
                position=position,
                requested_environment_id=environment.id,
                environment=environment,
                environment_name=environment_name(environment),
                launch_status=SimulationRunGroupMember.LaunchState.DISPATCHING,
                claim_token=token,
                claim_expires_at=now + _MEMBER_CLAIM_TTL,
            )
            return member, token

        if member.launch_status in _FINAL_LAUNCH_STATES:
            return member, None

        if member.claim_expires_at is not None and member.claim_expires_at > now:
            logger.warning(
                "run group member dispatch already in progress group=%s position=%s",
                group.id,
                position,
            )
            _raise_in_progress()

        token = uuid.uuid4()
        member.claim_token = token
        member.claim_expires_at = now + _MEMBER_CLAIM_TTL
        member.save(update_fields=["claim_token", "claim_expires_at", "updated_at"])
        return member, token


def _bind_member_child(
    *,
    group: SimulationRunGroup,
    position: int,
    claim_token: uuid.UUID,
    child: HostedHarnessJob,
) -> tuple[bool, SimulationRunGroupMember]:
    """Attach a recovered member child under the active fence and renew the lease."""
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{position}")
        now = timezone.now()
        member = SimulationRunGroupMember.no_workspace_objects.select_for_update().get(
            group=group,
            position=position,
            deleted=False,
        )
        if not _is_claim_held(member, claim_token, now):
            return False, _resolve_fence_lost(member)

        member.job = child
        member.claim_expires_at = now + _MEMBER_CLAIM_TTL
        member.save(update_fields=["job", "claim_expires_at", "updated_at"])
        HostedHarnessJob.no_workspace_objects.filter(
            id=child.id,
            state=HostedHarnessJob.State.QUEUED,
        ).update(updated_at=now)
        return True, member


def _mark_member_queued_locked(
    *,
    member: SimulationRunGroupMember,
    group: SimulationRunGroup,
    position: int,
    child: HostedHarnessJob,
    now: datetime,
) -> SimulationRunGroupMember:
    member.job = child
    member.launch_status = SimulationRunGroupMember.LaunchState.QUEUED
    member.claim_token = None
    member.claim_expires_at = None
    member.error_code = ""
    member.error_message = ""
    member.save(
        update_fields=[
            "job",
            "launch_status",
            "claim_token",
            "claim_expires_at",
            "error_code",
            "error_message",
            "updated_at",
        ]
    )
    HostedHarnessJob.no_workspace_objects.filter(id=child.id).update(
        run_group=group,
        run_group_position=position,
        updated_at=now,
    )
    return member


def _finalize_member_queued(
    *,
    group: SimulationRunGroup,
    position: int,
    claim_token: uuid.UUID,
    child: HostedHarnessJob,
) -> SimulationRunGroupMember:
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{position}")
        now = timezone.now()
        member = SimulationRunGroupMember.no_workspace_objects.select_for_update().get(
            group=group,
            position=position,
            deleted=False,
        )
        if not _is_claim_held(member, claim_token, now):
            return _resolve_fence_lost(member)
        return _mark_member_queued_locked(
            member=member,
            group=group,
            position=position,
            child=child,
            now=now,
        )


def _finalize_member_failed(
    *,
    group: SimulationRunGroup,
    position: int,
    claim_token: uuid.UUID,
    code: str,
    message: str,
) -> SimulationRunGroupMember:
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{position}")
        now = timezone.now()
        member = SimulationRunGroupMember.no_workspace_objects.select_for_update().get(
            group=group,
            position=position,
            deleted=False,
        )
        if not _is_claim_held(member, claim_token, now):
            return _resolve_fence_lost(member)

        member.job = None
        member.launch_status = SimulationRunGroupMember.LaunchState.FAILED
        member.claim_token = None
        member.claim_expires_at = None
        member.error_code = (code or "run_launch_failed")[:128]
        member.error_message = (
            message or "Could not start a run for this environment."
        )[:500]
        member.save(
            update_fields=[
                "job",
                "launch_status",
                "claim_token",
                "claim_expires_at",
                "error_code",
                "error_message",
                "updated_at",
            ]
        )
        return member


def _cleanup_refused_and_finalize_failed(
    *,
    group: SimulationRunGroup,
    position: int,
    claim_token: uuid.UUID,
    child: HostedHarnessJob,
) -> SimulationRunGroupMember:
    """Atomically remove an unstarted refused child and finalize failure under the fence."""
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{position}")
        now = timezone.now()
        member = SimulationRunGroupMember.no_workspace_objects.select_for_update().get(
            group=group,
            position=position,
            deleted=False,
        )
        if not _is_claim_held(member, claim_token, now) or member.job_id != child.id:
            return _resolve_fence_lost(member)

        if delete_unstarted_run(child):
            member.job = None
            member.launch_status = SimulationRunGroupMember.LaunchState.FAILED
            member.claim_token = None
            member.claim_expires_at = None
            member.error_code = RunSubmitOutcomeCode.RUN_NOT_CREATED.value
            member.error_message = RUN_NOT_CREATED_DETAIL[:500]
            member.save(
                update_fields=[
                    "job",
                    "launch_status",
                    "claim_token",
                    "claim_expires_at",
                    "error_code",
                    "error_message",
                    "updated_at",
                ]
            )
            return member

        return _mark_member_queued_locked(
            member=member,
            group=group,
            position=position,
            child=child,
            now=now,
        )


def _launch_and_persist_group_member(
    *,
    group: SimulationRunGroup,
    organization: Organization,
    environment: HostedHarnessJob,
    position: int,
    trials: int,
    scenario_ids: list[str] | None,
    split: str | None,
    seed: int | None,
    picks: VersionPicks,
    public_base_url: str,
    coding_agent_key: Any,
) -> SimulationRunGroupMember:
    """Serialize ownership of one member across creation, dispatch, cleanup, and persist."""
    member, claim_token = _claim_group_member(
        group=group,
        environment=environment,
        position=position,
    )
    if claim_token is None:
        return member

    member_idempotency_key = f"run-group:{group.id}:{environment.id}"
    child: HostedHarnessJob | None = None
    if member.job_id is not None:
        child = HostedHarnessJob.no_workspace_objects.filter(
            id=member.job_id,
            deleted=False,
        ).first()
    if child is None:
        child = _find_existing_member_child(
            organization=organization,
            environment=environment,
            member_idempotency_key=member_idempotency_key,
            coding_agent_key=coding_agent_key,
        )

    created = False
    retry_dispatch = False
    if child is not None:
        retry_dispatch = _reset_unscheduled_child_if_needed(child)
        if retry_dispatch:
            child.refresh_from_db()
    else:
        if environment.deleted:
            return _finalize_member_failed(
                group=group,
                position=position,
                claim_token=claim_token,
                code="environment_not_found",
                message="Environment was removed before this run started.",
            )

        locked_member_holder: list[SimulationRunGroupMember] = []

        def _lock_and_verify_fence() -> None:
            advisory_xact_lock(f"run-group-member:{group.id}:{position}")
            now = timezone.now()
            locked = (
                SimulationRunGroupMember.no_workspace_objects.select_for_update().get(
                    group=group,
                    position=position,
                    deleted=False,
                )
            )
            if not _is_claim_held(locked, claim_token, now):
                raise _RunGroupFenceLost(locked)
            locked_member_holder.clear()
            locked_member_holder.append(locked)

        def _bind_created_child_in_tx(created_child: HostedHarnessJob) -> None:
            now = timezone.now()
            locked = locked_member_holder[0]
            if not _is_claim_held(locked, claim_token, now):
                raise _RunGroupFenceLost(locked)
            locked.job = created_child
            locked.claim_expires_at = now + _MEMBER_CLAIM_TTL
            locked.save(update_fields=["job", "claim_expires_at", "updated_at"])
            HostedHarnessJob.no_workspace_objects.filter(
                id=created_child.id,
                state=HostedHarnessJob.State.QUEUED,
            ).update(updated_at=now)

        try:
            try:
                require_harness_call_usage(environment)
            except Exception as exc:
                limit_error = usage_limit_error(exc)
                if limit_error is not None:
                    raise limit_error from exc
                raise

            if coding_agent_key is not None:
                require_default_suite(environment, picks.suite_version_id)

            from simulate.services.harness_provider import _refuse_paused_run

            _refuse_paused_run(environment, picks=picks)

            if scenario_ids is not None:
                scenario_keys = list(scenario_ids)
            elif split is not None:
                scenario_keys = []
            else:
                chosen = (
                    held_back(environment) if coding_agent_key is not None else None
                )
                scenario_keys = all_run_keys(
                    environment,
                    picks=picks,
                    hidden=(chosen.scenario_keys if chosen is not None else ()),
                )

            child, created = create_selected_harness_run(
                environment,
                scenario_keys=scenario_keys,
                split=split,
                trials=trials,
                idempotency_key=member_idempotency_key,
                seed=seed,
                picks=picks,
                coding_agent_key_id=(
                    str(coding_agent_key.id) if coding_agent_key is not None else None
                ),
                apply_policy=True,
                before_create_lock=_lock_and_verify_fence,
                on_child_created=_bind_created_child_in_tx,
            )
            if not created:
                retry_dispatch = _reset_unscheduled_child_if_needed(child)
                if retry_dispatch:
                    child.refresh_from_db()
        except _RunGroupFenceLost as exc:
            return _resolve_fence_lost(exc.member)
        except HostedHarnessError as exc:
            return _finalize_member_failed(
                group=group,
                position=position,
                claim_token=claim_token,
                code=exc.code,
                message=exc.message,
            )
        except Exception:
            logger.exception(
                "run group member creation failed environment=%s",
                environment.id,
            )
            return _finalize_member_failed(
                group=group,
                position=position,
                claim_token=claim_token,
                code="run_launch_failed",
                message="Could not start a run for this environment.",
            )

    if not created:
        bound, bound_member = _bind_member_child(
            group=group,
            position=position,
            claim_token=claim_token,
            child=child,
        )
        if not bound:
            return bound_member

    needs_dispatch = (
        created
        or retry_dispatch
        or (
            child.state == HostedHarnessJob.State.QUEUED
            and not HostedHarnessAttempt._base_manager.filter(job_id=child.id).exists()
        )
    )
    if needs_dispatch:
        retry_config = child.payload["retry"]
        try:
            start_hosted_harness_gateway_workflow(
                str(child.id),
                public_base_url,
                retry_config["max_infrastructure_attempts"],
                retry_config["initial_backoff_seconds"],
                retry_config["max_backoff_seconds"],
            )
        except Exception as exc:
            logger.exception(
                "run group member workflow dispatch failed environment=%s job=%s",
                environment.id,
                child.id,
            )
            # Only delete when this request freshly created the child; recovered
            # children may have a prior in-flight/accepted dispatch (sweeper reconciles).
            if (
                created
                and classify_dispatch_error(exc) == RunSubmitOutcomeCode.RUN_NOT_CREATED
            ):
                return _cleanup_refused_and_finalize_failed(
                    group=group,
                    position=position,
                    claim_token=claim_token,
                    child=child,
                )

    return _finalize_member_queued(
        group=group,
        position=position,
        claim_token=claim_token,
        child=child,
    )


def create_run_group(
    *,
    organization: Organization,
    workspace: Workspace | None,
    user: Any,
    idempotency_key: str,
    environment_ids: list[uuid.UUID],
    trials: int = 1,
    scenario_ids: list[str] | None = None,
    split: str | None = None,
    seed: int | None = None,
    agent_version_id: uuid.UUID | None = None,
    environment_version_id: uuid.UUID | None = None,
    suite_version_id: uuid.UUID | None = None,
    public_base_url: str | None = None,
    coding_agent_key: Any = None,
) -> RunGroupCreateResult:
    """Create one idempotent SimulationRunGroup and launch one run per environment."""
    cleaned_key = idempotency_key.strip()
    if not cleaned_key:
        raise HostedHarnessError(
            "idempotency_key_required",
            "Idempotency-Key header is required",
            status_code=400,
        )
    if len(cleaned_key) > 255:
        raise HostedHarnessError(
            "idempotency_key_too_long",
            "Idempotency-Key header must be at most 255 characters",
            status_code=400,
        )
    if not environment_ids:
        raise HostedHarnessError(
            "environment_ids_empty",
            "Select at least one environment.",
            status_code=400,
        )
    if len(environment_ids) > MAX_RUN_GROUP_ENVIRONMENTS:
        raise HostedHarnessError(
            "environment_ids_too_many",
            f"At most {MAX_RUN_GROUP_ENVIRONMENTS} environments may be launched in one group.",
            status_code=400,
        )
    if len(environment_ids) != len(set(environment_ids)):
        raise HostedHarnessError(
            "duplicate_environment_ids",
            "environment_ids must not contain duplicates",
            status_code=400,
        )
    if split is not None and coding_agent_key is not None:
        raise HostedHarnessError(
            "split_not_for_coding_agent",
            "A coding agent runs every scenario. Leave out the split.",
            status_code=422,
        )

    stored_key = _stored_idempotency_key(cleaned_key, coding_agent_key)
    canonical_request = {
        "environment_ids": [str(env_id) for env_id in environment_ids],
        "scenario_ids": list(scenario_ids) if scenario_ids is not None else None,
        "split": split,
        "trials": trials,
        "seed": seed,
        "agent_version_id": (
            str(agent_version_id) if agent_version_id is not None else None
        ),
        "environment_version_id": (
            str(environment_version_id) if environment_version_id is not None else None
        ),
        "suite_version_id": (
            str(suite_version_id) if suite_version_id is not None else None
        ),
    }
    request_digest = canonical_digest(canonical_request)

    environments_by_id: dict[uuid.UUID, HostedHarnessJob] | None = None
    resolved_base_url: str | None = None
    with transaction.atomic():
        advisory_xact_lock(f"run-group:{organization.id}:{stored_key}")
        existing = _find_replayed_group(
            organization,
            stored_key,
            workspace=workspace,
            request_digest=request_digest,
            lock=True,
        )
        if existing is not None:
            group = existing
            finalized_positions = set(
                SimulationRunGroupMember.no_workspace_objects.filter(
                    group=group,
                    launch_status__in=_FINAL_LAUNCH_STATES,
                    deleted=False,
                ).values_list("position", flat=True)
            )
            if len(finalized_positions) == group.member_count:
                return _serialize_created_group(group)
        else:
            environments_by_id = {
                environment.id: environment
                for environment in HostedHarnessJob.no_workspace_objects.filter(
                    in_scope(workspace),
                    id__in=environment_ids,
                    organization=organization,
                    deleted=False,
                )
            }
            if any(env_id not in environments_by_id for env_id in environment_ids):
                raise HostedHarnessError(
                    "environment_not_found",
                    "One or more environments were not found in this workspace.",
                    status_code=404,
                )
            resolved_base_url = (
                public_base_url
                if public_base_url is not None
                else _public_base_url(None)
            )
            group = SimulationRunGroup.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                created_by=user if getattr(user, "is_authenticated", False) else None,
                idempotency_key=stored_key,
                request_digest=request_digest,
                member_count=len(environment_ids),
            )
            finalized_positions = set()

    if environments_by_id is None:
        missing_env_ids = [
            env_id
            for pos, env_id in enumerate(environment_ids, start=1)
            if pos not in finalized_positions
        ]
        environments_by_id = {
            environment.id: environment
            for environment in HostedHarnessJob._base_manager.filter(
                in_scope(workspace),
                id__in=missing_env_ids,
                organization=organization,
            )
        }
        if any(env_id not in environments_by_id for env_id in missing_env_ids):
            raise HostedHarnessError(
                "environment_not_found",
                "One or more environments were not found in this workspace.",
                status_code=404,
            )
    if resolved_base_url is None:
        resolved_base_url = (
            public_base_url if public_base_url is not None else _public_base_url(None)
        )

    picks = VersionPicks(
        agent_version_id=agent_version_id,
        environment_version_id=environment_version_id,
        suite_version_id=suite_version_id,
    )

    for position, env_id in enumerate(environment_ids, start=1):
        if position in finalized_positions:
            continue
        _launch_and_persist_group_member(
            group=group,
            organization=organization,
            environment=environments_by_id[env_id],
            position=position,
            trials=trials,
            scenario_ids=scenario_ids,
            split=split,
            seed=seed,
            picks=picks,
            public_base_url=resolved_base_url,
            coding_agent_key=coding_agent_key,
        )

    return _serialize_created_group(group)


def _derive_base_live_status(job: HostedHarnessJob) -> LiveRunStatus:
    if job.state == HostedHarnessJob.State.COMPLETED:
        return LiveRunStatus.COMPLETED
    if job.state == HostedHarnessJob.State.CANCELED:
        return derive_canceled_live_run_status(job)
    stop_state = cancel_status(job)
    if stop_state == RunStopRecord.Status.CLEANUP_FAILED.value:
        return LiveRunStatus.CLEANUP_FAILED
    if stop_state == RunStopRecord.Status.UNCONFIRMED.value:
        return LiveRunStatus.STOP_UNCONFIRMED
    if stop_state == RunStopRecord.Status.CONFIRMED.value:
        return LiveRunStatus.STOPPED
    if stop_state == RunStopRecord.Status.REQUESTED.value:
        return LiveRunStatus.STOP_REQUESTED

    if job.state in _QUEUED_JOB_STATES:
        return LiveRunStatus.QUEUED
    if job.state == HostedHarnessJob.State.FAILED:
        return LiveRunStatus.FAILED
    return LiveRunStatus.RUNNING


def _classify_receipt(
    receipt_status: str, receipt_body: Mapping[str, Any]
) -> tuple[str, str | None]:
    normalized_status = str(receipt_status or "").strip().lower()
    call_data = receipt_body.get("call")
    raw_failure = receipt_body.get("failure")
    failure = raw_failure if isinstance(raw_failure, Mapping) else None
    failure_domain = (
        str(failure.get("domain") or "").strip().lower() if failure is not None else ""
    )

    if normalized_status in SKIPPED_HARNESS_STATUSES and not call_data:
        return ("not_started", None)
    if normalized_status in ("cancelled", "canceled"):
        return ("interrupted" if call_data else "not_started", None)
    if failure_domain in _INTERRUPTED_FAILURE_DOMAINS:
        return ("interrupted", None)
    if (
        normalized_status in HARNESS_ERROR
        and failure_domain != "agent"
        and failure_domain not in _UNSCORED_DONE_FAILURE_DOMAINS
        and not call_data
    ):
        return ("interrupted", None)

    verdict = trial_passed(
        receipt_body.get("sub_goals"),
        normalized_status,
        failure,
    )
    if verdict is True:
        return ("done", "passed")
    if verdict is False:
        return ("done", "failed")
    return ("done", "not_scored")


def _pending_rerun_keys(
    job: HostedHarnessJob,
    attempt_number: int,
) -> frozenset[str]:
    metadata = (job.payload or {}).get("metadata") or {}
    rerun_keys = metadata.get(RERUN_EXECUTION_KEYS)
    if not rerun_keys:
        return frozenset()
    cycle_start = metadata.get("attempt_cycle_start")
    if type(cycle_start) is int and attempt_number < cycle_start:
        return frozenset(str(key) for key in rerun_keys)
    return frozenset()


def _live_summaries_for_jobs(
    jobs: list[HostedHarnessJob],
) -> dict[uuid.UUID, tuple[LiveRunStatus, LiveRunCounts]]:
    if not jobs:
        return {}

    job_ids = [job.id for job in jobs]
    executions_by_job: dict[
        uuid.UUID, list[tuple[uuid.UUID, str, str | None, datetime | None]]
    ] = defaultdict(list)
    for (
        row_execution_id,
        row_job_id,
        row_execution_key,
        row_call_status,
        row_call_started_at,
    ) in HostedHarnessExecution.no_workspace_objects.filter(
        job_id__in=job_ids
    ).values_list(
        "id",
        "job_id",
        "execution_key",
        "call_execution__status",
        "call_execution__started_at",
    ):
        executions_by_job[row_job_id].append(
            (row_execution_id, row_execution_key, row_call_status, row_call_started_at)
        )

    receipt_query = Q()
    for job in jobs:
        receipt_query |= current_receipt_filter(job)

    receipts_by_execution: dict[uuid.UUID, tuple[str, Mapping[str, Any]]] = {}
    for (
        execution_id,
        receipt_status,
        receipt_body,
    ) in HostedHarnessReceipt.no_workspace_objects.filter(
        receipt_query, execution__isnull=False
    ).values_list("execution_id", "status", "body"):
        if execution_id is not None:
            receipts_by_execution[execution_id] = (
                receipt_status,
                receipt_body if isinstance(receipt_body, Mapping) else {},
            )

    latest_attempt_by_job: dict[uuid.UUID, tuple[uuid.UUID, str, int]] = {
        attempt_job_id: (attempt_id, attempt_state, attempt_number)
        for attempt_job_id, attempt_id, attempt_state, attempt_number in (
            HostedHarnessAttempt.no_workspace_objects.filter(job_id__in=job_ids)
            .order_by("job_id", "-attempt_number")
            .distinct("job_id")
            .values_list("job_id", "id", "state", "attempt_number")
        )
    }

    trial_event_state_by_attempt: dict[uuid.UUID, dict[str, str]] = defaultdict(dict)
    attempt_ids = [attempt_id for attempt_id, _, _ in latest_attempt_by_job.values()]
    if attempt_ids:
        for (
            attempt_id,
            event_type,
            scenario_key,
        ) in (
            HostedHarnessEvent.no_workspace_objects.filter(
                attempt_id__in=attempt_ids,
                accepted=True,
                event_type__in=_LIVE_TRIAL_EVENT_TYPES,
            )
            .order_by("attempt_id", "sequence")
            .values_list("attempt_id", "event_type", "payload__scenario_key")
        ):
            if not scenario_key:
                continue
            key_str = str(scenario_key)
            if event_type == "scenario_grading":
                trial_event_state_by_attempt[attempt_id][key_str] = "grading"
            elif event_type in _RUNNING_EVENT_TYPES:
                trial_event_state_by_attempt[attempt_id][key_str] = "running"

    summaries: dict[uuid.UUID, tuple[LiveRunStatus, LiveRunCounts]] = {}
    for job in jobs:
        base_status = _derive_base_live_status(job)
        job_is_terminal = base_status in TERMINAL_LIVE_RUN_STATUSES
        latest_attempt = latest_attempt_by_job.get(job.id)
        if latest_attempt is not None and (
            job_is_terminal or latest_attempt[1] in _ACTIVE_ATTEMPT_STATES
        ):
            excluded_keys = _pending_rerun_keys(job, latest_attempt[2])
            raw_states = trial_event_state_by_attempt.get(latest_attempt[0], {})
            event_states = (
                {k: v for k, v in raw_states.items() if k not in excluded_keys}
                if excluded_keys
                else raw_states
            )
        else:
            event_states = {}
        executions = executions_by_job.get(job.id, [])

        queued = 0
        running = 0
        grading = 0
        passed = 0
        failed = 0
        not_scored = 0
        interrupted = 0
        not_started = 0

        if not executions:
            fallback_total = int(job.scenario_count or 0)
            if job_is_terminal:
                not_started = fallback_total
            else:
                queued = fallback_total
        else:
            for (
                execution_id,
                execution_key,
                call_status,
                call_started_at,
            ) in executions:
                receipt = receipts_by_execution.get(execution_id)
                if receipt is not None:
                    bucket, verdict = _classify_receipt(receipt[0], receipt[1])
                    if bucket == "not_started":
                        not_started += 1
                    elif bucket == "interrupted":
                        interrupted += 1
                    elif verdict == "passed":
                        passed += 1
                    elif verdict == "failed":
                        failed += 1
                    else:
                        not_scored += 1
                    continue

                event_state = event_states.get(execution_key)
                if (
                    event_state == "grading"
                    or call_status == CallExecution.CallStatus.ANALYZING
                ):
                    if job_is_terminal:
                        interrupted += 1
                    else:
                        grading += 1
                elif (
                    event_state == "running"
                    or call_status == CallExecution.CallStatus.ONGOING
                ):
                    if job_is_terminal:
                        interrupted += 1
                    else:
                        running += 1
                elif call_status == CallExecution.CallStatus.COMPLETED:
                    not_scored += 1
                elif call_status in (
                    CallExecution.CallStatus.FAILED,
                    CallExecution.CallStatus.CANCELLED,
                ):
                    if call_started_at is not None:
                        interrupted += 1
                    else:
                        not_started += 1
                elif job_is_terminal:
                    if call_started_at is not None:
                        interrupted += 1
                    else:
                        not_started += 1
                else:
                    queued += 1

        done = passed + failed + not_scored
        total = queued + running + grading + done + interrupted + not_started
        counts: LiveRunCounts = {
            "total": total,
            "queued": queued,
            "running": running,
            "grading": grading,
            "done": done,
            "passed": passed,
            "failed": failed,
            "not_scored": not_scored,
            "interrupted": interrupted,
            "not_started": not_started,
        }

        final_status = base_status
        failure_domain = str((job.failure or {}).get("domain") or "").strip().lower()
        if (
            base_status == LiveRunStatus.FAILED
            and failure_domain in _INTERRUPTED_FAILURE_DOMAINS
            and done > 0
            and (interrupted > 0 or not_started > 0)
        ):
            final_status = LiveRunStatus.INTERRUPTED

        summaries[job.id] = (final_status, counts)

    return summaries


def get_run_group_detail(
    *,
    group_id: uuid.UUID,
    organization: Organization,
    workspace: Workspace | None,
) -> RunGroupDetailResult | None:
    """Return ordered run-group detail with derived live statuses and counts."""
    group = SimulationRunGroup.no_workspace_objects.filter(
        in_scope(workspace),
        id=group_id,
        organization=organization,
        deleted=False,
    ).first()
    if group is None:
        return None

    members = list(
        SimulationRunGroupMember.no_workspace_objects.filter(group=group, deleted=False)
        .select_related("environment", "job")
        .order_by("position")
    )
    launched_jobs = [
        member.job
        for member in members
        if member.launch_status == SimulationRunGroupMember.LaunchState.QUEUED
        and member.job is not None
    ]
    summaries = _live_summaries_for_jobs(launched_jobs)

    member_rows: list[RunGroupMemberSummary] = []
    for member in members:
        resolved_env_name = (
            environment_name(member.environment)
            if member.environment is not None
            else (
                member.environment_name
                or f"simulation-{str(member.requested_environment_id)[:8]}"
            )
        )
        if (
            member.launch_status == SimulationRunGroupMember.LaunchState.QUEUED
            and member.job is not None
            and member.job.id in summaries
        ):
            live_status, live_counts = summaries[member.job.id]
            member_rows.append(
                {
                    "environment_id": member.requested_environment_id,
                    "environment_name": resolved_env_name,
                    "position": member.position,
                    "run_test_id": member.job.run_test_id,
                    "test_execution_id": member.job.test_execution_id,
                    "status": live_status.value,
                    "counts": live_counts,
                    "error": None,
                }
            )
        elif member.launch_status == SimulationRunGroupMember.LaunchState.DISPATCHING:
            member_rows.append(
                {
                    "environment_id": member.requested_environment_id,
                    "environment_name": resolved_env_name,
                    "position": member.position,
                    "run_test_id": None,
                    "test_execution_id": None,
                    "status": LiveRunStatus.QUEUED.value,
                    "counts": None,
                    "error": None,
                }
            )
        else:
            member_rows.append(
                {
                    "environment_id": member.requested_environment_id,
                    "environment_name": resolved_env_name,
                    "position": member.position,
                    "run_test_id": None,
                    "test_execution_id": None,
                    "status": LiveRunStatus.FAILED.value,
                    "counts": None,
                    "error": {
                        "code": member.error_code or "run_launch_failed",
                        "message": member.error_message
                        or "Could not start a run for this environment.",
                    },
                }
            )

    return {
        "group_id": group.id,
        "created_at": group.created_at,
        "member_count": group.member_count,
        "members": member_rows,
    }


__all__ = [
    "LiveRunCounts",
    "RunGroupCreateResult",
    "RunGroupCreatedRun",
    "RunGroupDetailResult",
    "RunGroupMemberError",
    "RunGroupMemberSummary",
    "create_run_group",
    "get_run_group_detail",
]
