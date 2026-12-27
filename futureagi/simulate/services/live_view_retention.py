"""Retention pruning for high-volume Simulation Live View event rows."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timedelta

import structlog
from django.conf import settings
from django.db.models import Count, Exists, Min, OuterRef, Q, QuerySet
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from simulate.constants.live_view import AlkV14EventType
from simulate.models import HostedHarnessEvent, HostedHarnessJob, HostedHarnessReceipt
from tfc.retention_switch import Expired, retention_deletes, within_limit

logger = structlog.get_logger(__name__)

DEFAULT_LIVE_VIEW_EVENT_RETENTION_DAYS = 14
_DEFAULT_BATCH_SIZE = 5000
_DEFAULT_MAX_SECONDS = 180.0
# Enough to see that rows wait; an exact count of this table is not worth its cost.
_COUNT_UP_TO = 100_000

PRUNABLE_LIVE_VIEW_EVENT_TYPES: tuple[str, ...] = (
    AlkV14EventType.HEARTBEAT.value,
    AlkV14EventType.SCENARIO_TURN.value,
)
_HEARTBEATS = Q(event_type=AlkV14EventType.HEARTBEAT.value)
_TURNS = Q(event_type=AlkV14EventType.SCENARIO_TURN.value, _has_receipt=True)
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


def _expired_events(cutoff: datetime) -> QuerySet[HostedHarnessEvent]:
    """The heartbeats and turns of runs that ended before ``cutoff``, oldest first."""
    receipt_exists = Exists(
        HostedHarnessReceipt.no_workspace_objects.filter(
            attempt_id=OuterRef("attempt_id"),
        ).filter(
            Q(
                execution_id__isnull=False,
                execution__execution_key=OuterRef("_payload_scenario_key"),
            )
            | Q(
                execution_id__isnull=True,
                scenario__scenario_key=OuterRef("_payload_scenario_key"),
            )
        )
    )
    return (
        HostedHarnessEvent.no_workspace_objects.filter(
            event_type__in=PRUNABLE_LIVE_VIEW_EVENT_TYPES,
            created_at__lt=cutoff,
            attempt__job__state__in=TERMINAL_HARNESS_JOB_STATES,
        )
        .filter(
            Q(attempt__job__terminal_at__lt=cutoff)
            | Q(
                attempt__job__terminal_at__isnull=True,
                attempt__job__updated_at__lt=cutoff,
            )
        )
        .annotate(
            _payload_scenario_key=KeyTextTransform("scenario_key", "payload"),
            _has_receipt=receipt_exists,
        )
        .order_by("created_at", "event_id")
    )


def count_expired_live_view_turns(*, now: datetime | None = None) -> Expired:
    """What the job would delete with ``retention_deletes``, of all organizations
    together. The heartbeats go without it, and are not counted."""
    days = configured_live_view_event_retention_days()
    cutoff = (now or timezone.now()) - timedelta(days=days)
    turns = _expired_events(cutoff).filter(_TURNS)
    counted = within_limit(
        lambda: turns.order_by().aggregate(rows=Count("pk"), oldest=Min("created_at"))
    ) or {"rows": None, "oldest": None}
    return Expired("all", "live_view_turns", days, **counted, hidden=0)


def prune_old_live_view_events_rows(
    *,
    retention_days: int | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    max_batches: int | None = None,
    max_seconds: float = _DEFAULT_MAX_SECONDS,
    now: datetime | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, int]:
    """Delete aged heartbeat rows and receipt-backed scenario_turn rows for terminal jobs.

    A turn can still be read from the events of a finished run. So turns wait for
    ``retention_deletes``, and are counted until then. Heartbeats, one every 5 seconds of
    a running job, say nothing once it has ended, and always go.
    """
    resolved_days = (
        max(1, int(retention_days))
        if retention_days is not None
        else configured_live_view_event_retention_days()
    )
    resolved_batch_size = max(1, int(batch_size))
    resolved_max_batches = max(1, int(max_batches)) if max_batches is not None else None
    resolved_max_seconds = max(0.0, float(max_seconds))
    reference_time = now if now is not None else timezone.now()
    cutoff = reference_time - timedelta(days=resolved_days)

    candidate_queryset = _expired_events(cutoff)
    if retention_deletes():
        candidate_queryset = candidate_queryset.filter(_HEARTBEATS | _TURNS)
    else:
        waiting = candidate_queryset.filter(_TURNS).order_by()
        rows = waiting[: _COUNT_UP_TO + 1].count()
        if rows:
            logger.info(
                "retention_would_delete",
                data="live_view_turns",
                days=resolved_days,
                rows=min(rows, _COUNT_UP_TO),
                there_are_more=rows > _COUNT_UP_TO,
            )
        candidate_queryset = candidate_queryset.filter(_HEARTBEATS)

    started_at = monotonic()
    total_deleted = 0
    batches = 0
    budget_exhausted = False
    cursor_created_at: datetime | None = None
    cursor_event_id: str | None = None

    while True:
        if resolved_max_batches is not None and batches >= resolved_max_batches:
            break
        if batches > 0 and (monotonic() - started_at) >= resolved_max_seconds:
            budget_exhausted = True
            break

        batch_queryset = candidate_queryset
        if cursor_created_at is not None and cursor_event_id is not None:
            batch_queryset = batch_queryset.filter(
                created_at__gte=cursor_created_at
            ).filter(
                Q(created_at__gt=cursor_created_at)
                | Q(created_at=cursor_created_at, event_id__gt=cursor_event_id)
            )

        batch_rows = list(
            batch_queryset.values_list("event_id", "created_at")[:resolved_batch_size]
        )
        if not batch_rows:
            break

        event_ids = [event_id for event_id, _ in batch_rows]
        cursor_event_id, cursor_created_at = batch_rows[-1]
        deleted_count, _ = HostedHarnessEvent.no_workspace_objects.filter(
            event_id__in=event_ids
        ).delete()
        total_deleted += deleted_count
        batches += 1
        if len(batch_rows) < resolved_batch_size:
            break

    summary = {
        "deleted": total_deleted,
        "batches": batches,
        "retention_days": resolved_days,
    }
    if total_deleted > 0 or budget_exhausted:
        logger.info(
            "live_view_events_pruned",
            **summary,
            budget_exhausted=budget_exhausted,
            elapsed_seconds=round(max(0.0, monotonic() - started_at), 3),
        )
    return summary


__all__ = [
    "DEFAULT_LIVE_VIEW_EVENT_RETENTION_DAYS",
    "PRUNABLE_LIVE_VIEW_EVENT_TYPES",
    "TERMINAL_HARNESS_JOB_STATES",
    "configured_live_view_event_retention_days",
    "prune_old_live_view_events_rows",
]
