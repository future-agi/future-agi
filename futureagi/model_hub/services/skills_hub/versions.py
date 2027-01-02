"""Skill creation and immutable publication under a per-skill row lock."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NoReturn

from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillBlob,
    HubSkillDraft,
    HubSkillFile,
    HubSkillVersion,
)
from model_hub.selectors.skills_hub import scoped_skill, skills_for_request_scope
from model_hub.services.skills_hub.agent_secrets import refuse_agent_secrets
from model_hub.services.skills_hub.checks import (
    estimate_tokens,
    parse_frontmatter,
    run_checks,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.events import outbox
from model_hub.services.skills_hub.file_refs import (
    expand_file_refs,
    recheck_file_refs,
)
from model_hub.services.skills_hub.labels import _set_label_locked, _validate_name
from model_hub.services.skills_hub.limits import (
    MAX_DESCRIPTION,
    MAX_LABELS,
    MAX_NAME,
    MAX_NOTE,
    MAX_TAGS,
    NAME_RE,
    TAG_RE,
)
from model_hub.services.skills_hub.packages import file_sha256, manifest_digest
from model_hub.services.skills_hub.templates_registry import get_template_files
from model_hub.services.skills_hub.types import (
    MISSING,
    Actor,
    FileInput,
    FileRef,
    PublishResult,
)
from model_hub.services.skills_hub.v11.evidence import (
    attach_test_evidence_locked,
    validate_test_evidence_locked,
)
from model_hub.services.skills_hub.v11.governance import (
    authorize_archive_locked,
    authorize_release_locked,
    principal_for_actor,
)
from model_hub.services.skills_hub.v11.principals import (
    require_private_principal,
    require_scope_access,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal


def _validate_tags(tags: list[str]) -> None:
    if (
        not isinstance(tags, list)
        or len(tags) > MAX_TAGS
        or any(
            not isinstance(tag, str) or not re.fullmatch(TAG_RE, tag) for tag in tags
        )
    ):
        raise SkillsHubError(
            "invalid_tags",
            f"Use up to {MAX_TAGS} lowercase tags of at most 40 characters.",
            status=400,
        )


def _validate_identity(name: str, description: str, tags: list[str]) -> None:
    if (
        not isinstance(name, str)
        or not 1 <= len(name) <= MAX_NAME
        or not re.fullmatch(NAME_RE, name)
    ):
        raise SkillsHubError(
            "invalid_name",
            "Use 1–64 lowercase letters, numbers and single hyphens for the name.",
            status=400,
        )
    if not isinstance(description, str) or not 1 <= len(description) <= MAX_DESCRIPTION:
        raise SkillsHubError(
            "invalid_name", "Add a description of 1–1024 characters.", status=400
        )
    _validate_tags(tags)


def _validate_note(note: str) -> None:
    if len(note) > MAX_NOTE:
        raise SkillsHubError(
            "payload_too_large",
            "Version notes can have up to 2000 characters.",
            status=413,
        )


def _checked(
    files: list[FileInput],
    *,
    name: str | None,
    acknowledge_warnings: bool,
    agent: bool = False,
) -> tuple[dict, dict]:
    checks = run_checks(files, expected_name=name)
    if checks["summary"]["errors"]:
        raise SkillsHubError(
            "checks_failed",
            "Fix the errors before publishing.",
            status=422,
            detail=checks,
        )
    # Before the warnings: a model would acknowledge them and be refused after.
    refuse_agent_secrets(agent=agent, files=files, checks=checks)
    if checks["summary"]["warnings"] and not acknowledge_warnings:
        raise SkillsHubError(
            "warnings_unacknowledged",
            "Review and acknowledge the warnings before publishing.",
            status=422,
            detail=checks,
        )
    # Checks are redacted diagnostics, never the authoritative publication data.
    root = next(file["content"] for file in files if file["path"] == "SKILL.md")
    frontmatter, _, _ = parse_frontmatter(root)
    assert frontmatter is not None  # Successful checks guarantee a valid root mapping.
    return checks, frontmatter


def _push_inputs(
    *,
    files: list[FileInput],
    note: str,
    tags: object,
    labels: list[str],
    acknowledge_warnings: bool,
    agent: bool,
) -> tuple[list[str] | None, dict, dict]:
    """Validate a push body in the order shared by publish and its dry run.

    The files are used exactly as sent; a push never drops or rewrites paths.
    """
    _validate_note(note)
    supplied_tags: list[str] | None = None
    if tags is not MISSING:
        if not isinstance(tags, list):
            raise SkillsHubError(
                "invalid_tags",
                "Use up to 20 lowercase tags of at most 40 characters.",
                status=400,
            )
        _validate_tags(tags)
        supplied_tags = list(dict.fromkeys(tags))
    checks, frontmatter = _checked(
        files,
        name=None,
        acknowledge_warnings=acknowledge_warnings,
        agent=agent,
    )
    refuse_agent_secrets(agent=agent, texts=[note, *(supplied_tags or ()), *labels])
    return supplied_tags, checks, frontmatter


def _current_head(skill: HubSkill) -> HubSkillVersion | None:
    # An identity without versions (including an unsaved dry-run row) has no head.
    if not skill.latest_version_number:
        return None
    return skill.versions.filter(number=skill.latest_version_number).first()


def _head_checked(expected_head_version: object, expected_head_digest: object) -> bool:
    return expected_head_version is not MISSING or expected_head_digest is not MISSING


def _head_detail(
    *,
    skill: HubSkill,
    head: HubSkillVersion | None,
    candidate_digest: str,
    expected_head_version: object,
    expected_head_digest: object,
) -> dict:
    """The locked head as reported by a head-checked push conflict.

    Equal latest_digest and candidate_digest only mean that the requested bytes
    are already at head. They are not a receipt for this request: another
    writer can publish the same files without its labels, tags or evidence.
    """
    return {
        "base_version": (
            None if expected_head_version is MISSING else expected_head_version
        ),
        "expected_head_digest": (
            None if expected_head_digest is MISSING else expected_head_digest
        ),
        "latest_version": head.number if head is not None else None,
        "latest_digest": head.digest if head is not None else None,
        "candidate_digest": candidate_digest,
        "release_revision": skill.release_revision,
    }


def _require_expected_head(
    *,
    skill: HubSkill,
    head: HubSkillVersion | None,
    candidate_digest: str,
    expected_head_version: object = MISSING,
    expected_head_digest: object = MISSING,
) -> None:
    """Compare-and-swap on the published head; the caller holds the row lock.

    MISSING skips a field, None requires that no version is published, and a
    value must equal the current head. Both supplied fields must match. Version
    numbers restart when a name is archived and reused, so a guarded push
    should send the digest too; the version alone does not identify the skill.
    """
    if not _head_checked(expected_head_version, expected_head_digest):
        return
    latest_version = head.number if head is not None else None
    latest_digest = head.digest if head is not None else None
    version_moved = (
        expected_head_version is not MISSING and expected_head_version != latest_version
    )
    digest_moved = (
        expected_head_digest is not MISSING and expected_head_digest != latest_digest
    )
    if version_moved or digest_moved:
        raise SkillsHubError(
            "stale_base",
            "The skill changed since your last pull. Compare it before pushing.",
            status=409,
            detail=_head_detail(
                skill=skill,
                head=head,
                candidate_digest=candidate_digest,
                expected_head_version=expected_head_version,
                expected_head_digest=expected_head_digest,
            ),
        )


def _expects_a_published_head(
    expected_head_version: object, expected_head_digest: object
) -> bool:
    """True when a supplied head field is non-null, so no head cannot match."""
    return any(
        value is not MISSING and value is not None
        for value in (expected_head_version, expected_head_digest)
    )


_LOCK_ATTEMPTS = 3


def _lock_live_skill_by_name(
    scope: QuerySet[HubSkill], name: str, *, re_resolve: bool
) -> HubSkill | None:
    """Find and lock the live skill holding name in scope; None if none does.

    The name is read without a lock and the row is then locked by key. A row
    archived while this waits for its lock is no longer live. With re_resolve,
    the name is read again instead of failing with skill_not_found: a
    replacement that committed meanwhile is locked, and a name that is now
    free returns None. Without it, the earlier skill_not_found is kept.
    """
    attempts = _LOCK_ATTEMPTS if re_resolve else 1
    for attempt in range(1, attempts + 1):
        candidate = scope.filter(name=name).first()
        if candidate is None:
            return None
        try:
            return scoped_skill(candidate, lock=True)
        except SkillsHubError as exc:
            if exc.code != "skill_not_found" or attempt == attempts:
                raise
    return None  # Unreachable: the last attempt returns or raises.


def _refuse_absent_head(
    *,
    organization: Organization,
    workspace: Workspace,
    actor: Actor,
    name: str,
    description: str,
    tags: list[str],
    files: list[FileInput],
    labels: list[str],
    expected_release_revision: object,
    expected_head_version: object,
    expected_head_digest: object,
) -> NoReturn:
    """Refuse a push that expects a published head on a name no skill holds.

    No row is inserted: the head cannot match. Errors keep the order of a
    create followed by a publish (identity, a name held by another kind,
    new-identity release policy, label names), and the request then fails
    with stale_base reporting no head.
    """
    _validate_identity(name, description, tags)
    if workspace.organization_id != organization.pk:
        raise SkillsHubError(
            "workspace_required", "Choose a workspace in this organization.", status=403
        )
    if (
        HubSkill.no_workspace_objects.filter(
            organization_id=organization.pk,
            workspace_id=workspace.pk,
            workspace__organization_id=organization.pk,
            name=name,
        )
        .exclude(kind=HubSkill.Kind.SKILL)
        .exists()
    ):
        # Another kind (an agent context) holds the name, as a create finds. A
        # skill that committed after the name read is a point-in-time absence:
        # the push still fails with stale_base, reporting no head.
        raise SkillsHubError(
            "name_taken", "A skill with this name already exists.", status=409
        )
    # Never saved: it only carries the scope and new-identity release policy.
    skill = HubSkill(
        organization=organization,
        workspace=workspace,
        name=name,
        description=description,
        tags=tags,
        kind=HubSkill.Kind.SKILL,
    )
    candidate_digest = manifest_digest(files)
    _authorize_push_release(
        principal=principal_for_actor(skill=skill, actor=actor),
        skill=skill,
        labels=labels,
        expected_release_revision=expected_release_revision,
        head_detail=_head_detail(
            skill=skill,
            head=None,
            candidate_digest=candidate_digest,
            expected_head_version=expected_head_version,
            expected_head_digest=expected_head_digest,
        ),
    )
    for label in labels:
        _validate_name(label)
    _require_expected_head(
        skill=skill,
        head=None,
        candidate_digest=candidate_digest,
        expected_head_version=expected_head_version,
        expected_head_digest=expected_head_digest,
    )
    raise RuntimeError("A non-null expected head cannot match an absent skill.")


def _authorize_push_release(
    *,
    principal: SkillPrincipal,
    skill: HubSkill,
    labels: list[str],
    expected_release_revision: object,
    head_detail: dict | None,
) -> None:
    """Authorize a whole push; a stale release revision also reports the head.

    Permission checks decide first. Only a release_conflict raised after them
    gains the head fields, and only when the caller sent a head precondition,
    so callers that send only expected_release_revision see the same detail.
    """
    try:
        authorize_release_locked(
            principal=principal,
            skill=skill,
            label_names=labels,
            expected_release_revision=expected_release_revision,
        )
    except SkillsHubError as exc:
        if exc.code != "release_conflict" or head_detail is None:
            raise
        raise SkillsHubError(
            exc.code,
            exc.message,
            status=exc.status,
            detail={**head_detail, **exc.detail},
        ) from exc


def _change_summary(before: dict[str, str], after: dict[str, str]) -> dict:
    """Count path/hash changes without reading stored file text."""
    summary = {"added": 0, "removed": 0, "modified": 0, "unchanged": 0}
    for path in before.keys() | after.keys():
        if path not in before:
            summary["added"] += 1
        elif path not in after:
            summary["removed"] += 1
        elif before[path] == after[path]:
            summary["unchanged"] += 1
        else:
            summary["modified"] += 1
    return summary


def _create_identity(
    *,
    organization: Organization,
    workspace: Workspace,
    actor: Actor,
    name: str,
    description: str,
    tags: list[str],
    source: dict,
) -> HubSkill:
    _validate_identity(name, description, tags)
    if workspace.organization_id != organization.pk:
        raise SkillsHubError(
            "workspace_required", "Choose a workspace in this organization.", status=403
        )
    try:
        # The savepoint keeps an expected unique-name collision recoverable.
        with transaction.atomic():
            return HubSkill.no_workspace_objects.create(
                organization=organization,
                workspace=workspace,
                name=name,
                description=description,
                tags=list(dict.fromkeys(tags)),
                source=source,
                created_by=actor.user,
                updated_by=actor.user,
            )
    except IntegrityError as exc:
        if HubSkill.no_workspace_objects.filter(
            organization_id=organization.pk, workspace_id=workspace.pk, name=name
        ).exists():
            raise SkillsHubError(
                "name_taken", "A skill with this name already exists.", status=409
            ) from exc
        raise


@transaction.atomic
def create_skill(
    *,
    organization: Organization,
    workspace: Workspace,
    actor: Actor,
    name: str,
    description: str,
    tags: list[str],
    template_id: str | None = None,
) -> HubSkill:
    """Create a stable identity and the creator's first revisioned draft."""
    source = (
        {"type": "template", "template_id": template_id}
        if template_id
        else {"type": "blank"}
    )
    skill = _create_identity(
        organization=organization,
        workspace=workspace,
        actor=actor,
        name=name,
        description=description,
        tags=tags,
        source=source,
    )
    refuse_agent_secrets(agent=actor.agent, texts=[name, description, *tags])
    files = get_template_files(
        template_id or "blank", name=name, description=description
    )
    principal = principal_for_actor(skill=skill, actor=actor)
    require_scope_access(principal=principal, write=True)
    require_private_principal(principal=principal)
    if actor.user is not None:
        HubSkillDraft.objects.create(
            skill=skill,
            user=actor.user,
            files=files,
            note="",
            base_version=None,
            revision=1,
        )
    return skill


