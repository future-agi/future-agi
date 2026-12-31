"""Reviewed Upload plans: retain the exact parsed bundles, publish one item at a time.

The ordinary Upload tab keeps its meaning: the SKILL.md name is the identity, a live
skill with that name is the destination, and a new name creates the skill. What
changes is that publication is bound to the previewed plan. Publishing never reads an
upload or a label again; it re-hashes the retained bytes against the plan fingerprint,
compares the destination head the reviewer saw, and writes one operation and one
receipt in the same transaction. Receipts hold identities, never file text.
"""

from __future__ import annotations

import copy
import hashlib
import re
from uuid import UUID

import yaml
from django.db import transaction
from django.db.models import Q, QuerySet

from model_hub.models.skills_hub import HubSkill
from model_hub.models.skills_hub_r3 import HubSkillIntakePlan, HubSkillIntakeReceipt
from model_hub.selectors.skills_hub_v12 import get_resource, resources_for_scope
from model_hub.services.skills_hub.checks import parse_frontmatter, run_checks
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.limits import MAX_IMPORT_SKILLS, MAX_NAME, NAME_RE
from model_hub.services.skills_hub.packages import manifest_digest
from model_hub.services.skills_hub.r3 import import_plans
from model_hub.services.skills_hub.r3.import_plans import (
    _create_import_identity,
    checked_plan_item,
    complete_operation,
    get_import_plan,
    head_identity,
    intake_actor,
    lock_intake_workspace,
    operation_replay,
    require_plan_head,
    retained_plan,
)
from model_hub.services.skills_hub.types import MISSING, FileInput
from model_hub.services.skills_hub.v11.types import SkillPrincipal
from model_hub.services.skills_hub.v12.credentials import canonical_digest
from model_hub.services.skills_hub.versions import _checked, _publish_checked

KIND = "upload_import"
OPERATION = "upload.publish"
# Blockers computed from names. A revised plan recomputes them; every other blocker
# comes from the parse and follows the item into a revised plan.
NAME_BLOCKERS = frozenset({"name_duplicate", "name_taken_by_context"})

# The longest `name:` line a rename will touch. A longer one is refused before any
# pattern runs on it.
MAX_NAME_LINE = 256

# A top-level `name:` line of a block mapping: head, value (plain, single or double
# quoted, or empty) and an optional trailing comment. Whitespace is taken once and
# never given back (possessive quantifiers), and a plain value ends at its last
# non-space character, so no whitespace run is matched twice and the match is linear.
_NAME_LINE = re.compile(
    r"^(?P<head>name[ \t]*+:[ \t]*+)"
    r"(?P<value>\"(?:[^\"\\]|\\.)*+\"|'(?:[^']|'')*+'"
    r"|[^\s#'\"|>&*!\[\]{}%@`,?-](?:[^#]*[^\s#])?|)"
    r"(?P<tail>(?:[ \t]++#.*+)?[ \t]*+)$"
)


def _hard_blockers(item: dict) -> list[dict]:
    return [row for row in item["blockers"] if row["reason"] not in NAME_BLOCKERS]


def _describe(item: dict) -> None:
    files = item["files"]
    item["digest"] = manifest_digest(files)
    item["file_count"] = len(files)
    item["total_bytes"] = sum(len(file["content"].encode("utf-8")) for file in files)


