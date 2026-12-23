"""Housekeeping and retention for gateway outbound webhook events.

All operations use existing ``AgentccWebhook`` and ``AgentccWebhookEvent``
columns (zero schema migrations):
- ``enforce_pending_cap`` bounds pending backlog per webhook by dead-lettering
  the oldest excess rows.
- ``expire_stale_pending_events`` dead-letters pending events that were last due
  more than ``AGENTCC_WEBHOOK_PENDING_MAX_AGE_HOURS`` ago.
- ``cancel_orphaned_webhook_events`` dead-letters pending events belonging to
  inactive or soft-deleted webhooks.
- ``purge_webhook_events`` deletes aged delivered, terminal, or deleted-webhook
  event rows in bounded batches.
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

import structlog
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from agentcc.models.webhook import AgentccWebhookEvent

logger = structlog.get_logger(__name__)

DEFAULT_PENDING_MAX_AGE_HOURS = 24
DEFAULT_MAX_PENDING_PER_WEBHOOK = 10_000
DEFAULT_BATCH_SIZE = 500

# How long a claimed event stays with the sender that claimed it: well above
# webhook_delivery.TOTAL_POST_SECONDS. An event whose sender died is due again
# when it ends.
DELIVERY_LEASE = timedelta(seconds=60)
# A claim made just after the clock was read here, or by a host whose clock is
# ahead, ends later than DELIVERY_LEASE from now.
CLAIM_MARGIN = timedelta(seconds=30)

PENDING_EXPIRED_ERROR = "Pending webhook event expired before delivery."
PENDING_CAP_EXCEEDED_ERROR = "Pending webhook queue limit exceeded."
WEBHOOK_INACTIVE_OR_DELETED_ERROR = "Webhook is inactive or deleted"


def pending_max_age_hours() -> int:
    raw = getattr(
        settings,
        "AGENTCC_WEBHOOK_PENDING_MAX_AGE_HOURS",
        DEFAULT_PENDING_MAX_AGE_HOURS,
    )
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_PENDING_MAX_AGE_HOURS


def max_pending_per_webhook() -> int:
    raw = getattr(
        settings,
        "AGENTCC_WEBHOOK_MAX_PENDING_PER_WEBHOOK",
        DEFAULT_MAX_PENDING_PER_WEBHOOK,
    )
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_MAX_PENDING_PER_WEBHOOK


def _events():
    return AgentccWebhookEvent.no_workspace_objects


def may_be_in_a_send() -> Q:
    """Matches the pending events that a sender may be posting right now. A claim
    looks like a retry that is due soon, so such a retry matches too."""
    now = timezone.now()
    return Q(
        status=AgentccWebhookEvent.PENDING,
        next_retry_at__gt=now,
        next_retry_at__lte=now + DELIVERY_LEASE + CLAIM_MARGIN,
    )


def _batched_update(queryset, *, batch_size: int = DEFAULT_BATCH_SIZE, **fields) -> int:
    """Update the pending events of ``queryset`` in batches, but none that may be
    in a send: its sender could not store the result."""
    updated_total = 0
    while True:
        ids = list(
            queryset.exclude(may_be_in_a_send()).values_list("id", flat=True)[
                :batch_size
            ]
        )
        if not ids:
            break
        # A sender may have claimed or finished one since.
        updated = (
            _events()
            .filter(id__in=ids, status=AgentccWebhookEvent.PENDING)
            .exclude(may_be_in_a_send())
            .update(**fields)
        )
        updated_total += int(updated)
        if len(ids) < batch_size or not updated:
            break
    return updated_total


def _batched_delete(
    queryset,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sleep_seconds: float = 0.0,
    dry_run: bool = False,
) -> int:
    if dry_run:
        return int(queryset.count())
    deleted_total = 0
    while True:
        ids = list(queryset.values_list("id", flat=True)[:batch_size])
        if not ids:
            break
        deleted, _ = _events().filter(id__in=ids).delete()
        deleted_total += int(deleted)
        if len(ids) < batch_size:
            break
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)
    return deleted_total


def enforce_pending_cap(
    webhook_ids: Iterable[Any],
    *,
    max_pending: int | None = None,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Keep at most ``max_pending`` pending events per webhook.

    Excess oldest pending rows are transitioned to ``DEAD_LETTER`` so a
    stalled receiver cannot accumulate an unbounded queue. An event that may be
    in a send is left for the next call. ``0`` disables the cap.
    """
    cap = max_pending_per_webhook() if max_pending is None else max(0, int(max_pending))
    if cap <= 0:
        return 0
    unique_ids = list(dict.fromkeys(wid for wid in webhook_ids if wid is not None))
    if not unique_ids:
        return 0

    current_time = now or timezone.now()
    dropped_total = 0
    for webhook_id in unique_ids:
        pending_qs = _events().filter(
            webhook_id=webhook_id,
            status=AgentccWebhookEvent.PENDING,
            deleted=False,
        )
        pending_count = pending_qs.count()
        excess = pending_count - cap
        if excess <= 0:
            continue

        remaining = excess
        dropped_for_hook = 0
        while remaining > 0:
            chunk_size = min(remaining, batch_size)
            oldest_ids = list(
                pending_qs.exclude(may_be_in_a_send())
                .order_by("created_at", "id")
                .values_list("id", flat=True)[:chunk_size]
            )
            if not oldest_ids:
                break
            updated = (
                _events()
                .filter(id__in=oldest_ids, status=AgentccWebhookEvent.PENDING)
                .exclude(may_be_in_a_send())
                .update(
                    status=AgentccWebhookEvent.DEAD_LETTER,
                    next_retry_at=None,
                    last_error=PENDING_CAP_EXCEEDED_ERROR,
                    updated_at=current_time,
                )
            )
            dropped_for_hook += int(updated)
            remaining -= len(oldest_ids)
            if len(oldest_ids) < chunk_size:
                break

        if dropped_for_hook:
            dropped_total += dropped_for_hook
            logger.warning(
                "agentcc_webhook_pending_cap_enforced",
                webhook_id=str(webhook_id),
                cap=cap,
                dropped=dropped_for_hook,
            )

    return dropped_total