def _validate_persistable(
    *,
    skill: HubSkill,
    files: list[FileInput],
    note: str,
    description: str,
    frontmatter: dict,
    checks: dict,
) -> None:
    """Storage pre-checks shared by persistence and the write-free push preview."""
    from model_hub.services.skills_hub.drafts import _validate_payload

    _validate_payload(files, note)
    if (
        not description
        or len(description) > MAX_DESCRIPTION
        or checks["summary"]["errors"]
    ):
        raise SkillsHubError(
            "checks_failed",
            "Validate the complete candidate before publication.",
            status=422,
        )
    if skill.kind == HubSkill.Kind.AGENT_CONTEXT and frontmatter:
        raise SkillsHubError(
            "invalid_context_definition",
            "Context versions have no frontmatter.",
            status=400,
        )


def persist_immutable_version_locked(
    *,
    skill: HubSkill,
    actor: Actor,
    files: list[FileInput],
    note: str,
    parent_number: int | None,
    origin_number: int | None,
    description: str,
    frontmatter: dict,
    checks: dict,
    source: dict,
    always_new: bool = False,
    expected_digest: str | None = None,
) -> tuple[HubSkillVersion, bool]:
    """Persist validated bytes without parsing kind-specific instructions.

    The caller owns the atomic transaction and sorted parent/child locks and must
    authorize ALL effects before calling, including deduplication. No labels move.
    Context callers write the descriptor projection in the same transaction.
    """
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("Immutable persistence requires an atomic caller.")
    _validate_persistable(
        skill=skill,
        files=files,
        note=note,
        description=description,
        frontmatter=frontmatter,
        checks=checks,
    )
    # Every publication and restoration ends here, whichever path it took.
    refuse_agent_secrets(
        agent=actor.agent, files=files, texts=[note, description], checks=checks
    )
    hashed = [
        {
            "path": file["path"],
            "content": file["content"],
            "sha256": file_sha256(file["content"]),
        }
        for file in sorted(files, key=lambda file: file["path"])
    ]
    digest = manifest_digest(hashed)
    if expected_digest is not None and expected_digest != digest:
        raise SkillsHubError(
            "candidate_changed", "The reviewed content changed.", status=409
        )
    latest = skill.versions.filter(number=skill.latest_version_number).first()
    if latest is not None and latest.digest == digest and not always_new:
        from model_hub.services.skills_hub.v12.resolution_leases import (
            require_distribution_eligibility,
        )

        require_distribution_eligibility(latest)
        return latest, True
    if source.get("provider") == "github":
        source = {
            **source,
            "local_modifications": digest != source.get("upstream_digest"),
        }
    version = skill.versions.create(
        number=skill.latest_version_number + 1,
        digest=digest,
        note=note,
        created_by=actor.user,
        created_by_api_key=actor.api_key,
        file_count=len(files),
        total_bytes=sum(len(file["content"].encode("utf-8")) for file in files),
        frontmatter=frontmatter,
        checks=checks,
        parent_number=parent_number,
        origin_number=origin_number,
        source=source,
    )
    # Global content-addressed keys are acquired in hash order to avoid deadlock.
    content_by_hash = {file["sha256"]: file["content"] for file in hashed}
    blobs = {}
    for sha256, content in sorted(content_by_hash.items()):
        blobs[sha256], _ = HubSkillBlob.objects.get_or_create(
            organization_id=skill.organization_id,
            sha256=sha256,
            defaults={"content": content, "size_bytes": len(content.encode("utf-8"))},
        )
    HubSkillFile.objects.bulk_create(
        [
            HubSkillFile(
                version=version,
                path=file["path"],
                blob=blobs[file["sha256"]],
                size_bytes=len(file["content"].encode("utf-8")),
                sha256=file["sha256"],
                token_estimate=estimate_tokens(file["content"]),
            )
            for file in hashed
        ]
    )
    skill.description = description
    skill.latest_version_number = version.number
    skill.updated_by = actor.user
    skill.save(
        update_fields=[
            "description",
            "latest_version_number",
            "updated_by",
            "updated_at",
        ]
    )
    outbox.enqueue_version_events(
        skill=skill,
        version=version,
        restored=always_new
        and (source.get("operation") == "restore" or source.get("type") == "restore"),
    )
    return version, False


