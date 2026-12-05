"""Retention pruning for high-volume Simulation Live View event rows."""

from __future__ import annotations

from datetime import datetime, timedelta

import structlog
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from simulate.constants.live_view import AlkV14EventType
from simulate.models import HostedHarnessEvent, HostedHarnessJob

logger = structlog.get_logger(__name__)

DEFAULT_LIVE_VIEW_EVENT_RETENTION_DAYS = 14
_DEFAULT_BATCH_SIZE = 5000
_DEFAULT_MAX_BATCHES = 20

PRUNABLE_LIVE_VIEW_EVENT_TYPES: tuple[str, ...] = (
    AlkV14EventType.HEARTBEAT.value,
    AlkV14EventType.SCENARIO_TURN.value,
)
TERMINAL_HARNESS_JOB_STATES: tuple[str, ...] = (
    HostedHarnessJob.State.COMPLETED.value,
    HostedHarnessJob.State.FAILED.value,
    HostedHarnessJob.State.CANCELED.value,
)


def configured_live_view_event_retention_days() -> int:
    raw_days = getattr(
        settings,
        "LIVE_VIEW_EVENT_RETENTION_DAYS",
        DEFAULT_LIVE_VIEW_EVENT_RETENTION_DAYS,
    )
    try:
        parsed_days = int(raw_days)
    except (TypeError, ValueError):
        return DEFAULT_LIVE_VIEW_EVENT_RETENTION_DAYS
    return max(1, parsed_days)


def prune_old_live_view_events_rows(
    *,
    retention_days: int | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    max_batches: int = _DEFAULT_MAX_BATCHES,
    now: datetime | None = None,
) -> dict[str, int]:
    """Delete heartbeat and scenario_turn rows for terminal jobs older than retention_days."""
    resolved_days = (
        max(1, int(retention_days))
        if retention_days is not None
        else configured_live_view_event_retention_days()
    )
    resolved_batch_size = max(1, int(batch_size))
    resolved_max_batches = max(1, int(max_batches))
    reference_time = now if now is not None else timezone.now()
    cutoff = reference_time - timedelta(days=resolved_days)

    candidate_queryset = (
        HostedHarnessEvent.no_workspace_objects.filter(
            event_type__in=PRUNABLE_LIVE_VIEW_EVENT_TYPES,
            attempt__job__state__in=TERMINAL_HARNESS_JOB_STATES,
        )
        .filter(
            Q(attempt__job__terminal_at__lt=cutoff)
            | Q(
                attempt__job__terminal_at__isnull=True,
                attempt__job__updated_at__lt=cutoff,
            )
        )
        .order_by("created_at", "event_id")
    )

    total_deleted = 0
    batches = 0
    for _ in range(resolved_max_batches):
        event_ids = list(
            candidate_queryset.values_list("event_id", flat=True)[:resolved_batch_size]
        )
        if not event_ids:
            break
        deleted_count, _ = HostedHarnessEvent.no_workspace_objects.filter(
            event_id__in=event_ids
        ).delete()
        total_deleted += deleted_count
        batches += 1
        if len(event_ids) < resolved_batch_size:
            break

    summary = {
        "deleted": total_deleted,
        "batches": batches,
        "retention_days": resolved_days,
    }
    if total_deleted > 0:
        logger.info("live_view_events_pruned", **summary)
    return summary


__all__ = [
    "DEFAULT_LIVE_VIEW_EVENT_RETENTION_DAYS",
    "PRUNABLE_LIVE_VIEW_EVENT_TYPES",
    "TERMINAL_HARNESS_JOB_STATES",
    "configured_live_view_event_retention_days",
    "prune_old_live_view_events_rows",
]
