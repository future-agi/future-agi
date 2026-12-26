"""Builds held until the agent version they name passes its check. A held build is
created and bound but not started: no sandbox runs and nothing is spent until the
check settles. A pass starts it as any build starts, or opens its design review
where one applies; a failure ends it with the check's own reason."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import structlog
from django.db import DatabaseError, transaction
from django.utils import timezone
from temporalio.exceptions import TemporalError

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.harness_agent_versions import (
    _side_row,
    version_not_ready_message,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    project_terminal_job_onto_run,
)

logger = structlog.get_logger(__name__)

Status = HarnessAgentVersionRuntime.PreflightStatus

HOLD_KEY = "agent_check_hold"
HOLD_STAGE = "waiting_for_agent_check"
HOLD_DEADLINE = timedelta(hours=2)

STARTED = "started"
FAILED = "failed"
HELD = "held"
NOT_HELD = "not_held"


def waits_for_check(
    runtime: HarnessAgentVersionRuntime, metadata: Mapping[str, Any]
) -> bool:
    """Whether a build naming this version is held: the version it names is still
    being checked."""
    return runtime.preflight_status == Status.PENDING and str(
        metadata.get("agent_version_id") or ""
    ) == str(runtime.agent_version_id)


def hold_record(runtime: HarnessAgentVersionRuntime) -> dict[str, str]:
    version = runtime.agent_version
    return {
        "agent_version_id": str(runtime.agent_version_id),
        "version_label": version.version_name or f"v{version.version_number}",
    }


def held_version_id(job: HostedHarnessJob) -> str | None:
    record = ((job.payload or {}).get("metadata") or {}).get(HOLD_KEY)
    if not isinstance(record, dict) or not record.get("agent_version_id"):
        return None
    return str(record["agent_version_id"])


def is_held(job: HostedHarnessJob) -> bool:
    return (
        job.state == HostedHarnessJob.State.RECEIVED
        and held_version_id(job) is not None
    )


def ended_at_hold(job: HostedHarnessJob) -> bool:
    """A build ended while it was held, by its check or by a stop: its version
    never passed its check."""
    failure = job.failure if isinstance(job.failure, dict) else {}
    if failure.get("stage") == HOLD_STAGE:
        return True
    return (
        job.state == HostedHarnessJob.State.CANCELED
        and held_version_id(job) is not None
    )


def unheld_payload(job: HostedHarnessJob) -> dict[str, Any]:
    metadata = dict((job.payload or {}).get("metadata") or {})
    metadata.pop(HOLD_KEY, None)
    return {**job.payload, "metadata": metadata}


def _queue(job: HostedHarnessJob) -> dict[str, Any]:
    held = {
        "record": job.payload["metadata"][HOLD_KEY],
        "deadline_at": job.deadline_at,
    }
    job.payload = unheld_payload(job)
    job.state = HostedHarnessJob.State.QUEUED
    job.current_stage = "queued"
    job.deadline_at = timezone.now() + timedelta(
        seconds=job.payload["runtime"]["max_duration_seconds"]
    )
    job.save(
        update_fields=["payload", "state", "current_stage", "deadline_at", "updated_at"]
    )
    return held


def _hold_again(job_id: Any, held: dict[str, Any]) -> None:
    with transaction.atomic():
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=job_id)
            .first()
        )
        if job is None or job.state != HostedHarnessJob.State.QUEUED:
            return
        metadata = dict((job.payload or {}).get("metadata") or {})
        metadata[HOLD_KEY] = held["record"]
        job.payload = {**job.payload, "metadata": metadata}
        job.state = HostedHarnessJob.State.RECEIVED
        job.current_stage = HOLD_STAGE
        job.deadline_at = held["deadline_at"]
        job.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "deadline_at",
                "updated_at",
            ]
        )


def _start(job: HostedHarnessJob, held: dict[str, Any]) -> str:
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    retry = job.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(job.id),
            public_base_url(None),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except (HostedHarnessError, OSError, RuntimeError, TemporalError):
        logger.warning(
            "held_build_not_started", environment_id=str(job.id), exc_info=True
        )
        _hold_again(job.id, held)
        return HELD
    logger.info("held_build_started", environment_id=str(job.id))
    return STARTED


def _fail(job: HostedHarnessJob, *, code: str, message: str) -> None:
    now = timezone.now()
    job.payload = unheld_payload(job)
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.terminal_at = now
    job.failure = {
        "domain": "agent",
        "stage": HOLD_STAGE,
        "code": code,
        "message": message,
        "retryable": False,
    }
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "terminal_at",
            "failure",
            "updated_at",
        ]
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(job.id)
    project_terminal_job_onto_run(job, now)
    logger.info("held_build_failed", environment_id=str(job.id), code=code)


def release_held_build(job_id: Any) -> str:
    """Start a held build whose version passed its check, or end it when the check
    failed or did not settle within ``HOLD_DEADLINE``. Decided once per build under
    its row lock; a build no longer held is left as it is. A build whose design is
    reviewed opens its review under the lock instead, and its approval starts it.
    Otherwise the build is queued and committed before its workflow starts, outside
    the lock; one whose start could not be scheduled is held again for the next
    release."""
    with transaction.atomic():
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=job_id)
            .first()
        )
        if job is None:
            return NOT_HELD
        version_id = held_version_id(job)
        if version_id is None or job.state != HostedHarnessJob.State.RECEIVED:
            return NOT_HELD
        runtime = _side_row(version_id)
        if runtime is not None and runtime.preflight_status in (
            Status.PASSED,
            Status.LEGACY,
        ):
            from simulate.services.harness_design_review import (
                begin_design_review,
                review_applies,
                review_contract_for,
            )

            if review_applies(runtime, job.payload):
                job.payload = unheld_payload(job)
                begin_design_review(job, runtime, review_contract_for(runtime))
                logger.info("held_build_reviewing", environment_id=str(job.id))
                return STARTED
            held = _queue(job)
        else:
            return _settle(job, runtime)
    return _start(job, held)


def _settle(job: HostedHarnessJob, runtime: HarnessAgentVersionRuntime | None) -> str:
    from simulate.services.agent_version_steps import check_failure

    if runtime is not None and runtime.preflight_status == Status.PENDING:
        if job.created_at > timezone.now() - HOLD_DEADLINE:
            return HELD
        label = job.payload["metadata"][HOLD_KEY].get("version_label") or (
            "The agent version"
        )
        _fail(
            job,
            code="agent_check_timed_out",
            message=f"{label}'s check didn't finish in time, so nothing was"
            " built. Build again.",
        )
        return FAILED
    if runtime is None:
        _fail(
            job,
            code="version_not_found",
            message="The agent version this build names is gone, so nothing"
            " was built. Build again.",
        )
        return FAILED
    _fail(
        job,
        code=str((check_failure(runtime) or {}).get("code") or "version_not_ready"),
        message=version_not_ready_message(runtime),
    )
    return FAILED


def _held_job_ids(**filters: Any) -> list[Any]:
    return list(
        HostedHarnessJob.no_workspace_objects.filter(
            state=HostedHarnessJob.State.RECEIVED,
            current_stage=HOLD_STAGE,
            **filters,
        ).values_list("id", flat=True)
    )


def release_held_builds(version_id: Any) -> None:
    """Release every build held on this version, once its check settled."""
    for job_id in _held_job_ids(agent_version_id=version_id):
        try:
            release_held_build(job_id)
        except DatabaseError:
            logger.warning(
                "held_build_release_failed",
                environment_id=str(job_id),
                exc_info=True,
            )


def release_on_commit(version_id: Any) -> None:
    transaction.on_commit(lambda: release_held_builds(version_id))


def sweep_held_builds() -> dict[str, int]:
    """Release what a settle missed, and end builds held past ``HOLD_DEADLINE``."""
    counts = {"checked": 0, STARTED: 0, FAILED: 0}
    for job_id in _held_job_ids():
        counts["checked"] += 1
        try:
            outcome = release_held_build(job_id)
        except DatabaseError:
            logger.warning(
                "held_build_sweep_failed", environment_id=str(job_id), exc_info=True
            )
            continue
        if outcome in (STARTED, FAILED):
            counts[outcome] += 1
    return counts
