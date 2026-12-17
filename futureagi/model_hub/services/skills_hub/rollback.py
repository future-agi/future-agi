"""Roll one skill label back to the version it pointed at before a move.

Nothing here moves a pointer by itself. An unprotected label moves through
`labels.set_label`, with its authorization, version, release-revision and digest
compare-and-swap checks. A protected label never moves here: the rollback is
sent as a release request, which a different reviewer approves and a workspace
admin executes through the existing release-request path.

A keyed send records a rollback receipt in the same transaction as its move or
request. The receipt binds the operation key to the exact rollback, answers an
exact replay, and is what "check status" reads after a lost response.
"""

from __future__ import annotations

from uuid import UUID

from django.db import transaction
from django.utils import timezone

from model_hub.models.skills_hub import HubSkill, HubSkillLabelEvent
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.selectors.skills_hub import scoped_skill
from model_hub.services.skills_hub import labels
from model_hub.services.skills_hub.consequences import consequence_payload
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.r3.release_requests import (
    _authorize,
    _request_packet,
    _review_digest,
    _workspace_lock,
    preview_release_packet,
    submit_release_request,
)
from model_hub.services.skills_hub.types import Actor
from model_hub.services.skills_hub.v11.principals import (
    require_private_principal,
    require_scope_access,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal
from model_hub.services.skills_hub.v12.resolution_leases import (
    require_distribution_eligibility,
)

ROLLBACK_OPERATION = "label_rollback"


def _is_protected(skill: HubSkill, label: str) -> bool:
    return label in (skill.protected_label_names or [])


def _rollback_target(*, skill: HubSkill, label: str, event_id: UUID):
    """The move to undo, the version the label points at now, and the target.

    Only the latest move of the label can be rolled back, and only while the
    label still points at that move's version.
    """
    labels._validate_name(label)
    event = skill.label_events.filter(pk=event_id, label=label).first()
    if event is None:
        raise SkillsHubError(
            "label_event_not_found", "This label move cannot be opened.", status=404
        )
    if event.from_version is None or event.to_version is None:
        raise SkillsHubError(
            "rollback_unavailable",
            "This move has no earlier version to roll back to.",
            status=409,
        )
    latest = (
        skill.label_events.filter(label=label).order_by("-created_at", "-id").first()
    )
    current = skill.labels.select_related("version").filter(name=label).first()
    current_number = current.version.number if current else None
    if (
        current is None
        or latest is None
        or latest.pk != event.pk
        or current_number != event.to_version
    ):
        raise SkillsHubError(
            "rollback_stale",
            "This label moved again. Reload it before rolling back.",
            status=409,
            detail={
                "current_version": current_number,
                "release_revision": skill.release_revision,
            },
        )
    target = skill.versions.filter(number=event.from_version).first()
    if target is None:
        raise SkillsHubError("version_not_found", "Version not found.", status=404)
    return event, current.version, target


def _version(row) -> dict:
    return {"version": row.number, "version_id": row.pk, "digest": row.digest}


def rollback_preview(
    *, principal: SkillPrincipal, skill: HubSkill, label: str, event_id: UUID
) -> dict:
    """What a rollback would do, and whether this caller can send it."""
    skill = scoped_skill(skill)
    event, current, target = _rollback_target(
        skill=skill, label=label, event_id=event_id
    )
    protected = _is_protected(skill, label)
    reason = None
    release = None
    try:
        require_scope_access(principal=principal, write=True)
        if protected:
            require_private_principal(principal=principal)
        require_distribution_eligibility(target)
        if protected:
            # The same packet and fingerprint the release-request composer reviews.
            release = preview_release_packet(
                principal=principal,
                resource_id=skill.pk,
                kind=skill.kind,
                candidate_version_id=target.pk,
                label=label,
            )
    except SkillsHubError as exc:
        reason = exc.code
        release = None
    return {
        "event_id": event.pk,
        "label": label,
        "is_protected": protected,
        "path": "release_request" if protected else "label_move",
        "from": _version(current),
        "to": _version(target),
        "expected_version": event.to_version,
        "release_revision": skill.release_revision,
        "consequence": consequence_payload(event),
        "can_rollback": reason is None,
        "reason": reason,
        "release": release,
    }


# --- Rollback receipts --------------------------------------------------------


def _principal_key(principal: SkillPrincipal) -> str:
    if principal.user_id is not None:
        return f"user:{principal.user_id}"
    return f"key:{principal.api_key_id}"


def _lookup(principal: SkillPrincipal, idempotency_key: UUID) -> dict:
    return {
        "organization_id": principal.scope.organization_id,
        "workspace_id": principal.scope.workspace_id,
        "principal_key": _principal_key(principal),
        "operation": ROLLBACK_OPERATION,
        "idempotency_key": idempotency_key,
    }


def _idempotency_conflict() -> SkillsHubError:
    return SkillsHubError(
        "idempotency_conflict",
        "This operation key was used for a different request.",
        status=409,
    )


def _existing_receipt(lookup: dict, digest: str) -> HubSkillContextOperation | None:
    """The receipt for this key, if any; a different body under it conflicts."""
    receipt = HubSkillContextOperation.objects.filter(**lookup).first()
    if receipt is not None and receipt.request_digest != digest:
        raise _idempotency_conflict()
    return receipt


def _record_receipt(
    lookup: dict, digest: str, *, resource_id: UUID, response: dict
) -> None:
    HubSkillContextOperation.objects.create(
        **lookup,
        request_digest=digest,
        result_resource_id=resource_id,
        response=response,
        completed_at=timezone.now(),
    )


def _receipt_request_id(receipt: HubSkillContextOperation) -> UUID:
    if receipt.result_resource_id is None:
        raise SkillsHubError(
            "rollback_receipt_not_found",
            "No rollback was recorded with this key.",
            status=404,
        )
    return receipt.result_resource_id


def _replay(principal: SkillPrincipal, receipt: HubSkillContextOperation) -> dict:
    """The stored result of an exact retry, even after the label moved on."""
    stored = dict(receipt.response)
    if stored.get("path") == "release_request":
        # The caller must still be able to open the request it created.
        _request_packet(principal=principal, request_id=_receipt_request_id(receipt))
        return {"path": "release_request", "request": dict(stored["request"])}
    return {"path": "label_move", "event_id": UUID(str(stored["event_id"]))}


def rollback_receipt(
    *, principal: SkillPrincipal, skill: HubSkill, label: str, operation_key: UUID
) -> dict:
    """Read-only: what one keyed rollback send recorded, with its live status.

    Only the principal that sent it can read it, only through the skill and
    label it was sent for. No receipt means that send never committed: the
    receipt is written in the same transaction as the move or the request.
    """
    require_scope_access(principal=principal, write=False)
    skill = scoped_skill(skill)
    receipt = HubSkillContextOperation.objects.filter(
        **_lookup(principal, operation_key)
    ).first()
    stored = dict(receipt.response) if receipt is not None else {}
    if (
        receipt is None
        or stored.get("skill_id") != str(skill.pk)
        or stored.get("label") != label
    ):
        raise SkillsHubError(
            "rollback_receipt_not_found",
            "No rollback was recorded with this key.",
            status=404,
        )
    result = {
        "path": stored["path"],
        "operation_key": operation_key,
        "rolled_back_event_id": UUID(str(stored["rolled_back_event_id"])),
    }
    if stored["path"] == "release_request":
        request, _ = _request_packet(
            principal=principal, request_id=_receipt_request_id(receipt)
        )
        result["request"] = {
            "id": str(request.pk),
            "revision": request.revision,
            "status": request.status,
        }
        result["recipient_ids"] = sorted(
            str(value)
            for value in request.hub_skill_recipients.values_list(
                "recipient_id", flat=True
            )
        )
    else:
        result["event_id"] = UUID(str(stored["event_id"]))
    return result


# --- Sending ------------------------------------------------------------------


def _direct_digest(
    *,
    skill: HubSkill,
    label: str,
    event_id: UUID,
    expected_version: int,
    expected_release_revision: int,
    expected_digest: str,
    note: str,
) -> str:
    """The identity a keyed direct send's receipt is bound to."""
    return _review_digest(
        {
            "path": "label_move",
            "skill_id": str(skill.pk),
            "label": label,
            "event_id": str(event_id),
            "expected_version": expected_version,
            "expected_release_revision": expected_release_revision,
            "expected_digest": expected_digest,
            "note": note.strip(),
        }
    )


@transaction.atomic
def _replay_direct(
    *,
    principal: SkillPrincipal,
    skill: HubSkill,
    label: str,
    event_id: UUID,
    expected_version: int,
    expected_release_revision: int,
    expected_digest: str,
    note: str,
    idempotency_key: UUID,
) -> dict | None:
    """The stored result of an exact keyed direct retry, or None if it is new.

    Read before the label's protection, so a retry still replays after the
    label became protected.
    """
    require_scope_access(principal=principal, write=True)
    _workspace_lock(principal)
    receipt = _existing_receipt(
        _lookup(principal, idempotency_key),
        _direct_digest(
            skill=skill,
            label=label,
            event_id=event_id,
            expected_version=expected_version,
            expected_release_revision=expected_release_revision,
            expected_digest=expected_digest,
            note=note,
        ),
    )
    return _replay(principal, receipt) if receipt is not None else None


def _move_back(
    *,
    principal: SkillPrincipal,
    actor: Actor,
    skill: HubSkill,
    label: str,
    event_id: UUID,
    expected_version: int,
    expected_release_revision: int,
    expected_digest: str,
    note: str,
    idempotency_key: UUID | None,
) -> dict:
    with transaction.atomic():
        lookup = digest = None
        if idempotency_key is not None:
            # The same workspace lock the release path takes, before any
            # receipt is read, so two sends under one key never both write.
            require_scope_access(principal=principal, write=True)
            _workspace_lock(principal)
            lookup = _lookup(principal, idempotency_key)
            digest = _direct_digest(
                skill=skill,
                label=label,
                event_id=event_id,
                expected_version=expected_version,
                expected_release_revision=expected_release_revision,
                expected_digest=expected_digest,
                note=note,
            )
            receipt = _existing_receipt(lookup, digest)
            if receipt is not None:
                return _replay(principal, receipt)
        locked = scoped_skill(skill, lock=True)
        if _is_protected(locked, label):
            raise SkillsHubError(
                "release_request_required",
                "This label is protected now. Send the rollback for review instead.",
                status=409,
            )
        event, _, _ = _rollback_target(skill=locked, label=label, event_id=event_id)
        result = labels.set_label(
            skill=locked,
            actor=actor,
            name=label,
            version_number=event.from_version,
            expected_version=expected_version,
            expected_release_revision=expected_release_revision,
            expected_digest=expected_digest,
            note=note.strip()
            or f"Rolled back the move from v{event.from_version} to v{event.to_version}.",
        )
        moved = HubSkillLabelEvent.objects.get(
            skill=result.skill, release_revision=result.skill.release_revision
        )
        if lookup is not None and digest is not None:
            _record_receipt(
                lookup,
                digest,
                resource_id=moved.pk,
                response={
                    "path": "label_move",
                    "skill_id": str(skill.pk),
                    "label": label,
                    "rolled_back_event_id": str(event.pk),
                    "event_id": str(moved.pk),
                },
            )
    return {"path": "label_move", "label": result, "event_id": moved.pk}


def _check_packet(
    *,
    packet: dict,
    skill: HubSkill,
    label: str,
    event: HubSkillLabelEvent,
    target,
    expected_version: int,
    expected_release_revision: int,
    expected_digest: str,
) -> None:
    """The reviewed packet must describe exactly this rollback, nothing else."""
    transition = packet.get("transition") or {}
    exact = (
        str(packet.get("subject_id")) == str(skill.pk)
        and packet.get("subject_kind") == "skill"
        and transition.get("label") == label
        and str(packet.get("candidate_version_id")) == str(target.pk)
        and packet.get("candidate_digest") == target.digest == expected_digest
        and transition.get("version") == event.from_version
        and transition.get("expected_version") == expected_version == event.to_version
        and transition.get("expected_release_revision") == expected_release_revision
    )
    if not exact:
        raise SkillsHubError(
            "review_stale",
            "The reviewed rollback changed. Review it again before sending it.",
            status=409,
        )


@transaction.atomic
def _request_rollback(
    *,
    principal: SkillPrincipal,
    skill: HubSkill,
    label: str,
    event_id: UUID,
    expected_version: int,
    expected_release_revision: int,
    expected_digest: str,
    packet: dict | None,
    expected_fingerprint: str | None,
    recipient_ids: list[UUID] | None,
    idempotency_key: UUID | None,
) -> dict:
    if (
        packet is None
        or not expected_fingerprint
        or not recipient_ids
        or idempotency_key is None
    ):
        raise SkillsHubError(
            "release_precondition_required",
            "Review the rollback request and choose a reviewer before sending it.",
            status=428,
        )
    _authorize(principal, write=True)
    # Every release-request write takes this lock before reading a receipt.
    # Holding it from here to commit means no same-key send, rollback or
    # ordinary, can commit between the checks below and the new request.
    _workspace_lock(principal)
    # The rollback receipt binds the key to this exact rollback: the skill in
    # the URL, the label, the move and its preconditions, as well as the
    # release packet and reviewers. The release request's own receipt covers
    # only the packet, so it cannot tell two rollbacks apart.
    digest = _review_digest(
        {
            "skill_id": str(skill.pk),
            "label": label,
            "event_id": str(event_id),
            "expected_version": expected_version,
            "expected_release_revision": expected_release_revision,
            "expected_digest": expected_digest,
            "packet": packet,
            "expected_fingerprint": expected_fingerprint,
            "recipient_ids": sorted(str(value) for value in recipient_ids),
        }
    )
    lookup = _lookup(principal, idempotency_key)
    receipt = _existing_receipt(lookup, digest)
    if receipt is not None:
        # An exact retry, whatever the label's policy or pointer is now.
        return _replay(principal, receipt)
    if HubSkillContextOperation.objects.filter(
        **{**lookup, "operation": "release_request"}
    ).exists():
        # The key already created a release request that is not this rollback.
        raise _idempotency_conflict()
    current = scoped_skill(skill)
    if not _is_protected(current, label):
        # A new review-shaped send is never downgraded to a direct move.
        raise SkillsHubError(
            "review_stale",
            "This label is no longer protected. Reload the rollback before sending it.",
            status=409,
        )
    event, _, target = _rollback_target(skill=current, label=label, event_id=event_id)
    _check_packet(
        packet=packet,
        skill=current,
        label=label,
        event=event,
        target=target,
        expected_version=expected_version,
        expected_release_revision=expected_release_revision,
        expected_digest=expected_digest,
    )
    request = submit_release_request(
        principal=principal,
        packet=packet,
        expected_fingerprint=expected_fingerprint,
        recipient_ids=list(recipient_ids),
        idempotency_key=idempotency_key,
    )
    _record_receipt(
        lookup,
        digest,
        resource_id=UUID(str(request["id"])),
        response={
            "path": "release_request",
            "skill_id": str(skill.pk),
            "label": label,
            "rolled_back_event_id": str(event.pk),
            "request": request,
        },
    )
    return {"path": "release_request", "request": request}


def rollback_label(
    *,
    principal: SkillPrincipal,
    actor: Actor,
    skill: HubSkill,
    label: str,
    event_id: UUID,
    expected_version: int,
    expected_release_revision: int,
    expected_digest: str,
    note: str = "",
    packet: dict | None = None,
    expected_fingerprint: str | None = None,
    recipient_ids: list[UUID] | None = None,
    idempotency_key: UUID | None = None,
) -> dict:
    """Undo one move: a label move when unprotected, else a release request.

    The body's shape is read before today's policy. A body carrying a review
    packet, fingerprint or reviewers is a review submission: its receipt is
    checked first, and a new one is never sent as a direct move. A keyed
    direct body's receipt is checked first too, so an exact retry replays
    even after the label became protected.
    """
    labels._validate_name(label)
    if len(note) > 500:
        raise SkillsHubError(
            "payload_too_large",
            "Label notes can have up to 500 characters.",
            status=413,
        )
    review = packet is not None or bool(expected_fingerprint) or bool(recipient_ids)
    if not review and idempotency_key is not None:
        replay = _replay_direct(
            principal=principal,
            skill=skill,
            label=label,
            event_id=event_id,
            expected_version=expected_version,
            expected_release_revision=expected_release_revision,
            expected_digest=expected_digest,
            note=note,
            idempotency_key=idempotency_key,
        )
        if replay is not None:
            return replay
    if review or _is_protected(scoped_skill(skill), label):
        if note.strip():
            # A release request has no note field; never accept one and drop it.
            raise SkillsHubError(
                "rollback_note_unsupported",
                "A rollback request can't carry a note. Remove the note and send "
                "it again.",
                status=400,
            )
        return _request_rollback(
            principal=principal,
            skill=skill,
            label=label,
            event_id=event_id,
            expected_version=expected_version,
            expected_release_revision=expected_release_revision,
            expected_digest=expected_digest,
            packet=packet,
            expected_fingerprint=expected_fingerprint,
            recipient_ids=recipient_ids,
            idempotency_key=idempotency_key,
        )
    return _move_back(
        principal=principal,
        actor=actor,
        skill=skill,
        label=label,
        event_id=event_id,
        expected_version=expected_version,
        expected_release_revision=expected_release_revision,
        expected_digest=expected_digest,
        note=note,
        idempotency_key=idempotency_key,
    )
