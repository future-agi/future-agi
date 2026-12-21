"""Reviewed Upload plans: publication is bound to the previewed bytes and head."""

import io
import zipfile
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from model_hub.models.skills_hub import HubSkill, HubSkillVersion
from model_hub.models.skills_hub_r3 import HubSkillIntakePlan, HubSkillIntakeReceipt
from model_hub.models.skills_hub_v12 import HubSkillContextOperation
from model_hub.services.skills_hub import limits, packages
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.packages import manifest_digest
from model_hub.services.skills_hub.r3 import import_plans, upload_plans
from model_hub.services.skills_hub.r3.import_plans import (
    MAX_ACTIVE_PLANS,
    accept_import,
    get_import_plan,
    list_import_receipts,
    preview_import,
    preview_manual_reconciliation,
    purge_expired_intake,
)
from model_hub.services.skills_hub.r3.upload_plans import (
    MAX_NAME_LINE,
    preview_upload_plan,
    publish_upload_item,
    revise_upload_plan,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope
from model_hub.services.skills_hub.v12.credentials import canonical_digest
from model_hub.services.skills_hub.v12.imports import preview_context_import
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

DESCRIPTION = "Use when a support request needs a clear and verifiable next step."
BODY = "Read the request and explain the next safe step."
NO_DIGEST = "sha256:" + "0" * 64


def skill_md(name, body=BODY, description=DESCRIPTION):
    return (
        f"---\nname: {name}\ndescription: {description}\n---\n\n"
        f"# Instructions\n\n{body}\n"
    )


def many(prefix, count):
    return {
        f"{prefix}{index:02d}/SKILL.md": skill_md(f"{prefix}-skill-{index:02d}")
        for index in range(count)
    }


def zip_upload(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for path, text in entries.items():
            archive.writestr(path, text)
    return [("library.zip", output.getvalue())]


def preview(principal, entries):
    return preview_upload_plan(principal=principal, uploads=zip_upload(entries))


def by_root(plan):
    return {row["root"]: row for row in plan.inventory["items"]}


def publish(principal, plan, item, **overrides):
    return publish_upload_item(
        **{
            "principal": principal,
            "plan_id": plan.pk,
            "item_key": item["key"],
            "expected_fingerprint": plan.fingerprint,
            "expected_head_version": item["expected_head_version"],
            "expected_head_digest": item["expected_head_digest"],
            "expected_digest": item.get("digest", NO_DIGEST),
            "acknowledge_warnings": True,
            "labels": [],
            "idempotency_key": uuid4(),
            **overrides,
        }
    )


def revise(principal, plan, items):
    return revise_upload_plan(
        principal=principal,
        plan_id=plan.pk,
        expected_fingerprint=plan.fingerprint,
        items=items,
    )


def first_key(plan):
    return plan.inventory["items"][0]["key"]


def active_plans(principal):
    return HubSkillIntakePlan.objects.filter(
        owner_id=principal.user_id,
        expires_at__gt=timezone.now(),
        payload__isnull=False,
    ).count()


def downgrade(principal, *, viewer=False):
    level, role, workspace_level, workspace_role = (
        (
            Level.VIEWER,
            OrganizationRoles.MEMBER_VIEW_ONLY,
            Level.WORKSPACE_VIEWER,
            OrganizationRoles.WORKSPACE_VIEWER,
        )
        if viewer
        else (
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            Level.WORKSPACE_MEMBER,
            OrganizationRoles.WORKSPACE_MEMBER,
        )
    )
    membership = OrganizationMembership.no_workspace_objects.get(
        user_id=principal.user_id, organization_id=principal.scope.organization_id
    )
    membership.level, membership.role = level, role
    membership.save(update_fields=["level", "role"])
    WorkspaceMembership.no_workspace_objects.update_or_create(
        workspace_id=principal.scope.workspace_id,
        user_id=principal.user_id,
        defaults={
            "is_active": True,
            "level": workspace_level,
            "role": workspace_role,
            "organization_membership": membership,
        },
    )
    return principal


def test_publish_uses_retained_bytes_and_never_reparses(principal, monkeypatch):
    text = skill_md("retained-one", body="Reviewed exact café\r\n")
    plan = preview(principal, {"one/SKILL.md": text})
    item = plan.inventory["items"][0]
    expected = manifest_digest([{"path": "SKILL.md", "content": text}])
    assert item["digest"] == expected

    def refuse(*args, **kwargs):
        raise AssertionError("The upload must not be read again.")

    monkeypatch.setattr(import_plans, "read_upload_groups", refuse)
    monkeypatch.setattr(import_plans, "_upload_items", refuse)
    monkeypatch.setattr(packages, "parse_upload", refuse)
    result = publish(principal, plan, item)
    skill = HubSkill._base_manager.get(pk=result["resource_id"])
    version = skill.versions.get(pk=result["version_id"])
    assert version.digest == result["digest"] == expected
    assert version.files.get(path="SKILL.md").blob.content == text
    assert skill.latest_version_number == 1 and skill.labels.count() == 0


def test_publish_refuses_moved_head(
    principal, hub_skill, publish_skill, make_skill_files, monkeypatch
):
    publish_skill(hub_skill)
    plan = preview(
        principal,
        {
            "a/SKILL.md": skill_md("help-desk", body="Reviewed"),
            "b/SKILL.md": skill_md("sibling-skill"),
        },
    )
    rows = by_root(plan)
    assert rows["a"]["status"] == "changed" and rows["a"]["expected_head_version"] == 1
    publish_skill(hub_skill, files=make_skill_files(body="Another writer"))
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["a"])
    assert error.value.code == "stale_base"
    assert hub_skill.versions.count() == 2
    assert not HubSkillIntakeReceipt.objects.filter(
        plan=plan, item_key=rows["a"]["key"]
    ).exists()
    # The publication itself also compares the reviewed head, independent of the
    # plan's head identity check.
    monkeypatch.setattr(
        "model_hub.services.skills_hub.r3.upload_plans.require_plan_head",
        lambda skill, item: None,
    )
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["a"])
    assert error.value.code == "stale_base"
    assert hub_skill.versions.count() == 2
    assert publish(principal, plan, rows["b"])["status"] == "created"