def _publish_checked(
    *,
    skill: HubSkill,
    actor: Actor,
    files: list[FileInput],
    note: str,
    base_version: int | None,
    labels: list[str],
    checks: dict,
    frontmatter: dict,
    source: dict,
    force: bool,
    origin_number: int | None = None,
    always_new: bool = False,
    expected_digest: str | None = None,
    expected_release_revision: object = MISSING,
    evidence_run_id=None,
    expected_head_version: object = MISSING,
    expected_head_digest: object = MISSING,
    tags: list[str] | None = None,
) -> PublishResult:
    """Caller owns an atomic transaction; the lock serializes all publishers.

    Supplied tags replace the skill's tags only after authorization, the head
    check and evidence validation pass, so a refused push writes nothing first.
    """
    skill = scoped_skill(skill, lock=True)
    principal = principal_for_actor(skill=skill, actor=actor)
    head: HubSkillVersion | None = None
    head_detail: dict | None = None
    if _head_checked(expected_head_version, expected_head_digest):
        head = _current_head(skill)
        head_detail = _head_detail(
            skill=skill,
            head=head,
            candidate_digest=manifest_digest(files),
            expected_head_version=expected_head_version,
            expected_head_digest=expected_head_digest,
        )
    # Authorization decides first, so a caller without authority learns no head.
    _authorize_push_release(
        principal=principal,
        skill=skill,
        labels=labels,
        expected_release_revision=expected_release_revision,
        head_detail=head_detail,
    )
    for label in labels:
        _validate_name(label)
    if head_detail is not None:
        _require_expected_head(
            skill=skill,
            head=head,
            candidate_digest=head_detail["candidate_digest"],
            expected_head_version=expected_head_version,
            expected_head_digest=expected_head_digest,
        )
    latest_number = skill.latest_version_number or None
    if not force and base_version != latest_number:
        raise SkillsHubError(
            "stale_base",
            "A newer version was published. Compare it before publishing.",
            status=409,
            detail={"base_version": base_version, "latest_version": latest_number},
        )
    evidence_currentness = None
    if evidence_run_id is not None:
        _, evidence_currentness = validate_test_evidence_locked(
            principal=principal,
            skill=skill,
            candidate_digest=manifest_digest(files),
            run_id=evidence_run_id,
        )
    if tags is not None and skill.tags != tags:
        # Before persistence, which returns early for an unchanged push.
        skill.tags = tags
        skill.updated_by = actor.user
        skill.save(update_fields=["tags", "updated_by", "updated_at"])
    version, unchanged = persist_immutable_version_locked(
        skill=skill,
        actor=actor,
        files=files,
        note=note,
        parent_number=base_version,
        origin_number=base_version if origin_number is None else origin_number,
        description=frontmatter["description"],
        frontmatter=frontmatter,
        checks=checks,
        source=source,
        always_new=always_new,
        expected_digest=expected_digest,
    )
    for label in dict.fromkeys(labels):
        _set_label_locked(
            skill=skill,
            actor=actor,
            name=label,
            version_number=version.number,
            evidence_run_id=evidence_run_id,
            evidence_currentness=evidence_currentness,
        )
    evidence = None
    if evidence_run_id is not None:
        attached = attach_test_evidence_locked(
            principal=principal,
            skill=skill,
            version=version,
            run_id=evidence_run_id,
            currentness_at_action=evidence_currentness,
        )
        evidence = {
            "run_id": str(attached.run_id),
            "currentness": attached.currentness_at_action,
            "validity": attached.run.validity,
        }
    version.skill = skill
    return PublishResult(
        version=version,
        unchanged=unchanged,
        checks=checks,
        release_revision=skill.release_revision,
        evidence=evidence,
    )


