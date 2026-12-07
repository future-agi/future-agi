"""Outbox producers for Skills versions, release requests, archive and restore.

Each producer runs inside the transaction that makes its change, after the
caller has authorized it and while the caller's locks are held. It writes
nothing when no enabled endpoint in the skill's workspace subscribes to its
type, and its rows roll back with the change.

Payloads are metadata only: ids, version numbers, digests, counts and fixed
categories. They never carry file bodies or paths, version notes, review
comments, external-pipeline links or text, raw version provenance, or actor
ids, names or emails. Builders read only rows reached through the caller's
scoped skill or request, and a missing row becomes a null block rather than an
error, so a payload cannot fail the change it describes.
"""

from __future__ import annotations

import uuid

from model_hub.models.skills_hub import HubSkill, HubSkillLabel, HubSkillVersion
from model_hub.models.skills_hub_r3 import (
    HubSkillReleaseDecision,
    HubSkillReleasePacket,
    HubSkillReleaseRecipient,
    HubSkillReleaseRequest,
)
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.models.skills_hub_webhooks import HubSkillWebhookEvent
from model_hub.services.skills_hub.events import outbox

# Archiving writes no row of its own. Its source id is derived from the identity
# and the moment it was archived, so archive, restore and archive again differ.
ARCHIVE_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "skills-hub/webhooks/archived")
# A skill holds at most this many labels; the bound keeps the payload fixed.
MAX_PAYLOAD_LABELS = 20
SOURCE_PROVIDERS = ("github", "langfuse", "dataset")
SOURCE_TYPES = ("api", "draft", "import", "blank", "template")


def skill_block(skill: HubSkill) -> dict:
    return {"id": str(skill.pk), "name": skill.name, "kind": skill.kind}


def source_kind(source: object) -> str:
    """A fixed category for a version's provenance, never the provenance itself.

    A source can hold repository, origin, project, plan or trace identifiers, so
    only a value from a closed list is ever returned.
    """
    if not isinstance(source, dict):
        return "other"
    operation = source.get("operation")
    kind = source.get("type")
    provider = source.get("provider")
    if operation == "restore" or kind == "restore":
        return "restore"
    if operation == "reviewed_push":
        return "push"
    for allowed in SOURCE_PROVIDERS:
        if provider == allowed:
            return allowed
    for allowed in SOURCE_TYPES:
        if kind == allowed:
            return allowed
    return "other"


def _number(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _warning_count(checks: object) -> int | None:
    summary = checks.get("summary") if isinstance(checks, dict) else None
    return _number(summary.get("warnings") if isinstance(summary, dict) else None)


def _versions(skill: HubSkill, numbers: tuple[int | None, ...]) -> dict:
    wanted = [number for number in numbers if number is not None]
    if not wanted:
        return {}
    return {
        version.number: version
        for version in HubSkillVersion.objects.filter(
            skill_id=skill.pk, number__in=wanted
        ).only("id", "number", "digest", "file_count", "total_bytes")
    }


def _move(skill: HubSkill, from_number: int | None, to_number: int | None) -> dict:
    """Version blocks, digest-only change counts and direction, as label moves."""
    versions = _versions(skill, (from_number, to_number))
    before = versions.get(from_number) if from_number is not None else None
    after = versions.get(to_number) if to_number is not None else None
    return {
        "from": outbox._version_block(before),
        "to": outbox._version_block(after),
        "changes": outbox._change_counts(
            outbox._file_index(before), outbox._file_index(after)
        ),
        "compare": {
            "identical": bool(
                before is not None
                and after is not None
                and before.digest == after.digest
            ),
            "direction": outbox._direction(from_number, to_number),
        },
    }


def _transition(packet: object) -> dict:
    transition = packet.get("transition") if isinstance(packet, dict) else None
    return transition if isinstance(transition, dict) else {}


def _label(transition: dict) -> str | None:
    label = transition.get("label")
    return label if isinstance(label, str) else None


def _request_block(request: HubSkillReleaseRequest) -> dict:
    return {
        "id": str(request.pk),
        "revision": request.revision,
        "status": request.status,
    }


def build_version_created_payload(
    *, skill: HubSkill, version: HubSkillVersion, previous: HubSkillVersion | None
) -> dict:
    return {
        "skill": skill_block(skill),
        "version": outbox._version_block(version),
        "previous": outbox._version_block(previous),
        "origin_version": _number(version.origin_number),
        "source_kind": source_kind(version.source),
        "release_revision": skill.release_revision,
        "changes": outbox._change_counts(
            outbox._file_index(previous), outbox._file_index(version)
        ),
        "warning_count": _warning_count(version.checks),
    }


def enqueue_version_created(
    *, skill: HubSkill, version: HubSkillVersion, previous: HubSkillVersion | None
) -> HubSkillWebhookEvent | None:
    """Producer for each new immutable version; ``previous`` is the former head."""
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.VERSION_CREATED,
        source_id=version.pk,
        build_payload=lambda: build_version_created_payload(
            skill=skill, version=version, previous=previous
        ),
    )


