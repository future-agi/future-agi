"""Retry retiring ephemeral sandbox keys when a hosted harness job's initial revoke fails."""

from __future__ import annotations

from typing import Any

import structlog
from temporalio.common import WorkflowIDConflictPolicy

from tfc.temporal.drop_in import temporal_activity

logger = structlog.get_logger(__name__)


class SandboxKeyRevokeFailed(RuntimeError):
    """Raised when the gateway does not confirm sandbox key revocation so Temporal retries."""


@temporal_activity(time_limit=60, max_retries=10, retry_delay=15, queue="default")
def retry_hosted_harness_sandbox_key_revoke(
    job_id: str, run_id: str, key_id: str
) -> dict[str, Any]:
    from simulate.services.sandbox_ephemeral_key import revoke_ephemeral_sandbox_key

    revoked = revoke_ephemeral_sandbox_key(run_id, key_id=key_id)
    if not revoked:
        logger.error(
            "hosted_harness_sandbox_key_revoke_retry_failed",
            job_id=job_id,
            run_id=run_id,
            key_id=key_id,
        )
        raise SandboxKeyRevokeFailed(
            f"failed to revoke sandbox key {key_id} for {run_id}"
        )
    return {
        "job_id": job_id,
        "run_id": run_id,
        "key_id": key_id,
        "revoked": True,
    }


def schedule_sandbox_key_revoke_retry(job_id: str, run_id: str, key_id: str) -> bool:
    try:
        retry_hosted_harness_sandbox_key_revoke.apply_async(
            args=[job_id, run_id, key_id],
            task_id=f"hosted-harness-key-revoke-{run_id}-{key_id}",
            id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            dispatch_timeout_seconds=30,
        )
    except Exception:  # noqa: BLE001 - best-effort dispatch; logged for visibility
        logger.error(
            "hosted_harness_sandbox_key_revoke_retry_not_scheduled",
            job_id=job_id,
            run_id=run_id,
            key_id=key_id,
            exc_info=True,
        )
        return False
    return True


@temporal_activity(time_limit=120, max_retries=0, queue="default")
def sweep_expired_sandbox_gateway_keys() -> dict[str, int]:
    """Retire expired sandbox gateway keys and retry any unconfirmed revokes."""
    from simulate.services.sandbox_ephemeral_key import sweep_sandbox_ephemeral_keys

    stats = sweep_sandbox_ephemeral_keys()
    if stats["revoked"] or stats["failed"] or stats.get("dropped"):
        logger.info("hosted_harness_sandbox_key_sweep_completed", **stats)
    return stats