@transaction.atomic
def publish_files(
    *,
    skill: HubSkill,
    actor: Actor,
    files: list[FileInput],
    note: str,
    base_version: int | None,
    labels: list[str],
    acknowledge_warnings: bool,
    force: bool = False,
    source: dict,
    expected_digest: str | None = None,
    expected_release_revision: object = MISSING,
    evidence_run_id=None,
) -> PublishResult:
    """Check and atomically publish content, optionally moving requested labels."""
    _validate_note(note)
    checks, frontmatter = _checked(
        files,
        name=skill.name,
        acknowledge_warnings=acknowledge_warnings,
        agent=actor.agent,
    )
    return _publish_checked(
        skill=skill,
        actor=actor,
        files=files,
        note=note,
        base_version=base_version,
        labels=labels,
        checks=checks,
        frontmatter=frontmatter,
        source=source,
        force=force,
        expected_digest=expected_digest,
        expected_release_revision=expected_release_revision,
        evidence_run_id=evidence_run_id,
    )


@transaction.atomic
def publish_by_name(
    *,
    organization: Organization,
    workspace: Workspace,
    actor: Actor,
    files: Sequence[FileInput | FileRef],
    note: str,
    labels: list[str],
    tags: object = MISSING,
    acknowledge_warnings: bool,
    source: dict | None = None,
    expected_digest: str | None = None,
    expected_release_revision: object = MISSING,
    evidence_run_id=None,
    expected_head_version: object = MISSING,
    expected_head_digest: object = MISSING,
) -> PublishResult:
    """Push by name, preserving provenance; identical pushes are no-ops.

    Omitted tags keep an existing skill's tags; a supplied list replaces them.
    Supplied expected_head_* values make the push a compare-and-swap on the
    published head. A mismatch is decided before any write: no identity is
    inserted and no tags or versions are saved.

    A file may be {path, sha256} instead of {path, content} when the skill already
    holds those bytes. They are expanded first, so everything below sees content.

    A suspected secret is refused when the caller is a model: see agent_secrets.
    """
    source = {"type": "api"} if source is None else source
    expanded, file_refs = expand_file_refs(organization, workspace, files)
    supplied_tags, checks, frontmatter = _push_inputs(
        files=expanded,
        note=note,
        tags=tags,
        labels=labels,
        acknowledge_warnings=acknowledge_warnings,
        agent=actor.agent,
    )
    name = frontmatter["name"]
    # A guarded push compares against whoever owns the name once it holds the
    # lock, so an archive during lock acquisition re-reads the name instead of
    # failing with skill_not_found. Unguarded pushes keep the earlier behaviour.
    guarded = _head_checked(expected_head_version, expected_head_digest)
    scope = skills_for_request_scope(organization, workspace)
    # Refs were read without this lock: an archive while waiting for it is a
    # stale_file_refs, not a skill_not_found, so the name is read again.
    skill = _lock_live_skill_by_name(
        scope, name, re_resolve=guarded or file_refs is not None
    )
    if file_refs is not None:
        # Before any identity is created or head compared: an archive or
        # quarantine since the refs were read is refused, and nothing is written.
        recheck_file_refs(skill, file_refs)
    if skill is None and _expects_a_published_head(
        expected_head_version, expected_head_digest
    ):
        _refuse_absent_head(
            organization=organization,
            workspace=workspace,
            actor=actor,
            name=name,
            description=frontmatter["description"],
            tags=[] if supplied_tags is None else supplied_tags,
            files=expanded,
            labels=labels,
            expected_release_revision=expected_release_revision,
            expected_head_version=expected_head_version,
            expected_head_digest=expected_head_digest,
        )
    if skill is None:
        try:
            created = _create_identity(
                organization=organization,
                workspace=workspace,
                actor=actor,
                name=name,
                description=frontmatter["description"],
                tags=[] if supplied_tags is None else supplied_tags,
                source=source,
            )
        except SkillsHubError as exc:
            if exc.code != "name_taken":
                raise
            # A concurrent create won the name; publish over it under its lock.
            skill = _lock_live_skill_by_name(scope, name, re_resolve=guarded)
            if skill is None:
                raise
        else:
            skill = scoped_skill(created, lock=True)
    return _publish_checked(
        skill=skill,
        actor=actor,
        files=expanded,
        note=note,
        base_version=skill.latest_version_number or None,
        labels=labels,
        checks=checks,
        frontmatter=frontmatter,
        source=source,
        force=True,
        expected_digest=expected_digest,
        expected_release_revision=expected_release_revision,
        evidence_run_id=evidence_run_id,
        expected_head_version=expected_head_version,
        expected_head_digest=expected_head_digest,
        tags=supplied_tags,
    )


