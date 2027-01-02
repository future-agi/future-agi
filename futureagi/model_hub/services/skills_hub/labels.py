"""Transactional label pointers and their durable, OSS promotion history."""

from __future__ import annotations

import re

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillLabel,
    HubSkillLabelEvent,
    HubSkillVersion,
)
from model_hub.models.skills_hub_v11 import HubSkillJob, HubSkillTestRun
from model_hub.selectors.skills_hub import scoped_skill
from model_hub.services.skills_hub.agent_secrets import refuse_agent_secrets
from model_hub.services.skills_hub.consequences import enrol_move_locked
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.events.outbox import enqueue_label_event
from model_hub.services.skills_hub.limits import LABEL_RE, MAX_LABELS, RESERVED_LABELS
from model_hub.services.skills_hub.types import MISSING, Actor
from model_hub.services.skills_hub.v11.evidence import (
    attach_test_evidence_locked,
    validate_test_evidence_locked,
)
from model_hub.services.skills_hub.v11.governance import (
    advance_release_revision_locked,
    authorize_label_change_locked,
    authorize_label_set_locked,
    principal_for_actor,
)


def _validate_name(name: str) -> None:
    if (
        not isinstance(name, str)
        or not re.fullmatch(LABEL_RE, name)
        or name in RESERVED_LABELS
    ):
        raise SkillsHubError(
            "invalid_label", "Use a lowercase label name other than latest.", status=400
        )


def _check_expected(current: HubSkillLabel | None, expected_version: object) -> None:
    current_number = current.version.number if current else None
    if expected_version is not MISSING and expected_version != current_number:
        raise SkillsHubError(
            "label_conflict",
            "This label changed. Reload it before trying again.",
            status=409,
            detail={"current_version": current_number},
        )


@transaction.atomic
def set_label(
    *,
    skill: HubSkill,
    actor: Actor,
    name: str,
    version_number: int,
    expected_version: object = MISSING,
    note: str = "",
    expected_release_revision: object = MISSING,
    expected_digest: str | None = None,
    evidence_run_id=None,
    require_note_without_evidence: bool = False,
) -> HubSkillLabel:
    """Move one pointer with optional compare-and-swap, recording the change."""
    _validate_name(name)
    if len(note) > 500:
        raise SkillsHubError(
            "payload_too_large",
            "Label notes can have up to 500 characters.",
            status=413,
        )
    skill = scoped_skill(skill, lock=True)
    principal = principal_for_actor(skill=skill, actor=actor)
    authorize_label_change_locked(
        principal=principal,
        skill=skill,
        name=name,
        expected_version=expected_version,
        expected_release_revision=expected_release_revision,
    )
    return _set_label_locked(
        skill=skill,
        actor=actor,
        name=name,
        version_number=version_number,
        note=note,
        expected_digest=expected_digest,
        evidence_run_id=evidence_run_id,
        require_evidence_or_note=require_note_without_evidence,
    )


def _version_has_test_run(skill: HubSkill, version: HubSkillVersion) -> bool:
    """Whether at least one completed test run exists for this skill version's exact digest."""
    return HubSkillTestRun.objects.filter(
        job__skill=skill,
        job__organization_id=skill.organization_id,
        job__workspace_id=skill.workspace_id,
        job__status=HubSkillJob.Status.COMPLETED,
        candidate_digest=version.digest,
    ).exists()


