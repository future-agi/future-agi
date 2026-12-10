"""Credits lookup helper for RL UI endpoints (reads ee UsageEventLog by event id)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from simulate.models import HostedHarnessJob, RlSession
from simulate.services import rl_sessions
from tfc.ee_gating import is_oss


def session_event_id(session: RlSession) -> uuid.UUID:
    """Deterministic billing event id for an outside-agent RL session."""
    return rl_sessions._usage_event_id(session)


def hosted_job_event_ids(job: HostedHarnessJob) -> list[uuid.UUID]:
    """Deterministic billing event ids for a hosted-agent job's attempts."""
    ids: list[uuid.UUID] = []
    for attempt in job.attempts.all():
        report = attempt.usage_report or {}
        for item in report.get("records") or []:
            item_id = item.get("id")
            if item_id and item.get("amount"):
                ids.append(uuid.uuid5(uuid.UUID(str(attempt.id)), str(item_id)))
    return ids


def credits_by_event_ids(event_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """Grouped lookup of priced ai_credits from ee UsageEventLog; empty on OSS."""
    if not event_ids or is_oss():
        return {}
    try:
        from ee.usage.models.usage import UsageEventLog
    except ImportError:
        return {}
    rows = UsageEventLog.objects.filter(
        event_id__in=event_ids,
        dimension="ai_credits",
    ).values_list("event_id", "amount_display")
    return {event_id: Decimal(amount) for event_id, amount in rows}


def format_decimal(value: Decimal) -> str:
    """Format a Decimal credit amount cleanly without scientific notation."""
    normalized = value.quantize(Decimal("0.01"))
    return format(normalized, "f")


def sum_credits(
    event_ids: list[uuid.UUID],
    priced: dict[uuid.UUID, Decimal],
    *,
    expected_count: int | None = None,
) -> tuple[str | None, bool]:
    """Sum priced credits for a set of event ids and flag partial coverage."""
    if is_oss():
        return None, False
    if not event_ids:
        return None, bool(expected_count)
    matched = [priced[eid] for eid in event_ids if eid in priced]
    if not matched:
        return None, bool(expected_count)
    total = sum(matched, Decimal("0"))
    partial = len(matched) < len(event_ids) or (
        expected_count is not None and len(matched) < expected_count
    )
    return format_decimal(total), partial


def resolve_ui_credits(
    sessions: list[RlSession],
    jobs: list[HostedHarnessJob],
) -> dict[Any, Decimal]:
    """Fetch all ai_credits rows for a batch of RL sessions and hosted jobs in one query."""
    event_ids: list[uuid.UUID] = [session_event_id(s) for s in sessions]
    for job in jobs:
        event_ids.extend(hosted_job_event_ids(job))
    return credits_by_event_ids(event_ids)


__all__ = [
    "credits_by_event_ids",
    "format_decimal",
    "hosted_job_event_ids",
    "resolve_ui_credits",
    "session_event_id",
    "sum_credits",
]
