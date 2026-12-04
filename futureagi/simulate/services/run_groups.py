"""Idempotent multi-environment simulation run groups (create and live summary read)."""

from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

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
    SimulationRunGroup,
    SimulationRunGroupMember,
    TestExecution,
)
from simulate.models.run_group import MAX_RUN_GROUP_ENVIRONMENTS
from simulate.selectors.agent_environments import in_scope
from simulate.selectors.held_back import held_back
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
    fail_unscheduled_run,
    run_idempotency_key,
)
from simulate.services.hosted_harness_ingress import _public_base_url
from simulate.services.run_compare import trial_passed
from simulate.services.run_results_v3_scoring import (
    HARNESS_ERROR,
    SKIPPED_HARNESS_STATUSES,
)
from simulate.temporal.client import start_hosted_harness_gateway_workflow
from tfc.utils.distributed_locks import (
    LockAcquisitionError,
    RedisUnavailableError,
    distributed_lock_manager,
)

logger = structlog.get_logger(__name__)

_MEMBER_LOCK_TIMEOUT_SECONDS = 120
_MEMBER_LOCK_BLOCKING_TIMEOUT_SECONDS = 30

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


@dataclass(frozen=True)
class _MemberLaunchOutcome:
    position: int
    environment: HostedHarnessJob
    job: HostedHarnessJob | None
    launch_status: str
    error_code: str = ""
    error_message: str = ""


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
    runs: list[RunGroupCreatedRun] = []
    for member in members:
        if (
            member.launch_status == RunGroupMemberStatus.QUEUED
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


def _failed_outcome(
    environment: HostedHarnessJob,
    position: int,
    code: str,
    message: str,
) -> _MemberLaunchOutcome:
    return _MemberLaunchOutcome(
        position=position,
        environment=environment,
        job=None,
        launch_status=RunGroupMemberStatus.FAILED.value,
        error_code=(code or "run_launch_failed")[:128],
        error_message=(message or "Could not start a run for this environment.")[:500],
    )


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


def _persist_group_member(
    group: SimulationRunGroup,
    outcome: _MemberLaunchOutcome,
) -> SimulationRunGroupMember:
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{outcome.position}")
        existing = SimulationRunGroupMember.no_workspace_objects.filter(
            group=group, position=outcome.position
        ).first()
        if existing is not None:
            return existing
        member = SimulationRunGroupMember.no_workspace_objects.create(
            group=group,
            position=outcome.position,
            requested_environment_id=outcome.environment.id,
            environment=outcome.environment,
            environment_name=environment_name(outcome.environment),
            job=outcome.job,
            launch_status=outcome.launch_status,
            error_code=outcome.error_code,
            error_message=outcome.error_message,
        )
        if outcome.job is not None:
            HostedHarnessJob.no_workspace_objects.filter(id=outcome.job.id).update(
                run_group=group,
                run_group_position=outcome.position,
                updated_at=timezone.now(),
            )
        return member


def _cleanup_refused_and_persist_member(
    *,
    group: SimulationRunGroup,
    environment: HostedHarnessJob,
    position: int,
    child: HostedHarnessJob,
    created: bool,
) -> SimulationRunGroupMember:
    """Atomically remove an unstarted refused child and persist its failure outcome.

    Guards against deleting a child that another owner already attached to a member.
    """
    with transaction.atomic():
        advisory_xact_lock(f"run-group-member:{group.id}:{position}")
        existing = SimulationRunGroupMember.no_workspace_objects.filter(
            group=group, position=position
        ).first()
        if existing is not None:
            return existing
        if SimulationRunGroupMember._base_manager.filter(job_id=child.id).exists():
            return SimulationRunGroupMember._base_manager.get(job_id=child.id)

        cleaned = False
        if created:
            cleaned = delete_unstarted_run(child)
        else:
            if fail_unscheduled_run(child):
                cleaned = True
            else:
                child.refresh_from_db()
                cleaned = (
                    child.state == HostedHarnessJob.State.FAILED
                    and (child.failure or {}).get("code") == "scheduler_unavailable"
                )

        if cleaned:
            return SimulationRunGroupMember.no_workspace_objects.create(
                group=group,
                position=position,
                requested_environment_id=environment.id,
                environment=environment,
                environment_name=environment_name(environment),
                job=None,
                launch_status=RunGroupMemberStatus.FAILED.value,
                error_code=RunSubmitOutcomeCode.RUN_NOT_CREATED.value,
                error_message=RUN_NOT_CREATED_DETAIL[:500],
            )

        member = SimulationRunGroupMember.no_workspace_objects.create(
            group=group,
            position=position,
            requested_environment_id=environment.id,
            environment=environment,
            environment_name=environment_name(environment),
            job=child,
            launch_status=RunGroupMemberStatus.QUEUED.value,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=child.id).update(
            run_group=group,
            run_group_position=position,
            updated_at=timezone.now(),
        )
        return member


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
    lock_name = f"run-group-member:{group.id}:{position}"
    try:
        lock_context = distributed_lock_manager.lock(
            lock_name,
            timeout=_MEMBER_LOCK_TIMEOUT_SECONDS,
            blocking_timeout=_MEMBER_LOCK_BLOCKING_TIMEOUT_SECONDS,
        )
        with lock_context:
            existing_member = SimulationRunGroupMember.no_workspace_objects.filter(
                group=group, position=position, deleted=False
            ).first()
            if existing_member is not None:
                return existing_member

            member_idempotency_key = f"run-group:{group.id}:{environment.id}"
            child = _find_existing_member_child(
                organization=organization,
                environment=environment,
                member_idempotency_key=member_idempotency_key,
                coding_agent_key=coding_agent_key,
            )
            created = False
            retry_dispatch = False

            if child is not None:
                # Existing child recovered from a prior crash/dispatch: preserve its
                # identity without re-running mutable readiness or quota checks.
                retry_dispatch = _reset_unscheduled_child_if_needed(child)
                if retry_dispatch:
                    child.refresh_from_db()
            else:
                if environment.deleted:
                    return _persist_group_member(
                        group,
                        _failed_outcome(
                            environment,
                            position,
                            "environment_not_found",
                            "Environment was removed before this run started.",
                        ),
                    )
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

                    if scenario_ids is not None:
                        scenario_keys = list(scenario_ids)
                    elif split is not None:
                        scenario_keys = []
                    else:
                        chosen = (
                            held_back(environment)
                            if coding_agent_key is not None
                            else None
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
                            str(coding_agent_key.id)
                            if coding_agent_key is not None
                            else None
                        ),
                    )
                    if not created:
                        retry_dispatch = _reset_unscheduled_child_if_needed(child)
                        if retry_dispatch:
                            child.refresh_from_db()
                except HostedHarnessError as exc:
                    return _persist_group_member(
                        group,
                        _failed_outcome(environment, position, exc.code, exc.message),
                    )
                except Exception:
                    logger.exception(
                        "run group member creation failed environment=%s",
                        environment.id,
                    )
                    return _persist_group_member(
                        group,
                        _failed_outcome(
                            environment,
                            position,
                            "run_launch_failed",
                            "Could not start a run for this environment.",
                        ),
                    )

            if created or retry_dispatch:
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
                    if (
                        classify_dispatch_error(exc)
                        == RunSubmitOutcomeCode.RUN_NOT_CREATED
                    ):
                        return _cleanup_refused_and_persist_member(
                            group=group,
                            environment=environment,
                            position=position,
                            child=child,
                            created=created,
                        )
                    # Uncertain dispatch (e.g. ack timeout): keep the committed child
                    # visible so replays stay consistent and the queued-run sweeper
                    # reconciles dispatch if Temporal did not accept it.

            return _persist_group_member(
                group,
                _MemberLaunchOutcome(
                    position=position,
                    environment=environment,
                    job=child,
                    launch_status=RunGroupMemberStatus.QUEUED.value,
                ),
            )
    except (LockAcquisitionError, RedisUnavailableError) as exc:
        logger.warning(
            "run group member ownership lock unavailable group=%s position=%s",
            group.id,
            position,
        )
        raise HostedHarnessError(
            "run_group_in_progress",
            "This run group is currently being submitted. Retry shortly with the same Idempotency-Key.",
            status_code=409,
            retryable=True,
        ) from exc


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

    # Atomically reserve (organization, idempotency_key, workspace, request_digest)
    # BEFORE any member launch so concurrent conflicting payloads fail with 409
    # without launching orphaned runs.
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
            existing_positions = set(
                SimulationRunGroupMember.no_workspace_objects.filter(
                    group=group, deleted=False
                ).values_list("position", flat=True)
            )
            if len(existing_positions) == group.member_count:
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
            existing_positions = set()

    if environments_by_id is None:
        missing_env_ids = [
            env_id
            for pos, env_id in enumerate(environment_ids, start=1)
            if pos not in existing_positions
        ]
        # Use _base_manager on recovery so an existing child can still be recovered
        # even if its environment was soft-deleted after dispatch.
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
        if position in existing_positions:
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
    stop_state = cancel_status(job)
    if stop_state == "cleanup_failed":
        return LiveRunStatus.CLEANUP_FAILED
    if stop_state == "unconfirmed":
        return LiveRunStatus.STOP_UNCONFIRMED
    if stop_state == "confirmed":
        return LiveRunStatus.STOPPED
    if stop_state == "requested":
        return LiveRunStatus.STOP_REQUESTED

    if job.state in _QUEUED_JOB_STATES:
        return LiveRunStatus.QUEUED
    if job.state == HostedHarnessJob.State.COMPLETED:
        return LiveRunStatus.COMPLETED
    if job.state == HostedHarnessJob.State.CANCELED:
        return LiveRunStatus.STOPPED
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
        if member.launch_status == RunGroupMemberStatus.QUEUED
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
            member.launch_status == RunGroupMemberStatus.QUEUED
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