@transaction.atomic
def preview_publish_by_name(
    *,
    organization: Organization,
    workspace: Workspace,
    actor: Actor,
    files: Sequence[FileInput | FileRef],
    note: str = "",
    labels: list[str],
    tags: object = MISSING,
    acknowledge_warnings: bool,
    expected_digest: str | None = None,
    expected_release_revision: object = MISSING,
    evidence_run_id=None,
    expected_head_version: object = MISSING,
    expected_head_digest: object = MISSING,
) -> dict:
    """Report what publish_by_name would do, raising the same errors; never writes.

    This is the dry_run of POST publish/. Checks run in publish_by_name's order.
    Only row locks are taken, so the answer is current for this transaction and
    may differ on a later push. Files sent as {path, sha256} are expanded exactly
    as a real push expands them, so the counts and digest are those of the push.
    """
    from model_hub.services.skills_hub.v12.resolution_leases import (
        require_distribution_eligibility,
    )

    expanded, file_refs = expand_file_refs(organization, workspace, files)
    supplied_tags, checks, frontmatter = _push_inputs(
        files=expanded,
        note=note,
        tags=tags,
        labels=labels,
        acknowledge_warnings=acknowledge_warnings,
        agent=actor.agent,
    )
    name = frontmatter["name"]
    description = frontmatter["description"]
    skills_for_request_scope(organization, workspace)  # Requires a resolved scope.
    # One locked lookup across kinds: the live name index spans every kind, so a
    # same-name skill and its kind are read together, as the real create finds.
    occupant = (
        HubSkill.no_workspace_objects.filter(
            organization_id=organization.pk,
            workspace_id=workspace.pk,
            workspace__organization_id=organization.pk,
            name=name,
        )
        .select_for_update(of=("self",))
        .first()
    )
    if file_refs is not None:
        # The refs were read without this lock; see publish_by_name.
        recheck_file_refs(
            occupant
            if occupant is not None and occupant.kind == HubSkill.Kind.SKILL
            else None,
            file_refs,
        )
    skill: HubSkill
    exists = False
    if occupant is not None and occupant.kind == HubSkill.Kind.SKILL:
        skill, exists = occupant, True
        tags_after = skill.tags if supplied_tags is None else supplied_tags
    else:
        tags_after = [] if supplied_tags is None else supplied_tags
        _validate_identity(name, description, tags_after)
        if workspace.organization_id != organization.pk:
            raise SkillsHubError(
                "workspace_required",
                "Choose a workspace in this organization.",
                status=403,
            )
        if occupant is not None:
            # Only another kind (an agent context) holds the name here.
            raise SkillsHubError(
                "name_taken", "A skill with this name already exists.", status=409
            )
        # Never saved: it only carries the scope and new-identity release policy.
        skill = HubSkill(
            organization=organization,
            workspace=workspace,
            name=name,
            description=description,
            tags=tags_after,
            kind=HubSkill.Kind.SKILL,
        )
    principal = principal_for_actor(skill=skill, actor=actor)
    head = _current_head(skill) if exists else None
    candidate_digest = manifest_digest(expanded)
    _authorize_push_release(
        principal=principal,
        skill=skill,
        labels=labels,
        expected_release_revision=expected_release_revision,
        head_detail=(
            _head_detail(
                skill=skill,
                head=head,
                candidate_digest=candidate_digest,
                expected_head_version=expected_head_version,
                expected_head_digest=expected_head_digest,
            )
            if _head_checked(expected_head_version, expected_head_digest)
            else None
        ),
    )
    for label in labels:
        _validate_name(label)
    _require_expected_head(
        skill=skill,
        head=head,
        candidate_digest=candidate_digest,
        expected_head_version=expected_head_version,
        expected_head_digest=expected_head_digest,
    )
    if evidence_run_id is not None:
        if exists:
            validate_test_evidence_locked(
                principal=principal,
                skill=skill,
                candidate_digest=candidate_digest,
                run_id=evidence_run_id,
            )
        else:
            # A new identity has no test runs, as a real push would find.
            require_private_principal(principal=principal)
            require_scope_access(principal=principal, write=True)
            raise SkillsHubError(
                "evidence_mismatch",
                "Evidence does not match this release.",
                status=409,
            )
    _validate_persistable(
        skill=skill,
        files=expanded,
        note=note,
        description=description,
        frontmatter=frontmatter,
        checks=checks,
    )
    if expected_digest is not None and expected_digest != candidate_digest:
        raise SkillsHubError(
            "candidate_changed", "The reviewed content changed.", status=409
        )
    candidate = {file["path"]: file_sha256(file["content"]) for file in expanded}
    changes: dict | None
    if head is None:
        action = "publish" if exists else "create"
        changes = _change_summary({}, candidate)
    else:
        identical = head.digest == candidate_digest
        action = "unchanged" if identical else "publish"
        # Eligibility decides before anything stored under the head is compared.
        try:
            require_distribution_eligibility(head)
        except SkillsHubError:
            if identical:
                # The real push refuses an identical ineligible head the same way.
                raise
            # A replacement may still be published over an ineligible head, but
            # the dry run reports nothing derived from that head's files.
            changes = None
        else:
            # Stored path/hash pairs only; no file text is read.
            changes = _change_summary(
                dict(head.files.values_list("path", "sha256")), candidate
            )
    # The label writes after persistence apply this cap; mirror it here.
    held: set[str] = (
        set(skill.labels.values_list("name", flat=True)) if exists else set()
    )
    if len(held | set(labels)) > MAX_LABELS:
        raise SkillsHubError(
            "invalid_label", "A skill can have up to 20 labels.", status=400
        )
    return {
        "dry_run": True,
        "action": action,
        "name": name,
        "skill_id": skill.pk if exists else None,
        "head_version": head.number if head is not None else None,
        "head_digest": head.digest if head is not None else None,
        "release_revision": skill.release_revision,
        "candidate_digest": candidate_digest,
        "next_version": (
            None if action == "unchanged" else skill.latest_version_number + 1
        ),
        "labels": list(dict.fromkeys(labels)),
        "tags": list(tags_after),
        "file_count": len(expanded),
        "total_bytes": sum(len(file["content"].encode("utf-8")) for file in expanded),
        "changes": changes,
        "checks": checks,
    }