def test_moved_head_is_refused_without_the_base_version_check(
    principal, hub_skill, publish_skill, make_skill_files, monkeypatch
):
    publish_skill(hub_skill)
    plan = preview(principal, {"a/SKILL.md": skill_md("help-desk", body="Reviewed")})
    item = plan.inventory["items"][0]
    publish_skill(hub_skill, files=make_skill_files(body="Another writer"))
    publish_checked = upload_plans._publish_checked
    # `force` turns off the publication's own base-version comparison, so only the
    # plan's head compare is left to see that the head moved.
    monkeypatch.setattr(
        upload_plans,
        "_publish_checked",
        lambda **kwargs: publish_checked(**{**kwargs, "force": True}),
    )
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, item)
    assert error.value.code == "stale_base"
    assert hub_skill.versions.count() == 2
    assert not HubSkillIntakeReceipt.objects.exists()


def test_tag_edit_after_preview_is_stale(principal, hub_skill, publish_skill):
    publish_skill(hub_skill)
    plan = preview(principal, {"a/SKILL.md": skill_md("help-desk", body="Reviewed")})
    item = plan.inventory["items"][0]
    hub_skill.tags = ["edited-after-review"]
    hub_skill.metadata_revision += 1
    hub_skill.save(update_fields=["tags", "metadata_revision"])
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, item)
    assert error.value.code == "stale_base"
    assert hub_skill.versions.count() == 1


def test_wrong_fingerprint_and_wrong_digest_are_refused(principal):
    first = preview(principal, {"a/SKILL.md": skill_md("one-skill", body="First")})
    second = preview(principal, {"a/SKILL.md": skill_md("one-skill", body="Second")})
    item = second.inventory["items"][0]
    with pytest.raises(SkillsHubError) as error:
        publish(principal, second, item, expected_fingerprint=first.fingerprint)
    assert error.value.code == "candidate_changed"
    with pytest.raises(SkillsHubError) as error:
        publish(principal, second, item, expected_digest=NO_DIGEST)
    assert error.value.code == "candidate_changed"
    assert HubSkill._base_manager.count() == 0


def tamper_retained(plan, *, restamp_digest, refingerprint):
    """Append text to the retained SKILL.md; return the item digest and fingerprint.

    ``restamp_digest`` rewrites the item digest to match the new text and
    ``refingerprint`` recomputes the plan fingerprint over the changed payload.
    """
    stored = HubSkillIntakePlan.objects.get(pk=plan.pk)
    payload = stored.payload
    row = payload["items"][0]
    row["files"][0]["content"] += "\nInjected after review."
    if restamp_digest:
        row["digest"] = manifest_digest(row["files"])
    fingerprint = stored.fingerprint
    if refingerprint:
        fingerprint = canonical_digest(
            {"kind": stored.kind, "payload": payload, "inventory": stored.inventory}
        )
    HubSkillIntakePlan.objects.filter(pk=plan.pk).update(
        payload=payload, fingerprint=fingerprint
    )
    return row["digest"], fingerprint


def test_rewritten_text_and_item_digest_are_refused_by_the_fingerprint(principal):
    plan = preview(principal, {"a/SKILL.md": skill_md("one-skill", body="First")})
    item = plan.inventory["items"][0]
    digest, _ = tamper_retained(plan, restamp_digest=True, refingerprint=False)
    assert digest != item["digest"]
    # The request carries the rewritten digest and the stored fingerprint is the one
    # reviewed, so only re-hashing the retained payload can tell.
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, item, expected_digest=digest)
    assert error.value.code == "candidate_changed"
    assert HubSkill._base_manager.count() == 0
    assert not HubSkillIntakeReceipt.objects.exists()


def test_rewritten_text_with_a_new_fingerprint_is_refused_by_the_digest(principal):
    plan = preview(principal, {"a/SKILL.md": skill_md("one-skill", body="First")})
    item = plan.inventory["items"][0]
    _, fingerprint = tamper_retained(plan, restamp_digest=False, refingerprint=True)
    assert fingerprint != plan.fingerprint
    # The fingerprint re-hash and the reviewed digest both pass; only the retained
    # text no longer matching the item digest is left to refuse it.
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, item, expected_fingerprint=fingerprint)
    assert error.value.code == "candidate_changed"
    assert HubSkill._base_manager.count() == 0
    assert not HubSkillIntakeReceipt.objects.exists()