def _set_label_locked(
    *,
    skill: HubSkill,
    actor: Actor,
    name: str,
    version_number: int,
    note="",
    expected_digest=None,
    evidence_run_id=None,
    evidence_currentness: dict | None = None,
    require_evidence_or_note: bool = False,
) -> HubSkillLabel:
    """Private mutation seam: caller holds the skill lock and has authorized all moves."""
    _validate_name(name)
    refuse_agent_secrets(agent=actor.agent, texts=[name, note])
    current = skill.labels.select_related("version").filter(name=name).first()
    version = skill.versions.filter(number=version_number).first()
    if version is None:
        raise SkillsHubError("version_not_found", "Version not found.", status=404)
    from model_hub.services.skills_hub.v12.resolution_leases import (
        require_distribution_eligibility,
    )

    require_distribution_eligibility(version)
    if expected_digest is not None and expected_digest != version.digest:
        raise SkillsHubError(
            "candidate_changed", "The reviewed content changed.", status=409
        )
    principal = principal_for_actor(skill=skill, actor=actor)
    if current is None and skill.labels.count() >= MAX_LABELS:
        raise SkillsHubError(
            "invalid_label", "A skill can have up to 20 labels.", status=400
        )
    freshness = evidence_currentness
    if evidence_run_id is not None:
        _, observed = validate_test_evidence_locked(
            principal=principal,
            skill=skill,
            candidate_digest=version.digest,
            run_id=evidence_run_id,
        )
        if freshness is None:
            freshness = observed
    previous = current.version.number if current else None
    if current is not None and previous == version_number:
        if evidence_run_id is not None:
            attach_test_evidence_locked(
                principal=principal,
                skill=skill,
                version=version,
                run_id=evidence_run_id,
                currentness_at_action=freshness,
            )
        current.skill = skill
        return current
    cleaned_note = (note or "").strip()
    if (
        require_evidence_or_note
        and evidence_run_id is None
        and not cleaned_note
        and not _version_has_test_run(skill, version)
    ):
        raise SkillsHubError(
            "label_note_required",
            "Add a note explaining why you are moving this label without test evidence.",
            status=400,
        )
    if current is None:
        current = HubSkillLabel(skill=skill, name=name)
    current.version = version
    current.updated_by = actor.user
    current.updated_by_api_key = actor.api_key
    current.save()
    event = HubSkillLabelEvent.objects.create(
        skill=skill,
        label=name,
        from_version=previous,
        to_version=version_number,
        release_revision=advance_release_revision_locked(skill=skill),
        actor=actor.user,
        actor_api_key=actor.api_key,
        note=cleaned_note,
    )
    # Decided here, under the skill lock, from the policy in force for this move.
    enrol_move_locked(skill=skill, event=event)
    enqueue_label_event(skill=skill, event=event)
    if evidence_run_id is not None:
        attach_test_evidence_locked(
            principal=principal,
            skill=skill,
            version=version,
            run_id=evidence_run_id,
            label_event=event,
            currentness_at_action=freshness,
        )
    current.skill = skill
    skill.updated_by = actor.user
    skill.updated_at = timezone.now()
    skill.save(update_fields=["updated_by", "updated_at"])
    return current


@transaction.atomic
def remove_label(
    *,
    skill: HubSkill,
    actor: Actor,
    name: str,
    expected_version: object = MISSING,
    note: str = "",
    expected_release_revision: object = MISSING,
) -> None:
    """Remove a pointer with the same compare-and-swap semantics as promotion."""
    _validate_name(name)
    if len(note) > 500:
        raise SkillsHubError(
            "payload_too_large",
            "Label notes can have up to 500 characters.",
            status=413,
        )
    skill = scoped_skill(skill, lock=True)
    authorize_label_change_locked(
        principal=principal_for_actor(skill=skill, actor=actor),
        skill=skill,
        name=name,
        expected_version=expected_version,
        expected_release_revision=expected_release_revision,
    )
    current = skill.labels.select_related("version").filter(name=name).first()
    if current is None:
        raise SkillsHubError("label_not_found", "Label not found.", status=404)
    _remove_label_locked(skill=skill, actor=actor, current=current, note=note)


def _remove_label_locked(
    *, skill: HubSkill, actor: Actor, current: HubSkillLabel, note: str = ""
) -> None:
    """Private mutation seam: caller holds the skill lock and has authorized the removal."""
    refuse_agent_secrets(agent=actor.agent, texts=[note])
    previous = current.version.number
    name = current.name
    current.delete()
    event = HubSkillLabelEvent.objects.create(
        skill=skill,
        label=name,
        from_version=previous,
        to_version=None,
        release_revision=advance_release_revision_locked(skill=skill),
        actor=actor.user,
        actor_api_key=actor.api_key,
        note=note,
    )
    enqueue_label_event(skill=skill, event=event)
    skill.updated_by = actor.user
    skill.save(update_fields=["updated_by", "updated_at"])


