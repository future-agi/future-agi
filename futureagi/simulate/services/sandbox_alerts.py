from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from datetime import datetime

import structlog
from django.core.cache import cache

from simulate.models import SandboxSlot
from simulate.services.sandbox_limits import (
    alert_cooldown_seconds,
    alert_oldest_wait_seconds_threshold,
    alert_queue_length_threshold,
    max_wait_seconds,
)
from tfc.utils.slack import send_critical_slack_notification

logger = structlog.get_logger(__name__)

_QUEUE_LENGTH_ALERT_KEY = "sandbox:alert:queue_length"
_OLDEST_WAIT_ALERT_KEY = "sandbox:alert:oldest_wait"
_SLACK_TIMEOUT_SECONDS = 10
_SAMPLE_JOB_ID_LIMIT = 5

_LOCAL_COOLDOWN_LOCK = threading.Lock()
_LOCAL_COOLDOWNS: dict[str, float] = {}


def clear_alert_dedupe_state() -> None:
    with _LOCAL_COOLDOWN_LOCK:
        _LOCAL_COOLDOWNS.clear()
    for key in (_QUEUE_LENGTH_ALERT_KEY, _OLDEST_WAIT_ALERT_KEY):
        try:
            cache.delete(key)
        except Exception:
            logger.warning(
                "sandbox_capacity_alert_cache_clear_failed", key=key, exc_info=True
            )


def _claim_cooldown(key: str, cooldown_seconds: int) -> bool:
    now_mono = time.monotonic()
    try:
        claimed = bool(cache.add(key, 1, timeout=cooldown_seconds))
    except Exception:
        logger.warning(
            "sandbox_capacity_alert_cache_unavailable", key=key, op="add", exc_info=True
        )
        with _LOCAL_COOLDOWN_LOCK:
            expires = _LOCAL_COOLDOWNS.get(key, 0.0)
            if expires > now_mono:
                return False
            _LOCAL_COOLDOWNS[key] = now_mono + cooldown_seconds
            return True
    if claimed:
        with _LOCAL_COOLDOWN_LOCK:
            _LOCAL_COOLDOWNS[key] = now_mono + cooldown_seconds
    return claimed


def _reset_cooldown(key: str) -> None:
    with _LOCAL_COOLDOWN_LOCK:
        _LOCAL_COOLDOWNS.pop(key, None)
    try:
        cache.delete(key)
    except Exception:
        logger.warning(
            "sandbox_capacity_alert_cache_unavailable",
            key=key,
            op="delete",
            exc_info=True,
        )


def _send_slack_best_effort(alert_type: str, message: str) -> None:
    try:
        send_critical_slack_notification(message, timeout=_SLACK_TIMEOUT_SECONDS)
    except Exception:
        logger.warning(
            "sandbox_capacity_slack_alert_failed",
            alert_type=alert_type,
            exc_info=True,
        )


def evaluate_stale_waiter_alerts(
    stale_rows: Sequence[SandboxSlot],
    *,
    now: datetime,
    stale_after_seconds: int,
) -> dict[str, int]:
    """One log line and one batched Slack message per pass for hosted waiters whose
    workflow stopped polling. A row alerts once for each heartbeat it stopped on,
    claimed in Postgres, so it alerts again only after it polled and died again.
    The rows stay queued; they are only left out of ranking and the wait alerts.
    Never raises into the reconciler loop.
    """
    counts = {"alerts_stale_waiting": 0}
    if not stale_rows:
        return counts
    ordered = sorted(stale_rows, key=lambda r: (r.enqueued_at, r.id))
    logger.warning(
        "sandbox_stale_waiting_hosted_skipped",
        count=len(ordered),
        sample_job_ids=[r.owner_id for r in ordered[:_SAMPLE_JOB_ID_LIMIT]],
        stale_after_seconds=stale_after_seconds,
    )
    newly_stale: list[SandboxSlot] = []
    for row in ordered:
        heartbeat = row.wait_heartbeat_at or row.enqueued_at
        if row.stale_wait_alerted_for == heartbeat:
            continue
        claim = SandboxSlot.no_workspace_objects.filter(
            id=row.id, state=SandboxSlot.State.WAITING
        )
        if row.wait_heartbeat_at is None:
            claim = claim.filter(wait_heartbeat_at__isnull=True)
        else:
            claim = claim.filter(wait_heartbeat_at=row.wait_heartbeat_at)
        claimed = claim.exclude(stale_wait_alerted_for=heartbeat).update(
            stale_wait_alerted_for=heartbeat, updated_at=now
        )
        if claimed == 1:
            newly_stale.append(row)
    if newly_stale:
        counts["alerts_stale_waiting"] = len(newly_stale)
        sample_ids = ", ".join(r.owner_id for r in newly_stale[:_SAMPLE_JOB_ID_LIMIT])
        _send_slack_best_effort(
            "stale_waiting",
            (
                f"Hosted sandbox waiting-queue alert: {len(newly_stale)} queued "
                f"job(s) stopped polling (no heartbeat for over "
                f"{stale_after_seconds}s). They keep their place; admission and "
                f"the wait alerts ignore them until they poll again. "
                f"Sample job_ids: {sample_ids}"
            ),
        )
    return counts