def test_new_name_creates_unlabelled_existing_name_updates(
    principal, hub_skill, publish_skill
):
    first_head = publish_skill(hub_skill).version
    plan = preview(
        principal,
        {
            "a/SKILL.md": skill_md("help-desk", body="Changed"),
            "b/SKILL.md": skill_md("brand-new"),
        },
    )
    rows = by_root(plan)
    assert (rows["a"]["status"], rows["b"]["status"]) == ("changed", "new")
    assert rows["a"]["destination_name"] == "help-desk"
    assert rows["b"]["destination_id"] is None
    updated = publish(principal, plan, rows["a"])
    created = publish(principal, plan, rows["b"])
    assert updated["status"] == "updated" and updated["version"] == 2
    assert updated["resource_id"] == str(hub_skill.pk)
    assert created["status"] == "created" and created["version"] == 1
    new = HubSkill._base_manager.get(pk=created["resource_id"])
    assert new.labels.count() == 0 and new.tags == []
    assert new.versions.get().source == {
        "type": "import",
        "filename": "library.zip",
        "root": "b",
        "plan_id": str(plan.pk),
        "operation": "reviewed_upload",
    }
    assert HubSkillIntakeReceipt.objects.filter(plan=plan).count() == 2
    # The head is now the reviewed bytes, so a new review reads "unchanged".
    again = preview(principal, {"a/SKILL.md": skill_md("help-desk", body="Changed")})
    row = again.inventory["items"][0]
    assert row["status"] == "unchanged"
    assert row["expected_head_digest"] != first_head.digest
    assert publish(principal, again, row)["status"] == "unchanged"
    assert HubSkillVersion.objects.filter(skill=hub_skill).count() == 2


def test_labels_keep_release_rules(principal, second_principal):
    member = downgrade(second_principal)
    member_plan = preview(member, {"a/SKILL.md": skill_md("member-skill")})
    with pytest.raises(SkillsHubError) as error:
        publish(
            member,
            member_plan,
            member_plan.inventory["items"][0],
            labels=["production"],
            expected_release_revision=0,
        )
    assert error.value.code == "protected_label_forbidden"
    plan = preview(
        principal,
        {
            "a/SKILL.md": skill_md("admin-skill"),
            "b/SKILL.md": skill_md("conflict-skill"),
        },
    )
    rows = by_root(plan)
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["b"], labels=["production"])
    assert error.value.code == "release_precondition_required"
    with pytest.raises(SkillsHubError) as error:
        publish(
            principal,
            plan,
            rows["b"],
            labels=["production"],
            expected_release_revision=7,
        )
    assert error.value.code == "release_conflict"
    assert HubSkill._base_manager.count() == 0
    result = publish(
        principal,
        plan,
        rows["a"],
        labels=["production"],
        expected_release_revision=0,
    )
    skill = HubSkill._base_manager.get(pk=result["resource_id"])
    assert result["labels_moved"] == ["production"]
    assert skill.labels.get(name="production").version.number == 1


def test_labels_moved_lists_only_labels_that_moved(principal):
    text = skill_md("label-skill")
    first = preview(principal, {"a/SKILL.md": text})
    created = publish(principal, first, first.inventory["items"][0], labels=["staging"])
    assert created["status"] == "created" and created["labels_moved"] == ["staging"]
    # The same bytes again: "staging" already points at the head, "canary" is new.
    again = preview(principal, {"a/SKILL.md": text})
    row = again.inventory["items"][0]
    assert row["status"] == "unchanged"
    same = publish(principal, again, row, labels=["staging", "canary"])
    assert same["status"] == "unchanged" and same["version"] == 1
    assert same["labels_moved"] == ["canary"]
    # A new version moves every requested label, including one at the old head.
    newer = preview(principal, {"a/SKILL.md": skill_md("label-skill", body="Newer")})
    moved = publish(
        principal, newer, newer.inventory["items"][0], labels=["staging", "canary"]
    )
    assert moved["version"] == 2 and moved["labels_moved"] == ["staging", "canary"]
    skill = HubSkill._base_manager.get(pk=created["resource_id"])
    assert {label.name: label.version.number for label in skill.labels.all()} == {
        "staging": 2,
        "canary": 2,
    }


def test_warnings_need_acknowledgement_and_a_refusal_writes_nothing(principal):
    plan = preview(
        principal, {"a/SKILL.md": skill_md("short-one", description="Too short.")}
    )
    item = plan.inventory["items"][0]
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, item, acknowledge_warnings=False)
    assert error.value.code == "warnings_unacknowledged"
    assert HubSkill._base_manager.count() == 0
    assert not HubSkillIntakeReceipt.objects.exists()
    assert not HubSkillContextOperation.objects.exists()
    assert publish(principal, plan, item)["status"] == "created"