def build_release_submitted_payload(
    *,
    skill: HubSkill,
    request: HubSkillReleaseRequest,
    packet: HubSkillReleasePacket,
    renewal: bool,
) -> dict:
    body = packet.packet if isinstance(packet.packet, dict) else {}
    transition = _transition(body)
    evidence = body.get("evidence")
    reviewer_count = HubSkillReleaseRecipient.objects.filter(
        organization_id=request.organization_id,
        workspace_id=request.workspace_id,
        request_id=request.pk,
    ).count()
    return {
        "skill": skill_block(skill),
        "label": _label(transition),
        "release_request": _request_block(request),
        "packet_fingerprint": packet.fingerprint,
        **_move(
            skill,
            _number(transition.get("expected_version")),
            _number(transition.get("version")),
        ),
        "reviewer_count": reviewer_count,
        "evidence_count": len(evidence) if isinstance(evidence, list) else 0,
        "has_external_pipeline": body.get("external_pipeline") is not None,
        "renewal": renewal,
    }


def enqueue_release_submitted(
    *,
    skill: HubSkill,
    request: HubSkillReleaseRequest,
    packet: HubSkillReleasePacket,
    renewal: bool = False,
) -> HubSkillWebhookEvent | None:
    """Producer for each new packet revision: a submission or a renewal."""
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.RELEASE_REQUEST_SUBMITTED,
        source_id=packet.pk,
        build_payload=lambda: build_release_submitted_payload(
            skill=skill, request=request, packet=packet, renewal=renewal
        ),
    )


def build_release_decided_payload(
    *,
    skill: HubSkill,
    request: HubSkillReleaseRequest,
    packet: HubSkillReleasePacket,
    decision: HubSkillReleaseDecision,
) -> dict:
    transition = _transition(packet.packet)
    to_number = _number(transition.get("version"))
    candidate = _versions(skill, (to_number,)).get(to_number)
    return {
        "skill": skill_block(skill),
        "label": _label(transition),
        "release_request": _request_block(request),
        "decision_id": str(decision.pk),
        "decision": decision.decision,
        "packet_fingerprint": packet.fingerprint,
        "to": outbox._version_block(candidate),
    }


def enqueue_release_decided(
    *,
    skill: HubSkill,
    request: HubSkillReleaseRequest,
    packet: HubSkillReleasePacket,
    decision: HubSkillReleaseDecision,
) -> HubSkillWebhookEvent | None:
    """Producer for each reviewer decision. The comment never leaves the row."""
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.RELEASE_REQUEST_DECIDED,
        source_id=decision.pk,
        build_payload=lambda: build_release_decided_payload(
            skill=skill, request=request, packet=packet, decision=decision
        ),
    )


def build_release_executed_payload(
    *,
    skill: HubSkill,
    request: HubSkillReleaseRequest,
    packet: HubSkillReleasePacket,
    approval: HubSkillReleaseDecision,
    label_event_id: uuid.UUID | None,
) -> dict:
    transition = _transition(packet.packet)
    return {
        "skill": skill_block(skill),
        "label": _label(transition),
        "release_request": _request_block(request),
        "decision_id": str(approval.pk),
        "packet_fingerprint": packet.fingerprint,
        **_move(
            skill,
            _number(transition.get("expected_version")),
            _number(transition.get("version")),
        ),
        "release_revision": skill.release_revision,
        "label_event_id": str(label_event_id) if label_event_id is not None else None,
        "noop": label_event_id is None,
    }


def enqueue_release_executed(
    *,
    skill: HubSkill,
    request: HubSkillReleaseRequest,
    packet: HubSkillReleasePacket,
    approval: HubSkillReleaseDecision,
    label_event_id: uuid.UUID | None,
) -> HubSkillWebhookEvent | None:
    """Producer for the one execution of a packet; a no-op has no label event."""
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.RELEASE_REQUEST_EXECUTED,
        source_id=packet.pk,
        build_payload=lambda: build_release_executed_payload(
            skill=skill,
            request=request,
            packet=packet,
            approval=approval,
            label_event_id=label_event_id,
        ),
    )


def _retained_labels(skill: HubSkill) -> list[dict]:
    protected = skill.protected_label_names
    names = protected if isinstance(protected, list) else []
    rows = (
        HubSkillLabel.objects.filter(skill_id=skill.pk)
        .select_related("version")
        .order_by("name")[:MAX_PAYLOAD_LABELS]
    )
    return [
        {
            "label": row.name,
            "version": row.version.number,
            "version_id": str(row.version_id),
            "digest": row.version.digest,
            "protected": row.name in names,
        }
        for row in rows
    ]


def build_lifecycle_payload(*, skill: HubSkill) -> dict:
    """The identity as archived or restored: its head and retained labels."""
    head = skill.latest_version_number or None
    latest = _versions(skill, (head,)).get(head) if head is not None else None
    return {
        "skill": skill_block(skill),
        "release_revision": skill.release_revision,
        "latest": outbox._version_block(latest),
        "labels": _retained_labels(skill),
    }


def archive_source_id(skill: HubSkill) -> uuid.UUID:
    archived_at = skill.deleted_at.isoformat() if skill.deleted_at else ""
    return uuid.uuid5(ARCHIVE_NAMESPACE, f"{skill.pk}:{archived_at}")


def enqueue_archived(*, skill: HubSkill) -> HubSkillWebhookEvent | None:
    """Producer for archiving; call after ``deleted_at`` is saved."""
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.ARCHIVED,
        source_id=archive_source_id(skill),
        build_payload=lambda: build_lifecycle_payload(skill=skill),
    )


def enqueue_restored(
    *, skill: HubSkill, operation: HubSkillContextOperation
) -> HubSkillWebhookEvent | None:
    """Producer for restoring an archived identity. The restore note stays put."""
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.RESTORED,
        source_id=operation.pk,
        build_payload=lambda: build_lifecycle_payload(skill=skill),
    )
