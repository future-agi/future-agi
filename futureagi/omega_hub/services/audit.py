"""Writes to the append-only audit log (SPEC §8). One call per audited action."""

from __future__ import annotations

from collections.abc import Iterable

from omega_hub import pseudonym
from omega_hub.models import AuditEvent


def record(
    action: str,
    *,
    target_type: str,
    target_id,
    actor=None,
    actor_kind: str | None = None,
    publisher=None,
    data: dict | None = None,
) -> AuditEvent:
    if actor_kind is None:
        actor_kind = (
            AuditEvent.ActorKind.USER
            if actor is not None
            else AuditEvent.ActorKind.SYSTEM
        )
    actor = actor if actor is not None and getattr(actor, "pk", None) else None
    return AuditEvent.objects.create(
        actor=actor,
        actor_label=pseudonym.label_for(actor),
        actor_kind=actor_kind,
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        publisher=publisher,
        data=data or {},
    )


def last_removals(entry_ids: Iterable) -> dict[str, AuditEvent]:
    """The row of the latest removal of each entry, by the entry's key."""
    rows = AuditEvent.objects.filter(
        target_type="entry",
        action="entry.removed",
        target_id__in=[str(key) for key in entry_ids],
    ).order_by("at")
    return {row.target_id: row for row in rows}


def ends_of_suspensions(publisher_ids: Iterable) -> dict[str, list[AuditEvent]]:
    """The rows of the ended suspensions of each publisher, the oldest first."""
    ends: dict[str, list[AuditEvent]] = {}
    for row in AuditEvent.objects.filter(
        target_type="publisher",
        action="publisher.unsuspended",
        target_id__in=[str(key) for key in publisher_ids],
    ).order_by("at"):
        ends.setdefault(row.target_id, []).append(row)
    return ends


def record_checker(
    action: str,
    *,
    target_type: str,
    target_id,
    publisher=None,
    data: dict | None = None,
):
    return record(
        action,
        target_type=target_type,
        target_id=target_id,
        actor=None,
        actor_kind=AuditEvent.ActorKind.CHECKER,
        publisher=publisher,
        data=data,
    )