def test_duplicate_names_block_later_bundles_only(principal):
    plan = preview(
        principal,
        {
            "a/SKILL.md": skill_md("dup-name"),
            "b/SKILL.md": skill_md("dup-name", body="Second"),
            "c/SKILL.md": skill_md("dup-name", body="Third"),
            "d/SKILL.md": skill_md("solo-name"),
        },
    )
    rows = by_root(plan)
    blocker = [{"path": "SKILL.md", "reason": "name_duplicate"}]
    assert rows["a"]["blockers"] == [] and rows["a"]["status"] == "new"
    assert rows["b"]["blockers"] == blocker and rows["c"]["blockers"] == blocker
    assert rows["d"]["blockers"] == []
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["b"])
    assert error.value.code == "import_invalid"
    assert publish(principal, plan, rows["a"])["status"] == "created"
    assert HubSkill._base_manager.count() == 1


def test_name_held_by_context_is_blocked(principal, organization, workspace):
    HubSkill.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        kind="agent_context",
        name="context-held",
        description="Synthetic purpose",
        protected_label_names=[],
    )
    plan = preview(
        principal,
        {
            "a/SKILL.md": skill_md("context-held"),
            "b/SKILL.md": skill_md("free-name"),
        },
    )
    rows = by_root(plan)
    assert rows["a"]["blockers"] == [
        {"path": "SKILL.md", "reason": "name_taken_by_context"}
    ]
    assert rows["a"]["status"] == "new" and rows["a"]["destination_id"] is None
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["a"])
    assert error.value.code == "import_invalid"
    assert publish(principal, plan, rows["b"])["status"] == "created"


def test_a_package_with_a_parse_blocker_claims_no_name(principal):
    plan = preview(
        principal,
        {
            "broken/SKILL.md": "No frontmatter here\n",
            "good/SKILL.md": skill_md("broken"),
        },
    )
    rows = by_root(plan)
    # The broken bundle's fallback name is its folder name, "broken".
    assert rows["broken"]["name"] == "broken"
    assert rows["broken"]["status"] == "invalid"
    assert rows["broken"]["destination_id"] is None
    assert rows["good"]["blockers"] == [] and rows["good"]["status"] == "new"


CRLF = f"---\r\nname: old-crlf\r\ndescription: {DESCRIPTION}\r\n---\r\n\r\nBody\r\n"
QUOTED = f'---\nname: "old-quoted"\ndescription: {DESCRIPTION}\n---\n\nBody\n'
COMMENT = (
    f"---\nname: old-comment   # keep this note\ndescription: {DESCRIPTION}\n---\n\n"
    "Body\n"
)
MISSING = f"---\ndescription: {DESCRIPTION}\n---\n\nBody\n"


def test_revise_rename_rewrites_only_the_name_line(principal):
    parent = preview(
        principal,
        {
            "crlf/SKILL.md": CRLF,
            "quoted/SKILL.md": QUOTED,
            "comment/SKILL.md": COMMENT,
            "missing/SKILL.md": MISSING,
        },
    )
    rows = by_root(parent)
    assert rows["missing"]["status"] == "invalid"
    cases = {
        "crlf": ("old-crlf", "new-crlf", CRLF.replace("old-crlf", "new-crlf")),
        "quoted": (
            "old-quoted",
            "new-quoted",
            QUOTED.replace('"old-quoted"', '"new-quoted"'),
        ),
        "comment": (
            "old-comment",
            "new-comment",
            COMMENT.replace("old-comment", "new-comment"),
        ),
        "missing": (
            "missing",
            "new-missing",
            MISSING.replace("---\n", "---\nname: new-missing\n", 1),
        ),
    }
    requested = [
        {"item_key": rows[root]["key"], "name": case[1]} for root, case in cases.items()
    ]
    child = revise(principal, parent, requested)
    retained = {
        row["root"]: row
        for row in HubSkillIntakePlan.objects.get(pk=child.pk).payload["items"]
    }
    revised = by_root(child)
    for root, (old, new, expected) in cases.items():
        assert retained[root]["files"] == [{"path": "SKILL.md", "content": expected}]
        row = revised[root]
        assert row["rename"] == {"from": old, "to": new} and row["name"] == new
        assert row["status"] == "new" and row["blockers"] == []
        assert row["checks"]["summary"]["errors"] == 0
        assert row["digest"] != rows[root]["digest"]
        assert row["parent_plan_id"] == str(parent.pk)
    assert child.fingerprint != parent.fingerprint
    # The parent is untouched and its item can still be published (server rule).
    stored = HubSkillIntakePlan.objects.get(pk=parent.pk)
    assert stored.fingerprint == parent.fingerprint
    assert stored.payload == parent.payload
    assert publish(principal, parent, rows["crlf"])["name"] == "old-crlf"
    # Once published from the parent, the same item cannot be revised from it.
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": rows["crlf"]["key"]}])
    assert error.value.code == "item_already_imported" and error.value.status == 409