def _classify(
    principal: SkillPrincipal,
    items: list[dict],
    *,
    renamed: frozenset[str] = frozenset(),
    others: list[dict] | None = None,
) -> None:
    """Set each item's destination, head identity, status and name blockers.

    Only items without a parse blocker claim a name; the others carry a fallback
    name taken from their folder and are ``invalid``. Of several bundles with one
    name the first, in the order of (upload_source, root), keeps it, so a rename of a
    later bundle never depends on its siblings. A renamed bundle claims after every
    bundle that was not renamed, so it can never take a name from a sibling.
    ``others`` are unpublished bundles outside ``items`` that still hold their names.
    """
    for item in items:
        item["blockers"] = _hard_blockers(item)
    candidates = [item for item in items if not item["blockers"]]
    candidate_ids = {id(item) for item in candidates}
    siblings = [row for row in others or [] if not _hard_blockers(row)]
    names = {row["name"] for row in candidates + siblings}
    skills = {
        skill.name: skill
        for skill in resources_for_scope(scope=principal.scope, kind="skill").filter(
            name__in=names
        )
    }
    context_names = set(
        resources_for_scope(scope=principal.scope, kind="agent_context")
        .filter(name__in=names)
        .values_list("name", flat=True)
    )
    held: set[str] = set()
    duplicates: set[int] = set()
    claimants = sorted(
        [row for row in candidates + siblings if row["name"] not in context_names],
        key=lambda row: (row["key"] in renamed, row["upload_source"], row["root"]),
    )
    for row in claimants:
        if row["name"] in held:
            duplicates.add(id(row))
        else:
            held.add(row["name"])
    for item in items:
        valid = id(item) in candidate_ids
        skill = skills.get(item["name"]) if valid else None
        item.update(head_identity(skill))
        item.update(
            destination_id=str(skill.pk) if skill else None,
            destination_name=skill.name if skill else None,
        )
        if valid and item["name"] in context_names:
            item["blockers"].append(
                {"path": "SKILL.md", "reason": "name_taken_by_context"}
            )
        elif valid and id(item) in duplicates:
            item["blockers"].append({"path": "SKILL.md", "reason": "name_duplicate"})
        if not valid:
            item["status"] = "invalid"
        elif skill is None:
            item["status"] = "new"
        elif item["expected_head_digest"] == item["digest"]:
            item["status"] = "unchanged"
        else:
            item["status"] = "changed"


def _root_plan_id(plan: HubSkillIntakePlan) -> str:
    """The preview a plan was revised from, however many revisions ago."""
    rows = plan.inventory.get("items") or []
    return next(
        (row["root_plan_id"] for row in rows if row.get("root_plan_id")), str(plan.pk)
    )


def _family_receipts(
    principal: SkillPrincipal, plan: HubSkillIntakePlan
) -> QuerySet[HubSkillIntakeReceipt]:
    """Receipts on the plan, the preview it came from and every revision of it.

    A package is reviewed once per upload; whichever plan of that upload publishes it
    first is the only one that may.
    """
    root = _root_plan_id(plan)
    family = HubSkillIntakePlan.objects.filter(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        kind=KIND,
    ).filter(Q(pk=root) | Q(inventory__items__contains=[{"root_plan_id": root}]))
    return HubSkillIntakeReceipt.objects.filter(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        plan__in=family,
    )


def _already_imported() -> SkillsHubError:
    return SkillsHubError(
        "item_already_imported",
        "This package was already published from this review.",
        status=409,
    )


@transaction.atomic
def preview_upload_plan(
    *, principal: SkillPrincipal, uploads: list[tuple[str, bytes]]
) -> HubSkillIntakePlan:
    """Retain the exact parsed bundles with the destination each would publish to."""
    lock_intake_workspace(principal)
    # Slice so the plan works with either shape of the shared parser result.
    items, rejected, skipped = import_plans._upload_items(uploads)[:3]
    for item in items:
        _describe(item)
    _classify(principal, items)
    return retained_plan(
        principal=principal,
        kind=KIND,
        items=items,
        rejected=rejected,
        skipped=skipped,
        upload_digest=canonical_digest(
            [[path, hashlib.sha256(raw).hexdigest()] for path, raw in uploads]
        ),
    )


def _stale_destination() -> SkillsHubError:
    return SkillsHubError(
        "stale_base",
        "The destination changed after preview. Review a new plan.",
        status=409,
    )


