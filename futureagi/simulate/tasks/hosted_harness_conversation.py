from __future__ import annotations

import threading

import structlog
from django.db import close_old_connections

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)
_recovery_disabled_lock = threading.Lock()
_recovery_disabled_state: dict[str, bool] = {"logged": False}


def _claim_recovery_disabled_info_log() -> bool:
    """Return True once per unconfigured streak across concurrent worker ticks."""
    with _recovery_disabled_lock:
        if _recovery_disabled_state["logged"]:
            return False
        _recovery_disabled_state["logged"] = True
        return True


def _reset_recovery_disabled_log() -> None:
    with _recovery_disabled_lock:
        _recovery_disabled_state["logged"] = False


@temporal_activity(
    time_limit=1200,
    max_retries=3,
    queue="simulation_runner",
)
def ensure_hosted_harness_conversation_runtime(
    conversation_id: str,
    endpoint_base_url: str,
) -> str:
    """Start or reuse the replaceable managed runtime for one durable conversation."""
    from simulate.models import HostedHarnessConversation
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_conversation import fail_source_mismatch
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    close_old_connections()
    try:
        conversation = HostedHarnessConversation.no_workspace_objects.select_related(
            "job",
            "job__organization",
        ).get(id=conversation_id)
        lease = HostedHarnessGateway().ensure_conversation_runtime(
            conversation.job,
            conversation=conversation,
            endpoint_base_url=endpoint_base_url,
        )
        return str(lease.id) if lease is not None else ""
    except HostedHarnessError as exc:
        if exc.code != "conversation_source_snapshot_changed":
            raise
        fail_source_mismatch(conversation_id, exc.message)
        return ""
    finally:
        close_old_connections()


def schedule_conversation_runtime(
    conversation_id: str, endpoint_base_url: str, *, wakeup: str | None = None
):
    """Ask for a runtime; requests for one conversation coalesce while a start runs.

    A ``wakeup`` uses its own task ID so a start already running cannot absorb it;
    repeated wakeups with the same tag still coalesce."""
    from temporalio.common import WorkflowIDConflictPolicy

    task_id = f"hosted-conversation-runtime-{conversation_id}"
    return ensure_hosted_harness_conversation_runtime.apply_async(
        args=[conversation_id, endpoint_base_url],
        task_id=f"{task_id}-{wakeup}" if wakeup else task_id,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )


@temporal_activity(time_limit=600, max_retries=3, queue="default")
def promote_hosted_harness_conversation_checkpoint(
    conversation_id: str, turn_sequence: int
) -> str:
    """Publish a finished chat turn's workspace to its environment."""
    from simulate.services.hosted_harness import HostedHarnessError, is_harness_refusal
    from simulate.services.hosted_harness_conversation import (
        promote_turn_checkpoint,
        record_platform_landing_refused,
        report_checkpoint_rejection,
        start_chat_after_platform_landing,
    )

    try:
        environment = promote_turn_checkpoint(conversation_id, turn_sequence)
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        # A checkpoint that cannot be published stays unpublished; retrying cannot fix it.
        # A 4xx refusal is an outcome of the turn, not a fault: no error event.
        log = logger.warning if is_harness_refusal(exc) else logger.error
        log(
            "hosted_conversation_checkpoint_rejected",
            conversation_id=conversation_id,
            code=exc.code,
            message=exc.message,
        )
        if exc.code in {
            "scenario_key_retired",
            "scenario_key_taken",
            "draft_changed",
            "conversation_checkpoint_stale",
            "starting_record_not_as_seeded",
        }:
            # The person has to act (rename, or ask again), so they need to see why.
            report_checkpoint_rejection(conversation_id, exc.message)
        record_platform_landing_refused(
            conversation_id=conversation_id, turn_sequence=turn_sequence
        )
        start_chat_after_platform_landing(
            conversation_id=conversation_id, turn_sequence=turn_sequence
        )
        return ""
    start_chat_after_platform_landing(
        conversation_id=conversation_id, turn_sequence=turn_sequence
    )
    return str(environment.id) if environment is not None else ""


@temporal_activity(time_limit=120, max_retries=0, queue="default")
def recover_hosted_harness_conversations() -> dict[str, int]:
    """Restart chat runtimes that died holding messages; the next tick retries a failure."""
    from simulate.services.harness_designs import recover_reviewed_designs
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_conversation import (
        recover_stalled_conversations,
    )
    from simulate.services.hosted_harness_ingress import _public_base_url

    try:
        base_url = _public_base_url(None)
    except HostedHarnessError as exc:
        # Every hosted callback needs this URL, so a stack without it cannot run chat at all.
        if exc.code == "public_base_url_missing":
            if _claim_recovery_disabled_info_log():
                logger.info(
                    "hosted_conversation_recovery_disabled",
                    reason="no_public_url",
                )
            else:
                logger.debug(
                    "hosted_conversation_recovery_disabled",
                    reason="no_public_url",
                )
        else:
            logger.error(
                "hosted_conversation_recovery_disabled",
                reason=exc.code or "no_public_url",
            )
        return {}
    _reset_recovery_disabled_log()
    close_old_connections()
    try:
        counts = recover_stalled_conversations(
            lambda conversation_id: schedule_conversation_runtime(
                conversation_id, base_url
            )
        )
        if dispatched := recover_reviewed_designs(base_url):
            counts["reviewed_designs_dispatched"] = dispatched
    finally:
        close_old_connections()
    if (
        counts.get("restarted")
        or counts.get("settled")
        or counts.get("abandoned")
        or counts.get("reaped")
    ):
        logger.info("hosted_conversation_recovery", **counts)
    return counts
