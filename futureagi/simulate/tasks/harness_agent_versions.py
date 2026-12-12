from __future__ import annotations

import time
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog
from django.db import close_old_connections

from simulate.temporal.constants import READING_ACTIVITY_TIMEOUT_SECONDS
from tfc.temporal.drop_in import temporal_activity

if TYPE_CHECKING:
    from simulate.services.agent_reading_sandbox import ReadOutcome

__all__ = [
    "DESIGN_READING_DEADLINE_SECONDS",
    "preflight_harness_agent_version",
    "read_agent_for_design_review",
    "read_harness_agent_version_contract",
    "read_harness_agent_version_document",
    "schedule_agent_contract_reading",
    "schedule_agent_document_reading",
    "schedule_agent_preflight",
    "schedule_design_reading",
    "sweep_stale_design_readings",
]

logger = structlog.get_logger(__name__)


@temporal_activity(time_limit=600, max_retries=3, queue="simulation_runner")
def preflight_harness_agent_version(version_id: str) -> str:
    """Check one agent version; the input is its id only, values are read here."""
    from simulate.models import AgentVersion
    from simulate.services.harness_agent_versions import preflight_agent_version

    close_old_connections()
    try:
        version = AgentVersion._base_manager.filter(id=version_id).first()
        if version is None:
            return "missing"
        return preflight_agent_version(version).status
    finally:
        close_old_connections()


def schedule_agent_preflight(version_id: Any):
    """Start the check; requests for one version coalesce while one is running."""
    from temporalio.common import WorkflowIDConflictPolicy

    return preflight_harness_agent_version.apply_async(
        args=[str(version_id)],
        task_id=f"harness-agent-preflight-{version_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(
    time_limit=READING_ACTIVITY_TIMEOUT_SECONDS,
    max_retries=1,
    queue="simulation_runner",
)
def read_harness_agent_version_document(
    version_id: str, *, capacity_hops: int = 0
) -> str:
    """Read an environment-made agent version only to store its document; the
    version's check and its environments never wait for it. A version on its
    parent's code takes the parent's document instead of a reading. Every check
    start schedules it while no document is stored; each schedule is a new
    workflow run, which its retry and any request while it runs share. The
    reading's charge is keyed by that run, as a check's is by its own."""
    from simulate.services.agent_reading_sandbox import (
        capacity_wait_mode,
        read_version,
    )
    from simulate.services.agent_version_steps import reuse_parent_reading
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred
    from tfc.logging.temporal.context import try_activity_info

    close_old_connections()
    try:
        if reuse_parent_reading(version_id) is not None:
            return "reused"
        info = try_activity_info()
        try:
            with capacity_wait_mode(
                deadline_monotonic=time.monotonic() + READING_ACTIVITY_TIMEOUT_SECONDS
            ):
                return read_version(
                    version_id,
                    document_only=True,
                    check_id=info.workflow_run_id if info else None,
                ).status
        except AgentReadingCapacityDeferred:
            if capacity_hops < 4:
                read_harness_agent_version_document.apply_async(
                    args=[str(version_id)],
                    kwargs={"capacity_hops": capacity_hops + 1},
                    task_id=f"harness-agent-document-{version_id}-cap-{uuid.uuid4().hex[:8]}",
                    start_delay=timedelta(seconds=30),
                )
            return "capacity_deferred"
    finally:
        close_old_connections()