@transaction.atomic
def publish_upload_item(
    *,
    principal: SkillPrincipal,
    plan_id: UUID,
    item_key: str,
    expected_fingerprint: str,
    expected_head_version: int | None,
    expected_head_digest: str | None,
    expected_digest: str,
    acknowledge_warnings: bool,
    labels: list[str],
    idempotency_key: UUID,
    expected_release_revision: int | None = None,
) -> dict:
    """Publish one retained item exactly as reviewed, or refuse with a stable code."""
    lock_intake_workspace(principal)
    request: dict = {
        "plan_id": str(plan_id),
        "item_key": item_key,
        "expected_fingerprint": expected_fingerprint,
        "expected_head_version": expected_head_version,
        "expected_head_digest": expected_head_digest,
        "expected_digest": expected_digest,
        "acknowledge_warnings": acknowledge_warnings,
        "labels": list(labels),
        "expected_release_revision": expected_release_revision,
    }
    # A recorded operation settles before any mutable read, so a lost response
    # replays even after the retained payload has expired.
    replay = operation_replay(
        principal=principal,
        operation=OPERATION,
        idempotency_key=idempotency_key,
        request=request,
    )
    if replay is not None:
        get_resource(
            principal=principal, resource_id=UUID(replay["resource_id"]), kind="skill"
        )
        return replay
    plan, item = checked_plan_item(
        principal=principal,
        plan_id=plan_id,
        expected_fingerprint=expected_fingerprint,
        item_key=item_key,
        kind=KIND,
    )
    if any(
        request[key] != item[key]
        for key in ("expected_head_version", "expected_head_digest")
    ):
        raise SkillsHubError(
            "stale_base",
            "Publish to the exact destination head reviewed in this plan.",
            status=409,
        )
    if expected_digest != item["digest"]:
        raise SkillsHubError(
            "candidate_changed",
            "This package differs from the one reviewed.",
            status=409,
        )
    prior = HubSkillIntakeReceipt.objects.filter(plan=plan, item_key=item_key).first()
    if prior:
        # The head moved when this package was published; never compare it again.
        if prior.operation.request_digest != canonical_digest(request):
            raise SkillsHubError(
                "idempotency_conflict",
                "This package was already published with different choices.",
                status=409,
            )
        get_resource(
            principal=principal, resource_id=prior.destination_id, kind="skill"
        )
        recorded: dict = copy.deepcopy(prior.result)
        return recorded
    # Another plan of the same upload (its preview, a revision of it or a sibling
    # revision) already published this package.
    if _family_receipts(principal, plan).filter(item_key=item_key).exists():
        raise _already_imported()
    created = item["destination_id"] is None
    skill: HubSkill
    if created:
        skill = _create_import_identity(principal, item, [])
    else:
        try:
            skill = get_resource(
                principal=principal,
                resource_id=UUID(item["destination_id"]),
                kind="skill",
                lock=True,
            )
        except SkillsHubError as exc:
            if exc.status != 404:
                raise
            raise _stale_destination() from exc
        require_plan_head(skill, item)
    checks, frontmatter = _checked(
        item["files"],
        name=skill.name,
        acknowledge_warnings=acknowledge_warnings,
        agent=principal.agent,
    )
    # Read under the skill lock, before anything is written: these labels already
    # point at the head, so an unchanged publication leaves them where they are.
    at_head = set(
        skill.labels.filter(
            name__in=labels, version__number=skill.latest_version_number
        ).values_list("name", flat=True)
    )
    published = _publish_checked(
        skill=skill,
        actor=intake_actor(principal),
        files=item["files"],
        note="",
        base_version=item["expected_head_version"],
        labels=labels,
        checks=checks,
        frontmatter=frontmatter,
        source={
            "type": "import",
            "filename": item["filename"],
            "root": item["root"],
            "plan_id": str(plan.pk),
            "operation": "reviewed_upload",
        },
        force=False,
        expected_digest=item["digest"],
        expected_release_revision=(
            MISSING if expected_release_revision is None else expected_release_revision
        ),
    )
    version = published.version
    result = {
        "item_key": item_key,
        "status": (
            "unchanged" if published.unchanged else "created" if created else "updated"
        ),
        "resource_id": str(skill.pk),
        "name": skill.name,
        "version": version.number,
        "version_id": str(version.pk),
        "digest": version.digest,
        "labels_moved": [
            name
            for name in dict.fromkeys(labels)
            if not (published.unchanged and name in at_head)
        ],
    }
    operation = complete_operation(
        principal=principal,
        operation=OPERATION,
        idempotency_key=idempotency_key,
        request=request,
        response=result,
        resource_id=skill.pk,
    )
    HubSkillIntakeReceipt.objects.create(
        organization_id=principal.scope.organization_id,
        workspace_id=principal.scope.workspace_id,
        plan=plan,
        item_key=item_key,
        operation=operation,
        destination=skill,
        result=result,
    )
    return result


