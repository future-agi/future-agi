"""Prepare an older code agent for fit using the same reader as a fresh build.

The readiness result and production version stay unchanged. A separate note in
the runtime report owns this attempt, so polling never starts another reading
and a failed reading waits for an explicit retry.
"""

from datetime import timedelta
from uuid import UUID, uuid4

import structlog
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import AgentVersion, HarnessAgentVersionRuntime
from simulate.services.harness_code_agents import code_runtime
from simulate.services.hosted_harness import HostedHarnessError
from simulate.utils.websocket_notifications import schedule_agent_runtime_update

NOTE = "_ready_environment_reading"
PENDING = "agent_reading_pending"
FAILED = "agent_reading_failed"
logger = structlog.get_logger(__name__)


def _pending() -> HostedHarnessError:
    return HostedHarnessError(
        PENDING,
        "Preparing agent: reading its tools before matching this environment. You can come back later.",
        status_code=409,
        retryable=True,
    )


def _save(runtime, note):
    runtime.preflight_report = {**(runtime.preflight_report or {}), NOTE: note}
    runtime.save(update_fields=["preflight_report", "updated_at"])
    schedule_agent_runtime_update(runtime, stage=note.get("state"))


def ensure_ready_agent_contract(version: AgentVersion, *, retry: bool = False) -> None:
    """Called only by scoped, writable fit/adaptation requests, before matching."""
    from simulate.services.agent_contracts import (
        has_tool_reading,
        stored_version_contract,
    )

    runtime = code_runtime(version)
    if runtime is None:
        return
    contract = stored_version_contract(version.id)
    # A correctly read agent with zero tools is a valid result, not work to retry.
    if has_tool_reading(contract):
        return
    from simulate.tasks.harness_agent_versions import DESIGN_READING_DEADLINE_SECONDS

    error = _pending()
    with transaction.atomic():
        runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.select_for_update().get(
                id=runtime.id
            )
        )
        status = runtime.preflight_status
        if status == HarnessAgentVersionRuntime.PreflightStatus.PENDING:
            # A newly connected agent already has a reading/check workflow.
            raise _pending()
        if status not in (
            HarnessAgentVersionRuntime.PreflightStatus.PASSED,
            HarnessAgentVersionRuntime.PreflightStatus.LEGACY,
        ):
            raise HostedHarnessError(
                FAILED,
                "This agent version has not passed readiness. Open the agent in Agents and retry its check.",
                status_code=409,
            )
        note = (runtime.preflight_report or {}).get(NOTE) or {}
        if note.get("state") == "pending":
            started = parse_datetime(note.get("started_at") or "")
            if started and timezone.now() < started + timedelta(
                seconds=DESIGN_READING_DEADLINE_SECONDS
            ):
                raise _pending()
            note = {
                **note,
                "state": "failed",
                "message": "Reading the agent timed out. Retry to prepare it again.",
            }
            _save(runtime, note)
        if note and not retry:
            error = HostedHarnessError(
                FAILED,
                note.get("message")
                or "The reading did not produce usable tools. Retry to prepare the agent again.",
                status_code=409,
                retryable=True,
            )
        else:
            attempt = str(uuid4())
            _save(
                runtime,
                {
                    "state": "pending",
                    "attempt": attempt,
                    "started_at": timezone.now().isoformat(),
                },
            )
            transaction.on_commit(lambda: _schedule(str(version.id), attempt))
    # Raise after committing the preparation note (including timeout/failure).
    raise error


def _schedule(version_id: str, attempt: str) -> None:
    from simulate.tasks.harness_agent_versions import schedule_agent_contract_reading

    try:
        schedule_agent_contract_reading(version_id, preparation_id=attempt)
    except Exception:  # noqa: BLE001 - surface dispatch failures to the waiting user
        logger.warning(
            "ready_agent_reading_dispatch_failed", version_id=version_id, exc_info=True
        )
        finish_ready_agent_reading(
            version_id,
            attempt,
            failed=True,
            message="Reading the agent could not start. Retry to prepare it again.",
        )


def finish_ready_agent_reading(
    version_id: str, attempt: str, *, failed: bool, message: str = ""
) -> None:
    with transaction.atomic():
        runtime = (
            HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
            .filter(agent_version_id=UUID(version_id))
            .first()
        )
        if runtime is None:
            return
        note = (runtime.preflight_report or {}).get(NOTE) or {}
        if note.get("attempt") != attempt:
            return
        _save(
            runtime,
            {
                **note,
                "state": "failed" if failed else "complete",
                **({"message": message} if message else {}),
            },
        )