def test_one_reviewed_package_publishes_once_across_its_revisions(principal):
    parent = preview(principal, {"a/SKILL.md": skill_md("foo-skill")})
    key = first_key(parent)
    child = revise(principal, parent, [{"item_key": key, "name": "bar-skill"}])
    grandchild = revise(principal, child, [{"item_key": key, "name": "baz-skill"}])
    row = grandchild.inventory["items"][0]
    assert row["parent_plan_id"] == str(child.pk)
    assert row["root_plan_id"] == str(parent.pk)
    assert child.inventory["items"][0]["root_plan_id"] == str(parent.pk)
    sibling = revise(principal, parent, [{"item_key": key, "name": "qux-skill"}])
    published = publish(principal, child, child.inventory["items"][0])
    assert published["name"] == "bar-skill"
    # The preview, a sibling revision and a later revision all refuse the package.
    for plan in (parent, sibling, grandchild):
        with pytest.raises(SkillsHubError) as error:
            publish(principal, plan, plan.inventory["items"][0])
        assert error.value.code == "item_already_imported"
        assert error.value.status == 409
        with pytest.raises(SkillsHubError) as error:
            revise(principal, plan, [{"item_key": key, "name": "zed-skill"}])
        assert error.value.code == "item_already_imported"
    # The publishing plan still replays its own receipt.
    retry = publish(principal, child, child.inventory["items"][0])
    assert retry == published
    assert HubSkill._base_manager.count() == 1
    assert HubSkillIntakeReceipt.objects.count() == 1


def test_a_published_preview_blocks_its_later_revisions(principal):
    parent = preview(
        principal,
        {"a/SKILL.md": skill_md("foo-skill"), "b/SKILL.md": skill_md("other-skill")},
    )
    rows = by_root(parent)
    child = revise(principal, parent, [{"item_key": rows["a"]["key"], "name": "bar"}])
    grandchild = revise(principal, child, [{"item_key": rows["a"]["key"]}])
    publish(principal, parent, rows["a"])
    for plan in (child, grandchild):
        with pytest.raises(SkillsHubError) as error:
            publish(principal, plan, plan.inventory["items"][0])
        assert error.value.code == "item_already_imported"
    # Other packages of the same upload are unaffected.
    other = revise(principal, parent, [{"item_key": rows["b"]["key"]}])
    assert publish(principal, other, other.inventory["items"][0])["status"] == "created"
    assert HubSkill._base_manager.count() == 2


def test_rename_to_the_folder_fallback_name_is_not_a_no_op(principal):
    parent = preview(
        principal,
        {"missing/SKILL.md": MISSING, "plain/SKILL.md": "No frontmatter here\n"},
    )
    rows = by_root(parent)
    assert rows["missing"]["name"] == "missing" and rows["plain"]["name"] == "plain"
    # The folder name is only a fallback; the file has no name line to keep.
    child = revise(
        principal, parent, [{"item_key": rows["missing"]["key"], "name": "missing"}]
    )
    row = child.inventory["items"][0]
    assert row["rename"] == {"from": "missing", "to": "missing"}
    assert row["status"] == "new" and row["blockers"] == []
    stored = HubSkillIntakePlan.objects.get(pk=child.pk).payload["items"][0]
    assert stored["files"][0]["content"].startswith("---\nname: missing\n")
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": rows["plain"]["key"], "name": "plain"}])
    assert error.value.code == "rename_unsupported" and error.value.status == 422


def test_rename_onto_an_existing_skill_becomes_changed(
    principal, hub_skill, publish_skill
):
    publish_skill(hub_skill)
    parent = preview(principal, {"a/SKILL.md": skill_md("temp-name", body="Other")})
    assert parent.inventory["items"][0]["status"] == "new"
    child = revise(
        principal, parent, [{"item_key": first_key(parent), "name": "help-desk"}]
    )
    row = child.inventory["items"][0]
    assert row["status"] == "changed" and row["destination_id"] == str(hub_skill.pk)
    assert row["expected_head_version"] == 1


def test_rename_cannot_take_a_name_from_a_sibling(principal):
    parent = preview(
        principal,
        {"a/SKILL.md": skill_md("first-name"), "b/SKILL.md": skill_md("second-name")},
    )
    rows = by_root(parent)
    # "a" sorts first, but a renamed bundle claims after bundles that kept their name.
    child = revise(
        principal, parent, [{"item_key": rows["a"]["key"], "name": "second-name"}]
    )
    row = child.inventory["items"][0]
    assert row["blockers"] == [{"path": "SKILL.md", "reason": "name_duplicate"}]
    assert row["status"] == "new"


@pytest.mark.parametrize("name", ["a" * 65, "Bad Name", "-leading", "double--hyphen"])
def test_revise_refuses_an_invalid_name(principal, name):
    parent = preview(principal, {"a/SKILL.md": skill_md("temp-name")})
    before = HubSkillIntakePlan.objects.count()
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": first_key(parent), "name": name}])
    assert error.value.code == "invalid_name" and error.value.status == 400
    assert HubSkillIntakePlan.objects.count() == before


@pytest.mark.parametrize(
    "text",
    [
        "---\n{name: flow-skill, description: 'Use when a flow mapping is used.'}\n---\n\nBody\n",
        f"---\nname: >-\n  folded-name\ndescription: {DESCRIPTION}\n---\n\nBody\n",
        f"---\nname: first\n  second\ndescription: {DESCRIPTION}\n---\n\nBody\n",
        "No frontmatter at all\n",
    ],
)
def test_rename_refuses_shapes_it_cannot_rewrite_exactly(principal, text):
    parent = preview(principal, {"a/SKILL.md": text})
    before = HubSkillIntakePlan.objects.count()
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": first_key(parent), "name": "new-name"}])
    assert error.value.code == "rename_unsupported" and error.value.status == 422
    assert HubSkillIntakePlan.objects.count() == before