def _valid_new_name(name: object) -> str:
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
    return name


def _rename_skill_md(text: str, new_name: str) -> str:
    """Rewrite only the frontmatter name, or refuse. Any doubt is a refusal.

    Supported: a block-style mapping whose `name` is a plain or quoted single-line
    value (with an optional comment), or whose `name` key is missing. Line endings
    and every other byte are kept. The result is parsed again and must equal the
    original with only the name replaced.
    """
    unsupported = SkillsHubError(
        "rename_unsupported",
        "This SKILL.md can't be renamed here. Edit the file and choose it again.",
        status=422,
    )
    frontmatter, body, _ = parse_frontmatter(text)
    if frontmatter is None:
        raise unsupported
    lines = text.splitlines(keepends=True)
    end = next(
        index for index in range(1, len(lines)) if lines[index].rstrip("\r\n") == "---"
    )
    block = yaml.compose("".join(lines[1:end]), Loader=yaml.SafeLoader)
    if not isinstance(block, yaml.MappingNode) or block.flow_style:
        raise unsupported
    position = next(
        (
            index
            for index in range(1, end)
            if re.match(r"name[ \t]*:(?:[ \t]|\r|\n|$)", lines[index])
        ),
        None,
    )
    attempts: list[list[str]] = []
    if position is None:
        if "name" in frontmatter:
            raise unsupported
        eol = lines[0][len(lines[0].rstrip("\r\n")) :] or "\n"
        for value in (new_name, f'"{new_name}"'):
            attempts.append([*lines[:1], f"name: {value}{eol}", *lines[1:]])
    else:
        line = lines[position]
        eol = line[len(line.rstrip("\r\n")) :]
        name_line = line[: len(line) - len(eol)]
        if len(name_line) > MAX_NAME_LINE:
            raise unsupported
        match = _NAME_LINE.match(name_line)
        follower = lines[position + 1] if position + 1 < end else ""
        if match is None or (follower.strip() and follower[:1] in " \t"):
            raise unsupported
        head = match.group("head")
        if not head.endswith((" ", "\t")):
            head += " "
        quote = match.group("value")[:1]
        values = (
            [f"{quote}{new_name}{quote}"]
            if quote in {'"', "'"}
            else [new_name, f'"{new_name}"']
        )
        for value in values:
            changed = head + value + match.group("tail") + eol
            attempts.append([*lines[:position], changed, *lines[position + 1 :]])
    expected = {key: value for key, value in frontmatter.items() if key != "name"}
    for candidate in attempts:
        rewritten = "".join(candidate)
        parsed, parsed_body, _ = parse_frontmatter(rewritten)
        if (
            parsed is not None
            and parsed.get("name") == new_name
            and {key: value for key, value in parsed.items() if key != "name"}
            == expected
            and parsed_body == body
        ):
            return rewritten
    raise unsupported


def _written_name(files: list[FileInput]) -> object:
    """The name value written in SKILL.md, or None when there is none to read."""
    text = next((file["content"] for file in files if file["path"] == "SKILL.md"), "")
    frontmatter, _, _ = parse_frontmatter(text)
    return (frontmatter or {}).get("name")


