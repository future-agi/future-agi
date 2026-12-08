"""Outbox producers for Skills versions, release execution, archive and restore.

Each producer runs inside the transaction that makes its change, after the
caller has authorized it and while the caller's locks are held. It writes
nothing when no enabled endpoint in the skill's workspace subscribes to its
type, and its rows roll back with the change.

Any workspace admin can subscribe an endpoint to every type, so release-request
events expose only member-readable skill facts: the skill, the label, the
released version and how the label moved, all of which any workspace member
reads on the skill and its label history once the label has moved. Request
metadata stays participant-only: the request id, revision and status,
decisions, reviewers, evidence and the packet are readable only by the author
and the assigned reviewers, so submitting, deciding and renewing a request
write no event.

Payloads are metadata only: ids, version numbers, digests, counts and fixed
categories. They never carry file bodies or paths, version notes, review
comments, external-pipeline links or text, raw version provenance, or actor
ids, names or emails. Builders read only rows reached through the caller's
scoped skill, and a missing row becomes a null block rather than an error, so
a payload cannot fail the change it describes.
"""

from __future__ import annotations

import uuid

from model_hub.models.skills_hub import HubSkill, HubSkillLabel, HubSkillVersion
from model_hub.models.skills_hub_r3 import HubSkillReleasePacket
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


def _released_block(version: HubSkillVersion | None) -> dict | None:
    """The version a label points at, as any workspace member reads it."""
    if version is None:
        return None
    return {
        "version": version.number,
        "version_id": str(version.pk),
        "digest": version.digest,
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


def build_release_executed_payload(
    *,
    skill: HubSkill,
    label: str,
    from_number: int | None,
    to_number: int | None,
) -> dict:
    """The label move as any workspace member reads it on the skill afterwards.

    ``from_number`` and ``to_number`` are the label's positions before and after
    the execution, which the label history shows to every member. Nothing from
    the request, its packet or its decisions is passed in, so none can leak.
    """
    versions = _versions(skill, (from_number, to_number))
    before = versions.get(from_number) if from_number is not None else None
    after = versions.get(to_number) if to_number is not None else None
    return {
        "skill": {"id": str(skill.pk), "name": skill.name},
        "label": label,
        "version": _released_block(after),
        "compare": {
            "identical": bool(
                before is not None
                and after is not None
                and before.digest == after.digest
            ),
            "direction": outbox._direction(from_number, to_number),
        },
    }


def enqueue_release_executed(
    *,
    skill: HubSkill,
    packet: HubSkillReleasePacket,
    label: str,
    from_number: int | None,
    to_number: int | None,
) -> HubSkillWebhookEvent | None:
    """Producer for the one execution of a packet, a no-op included.

    The packet only makes the event unique per execution: it is the source id,
    which is never part of the payload.
    """
    return outbox.enqueue_skill_event(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        skill=skill,
        event_type=outbox.RELEASE_REQUEST_EXECUTED,
        source_id=packet.pk,
        build_payload=lambda: build_release_executed_payload(
            skill=skill,
            label=label,
            from_number=from_number,
            to_number=to_number,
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
