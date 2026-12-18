"""Retire recorded ephemeral sandbox keys whenever a hosted harness job ends."""

from __future__ import annotations

from typing import Any

import structlog

logger = structlog.get_logger(__name__)


def job_sandbox_key_run_ids(job_id: Any) -> tuple[str, ...]:
    """Return all ephemeral sandbox key run identifiers associated with a hosted job."""
    resolved = str(job_id)
    return (f"job-{resolved}", f"author-{resolved}")


def retire_job_sandbox_keys(job_id: Any, *, schedule_retry: bool = True) -> list[str]:
    """Revoke every recorded ephemeral sandbox key for ``job_id``.

    Any key whose revoke does not confirm removal is handed to a retry activity
    when ``schedule_retry`` is true so transient gateway failures are retried
    rather than dropped. Returns the list of ``run_id`` values whose revoke
    still requires retry.
    """
    from simulate.services.sandbox_ephemeral_key import (
        _peek_key_id,
        revoke_ephemeral_sandbox_key,
    )

    job_id_str = str(job_id)
    failed_run_ids: list[str] = []
    for run_id in job_sandbox_key_run_ids(job_id_str):
        key_id = _peek_key_id(run_id)
        if not key_id:
            continue
        try:
            revoked = revoke_ephemeral_sandbox_key(run_id, key_id=key_id)
        except Exception:  # noqa: BLE001 - schedule retry instead of dropping revoke
            logger.warning(
                "hosted_harness_sandbox_key_retire_error",
                job_id=job_id_str,
                run_id=run_id,
                key_id=key_id,
                exc_info=True,
            )
            revoked = False
        if not revoked:
            failed_run_ids.append(run_id)
            if schedule_retry:
                from simulate.tasks.hosted_harness_key_retirement import (
                    schedule_sandbox_key_revoke_retry,
                )

                schedule_sandbox_key_revoke_retry(job_id_str, run_id, key_id)
    return failed_run_ids


def schedule_job_sandbox_key_retirement(job_id: Any) -> None:
    """Retire a hosted job's recorded sandbox keys once the current DB transaction commits."""
    from django.db import transaction

    job_id_str = str(job_id)

    def _retire() -> None:
        try:
            retire_job_sandbox_keys(job_id_str)
        except Exception:  # noqa: BLE001 - isolate retirement from sibling on_commit hooks
            logger.warning(
                "hosted_harness_sandbox_key_retirement_callback_failed",
                job_id=job_id_str,
                exc_info=True,
            )

    try:
        transaction.on_commit(_retire, robust=True)
    except TypeError:
        transaction.on_commit(_retire)