@pytest.mark.parametrize(
    "text",
    [
        # Two top-level names: the first line is rewritten, the last one still wins.
        f"---\nname: first-name\ndescription: {DESCRIPTION}\nname: last-name\n---\n\nBody\n",
        # A blank line and an indented continuation: the rewritten name line would
        # still be continued by it, so the parsed name is not the new one.
        f"---\nname: first\n\n  second\ndescription: {DESCRIPTION}\n---\n\nBody\n",
    ],
)
def test_rename_refuses_a_rewrite_that_does_not_parse_to_the_new_name(principal, text):
    parent = preview(principal, {"a/SKILL.md": text})
    before = HubSkillIntakePlan.objects.count()
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": first_key(parent), "name": "new-name"}])
    assert error.value.code == "rename_unsupported" and error.value.status == 422
    assert HubSkillIntakePlan.objects.count() == before


@pytest.mark.parametrize("change", ["key", "body"])
def test_rename_refuses_a_rewrite_that_changes_more_than_the_name(
    principal, monkeypatch, change
):
    parent = preview(principal, {"a/SKILL.md": skill_md("old-name")})
    parse = upload_plans.parse_frontmatter

    def drifting(text):
        # Synthetic: no real input reaches these two comparisons, so the parse of
        # the rewritten file is made to differ from the original in one place.
        parsed, body, findings = parse(text)
        if parsed is not None and parsed.get("name") == "new-name":
            if change == "key":
                parsed = {**parsed, "added": "value"}
            else:
                body += "Changed."
        return parsed, body, findings

    monkeypatch.setattr(upload_plans, "parse_frontmatter", drifting)
    before = HubSkillIntakePlan.objects.count()
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": first_key(parent), "name": "new-name"}])
    assert error.value.code == "rename_unsupported" and error.value.status == 422
    assert HubSkillIntakePlan.objects.count() == before


def test_rename_refuses_a_name_line_over_the_cap_before_matching(principal):
    # A valid plain value, 4000 characters wide: without the cap it renames cleanly.
    text = f"---\nname: a{' ' * 4000}x\ndescription: {DESCRIPTION}\n---\n\nBody\n"
    parent = preview(principal, {"a/SKILL.md": text})
    before = HubSkillIntakePlan.objects.count()
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": first_key(parent), "name": "new-name"}])
    assert error.value.code == "rename_unsupported" and error.value.status == 422
    assert HubSkillIntakePlan.objects.count() == before


def test_rename_accepts_a_name_line_exactly_at_the_cap(principal):
    head = "name: old-name # "
    line = head + "c" * (MAX_NAME_LINE - len(head))
    assert len(line) == MAX_NAME_LINE
    text = f"---\n{line}\ndescription: {DESCRIPTION}\n---\n\nBody\n"
    parent = preview(principal, {"a/SKILL.md": text})
    child = revise(
        principal, parent, [{"item_key": first_key(parent), "name": "new-name"}]
    )
    stored = HubSkillIntakePlan.objects.get(pk=child.pk).payload["items"][0]
    assert stored["files"][0]["content"] == text.replace("old-name", "new-name")


def test_revise_many_items_is_one_plan(principal):
    parent = preview(principal, many("s", 30))
    before = active_plans(principal)
    child = revise(
        principal,
        parent,
        [
            {"item_key": row["key"], "name": f"renamed-{number:02d}"}
            for number, row in enumerate(parent.inventory["items"])
        ],
    )
    assert len(child.inventory["items"]) == 30
    assert active_plans(principal) == before + 1
    for _ in range(MAX_ACTIVE_PLANS - active_plans(principal)):
        preview(principal, {"a/SKILL.md": skill_md("filler-skill")})
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": first_key(parent)}])
    assert error.value.code == "context_rate_limited" and error.value.status == 429


def test_revise_without_name_refreshes_head_and_publishes(
    principal, hub_skill, publish_skill, make_skill_files
):
    publish_skill(hub_skill)
    parent = preview(principal, {"a/SKILL.md": skill_md("help-desk", body="Reviewed")})
    item = parent.inventory["items"][0]
    publish_skill(hub_skill, files=make_skill_files(body="Another writer"))
    with pytest.raises(SkillsHubError) as error:
        publish(principal, parent, item)
    assert error.value.code == "stale_base"
    child = revise(principal, parent, [{"item_key": item["key"]}])
    row = child.inventory["items"][0]
    assert row["expected_head_version"] == 2 and row["status"] == "changed"
    assert row["digest"] == item["digest"] and "rename" not in row
    assert row["parent_plan_id"] == str(parent.pk)
    assert publish(principal, child, row)["version"] == 3
    assert hub_skill.versions.count() == 3


def test_revise_wrong_fingerprint_unknown_and_repeated_items(principal):
    parent = preview(principal, {"a/SKILL.md": skill_md("one-skill")})
    key = first_key(parent)
    with pytest.raises(SkillsHubError) as error:
        revise_upload_plan(
            principal=principal,
            plan_id=parent.pk,
            expected_fingerprint=NO_DIGEST,
            items=[{"item_key": key}],
        )
    assert error.value.code == "candidate_changed"
    with pytest.raises(SkillsHubError) as error:
        revise(principal, parent, [{"item_key": "missing-key"}])
    assert error.value.status == 404
    for items in ([], [{"item_key": key}, {"item_key": key}]):
        with pytest.raises(SkillsHubError) as error:
            revise(principal, parent, items)
        assert error.value.code == "import_invalid"


