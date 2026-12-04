"""Read-only selectors for submitted hosted harness runs and live run status derivation."""

from __future__ import annotations

import uuid
from typing import Any

from simulate.constants.live_view import LiveRunStatus
from simulate.models import HostedHarnessJob
from simulate.selectors.agent_environments import in_scope
from simulate.services.harness_cancel import cancel_status
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    run_idempotency_key,
)


def derive_live_run_status(job: HostedHarnessJob) -> LiveRunStatus:
    """Derive LiveRunStatus from job state, stop confirmation, and failure domain."""
    state = job.state
    if state == HostedHarnessJob.State.COMPLETED:
        return LiveRunStatus.COMPLETED
    if state == HostedHarnessJob.State.CANCELED:
        stop_state = cancel_status(job)
        if stop_state == "confirmed" or stop_state is None:
            return LiveRunStatus.STOPPED
        if stop_state == "cleanup_failed":
            return LiveRunStatus.CLEANUP_FAILED
        if stop_state == "unconfirmed":
            return LiveRunStatus.STOP_UNCONFIRMED
        return LiveRunStatus.STOP_REQUESTED
    if state == HostedHarnessJob.State.FAILED:
        failure_domain = (job.failure or {}).get("domain")
        if failure_domain in PLATFORM_FAILURE_DOMAINS:
            return LiveRunStatus.INTERRUPTED
        return LiveRunStatus.FAILED
    if (
        state == HostedHarnessJob.State.CLEANING_UP
        or job.cancel_requested_at is not None
    ):
        if cancel_status(job) == "cleanup_failed":
            return LiveRunStatus.CLEANUP_FAILED
        return LiveRunStatus.STOP_REQUESTED
    if state in (HostedHarnessJob.State.RUNNING, HostedHarnessJob.State.FINALIZING):
        return LiveRunStatus.RUNNING
    return LiveRunStatus.QUEUED


def find_submitted_run_by_idempotency_key(
    *,
    organization: Any,
    environment_id: Any,
    idempotency_key: str,
    workspace: Any = None,
    coding_agent_key_id: str | None = None,
) -> HostedHarnessJob | None:
    """Resolve one submitted run scoped to organization, workspace, environment, and key."""
    if organization is None:
        return None
    normalized_key = idempotency_key.strip()
    if not normalized_key:
        return None
    try:
        environment_uuid = uuid.UUID(str(environment_id))
    except ValueError:
        return None

    environment = (
        HostedHarnessJob.no_workspace_objects.filter(
            id=environment_uuid,
            organization=organization,
            environment_id__isnull=True,
        )
        .filter(in_scope(workspace))
        .first()
    )
    if environment is None:
        return None

    effective_key = (
        f"coding-agent:{coding_agent_key_id}:{normalized_key}"
        if coding_agent_key_id is not None
        else normalized_key
    )
    stored_key = run_idempotency_key(environment, effective_key)
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            organization=organization,
            environment_id=environment.id,
            idempotency_key=stored_key,
            run_test_id__isnull=False,
            test_execution_id__isnull=False,
        )
        .filter(in_scope(workspace))
        .first()
    )