@transaction.atomic
def restore_version(
    *, skill: HubSkill, actor: Actor, number: int, note: str = ""
) -> PublishResult:
    """Restore a snapshot as a new version without moving any labels."""
    skill = scoped_skill(skill, lock=True)
    version = skill.versions.filter(number=number).first()
    if version is None:
        raise SkillsHubError("version_not_found", "Version not found.", status=404)
    from model_hub.services.skills_hub.v12.resolution_leases import (
        require_distribution_eligibility,
    )

    require_distribution_eligibility(version)
    files: list[FileInput] = [
        {"path": row.path, "content": row.blob.content}
        for row in version.files.select_related("blob").order_by("path")
    ]
    note = note or f"Restored from v{number}"
    _validate_note(note)
    checks, frontmatter = _checked(files, name=skill.name, acknowledge_warnings=True)
    return _publish_checked(
        skill=skill,
        actor=actor,
        files=files,
        note=note,
        base_version=skill.latest_version_number or None,
        labels=[],
        checks=checks,
        frontmatter=frontmatter,
        source=(
            {**version.source, "operation": "restore", "restored_from_version": number}
            if version.source.get("provider") == "github"
            else {"type": "restore", "version": number}
        ),
        force=False,
        origin_number=number,
        always_new=True,
    )