def _renamed_files(files: list[FileInput], new_name: str) -> list[FileInput]:
    if not any(file["path"] == "SKILL.md" for file in files):
        raise SkillsHubError(
            "rename_unsupported",
            "This package has no SKILL.md to rename.",
            status=422,
        )
    return [
        {
            "path": file["path"],
            "content": (
                _rename_skill_md(file["content"], new_name)
                if file["path"] == "SKILL.md"
                else file["content"]
            ),
        }
        for file in files
    ]


@transaction.atomic
def revise_upload_plan(
    *,
    principal: SkillPrincipal,
    plan_id: UUID,
    expected_fingerprint: str,
    items: list[dict],
) -> HubSkillIntakePlan:
    """One child plan from the retained parent bytes; the parent is never changed.

    Every listed item gets its destination, head, status and blockers recomputed. A
    listed name rewrites only the SKILL.md name. No upload is read again.
    """
    lock_intake_workspace(principal)
    parent = get_import_plan(principal=principal, plan_id=plan_id, kind=KIND)
    current = canonical_digest(
        {
            "kind": parent.kind,
            "payload": parent.payload,
            "inventory": parent.inventory,
        }
    )
    if expected_fingerprint != parent.fingerprint or parent.fingerprint != current:
        raise SkillsHubError(
            "candidate_changed",
            "Review the retained input before changing it.",
            status=409,
        )
    assert parent.payload is not None
    retained = {row["key"]: row for row in parent.payload["items"]}
    keys = [row["item_key"] for row in items]
    if not 1 <= len(keys) <= MAX_IMPORT_SKILLS or len(set(keys)) != len(keys):
        raise SkillsHubError(
            "import_invalid",
            f"List each package once, from 1 to {MAX_IMPORT_SKILLS}.",
            status=400,
        )
    if any(key not in retained for key in keys):
        raise SkillsHubError("resource_not_found", "Package not found.", status=404)
    imported = set(
        _family_receipts(principal, parent).values_list("item_key", flat=True)
    )
    if imported.intersection(keys):
        raise _already_imported()
    root_plan_id = _root_plan_id(parent)
    for row in items:
        if row.get("name") is not None:
            _valid_new_name(row["name"])
    revised: list[dict] = []
    renamed: set[str] = set()
    for row in items:
        item = copy.deepcopy(retained[row["item_key"]])
        new_name = row.get("name")
        # Compare with the name written in SKILL.md, not the folder fallback that an
        # item without a usable name carries, so a rename never silently does nothing.
        if new_name is not None and new_name != _written_name(item["files"]):
            previous = item.get("rename")
            item["rename"] = {
                "from": previous["from"] if previous else item["name"],
                "to": new_name,
            }
            item["files"] = _renamed_files(item["files"], new_name)
            item["name"] = new_name
            item["checks"] = run_checks(item["files"])
            item["blockers"] = [
                blocker
                for blocker in item["blockers"]
                if blocker["reason"] != "checks_failed"
            ]
            if item["checks"]["summary"]["errors"]:
                item["blockers"].append(
                    {"path": item["root"], "reason": "checks_failed"}
                )
            renamed.add(item["key"])
        item["parent_plan_id"] = str(parent.pk)
        item["root_plan_id"] = root_plan_id
        _describe(item)
        revised.append(item)
    others = [
        copy.deepcopy(row)
        for key, row in retained.items()
        if key not in keys and key not in imported
    ]
    _classify(principal, revised, renamed=frozenset(renamed), others=others)
    return retained_plan(
        principal=principal,
        kind=KIND,
        items=revised,
        rejected=[],
        skipped=[],
        upload_digest=canonical_digest(
            {
                "parent": parent.fingerprint,
                "items": [
                    {"item_key": row["item_key"], "name": row.get("name")}
                    for row in items
                ],
            }
        ),
    )
