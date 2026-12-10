"""Transactional outbox for Skills webhook events.

Producers call ``enqueue_skill_event`` inside the transaction that performs the
domain change. Event and delivery rows commit or roll back with that change, so
a rolled-back change never reaches a receiver. Network delivery happens later,
outside any transaction, in ``events.delivery``.

Later producers (version create, release-request submit/decide/execute, archive
and restore) add their type to ``EVENT_TYPES`` and supply their own payload
builder with a ``source_id`` that is unique per event type.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from django.db import transaction
from django.utils import timezone

from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillFile,
    HubSkillLabelEvent,
    HubSkillVersion,
)
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
    HubSkillWebhookEvent,
)
from tfc.routers import force_primary

LABEL_MOVED = "skill.label.moved"
EVENT_TYPES: frozenset[str] = frozenset({LABEL_MOVED})
SCHEMA_VERSION = 1
# Matches the per-workspace endpoint cap enforced by the settings service.
MAX_ENDPOINTS_PER_WORKSPACE = 10


def subscribed_endpoints(
    *, organization_id, workspace_id, event_type: str
) -> list[tuple[uuid.UUID, int]]:
    """(id, revision) of each enabled subscriber, read together on the primary.

    The revision travels with the delivery: if the endpoint is disabled (and
    perhaps re-enabled) after this read, the delivery no longer matches and is
    cancelled at dispatch instead of being sent.
    """
    return list(
        HubSkillWebhookEndpoint.objects.filter(
            organization_id=organization_id,
            workspace_id=workspace_id,
            enabled=True,
            event_types__contains=[event_type],
        )
        .order_by("created_at", "id")
        .values_list("pk", "revision")[:MAX_ENDPOINTS_PER_WORKSPACE]
    )


def enqueue_skill_event(
    *,
    organization_id,
    workspace_id,
    skill: HubSkill | None,
    event_type: str,
    source_id,
    build_payload: Callable[[], dict],
) -> HubSkillWebhookEvent | None:
    """Write one event and its pending deliveries in the caller's transaction.

    Returns None, writing nothing, when no enabled endpoint in the workspace
    subscribes to the type. ``build_payload`` is called only when needed and
    must return JSON-native values (strings, numbers, booleans, null).
    """
    if event_type not in EVENT_TYPES:
        raise ValueError("Unknown Skills webhook event type.")
    if not transaction.get_connection().in_atomic_block:
        # Outside a transaction the event could commit without its change.
        raise RuntimeError("Skills webhook events must be enqueued in a transaction.")
    # Every read here belongs to the caller's transaction: a replica cannot see
    # its uncommitted rows (a version published in the same transaction) and can
    # lag behind an endpoint being disabled.
    with force_primary():
        endpoints = subscribed_endpoints(
            organization_id=organization_id,
            workspace_id=workspace_id,
            event_type=event_type,
        )
        if not endpoints:
            return None
        event_id = uuid.uuid4()
        now = timezone.now()
        envelope = {
            "id": str(event_id),
            "type": event_type,
            "schema_version": SCHEMA_VERSION,
            "occurred_at": now.isoformat(),
            "organization_id": str(organization_id),
            "workspace_id": str(workspace_id),
        }
        # The envelope always wins: a builder cannot change identity or scope.
        payload = {**envelope, **build_payload(), **envelope}
    event = HubSkillWebhookEvent.objects.create(
        id=event_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        event_type=event_type,
        schema_version=SCHEMA_VERSION,
        skill=skill,
        source_id=source_id,
        payload=payload,
    )
    HubSkillWebhookDelivery.objects.bulk_create(
        [
            HubSkillWebhookDelivery(
                organization_id=organization_id,
                workspace_id=workspace_id,
                event=event,
                endpoint_id=endpoint_id,
                endpoint_revision=revision,
                status=HubSkillWebhookDelivery.Status.PENDING,
                next_attempt_at=now,
            )
            for endpoint_id, revision in endpoints
        ]
    )
    return event


def _version_block(version: HubSkillVersion | None) -> dict | None:
    if version is None:
        return None
    return {
        "version": version.number,
        "version_id": str(version.pk),
        "digest": version.digest,
        "file_count": version.file_count,
        "total_bytes": version.total_bytes,
    }


def _file_index(version: HubSkillVersion | None) -> dict[str, str]:
    """Path to sha256 only. Paths are used for counting and never leave here."""
    if version is None:
        return {}
    return dict(
        HubSkillFile.objects.filter(version_id=version.pk).values_list(
            "path", "sha256"
        )
    )


def _change_counts(before: dict[str, str], after: dict[str, str]) -> dict:
    """The same file classification as compare, on digests only, without text."""
    counts = {"added": 0, "removed": 0, "modified": 0, "unchanged": 0}
    for path in before.keys() | after.keys():
        left, right = before.get(path), after.get(path)
        if left is None:
            counts["added"] += 1
        elif right is None:
            counts["removed"] += 1
        elif left == right:
            counts["unchanged"] += 1
        else:
            counts["modified"] += 1
    return counts


def _direction(from_number: int | None, to_number: int | None) -> str:
    if to_number is None:
        return "removal"
    if from_number is None:
        return "initial"
    return "rollback" if to_number < from_number else "forward"


def build_label_moved_payload(*, skill: HubSkill, event: HubSkillLabelEvent) -> dict:
    """Metadata-only body for one label move.

    Reads version rows and file digests only: no blobs, no distribution checks
    and no paths, notes or actor identities in the result. A missing version row
    yields a null block rather than an error, so this cannot fail the move.
    """
    numbers = [n for n in (event.from_version, event.to_version) if n is not None]
    versions = {
        version.number: version
        for version in HubSkillVersion.objects.filter(
            skill_id=skill.pk, number__in=numbers
        ).only("id", "number", "digest", "file_count", "total_bytes")
    }
    before = (
        versions.get(event.from_version) if event.from_version is not None else None
    )
    after = versions.get(event.to_version) if event.to_version is not None else None
    return {
        "skill": {"id": str(skill.pk), "name": skill.name, "kind": skill.kind},
        "label": event.label,
        "action": "removed" if event.to_version is None else "set",
        "release_revision": event.release_revision,
        "label_event_id": str(event.pk),
        "from": _version_block(before),
        "to": _version_block(after),
        "changes": _change_counts(_file_index(before), _file_index(after)),
        "compare": {
            "identical": bool(
                before is not None
                and after is not None
                and before.digest == after.digest
            ),
            "direction": _direction(event.from_version, event.to_version),
        },
    }


def enqueue_label_event(
    *, skill: HubSkill, event: HubSkillLabelEvent
) -> HubSkillWebhookEvent | None:
    """Producer for label set and removal; call right after creating ``event``."""
    return enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=LABEL_MOVED,
        source_id=event.pk,
        build_payload=lambda: build_label_moved_payload(skill=skill, event=event),
    )