@transaction.atomic
def update_tags(*, skill: HubSkill, actor: Actor, tags: list[str]) -> HubSkill:
    """Change discovery tags without changing any immutable version."""
    _validate_tags(tags)
    refuse_agent_secrets(agent=actor.agent, texts=tags)
    skill = scoped_skill(skill, lock=True)
    skill.tags = list(dict.fromkeys(tags))
    skill.updated_by = actor.user
    skill.save(update_fields=["tags", "updated_by", "updated_at"])
    return skill


@transaction.atomic
def archive_skill(
    *,
    skill: HubSkill,
    actor: Actor,
    expected_release_revision: object = MISSING,
) -> None:
    """Hide an identity while retaining versions, labels and their history."""
    from simulate.services.agent_skills import blocking_agents_for_skill

    skill = scoped_skill(skill, lock=True)
    authorize_archive_locked(
        principal=principal_for_actor(skill=skill, actor=actor),
        skill=skill,
        expected_release_revision=expected_release_revision,
    )
    blocking_agents = blocking_agents_for_skill(skill)
    if blocking_agents:
        names = ", ".join(item["name"] for item in blocking_agents[:5])
        extra = (
            f" and {len(blocking_agents) - 5} more" if len(blocking_agents) > 5 else ""
        )
        raise SkillsHubError(
            "skill_in_use",
            f"Can't archive or delete this skill because it is attached to {names}{extra}. Detach it from those agent versions first.",
            status=409,
            detail={"agents": blocking_agents},
        )
    skill.deleted = True
    skill.deleted_at = timezone.now()
    skill.updated_by = actor.user
    skill.save(update_fields=["deleted", "deleted_at", "updated_by", "updated_at"])
    outbox.enqueue_archive_event(skill=skill)