def schedule_agent_document_reading(version_id: Any):
    """Start the reading; one runs per version at a time."""
    from temporalio.common import WorkflowIDConflictPolicy

    return read_harness_agent_version_document.apply_async(
        args=[str(version_id)],
        task_id=f"harness-agent-document-{version_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


DESIGN_READING_ATTEMPTS = 2
DESIGN_READING_DEADLINE_SECONDS = (
    READING_ACTIVITY_TIMEOUT_SECONDS * DESIGN_READING_ATTEMPTS + 300
)
_CRASHED_MESSAGE = (
    "Reading the agent stopped before it finished. Retry to read it again."
)


def _retries_left(info) -> bool:
    return info is not None and info.attempt < DESIGN_READING_ATTEMPTS


def _read_contract(version_id: str, **context: str) -> ReadOutcome:
    from simulate.services.agent_reading_sandbox import (
        CRASHED,
        ReadOutcome,
        read_version_contract,
    )
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred
    from tfc.logging.temporal.context import try_activity_info

    info = try_activity_info()
    try:
        outcome = read_version_contract(
            version_id,
            check_id=info.workflow_run_id if info else None,
            environment_id=context.get("environment_id"),
        )
    except AgentReadingCapacityDeferred:
        raise
    except Exception as exc:
        retryable = bool(getattr(exc, "retryable", True))
        if retryable and _retries_left(info):
            raise
        logger.warning(
            "design_reading_crashed",
            agent_version_id=version_id,
            exc_info=True,
            **context,
        )
        return ReadOutcome(
            "failed",
            code=str(getattr(exc, "code", "") or CRASHED),
            message=str(getattr(exc, "message", "") or _CRASHED_MESSAGE),
            retryable=retryable,
        )
    if outcome.status == "failed" and outcome.retryable and _retries_left(info):
        raise RuntimeError(outcome.code)
    return outcome


@temporal_activity(
    time_limit=READING_ACTIVITY_TIMEOUT_SECONDS,
    max_retries=DESIGN_READING_ATTEMPTS - 1,
    queue="simulation_runner",
)
def read_agent_for_design_review(job_id: str) -> str:
    from simulate.services.agent_reading_sandbox import capacity_wait_mode
    from simulate.services.harness_design_review import (
        open_review_after_reading,
        reading_version_id,
    )
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred

    close_old_connections()
    try:
        version_id = reading_version_id(job_id)
        if version_id is None:
            return "closed"
        try:
            with capacity_wait_mode(
                environment_id=str(job_id),
                deadline_monotonic=time.monotonic() + READING_ACTIVITY_TIMEOUT_SECONDS,
            ):
                outcome = _read_contract(version_id, environment_id=job_id)
        except AgentReadingCapacityDeferred:
            return "capacity_deferred"
        failed = outcome.status == "failed"
        return open_review_after_reading(
            job_id,
            code=outcome.code if failed else "",
            message=outcome.message if failed else "",
            retryable=outcome.retryable,
            commit_sha=outcome.commit_sha,
        )
    finally:
        close_old_connections()


def schedule_design_reading(job_id: Any):
    from temporalio.common import WorkflowIDConflictPolicy

    return read_agent_for_design_review.apply_async(
        args=[str(job_id)],
        task_id=f"harness-design-reading-{job_id}",
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(
    time_limit=READING_ACTIVITY_TIMEOUT_SECONDS,
    max_retries=DESIGN_READING_ATTEMPTS - 1,
    queue="simulation_runner",
)
def read_harness_agent_version_contract(
    version_id: str,
    preparation_id: str | None = None,
    *,
    capacity_hops: int = 0,
) -> str:
    from simulate.services.agent_reading_sandbox import capacity_wait_mode
    from simulate.services.sandbox_admission import AgentReadingCapacityDeferred

    close_old_connections()
    try:
        try:
            with capacity_wait_mode(
                deadline_monotonic=time.monotonic() + READING_ACTIVITY_TIMEOUT_SECONDS
            ):
                outcome = _read_contract(version_id)
        except AgentReadingCapacityDeferred:
            if capacity_hops < 4:
                read_harness_agent_version_contract.apply_async(
                    args=[str(version_id), preparation_id]
                    if preparation_id
                    else [str(version_id)],
                    kwargs={"capacity_hops": capacity_hops + 1},
                    task_id=f"harness-agent-contract-{version_id}-cap-{uuid.uuid4().hex[:8]}",
                    start_delay=timedelta(seconds=30),
                )
            elif preparation_id is not None:
                from simulate.services.ready_agent_reading import (
                    finish_ready_agent_reading,
                )

                finish_ready_agent_reading(
                    version_id,
                    preparation_id,
                    failed=True,
                    message=(
                        "Reading the agent timed out waiting for sandbox capacity. "
                        "Retry to prepare it again."
                    ),
                )
            return "capacity_deferred"
        if preparation_id is not None:
            from simulate.services.ready_agent_reading import finish_ready_agent_reading

            finish_ready_agent_reading(
                version_id,
                preparation_id,
                failed=outcome.status == "failed",
                message=outcome.message,
            )
        if outcome.status == "failed":
            logger.warning(
                "agent_contract_reading_failed",
                agent_version_id=version_id,
                code=outcome.code,
                retryable=outcome.retryable,
            )
        return outcome.status
    finally:
        close_old_connections()


def schedule_agent_contract_reading(
    version_id: Any, *, preparation_id: str | None = None
):
    from temporalio.common import WorkflowIDConflictPolicy

    return read_harness_agent_version_contract.apply_async(
        args=[str(version_id), preparation_id] if preparation_id else [str(version_id)],
        task_id=f"harness-agent-contract-{version_id}"
        + (f"-{preparation_id}" if preparation_id else ""),
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(time_limit=300, max_retries=0, queue="default")
def sweep_stale_design_readings() -> dict[str, int]:
    from simulate.services.harness_design_review import sweep_stale_readings

    close_old_connections()
    try:
        return sweep_stale_readings()
    finally:
        close_old_connections()