def test_retry_replays_and_only_failures_resend(
    principal, hub_skill, publish_skill, make_skill_files
):
    publish_skill(hub_skill)
    plan = preview(
        principal,
        {
            "a/SKILL.md": skill_md("alpha-skill"),
            "b/SKILL.md": skill_md("help-desk", body="Reviewed"),
        },
    )
    rows = by_root(plan)
    publish_skill(hub_skill, files=make_skill_files(body="Another writer"))
    key = uuid4()
    first = publish(principal, plan, rows["a"], idempotency_key=key)
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["b"])
    assert error.value.code == "stale_base"
    assert publish(principal, plan, rows["a"], idempotency_key=key) == first
    assert publish(principal, plan, rows["a"], idempotency_key=uuid4()) == first
    alpha = HubSkill._base_manager.get(pk=first["resource_id"])
    assert alpha.versions.count() == 1
    assert HubSkillIntakeReceipt.objects.filter(plan=plan).count() == 1
    operations = HubSkillContextOperation.objects.filter(operation="upload.publish")
    assert operations.count() == 1
    for overrides in (
        {"idempotency_key": key, "acknowledge_warnings": False},
        {"idempotency_key": uuid4(), "labels": ["staging"]},
    ):
        with pytest.raises(SkillsHubError) as error:
            publish(principal, plan, rows["a"], **overrides)
        assert error.value.code == "idempotency_conflict"
    assert alpha.versions.count() == 1