def expire_stale_pending_events(
    *,
    now: datetime | None = None,
    org_id: Any = None,
    event_ids: Iterable[Any] | None = None,
    max_age_hours: int | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Dead-letter pending events last due longer ago than the configured max age.

    An event is due at its ``next_retry_at``, or from its creation when it has
    none. Try again makes an old event due now, so it is sent and not expired
    for its creation time. ``0`` disables expiry.
    """
    hours = (
        pending_max_age_hours() if max_age_hours is None else max(0, int(max_age_hours))
    )
    if hours <= 0:
        return 0

    current_time = now or timezone.now()
    cutoff = current_time - timedelta(hours=hours)
    qs = (
        _events()
        .filter(
            status=AgentccWebhookEvent.PENDING,
            deleted=False,
        )
        .filter(
            Q(next_retry_at__isnull=True, created_at__lt=cutoff)
            | Q(next_retry_at__lt=cutoff)
        )
    )
    if org_id is not None:
        qs = qs.filter(organization_id=org_id)
    if event_ids:
        qs = qs.filter(id__in=event_ids)

    expired = _batched_update(
        qs,
        batch_size=batch_size,
        status=AgentccWebhookEvent.DEAD_LETTER,
        next_retry_at=None,
        last_error=PENDING_EXPIRED_ERROR,
        updated_at=current_time,
    )
    if expired:
        logger.info(
            "agentcc_webhook_pending_events_expired",
            expired=expired,
            max_age_hours=hours,
            org_id=str(org_id) if org_id is not None else None,
        )
    return expired


def cancel_orphaned_webhook_events(
    *,
    now: datetime | None = None,
    org_id: Any = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Dead-letter pending events belonging to inactive or soft-deleted webhooks."""
    current_time = now or timezone.now()
    qs = (
        _events()
        .filter(
            status=AgentccWebhookEvent.PENDING,
            deleted=False,
        )
        .filter(Q(webhook__deleted=True) | Q(webhook__is_active=False))
    )
    if org_id is not None:
        qs = qs.filter(organization_id=org_id)

    cancelled = _batched_update(
        qs,
        batch_size=batch_size,
        status=AgentccWebhookEvent.DEAD_LETTER,
        next_retry_at=None,
        last_error=WEBHOOK_INACTIVE_OR_DELETED_ERROR,
        updated_at=current_time,
    )
    if cancelled:
        logger.info(
            "agentcc_webhook_orphaned_events_cancelled",
            cancelled=cancelled,
            org_id=str(org_id) if org_id is not None else None,
        )
    return cancelled


def maintain_webhook_events(*, now: datetime | None = None) -> dict[str, int]:
    """Run periodic hygiene passes for pending gateway webhook events."""
    current_time = now or timezone.now()
    expired = expire_stale_pending_events(now=current_time)
    cancelled = cancel_orphaned_webhook_events(now=current_time)
    return {"expired": expired, "cancelled": cancelled}


def purge_webhook_events(
    *,
    delivered_older_than_days: int | None = None,
    terminal_older_than_days: int | None = None,
    deleted_webhooks: bool = False,
    organization_id: Any = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    sleep_seconds: float = 0.0,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, int]:
    """Delete aged or deleted-webhook ``AgentccWebhookEvent`` rows in batches."""
    current_time = now or timezone.now()
    base = _events().all()
    if organization_id is not None:
        base = base.filter(organization_id=organization_id)

    counts = {"delivered": 0, "deleted_webhooks": 0, "terminal": 0}
    remaining_base = base

    if deleted_webhooks:
        counts["deleted_webhooks"] = _batched_delete(
            base.filter(webhook__deleted=True),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            dry_run=dry_run,
        )
        # Keep dry-run and real-run counts disjoint when combined with age filters.
        remaining_base = base.filter(webhook__deleted=False)

    if delivered_older_than_days is not None:
        cutoff = current_time - timedelta(days=delivered_older_than_days)
        counts["delivered"] = _batched_delete(
            remaining_base.filter(
                status=AgentccWebhookEvent.DELIVERED, created_at__lt=cutoff
            ),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            dry_run=dry_run,
        )

    if terminal_older_than_days is not None:
        cutoff = current_time - timedelta(days=terminal_older_than_days)
        counts["terminal"] = _batched_delete(
            remaining_base.filter(
                status__in=[
                    AgentccWebhookEvent.FAILED,
                    AgentccWebhookEvent.DEAD_LETTER,
                ],
                created_at__lt=cutoff,
            ),
            batch_size=batch_size,
            sleep_seconds=sleep_seconds,
            dry_run=dry_run,
        )

    return counts