def _validated_label_set(names: object) -> list[str]:
    if not isinstance(names, list):
        raise SkillsHubError("invalid_label", "Send the labels as a list.", status=400)
    for name in names:
        _validate_name(name)
    if len(names) > MAX_LABELS or len(set(names)) != len(names):
        raise SkillsHubError(
            "invalid_label", "Use up to 20 unique label names.", status=400
        )
    return sorted(names)


@transaction.atomic
def replace_version_labels(
    *,
    skill: HubSkill,
    actor: Actor,
    version_number: int,
    labels: list[str],
    expected_release_revision: object = MISSING,
    expected_digest: str | None = None,
    note: str = "",
) -> dict:
    """Make the labels on one version exactly ``labels``, all or nothing.

    Unlisted labels on the version are removed, listed labels on other versions
    move here. Protected labels are never added, moved or removed by this call;
    restating one that is already on the version is a no-op.
    """
    names = _validated_label_set(labels)
    if len(note) > 500:
        raise SkillsHubError(
            "payload_too_large",
            "Label notes can have up to 500 characters.",
            status=413,
        )
    skill = scoped_skill(skill, lock=True)
    authorize_label_set_locked(
        principal=principal_for_actor(skill=skill, actor=actor),
        skill=skill,
        expected_release_revision=expected_release_revision,
    )
    version = skill.versions.filter(number=version_number).first()
    if version is None:
        raise SkillsHubError("version_not_found", "Version not found.", status=404)
    if expected_digest is not None and expected_digest != version.digest:
        raise SkillsHubError(
            "candidate_changed", "The reviewed content changed.", status=409
        )
    pointers = {row.name: row for row in skill.labels.select_related("version")}
    removed = sorted(
        name
        for name, row in pointers.items()
        if row.version_id == version.pk and name not in names
    )
    moved_names = [
        name
        for name in names
        if name in pointers and pointers[name].version_id != version.pk
    ]
    moved = [
        {"label": name, "from_version": pointers[name].version.number}
        for name in moved_names
    ]
    added = [name for name in names if name not in pointers]
    unchanged = [
        name
        for name in names
        if name in pointers and pointers[name].version_id == version.pk
    ]
    protected = sorted(
        {*removed, *moved_names, *added} & set(skill.protected_label_names)
    )
    if protected:
        raise SkillsHubError(
            "protected_labels_not_settable",
            "Protected labels cannot be changed here. Use a release request to "
            "change them, or list only the protected labels already on this version.",
            status=403,
            detail={
                "protected_labels": protected,
                "release_revision": skill.release_revision,
            },
        )
    cleaned_note = (note or "").strip()
    # Removals first: they free capacity under the label limit for the adds.
    for name in removed:
        _remove_label_locked(
            skill=skill, actor=actor, current=pointers[name], note=cleaned_note
        )
    for name in sorted(moved_names + added):
        _set_label_locked(
            skill=skill,
            actor=actor,
            name=name,
            version_number=version_number,
            note=cleaned_note,
        )
    return {
        "version": {
            "number": version.number,
            "id": version.pk,
            "digest": version.digest,
        },
        "labels": names,
        "added": added,
        "moved": moved,
        "removed": removed,
        "unchanged": unchanged,
        "release_revision": skill.release_revision,
        "changed": bool(removed or moved or added),
    }


def label_history(
    *, skill: HubSkill, label: str | None = None
) -> QuerySet[HubSkillLabelEvent]:
    """Read history newest first without requiring the licensed audit feature."""
    skill = scoped_skill(skill)
    queryset = skill.label_events.select_related(
        "actor", "actor_api_key", "consequence"
    )
    if label is not None:
        queryset = queryset.filter(label=label)
    return queryset.order_by("-created_at", "-id")