def test_expired_plan_replays_old_receipts_and_refuses_new_items(principal):
    plan = preview(
        principal,
        {"a/SKILL.md": skill_md("alpha-skill"), "b/SKILL.md": skill_md("beta-skill")},
    )
    rows = by_root(plan)
    key = uuid4()
    first = publish(principal, plan, rows["a"], idempotency_key=key)
    HubSkillIntakePlan.objects.filter(pk=plan.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert purge_expired_intake() == 1
    assert publish(principal, plan, rows["a"], idempotency_key=key) == first
    with pytest.raises(SkillsHubError) as error:
        publish(principal, plan, rows["b"])
    assert error.value.code == "import_preview_expired" and error.value.status == 410
    assert HubSkill._base_manager.count() == 1


def test_wrong_kind_plans_are_not_found(principal, make_skill_files):
    upload_plan = preview(principal, {"a/SKILL.md": skill_md("upload-skill")})
    item = upload_plan.inventory["items"][0]
    skill_plan = preview_import(
        principal=principal,
        uploads=[("SKILL.md", make_skill_files()[0]["content"].encode())],
    )
    context_plan = preview_context_import(
        principal=principal, uploads=[("AGENTS.md", b"Standing policy")]
    )
    # Without a kind the shared readers still return any plan of the owner.
    found = get_import_plan(principal=principal, plan_id=upload_plan.pk)
    assert found.pk == upload_plan.pk
    with pytest.raises(SkillsHubError) as error:
        get_import_plan(
            principal=principal, plan_id=upload_plan.pk, kind="skill_import"
        )
    assert error.value.status == 404
    with pytest.raises(SkillsHubError) as error:
        list_import_receipts(
            principal=principal, plan_id=upload_plan.pk, kind="skill_import"
        )
    assert error.value.status == 404
    receipts = list_import_receipts(
        principal=principal, plan_id=skill_plan.pk, kind="skill_import"
    )
    assert receipts["count"] == 0
    with pytest.raises(SkillsHubError) as error:
        accept_import(
            principal=principal,
            plan_id=upload_plan.pk,
            item_key=item["key"],
            expected_fingerprint=upload_plan.fingerprint,
            expected_head_version=None,
            expected_head_digest=None,
            rights_confirmed=True,
            idempotency_key=uuid4(),
        )
    assert error.value.status == 404
    with pytest.raises(SkillsHubError) as error:
        preview_manual_reconciliation(
            principal=principal,
            plan_id=upload_plan.pk,
            item_key=item["key"],
            expected_fingerprint=upload_plan.fingerprint,
            files=[],
        )
    assert error.value.status == 404
    for other in (skill_plan, context_plan):
        other_item = other.inventory["items"][0]
        with pytest.raises(SkillsHubError) as error:
            publish(principal, other, other_item)
        assert error.value.status == 404
        with pytest.raises(SkillsHubError) as error:
            revise(principal, other, [{"item_key": other_item["key"]}])
        assert error.value.status == 404
    assert HubSkill._base_manager.count() == 0


def test_private_owner_org_workspace_scope(
    principal,
    second_principal,
    hub_other_workspace,
    hub_other_organization,
    hub_other_org_workspace,
):
    plan = preview(principal, {"a/SKILL.md": skill_md("scoped-skill")})
    item = plan.inventory["items"][0]
    outsider = User.objects.create_user(
        email=f"upload-plan-{uuid4()}@example.test",
        name="Other organization owner",
        organization=hub_other_organization,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=outsider,
        organization=hub_other_organization,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    foreign = {
        "other owner": second_principal,
        "other workspace": replace(
            principal,
            scope=SkillScope(principal.scope.organization_id, hub_other_workspace.pk),
        ),
        "other organization": SkillPrincipal(
            SkillScope(hub_other_organization.pk, hub_other_org_workspace.pk),
            outsider.pk,
            None,
            "human",
        ),
    }
    for label, other in foreign.items():
        with pytest.raises(SkillsHubError) as error:
            publish(other, plan, item)
        assert error.value.status == 404, label
        with pytest.raises(SkillsHubError) as error:
            revise(other, plan, [{"item_key": item["key"]}])
        assert error.value.status == 404, label
    key_principal = replace(principal, kind="system_key", user_id=None)
    for call in (
        lambda: preview(key_principal, {"a/SKILL.md": skill_md("key-skill")}),
        lambda: publish(key_principal, plan, item),
        lambda: revise(key_principal, plan, [{"item_key": item["key"]}]),
    ):
        with pytest.raises(SkillsHubError) as error:
            call()
        assert error.value.code == "principal_not_supported"
    viewer = downgrade(second_principal, viewer=True)
    for call in (
        lambda: preview(viewer, {"a/SKILL.md": skill_md("viewer-skill")}),
        lambda: publish(viewer, plan, item),
    ):
        with pytest.raises(SkillsHubError) as error:
            call()
        assert error.value.code == "permission_denied"
    assert HubSkill._base_manager.count() == 0


def test_fifty_item_plan(principal):
    count = limits.MAX_IMPORT_SKILLS
    plan = preview(principal, many("s", count))
    assert len(plan.inventory["items"]) == count
    for row in plan.inventory["items"]:
        assert publish(principal, plan, row)["status"] == "created"
    assert HubSkill._base_manager.count() == count
    assert HubSkillVersion.objects.count() == count
    assert HubSkillIntakeReceipt.objects.filter(plan=plan).count() == count
    with pytest.raises(SkillsHubError) as error:
        preview(principal, many("t", count + 1))
    assert error.value.code == "payload_too_large" and error.value.status == 413
    # Open reviews are capped per owner across every kind of plan.
    for _ in range(MAX_ACTIVE_PLANS - active_plans(principal)):
        preview(principal, {"a/SKILL.md": skill_md("filler-skill")})
    with pytest.raises(SkillsHubError) as error:
        preview(principal, {"a/SKILL.md": skill_md("one-too-many")})
    assert error.value.code == "context_rate_limited" and error.value.status == 429


def test_langfuse_lock_is_metadata_in_retained_upload(principal):
    text = skill_md("example")
    plan = preview(
        principal,
        {
            "example/SKILL.md": text,
            "langfuse-skills.lock": '{"lockVersion":1,"skills":[{"path":"example","name":"example","selector":{"version":3},"version":3}]}',
            "unrelated.md": "Still unassigned.",
        },
    )
    (item,) = plan.inventory["items"]
    assert item["digest"] == manifest_digest([{"path": "SKILL.md", "content": text}])
    assert "matched (v3)" in item["checks"]["items"][-1]["message"]
    assert [finding["path"] for finding in plan.inventory["rejected"]] == [
        "unrelated.md"
    ]


@pytest.mark.parametrize("zipped", [False, True])
def test_rejected_langfuse_lock_matches_upload_preview(principal, zipped):
    lock = ".agents/skills/langfuse-skills.lock"
    entries = {
        ".agents/skills/example/SKILL.md": skill_md("example").encode(),
        lock: b"\xff",
    }
    uploads = zip_upload(entries) if zipped else list(entries.items())
    (bundle,) = packages.parse_upload(uploads)["bundles"]
    plan = preview_upload_plan(principal=principal, uploads=uploads)
    (row,) = plan.inventory["items"]
    assert bundle["checks"]["items"][-1]["message"] == "Langfuse lockfile invalid."
    assert row["checks"] == bundle["checks"]
    assert row["blockers"] == [
        {"path": lock, "reason": "file_not_text", "source": row["upload_source"]}
    ]


def test_rejected_langfuse_lock_is_scoped_to_its_upload_group(principal):
    lock = ".agents/skills/langfuse-skills.lock"
    path = ".agents/skills/example/SKILL.md"
    uploads = [
        *zip_upload({path: skill_md("example"), lock: b"\xff"}),
        *zip_upload({path: skill_md("example"), lock: '{"lockVersion":1,"skills":[]}'}),
        (path, skill_md("example").encode()),
    ]
    plan = preview_upload_plan(principal=principal, uploads=uploads)
    rows = {row["upload_source"]: row for row in plan.inventory["items"]}
    assert {
        source: row["checks"]["items"][-1]["message"] for source, row in rows.items()
    } == {
        "0:library.zip": "Langfuse lockfile invalid.",
        "1:library.zip": "Langfuse lock entry missing for this path.",
        "loose": "Langfuse lockfile missing.",
    }
    assert [
        source
        for source, row in rows.items()
        if any(b["reason"] == "file_not_text" for b in row["blockers"])
    ] == ["0:library.zip"]