def evaluate_waiting_queue_alerts(
    waiting_rows: Sequence[SandboxSlot],
    *,
    now: datetime,
    active_slots: int,
    acquiring_slots: int,
    platform_limit: int,
) -> dict[str, int]:
    """Emit deduplicated IDs/counts-only alerts for long waits and queue depth.

    Never drops waiting jobs and never raises into the reconciler loop.
    """
    counts = {
        "alerts_max_wait": 0,
        "alerts_queue_length": 0,
        "alerts_oldest_wait": 0,
    }
    queue_length = len(waiting_rows)
    max_wait_s = max_wait_seconds()
    length_threshold = alert_queue_length_threshold()
    oldest_threshold = alert_oldest_wait_seconds_threshold()
    cooldown_s = alert_cooldown_seconds()

    oldest_row: SandboxSlot | None = None
    oldest_wait_s = 0.0
    if waiting_rows:
        oldest_row = min(waiting_rows, key=lambda r: (r.enqueued_at, r.id))
        oldest_wait_s = max(0.0, (now - oldest_row.enqueued_at).total_seconds())

    # 1. Per-job max-wait alerts (durable Postgres atomic claim, 1 batched Slack summary).
    newly_exceeded: list[tuple[SandboxSlot, int]] = []
    for row in waiting_rows:
        if row.max_wait_alerted_at is not None:
            continue
        waited_s = int(max(0.0, (now - row.enqueued_at).total_seconds()))
        if waited_s < max_wait_s:
            continue
        claimed = SandboxSlot.no_workspace_objects.filter(
            id=row.id,
            state=SandboxSlot.State.WAITING,
            max_wait_alerted_at__isnull=True,
        ).update(max_wait_alerted_at=now, updated_at=now)
        if claimed != 1:
            continue
        newly_exceeded.append((row, waited_s))
        logger.warning(
            "sandbox_capacity_job_max_wait_exceeded",
            job_id=row.owner_id,
            slot_id=str(row.id),
            organization_id=str(row.organization_id) if row.organization_id else None,
            wait_reason=row.wait_reason or SandboxSlot.WaitReason.PLATFORM_CAPACITY,
            waited_seconds=waited_s,
            max_wait_seconds=max_wait_s,
            queue_length=queue_length,
        )

    if newly_exceeded:
        counts["alerts_max_wait"] = len(newly_exceeded)
        sample_ids = ", ".join(
            row.owner_id for row, _ in newly_exceeded[:_SAMPLE_JOB_ID_LIMIT]
        )
        max_waited = max(waited for _, waited in newly_exceeded)
        _send_slack_best_effort(
            "max_wait_exceeded",
            (
                f"Hosted sandbox capacity alert: {len(newly_exceeded)} queued job(s) "
                f"exceeded max wait ({max_wait_s}s; oldest {max_waited}s, "
                f"queue_length={queue_length}, active={active_slots}, "
                f"acquiring={acquiring_slots}, limit={platform_limit}). "
                f"Sample job_ids: {sample_ids}"
            ),
        )

    # 2. Queue-length threshold alert (cooldown + immediate reset on recovery).
    if queue_length >= length_threshold:
        if _claim_cooldown(_QUEUE_LENGTH_ALERT_KEY, cooldown_s):
            counts["alerts_queue_length"] = 1
            logger.warning(
                "sandbox_capacity_queue_length_alert",
                queue_length=queue_length,
                threshold=length_threshold,
                oldest_wait_seconds=int(oldest_wait_s),
                active_slots=active_slots,
                acquiring_slots=acquiring_slots,
                platform_limit=platform_limit,
            )
            _send_slack_best_effort(
                "queue_length",
                (
                    f"Hosted sandbox capacity queue length alert: {queue_length} jobs waiting "
                    f"(threshold={length_threshold}, oldest_wait={int(oldest_wait_s)}s, "
                    f"active={active_slots}, acquiring={acquiring_slots}, limit={platform_limit})."
                ),
            )
    else:
        _reset_cooldown(_QUEUE_LENGTH_ALERT_KEY)

    # 3. Oldest-wait threshold alert (cooldown + immediate reset on recovery).
    if oldest_row is not None and oldest_wait_s >= oldest_threshold:
        if _claim_cooldown(_OLDEST_WAIT_ALERT_KEY, cooldown_s):
            counts["alerts_oldest_wait"] = 1
            logger.warning(
                "sandbox_capacity_oldest_wait_alert",
                oldest_wait_seconds=int(oldest_wait_s),
                threshold=oldest_threshold,
                oldest_job_id=oldest_row.owner_id,
                queue_length=queue_length,
                active_slots=active_slots,
                acquiring_slots=acquiring_slots,
                platform_limit=platform_limit,
            )
            _send_slack_best_effort(
                "oldest_wait",
                (
                    f"Hosted sandbox oldest wait alert: oldest queued job waited "
                    f"{int(oldest_wait_s)}s (threshold={oldest_threshold}s, "
                    f"oldest_job_id={oldest_row.owner_id}, queue_length={queue_length}, "
                    f"active={active_slots}, acquiring={acquiring_slots}, limit={platform_limit})."
                ),
            )
    else:
        _reset_cooldown(_OLDEST_WAIT_ALERT_KEY)

    if queue_length > 0 or any(counts.values()):
        logger.info(
            "sandbox_capacity_queue_snapshot",
            queue_length=queue_length,
            oldest_wait_seconds=int(oldest_wait_s),
            active_slots=active_slots,
            acquiring_slots=acquiring_slots,
            platform_limit=platform_limit,
        )

    return counts
