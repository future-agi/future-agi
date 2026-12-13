import json
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from model_hub.models.skills_hub import HubSkillDraft
from model_hub.models.skills_hub_r3 import HubSkillDraftCheckpoint
from model_hub.services.skills_hub.authoring_foundation import (
    save_owned_draft,
    start_selected_draft,
)
from model_hub.services.skills_hub.drafts import save_draft
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.r3.draft_recovery import (
    CHECKPOINTS_FULL_MESSAGE,
    checkpoint_draft,
    checkpoint_draft_locked,
    compare_recovery_files,
    delete_checkpoint,
    draft_recovery_digest,
    export_unsent_draft,
    get_checkpoint,
    list_checkpoints,
    payload_fingerprint,
    purge_expired_checkpoints,
    restore_checkpoint,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal
from model_hub.services.skills_hub.v12.limits import CHECKPOINT_DAYS, MAX_CHECKPOINTS
from model_hub.services.skills_hub.v12.types import ResourceKind
from model_hub.services.skills_hub.versions import create_skill

pytestmark = pytest.mark.django_db


def save_checkpoint(principal, skill, **kwargs):
    draft = skill.drafts.get(user_id=principal.user_id)
    return checkpoint_draft(
        principal=principal,
        resource_id=skill.pk,
        kind=skill.kind,
        revision=draft.revision,
        expected_digest=draft_recovery_digest(draft),
        reason="suspension",
        suspend=kwargs.pop("suspend", True),
        idempotency_key=kwargs.pop("key", uuid4()),
        **kwargs,
    )


def test_suspend_historical_switch_restore_preserves_alternate(
    principal, hub_skill, publish_skill, make_skill_files
):
    first = publish_skill(hub_skill).version
    second = publish_skill(
        hub_skill, files=make_skill_files(body="Unrelated new policy")
    ).version
    draft = hub_skill.drafts.get(user_id=principal.user_id)
    original = draft.files
    saved = save_checkpoint(principal, hub_skill)
    tombstone = HubSkillDraft.all_objects.get(pk=draft.pk)
    assert tombstone.files == [] and tombstone.revision > draft.revision
    switched = start_selected_draft(
        principal=principal,
        resource_id=hub_skill.pk,
        kind="skill",
        revision=0,
        from_version=first.number,
    )
    assert (
        switched.base_version == first.number
        and switched.expected_head_version == second.number
    )
    assert switched.revision > tombstone.revision
    key = uuid4()
    request = {
        "principal": principal,
        "resource_id": hub_skill.pk,
        "kind": "skill",
        "checkpoint_id": UUID(saved["checkpoint"]["id"]),
        "revision": switched.revision,
        "expected_digest": saved["checkpoint"]["digest"],
        "idempotency_key": key,
    }
    restored = restore_checkpoint(**request)
    draft.refresh_from_db()
    assert draft.files == original and draft.revision > switched.revision
    assert draft.head_review_fingerprint == ""
    alternate = get_checkpoint(
        principal=principal,
        resource_id=hub_skill.pk,
        kind="skill",
        checkpoint_id=UUID(restored["preserved_checkpoint_id"]),
    )
    assert alternate.payload is not None
    assert alternate.payload["base_version"] == first.number
    edited = save_owned_draft(
        principal=principal,
        resource_id=hub_skill.pk,
        kind="skill",
        revision=draft.revision,
        base_version=draft.base_version,
        files=make_skill_files(body="Later authored work"),
        note="Later",
    )
    assert restore_checkpoint(**request) == restored
    edited.refresh_from_db()
    assert edited.note == "Later"


def test_checkpoint_replay_before_expiry_and_current_revision(principal, hub_skill):
    draft = hub_skill.drafts.get(user_id=principal.user_id)
    request = {
        "principal": principal,
        "resource_id": hub_skill.pk,
        "kind": "skill",
        "revision": draft.revision,
        "expected_digest": draft_recovery_digest(draft),
        "reason": "suspension",
        "suspend": True,
        "idempotency_key": uuid4(),
    }
    first = checkpoint_draft(**request)
    HubSkillDraftCheckpoint.objects.update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert purge_expired_checkpoints() == 1
    assert checkpoint_draft(**request) == first
    with pytest.raises(SkillsHubError, match="different inputs"):
        checkpoint_draft(**{**request, "suspend": False})
    with pytest.raises(SkillsHubError) as error:
        get_checkpoint(
            principal=principal,
            resource_id=hub_skill.pk,
            kind="skill",
            checkpoint_id=UUID(first["checkpoint"]["id"]),
        )
    assert error.value.code == "evidence_expired"
    listed = list_checkpoints(
        principal=principal, resource_id=hub_skill.pk, kind="skill"
    )
    assert listed["results"][0]["payload_expired"] is True
    assert "payload" not in listed["results"][0]


def test_owner_kind_scope_and_system_isolation(
    principal, second_principal, hub_skill, hub_other_workspace
):
    checkpoint = save_checkpoint(principal, hub_skill)
    assert (
        list_checkpoints(
            principal=second_principal, resource_id=hub_skill.pk, kind="skill"
        )["count"]
        == 0
    )
    denied_scopes: list[tuple[SkillPrincipal, ResourceKind]] = [
        (second_principal, "skill"),
        (principal, "agent_context"),
        (
            replace(
                principal,
                scope=replace(principal.scope, workspace_id=hub_other_workspace.pk),
            ),
            "skill",
        ),
    ]
    for actor, kind in denied_scopes:
        with pytest.raises(SkillsHubError) as error:
            get_checkpoint(
                principal=actor,
                resource_id=hub_skill.pk,
                kind=kind,
                checkpoint_id=UUID(checkpoint["checkpoint"]["id"]),
            )
        assert error.value.status == 404
    with pytest.raises(SkillsHubError) as error:
        list_checkpoints(
            principal=replace(principal, kind="system_key", user_id=None),
            resource_id=hub_skill.pk,
            kind="skill",
        )
    assert error.value.code == "principal_not_supported"


def test_revocation_denies_operation_replay(principal, hub_skill):
    draft = hub_skill.drafts.get(user_id=principal.user_id)
    request = {
        "principal": principal,
        "resource_id": hub_skill.pk,
        "kind": "skill",
        "revision": draft.revision,
        "expected_digest": draft_recovery_digest(draft),
        "reason": "manual",
        "suspend": False,
        "idempotency_key": uuid4(),
    }
    checkpoint_draft(**request)
    OrganizationMembership.no_workspace_objects.filter(
        user_id=principal.user_id
    ).update(is_active=False)
    with pytest.raises(SkillsHubError) as error:
        checkpoint_draft(**request)
    assert error.value.code == "access_revoked"


def test_bounded_checkpoints_do_not_silently_evict(principal, hub_skill):
    for index in range(20):
        set_draft(principal, hub_skill, note=f"Unsaved state {index}")
        save_checkpoint(principal, hub_skill, suspend=False)
    # None of the retained states is the stored saved revision.
    set_draft(principal, hub_skill, note="Current saved state")
    with pytest.raises(SkillsHubError) as error:
        save_checkpoint(principal, hub_skill, suspend=False)
    assert error.value.code == "context_rate_limited"
    assert error.value.status == 429
    # The cap message tells the author how to continue.
    assert error.value.message == CHECKPOINTS_FULL_MESSAGE
    assert "Save or delete a checkpoint to continue." in error.value.message
    assert HubSkillDraftCheckpoint.objects.count() == 20
    assert not HubSkillDraftCheckpoint.objects.filter(payload__isnull=True).exists()
    assert hub_skill.drafts.count() == 1


def draft_with_extra_file(principal, skill, make_skill_files):
    draft = skill.drafts.get(user_id=principal.user_id)
    draft.files = make_skill_files(extra=[{"path": "keep.md", "content": "keep"}])
    draft.save(update_fields=["files"])
    return draft


def fill_checkpoints(principal, skill, reasons):
    # Call before draft_with_extra_file so the filler payloads differ from the
    # draft being saved and are not reused as identical checkpoints.
    draft = skill.drafts.get(user_id=principal.user_id)
    with transaction.atomic():
        return [
            checkpoint_draft_locked(
                principal=principal, skill=skill, draft=draft, reason=reason
            )
            for reason in reasons
        ]


PAYLOAD_FIELDS = (
    "files",
    "note",
    "base_version",
    "source",
    "context_spec",
    "resolved_lock",
)


def live_checkpoints():
    return HubSkillDraftCheckpoint.objects.filter(
        expires_at__gt=timezone.now(), payload__isnull=False
    )


def set_draft(principal, skill, **fields):
    """Move the stored draft to another authored state without a checkpoint."""
    HubSkillDraft.objects.filter(skill=skill, user_id=principal.user_id).update(
        **fields
    )
    return skill.drafts.get(user_id=principal.user_id)


def take_checkpoint(principal, skill, reason="manual"):
    draft = skill.drafts.get(user_id=principal.user_id)
    with transaction.atomic():
        return checkpoint_draft_locked(
            principal=principal, skill=skill, draft=draft, reason=reason
        )


def fill_unsaved(principal, skill, count):
    """Checkpoints of distinct states that no stored saved revision matches."""
    filled = []
    for index in range(count):
        set_draft(principal, skill, note=f"Unsaved state {index}")
        filled.append(take_checkpoint(principal, skill))
    set_draft(principal, skill, note="")
    return filled


def owned_save(principal, skill, files, note=""):
    draft = skill.drafts.get(user_id=principal.user_id)
    return save_owned_draft(
        principal=principal,
        resource_id=skill.pk,
        kind="skill",
        revision=draft.revision,
        base_version=draft.base_version,
        files=files,
        note=note,
    )


def legacy_save(principal, skill, files, note=""):
    """The older draft save route, which takes the same deletion checkpoint."""
    draft = skill.drafts.get(user_id=principal.user_id)
    return save_draft(
        skill=skill,
        user=get_user_model().objects.get(pk=principal.user_id),
        files=files,
        note=note,
        base_version=draft.base_version,
        revision=draft.revision,
    )


def stored(rows):
    return {
        row.pk: (row.payload, row.expires_at)
        for row in HubSkillDraftCheckpoint.objects.filter(
            pk__in=[checkpoint.pk for checkpoint in rows]
        )
    }


def test_eviction_never_touches_an_unsuperseded_checkpoint(
    principal, hub_skill, make_skill_files
):
    keep = [{"path": "keep.md", "content": "keep"}]
    unsaved = fill_unsaved(principal, hub_skill, MAX_CHECKPOINTS - 2)
    # Taken before a save; the text it holds was deleted before saving. It is an
    # ancestor of the saved revision, not identical to it, so it is unsaved work.
    set_draft(
        principal,
        hub_skill,
        files=make_skill_files(
            body="Keep this. Draft text deleted before saving.", extra=keep
        ),
    )
    ancestor = take_checkpoint(principal, hub_skill)
    owned_save(principal, hub_skill, make_skill_files(body="Keep this.", extra=keep))
    # Identical to saved content: saving the same content again supersedes it.
    superseded = take_checkpoint(principal, hub_skill)
    superseded_expiry = HubSkillDraftCheckpoint.objects.get(pk=superseded.pk).expires_at
    saved = owned_save(
        principal, hub_skill, make_skill_files(body="Keep this.", extra=keep)
    )
    untouched = [*unsaved, ancestor]
    before = stored(untouched)
    assert live_checkpoints().count() == MAX_CHECKPOINTS
    # Destructive save (removes keep.md) on a full store.
    owned_save(principal, hub_skill, saved.files[:1])
    assert stored(untouched) == before
    assert all(payload is not None for payload, _ in before.values())
    superseded.refresh_from_db()
    assert superseded.payload is None
    assert superseded.expires_at == superseded_expiry
    created = live_checkpoints().exclude(pk__in=[row.pk for row in untouched]).get()
    assert created.reason == "deletion"
    assert created.payload["files"][-1]["path"] == "keep.md"
    assert live_checkpoints().count() == MAX_CHECKPOINTS


def test_one_differing_file_content_is_not_superseded(
    principal, hub_skill, make_skill_files
):
    fill_unsaved(principal, hub_skill, MAX_CHECKPOINTS - 1)
    set_draft(
        principal,
        hub_skill,
        files=make_skill_files(extra=[{"path": "keep.md", "content": "keep"}]),
    )
    near = take_checkpoint(principal, hub_skill)
    saved = owned_save(
        principal,
        hub_skill,
        make_skill_files(extra=[{"path": "keep.md", "content": "keep."}]),
    )
    saved_payload = {field: getattr(saved, field) for field in PAYLOAD_FIELDS}
    # Same paths and every other field; exactly one file's content differs.
    differing = [
        key for key in PAYLOAD_FIELDS if near.payload[key] != saved_payload[key]
    ]
    assert differing == ["files"]
    assert [file["path"] for file in near.payload["files"]] == [
        file["path"] for file in saved.files
    ]
    diff = [file for file in near.payload["files"] if file not in saved.files]
    assert [file["path"] for file in diff] == ["keep.md"]
    assert payload_fingerprint(near.payload) != payload_fingerprint(saved_payload)
    # The hash is over the whole canonical payload, so file order is irrelevant.
    reordered = {**saved_payload, "files": list(reversed(saved.files))}
    assert payload_fingerprint(reordered) == payload_fingerprint(saved_payload)
    with pytest.raises(SkillsHubError) as error:
        owned_save(principal, hub_skill, saved.files[:1])
    assert error.value.status == 429
    near.refresh_from_db()
    assert near.payload is not None
    assert live_checkpoints().count() == MAX_CHECKPOINTS
    assert hub_skill.drafts.get(user_id=principal.user_id).files == saved.files


def test_checkpoint_survives_when_its_matching_saved_revision_was_pruned(
    principal, hub_skill
):
    fill_unsaved(principal, hub_skill, MAX_CHECKPOINTS - 1)
    stale = hub_skill.drafts.get(user_id=principal.user_id)
    matching = take_checkpoint(principal, hub_skill)
    assert matching.digest == draft_recovery_digest(stale)
    # The matching saved revision is replaced after the caller loaded it and
    # before eviction runs; the eviction re-check reads the stored revision.
    set_draft(principal, hub_skill, note="A later saved revision")
    with pytest.raises(SkillsHubError) as error:
        with transaction.atomic():
            checkpoint_draft_locked(
                principal=principal, skill=hub_skill, draft=stale, reason="manual"
            )
    assert error.value.status == 429
    matching.refresh_from_db()
    assert matching.payload is not None
    assert live_checkpoints().count() == MAX_CHECKPOINTS


def test_checkpoint_delete_is_scoped_to_the_authors_own_draft(
    principal, second_principal, hub_skill, hub_other_workspace
):
    checkpoint_id = UUID(
        save_checkpoint(principal, hub_skill, suspend=False)["checkpoint"]["id"]
    )
    other_workspace = replace(
        principal, scope=replace(principal.scope, workspace_id=hub_other_workspace.pk)
    )
    denied: list[tuple[SkillPrincipal, ResourceKind, set[int]]] = [
        (second_principal, "skill", {404}),
        (principal, "agent_context", {404}),
        (other_workspace, "skill", {403, 404}),
    ]
    for actor, kind, statuses in denied:
        with pytest.raises(SkillsHubError) as error:
            delete_checkpoint(
                principal=actor,
                resource_id=hub_skill.pk,
                kind=kind,
                checkpoint_id=checkpoint_id,
            )
        assert error.value.status in statuses
    with pytest.raises(SkillsHubError) as error:
        delete_checkpoint(
            principal=replace(principal, kind="system_key", user_id=None),
            resource_id=hub_skill.pk,
            kind="skill",
            checkpoint_id=checkpoint_id,
        )
    assert error.value.code == "principal_not_supported"
    with pytest.raises(SkillsHubError) as error:
        delete_checkpoint(
            principal=principal,
            resource_id=hub_skill.pk,
            kind="skill",
            checkpoint_id=uuid4(),
        )
    assert error.value.status == 404
    row = HubSkillDraftCheckpoint.objects.get(pk=checkpoint_id)
    assert row.payload is not None
    expiry = row.expires_at
    request = {
        "principal": principal,
        "resource_id": hub_skill.pk,
        "kind": "skill",
        "checkpoint_id": checkpoint_id,
    }
    delete_checkpoint(**request)
    delete_checkpoint(**request)  # repeating is harmless
    row.refresh_from_db()
    # Soft removal: the receipt and its expiry stay, the slot is freed.
    assert row.payload is None and row.expires_at == expiry
    assert not live_checkpoints().exists()
    listed = list_checkpoints(
        principal=principal, resource_id=hub_skill.pk, kind="skill"
    )["results"]
    assert listed[0]["id"] == str(checkpoint_id)
    assert listed[0]["payload_expired"] is True
    with pytest.raises(SkillsHubError) as error:
        get_checkpoint(**request)
    assert error.value.code == "evidence_expired"


def test_checkpoint_delete_is_scoped_to_its_own_resource(
    principal, hub_skill, organization, workspace, hub_actor
):
    # The same author can write a second skill; its route never reaches this
    # skill's checkpoint.
    other = create_skill(
        organization=organization,
        workspace=workspace,
        actor=hub_actor,
        name="billing-desk",
        description="Use when a billing question needs a clear and safe next step.",
        tags=[],
    )
    checkpoint_id = UUID(
        save_checkpoint(principal, hub_skill, suspend=False)["checkpoint"]["id"]
    )
    with pytest.raises(SkillsHubError) as error:
        delete_checkpoint(
            principal=principal,
            resource_id=other.pk,
            kind="skill",
            checkpoint_id=checkpoint_id,
        )
    # The other resource was found; the checkpoint filter refused it.
    assert error.value.status == 404
    assert error.value.message == "Checkpoint not found."
    assert HubSkillDraftCheckpoint.objects.get(pk=checkpoint_id).payload is not None
    assert live_checkpoints().count() == 1


def test_thirty_day_expiry_is_unchanged(principal, hub_skill):
    assert CHECKPOINT_DAYS == 30
    started = timezone.now()
    created = take_checkpoint(principal, hub_skill)
    finished = timezone.now()
    assert (
        started + timedelta(days=30)
        <= created.expires_at
        <= finished + timedelta(days=30)
    )
    set_draft(principal, hub_skill, note="Another unsaved state")
    kept = take_checkpoint(principal, hub_skill)
    expiry = HubSkillDraftCheckpoint.objects.get(pk=kept.pk).expires_at
    # Deleting one checkpoint never moves another checkpoint's expiry.
    delete_checkpoint(
        principal=principal,
        resource_id=hub_skill.pk,
        kind="skill",
        checkpoint_id=created.pk,
    )
    assert HubSkillDraftCheckpoint.objects.get(pk=kept.pk).expires_at == expiry
    # Expiry still ends recovery, and the purge still clears expired payloads.
    HubSkillDraftCheckpoint.objects.filter(pk=kept.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with pytest.raises(SkillsHubError) as error:
        get_checkpoint(
            principal=principal,
            resource_id=hub_skill.pk,
            kind="skill",
            checkpoint_id=kept.pk,
        )
    assert error.value.code == "evidence_expired"
    assert purge_expired_checkpoints() == 1


def explicit_deletion_then_save(principal, skill, draft, save=None):
    """The editor's deleteFile path: explicit checkpoint, then the owned save."""
    checkpoint = checkpoint_draft(
        principal=principal,
        resource_id=skill.pk,
        kind=skill.kind,
        revision=draft.revision,
        expected_digest=draft_recovery_digest(draft),
        reason="deletion",
        suspend=False,
        idempotency_key=uuid4(),
    )
    if save is not None:
        return checkpoint, save(principal, skill, draft.files[:1])
    saved = save_owned_draft(
        principal=principal,
        resource_id=skill.pk,
        kind=skill.kind,
        revision=draft.revision,
        base_version=draft.base_version,
        files=draft.files[:1],
        note="",
    )
    return checkpoint, saved


@pytest.mark.parametrize("save", [owned_save, legacy_save], ids=["owned", "legacy"])
def test_explicit_deletion_checkpoint_is_not_duplicated_by_the_save(
    save, principal, hub_skill, make_skill_files
):
    filled = fill_checkpoints(principal, hub_skill, ["deletion"] * 19)
    draft = draft_with_extra_file(principal, hub_skill, make_skill_files)
    checkpoint, _ = explicit_deletion_then_save(principal, hub_skill, draft, save)
    assert not HubSkillDraftCheckpoint.objects.filter(payload__isnull=True).exists()
    assert live_checkpoints().count() == 20
    created = HubSkillDraftCheckpoint.objects.exclude(
        pk__in=[row.pk for row in filled]
    ).get()
    assert str(created.pk) == checkpoint["checkpoint"]["id"]


@pytest.mark.parametrize("save", [owned_save, legacy_save], ids=["owned", "legacy"])
def test_reused_checkpoint_keeps_the_full_recovery_window(
    save, principal, hub_skill, make_skill_files
):
    draft = draft_with_extra_file(principal, hub_skill, make_skill_files)
    explicit = take_checkpoint(principal, hub_skill, reason="deletion")
    # Taken long ago; the draft stayed at the same revision and content since.
    HubSkillDraftCheckpoint.objects.filter(pk=explicit.pk).update(
        expires_at=timezone.now() + timedelta(days=1)
    )
    started = timezone.now()
    save(principal, hub_skill, draft.files[:1])
    finished = timezone.now()
    reused = HubSkillDraftCheckpoint.objects.get()
    assert reused.pk == explicit.pk
    assert reused.payload["files"][-1]["path"] == "keep.md"
    # The removed file stays recoverable for the full period from this save.
    assert (
        started + timedelta(days=CHECKPOINT_DAYS)
        <= reused.expires_at
        <= finished + timedelta(days=CHECKPOINT_DAYS)
    )


def test_restore_on_a_full_store_never_clears_the_restored_checkpoint(
    principal, hub_skill
):
    fill_unsaved(principal, hub_skill, MAX_CHECKPOINTS - 2)
    # Both are identical to the stored saved revision, so both are superseded.
    restored = take_checkpoint(principal, hub_skill)
    duplicate = take_checkpoint(principal, hub_skill)
    assert live_checkpoints().count() == MAX_CHECKPOINTS
    draft = hub_skill.drafts.get(user_id=principal.user_id)
    receipt = restore_checkpoint(
        principal=principal,
        resource_id=hub_skill.pk,
        kind="skill",
        checkpoint_id=restored.pk,
        revision=draft.revision,
        expected_digest=restored.digest,
        idempotency_key=uuid4(),
    )
    assert receipt["checkpoint_id"] == str(restored.pk)
    assert receipt["preserved_checkpoint_id"] is not None
    # Room for the alternate came from the other identical copy, never from the
    # checkpoint being restored, which stays restorable.
    restored.refresh_from_db()
    assert restored.payload is not None
    assert restored.restored_revision == receipt["draft_revision"]
    duplicate.refresh_from_db()
    assert duplicate.payload is None
    readable = get_checkpoint(
        principal=principal,
        resource_id=hub_skill.pk,
        kind="skill",
        checkpoint_id=restored.pk,
    )
    assert readable.payload is not None
    assert live_checkpoints().count() == MAX_CHECKPOINTS


def test_cas_and_digest_fail_without_checkpoints(principal, hub_skill):
    draft = hub_skill.drafts.get(user_id=principal.user_id)
    for revision, digest, code in [
        (draft.revision + 1, draft_recovery_digest(draft), "draft_conflict"),
        (draft.revision, "sha256:" + "0" * 64, "candidate_changed"),
    ]:
        with pytest.raises(SkillsHubError) as error:
            checkpoint_draft(
                principal=principal,
                resource_id=hub_skill.pk,
                kind="skill",
                revision=revision,
                expected_digest=digest,
                reason="manual",
                suspend=True,
                idempotency_key=uuid4(),
            )
        assert error.value.code == code
    assert HubSkillDraftCheckpoint.objects.count() == 0
    assert hub_skill.drafts.count() == 1


def test_recovery_export_is_lossless_and_comparison_has_three_columns(make_skill_files):
    base = make_skill_files(body="Base café\r\n")
    local = make_skill_files(body="Unsent 本文\r\n")
    server = make_skill_files(body="Server alternative")
    assert json.loads(export_unsent_draft(files=local, note="unsent"))["files"] == local
    comparison = compare_recovery_files(base=base, local=local, server=server)
    assert set(comparison) == {"base_local", "base_server", "local_server"}
    assert comparison["base_local"]["files"][0]["to_text"] == local[0]["content"]
    assert comparison["local_server"]["files"][0]["to_text"] == server[0]["content"]
