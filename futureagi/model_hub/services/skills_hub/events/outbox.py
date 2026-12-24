"""Transactional outbox for Skills webhook events.

Producers call ``enqueue_skill_event`` inside the transaction that performs the
domain change. Event and delivery rows commit or roll back with that change, so
a rolled-back change never reaches a receiver. Network delivery happens later,
outside any transaction, in ``events.delivery``.

A source identifies one transition within an event type. Retries reuse the
stored envelope, even if the resource changes after commit.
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
from model_hub.models.skills_hub_r3 import (
    HubSkillReleaseDecision,
    HubSkillReleasePacket,
)
from model_hub.models.skills_hub_webhooks import (
    HubSkillWebhookDelivery,
    HubSkillWebhookEndpoint,
    HubSkillWebhookEvent,
)
from tfc.routers import force_primary

LABEL_MOVED = "skill.label.moved"
VERSION_CREATED = "skill.version.created"
VERSION_RESTORED = "skill.version.restored"
RELEASE_SUBMITTED = "skill.release_request.submitted"
RELEASE_DECIDED = "skill.release_request.decided"
RELEASE_EXECUTED = "skill.release_request.executed"
RELEASE_RENEWED = "skill.release_request.renewed"
RELEASE_SUPERSEDED = "skill.release_request.superseded"
ARCHIVED = "skill.archived"
RESTORED = "skill.restored"
EVENT_TYPES = frozenset(
    {
        LABEL_MOVED,
        VERSION_CREATED,
        VERSION_RESTORED,
        RELEASE_SUBMITTED,
        RELEASE_DECIDED,
        RELEASE_EXECUTED,
        RELEASE_RENEWED,
        RELEASE_SUPERSEDED,
        ARCHIVED,
        RESTORED,
    }
)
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
        HubSkillFile.objects.filter(version_id=version.pk).values_list("path", "sha256")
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


def _enqueue_lifecycle(
    skill: HubSkill, event_type: str, source_id: uuid.UUID, **metadata
) -> None:
    enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=event_type,
        source_id=source_id,
        build_payload=lambda: {
            "skill": {"id": str(skill.pk), "kind": skill.kind},
            **metadata,
        },
    )


def enqueue_version_events(
    *, skill: HubSkill, version: HubSkillVersion, restored: bool
) -> None:
    block = _version_block(version)
    _enqueue_lifecycle(skill, VERSION_CREATED, version.pk, version=block)
    if restored:
        _enqueue_lifecycle(
            skill,
            VERSION_RESTORED,
            version.pk,
            version=block,
            restored_from_version=version.origin_number,
        )


def enqueue_archive_event(*, skill: HubSkill) -> None:
    # Archive has no audit row. Unarchiving advances release_revision under
    # the same skill lock, giving each archive/restore cycle a distinct key.
    _enqueue_lifecycle(
        skill,
        ARCHIVED if skill.deleted else RESTORED,
        uuid.uuid5(skill.pk, str(skill.release_revision)),
        release_revision=skill.release_revision,
        latest_version=skill.latest_version_number or None,
    )


def enqueue_release_event(
    *,
    packet: HubSkillReleasePacket,
    event_type: str,
    decision: HubSkillReleaseDecision | None = None,
) -> None:
    # One immutable packet per revision, potentially many independent decisions.
    request = packet.request
    transition = packet.packet["transition"]
    _enqueue_lifecycle(
        request.skill,
        event_type,
        decision.pk if decision else packet.pk,
        release_request={
            "id": str(request.pk),
            "revision": packet.revision,
            "status": request.status,
        },
        version={
            "version_id": str(packet.candidate_id),
            "version": transition["version"],
            "digest": packet.packet["candidate_digest"],
        },
        label=transition["label"],
        **(
            {"decision": decision.decision, "decision_id": str(decision.pk)}
            if decision
            else {}
        ),
    )
