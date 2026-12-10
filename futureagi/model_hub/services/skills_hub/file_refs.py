"""Publish by content hash: expand {path, sha256} items to bytes the skill holds.

A push item is either {path, content} or {path, sha256}. A reference resolves
only through the stored files of published versions of the one live skill that
SKILL.md's name addresses in the request's workspace, and only through versions
that may still be distributed. Everything after expansion (checks, the candidate
digest, the dry run, the head compare-and-swap and persistence) sees plain
{path, content} items, so no caller-supplied hash can reach manifest_digest.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NoReturn, TypeGuard, cast
from uuid import UUID

from django.conf import settings

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillBlob,
    HubSkillFile,
    HubSkillVersion,
)
from model_hub.selectors.skills_hub import skills_for_request_scope
from model_hub.services.skills_hub import checks as skill_checks
from model_hub.services.skills_hub.checks import (
    parse_frontmatter,
    run_checks,
    text_is_valid,
)
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.limits import MAX_NAME, NAME_RE
from model_hub.services.skills_hub.packages import file_sha256
from model_hub.services.skills_hub.types import FileInput, FileRef

logger = logging.getLogger(__name__)

SKILL_MD = "SKILL.md"
# Bare lowercase hex, as manifests return it; not the "sha256:" manifest digest.
_SHA256 = re.compile(r"[0-9a-f]{64}")
# Stands in for a referenced file's bytes while only the file count is checked.
_PLACEHOLDER = "-"


@dataclass(frozen=True)
class FileRefSources:
    """The skill and the versions whose stored files supplied referenced bytes."""

    skill_id: UUID
    version_ids: frozenset[UUID]


@dataclass(frozen=True)
class _Source:
    """Where one hash is held: an eligible version's file row, before its bytes."""

    version_id: UUID
    blob_id: UUID
    size_bytes: int


def file_refs_enabled() -> bool:
    return bool(getattr(settings, "SKILLS_FILE_REFS_ENABLED", False))


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def check_item_shape(item: Mapping[str, object]) -> None:
    """Refuse a push item that is not exactly {path, content} or {path, sha256}.

    A hash item is refused first while references are not enabled, so a
    deployment that keeps them off never accepts the new shape.
    """
    has_content, has_hash = "content" in item, "sha256" in item
    if has_hash and not file_refs_enabled():
        raise SkillsHubError(
            "file_refs_disabled",
            "Sending files by hash is not enabled. Send the file content.",
            status=400,
        )
    if has_content == has_hash:
        raise SkillsHubError(
            "invalid_file_input",
            "Send each file with either content or sha256, not both.",
            status=400,
        )
    if not has_hash:
        return
    if not is_sha256(item["sha256"]):
        raise SkillsHubError(
            "invalid_file_input",
            "Use the 64-character lowercase hex SHA-256 of the file content.",
            status=400,
        )
    if item.get("path") == SKILL_MD:
        raise SkillsHubError(
            "skill_md_inline_required",
            "Send SKILL.md as content; the skill name and metadata come from it.",
            status=400,
        )


def _is_ref(file: FileInput | FileRef) -> TypeGuard[FileRef]:
    return "sha256" in file


def _unresolved(missing: list[dict[str, str]]) -> SkillsHubError:
    # One shape for every cause, so the response is no probe for what exists.
    return SkillsHubError(
        "file_refs_unresolved",
        "Some files are not held by this skill. Send them with their content.",
        status=422,
        detail={"missing": missing},
    )


def stale_file_refs() -> SkillsHubError:
    return SkillsHubError(
        "stale_file_refs",
        "The files you referenced changed while publishing. Retry the publish.",
        status=409,
    )


def _skill_md_name(files: Sequence[FileInput | FileRef]) -> str | None:
    """The valid skill name in an inline, readable SKILL.md; None otherwise."""
    for file in files:
        content = file.get("content")
        if file.get("path") != SKILL_MD or not isinstance(content, str):
            continue
        if not text_is_valid(content):
            return None
        frontmatter, _, _ = parse_frontmatter(content)
        name = frontmatter.get("name") if frontmatter else None
        if (
            isinstance(name, str)
            and len(name) <= MAX_NAME
            and re.fullmatch(NAME_RE, name)
        ):
            return name
        return None
    return None


def _refuse_unreadable_skill_md(
    files: Sequence[FileInput | FileRef], missing: list[dict[str, str]]
) -> NoReturn:
    """No skill can be addressed: report what the ordinary checks report.

    The checks run over the inline items only. A SKILL.md that is absent,
    not text, has no valid frontmatter or has no valid name is always an error
    there, so this raises the same checks_failed a content push would.
    """
    inline = [cast(FileInput, file) for file in files if "content" in file]
    checks = run_checks(inline)
    if checks["summary"]["errors"]:
        raise SkillsHubError(
            "checks_failed",
            "Fix the errors before publishing.",
            status=422,
            detail=checks,
        )
    raise _unresolved(missing)


def _is_eligible(version: HubSkillVersion) -> bool:
    """Whether a version of a scope-checked skill may still be distributed."""
    from model_hub.services.skills_hub.v12.resolution_leases import (
        require_distribution_eligibility,
    )

    try:
        require_distribution_eligibility(version)
    except SkillsHubError:
        return False
    return True


def _locate(skill: HubSkill, hashes: list[str]) -> dict[str, _Source]:
    """Map each hash an eligible version of this skill holds to where it is held.

    Only HubSkillFile rows of this skill's own versions are read, never the
    organization-wide blob table, which has no workspace or skill boundary. No
    file text is read here. Versions are checked newest first and only until one
    holds the hash, so an unchanged file costs the eligibility check of the head
    alone.
    """
    rows = (
        HubSkillFile.objects.filter(
            version__skill_id=skill.pk,
            sha256__in=hashes,
            blob__organization_id=skill.organization_id,
        )
        .order_by("-version__number")
        .values_list("sha256", "version_id", "blob_id", "size_bytes")
    )
    candidates: dict[str, list[_Source]] = {}
    for sha256, version_id, blob_id, size_bytes in rows:
        candidates.setdefault(sha256, []).append(
            _Source(version_id=version_id, blob_id=blob_id, size_bytes=size_bytes)
        )
    # Through the skill, so each version already carries its tenant-scoped skill.
    ids = {source.version_id for sources in candidates.values() for source in sources}
    candidate_versions = {v.pk: v for v in skill.versions.filter(pk__in=ids)}
    verdicts: dict[UUID, bool] = {}
    chosen: dict[str, _Source] = {}
    for sha256, sources in candidates.items():
        for source in sources:
            if source.version_id not in verdicts:
                verdicts[source.version_id] = _is_eligible(
                    candidate_versions[source.version_id]
                )
            if verdicts[source.version_id]:
                chosen[sha256] = source
                break
    return chosen


def _load(skill: HubSkill, sources: Mapping[str, _Source]) -> dict[str, str]:
    """Read the bytes of the located hashes; a row that disagrees with them is absent.

    HubSkillFile.sha256 and size_bytes are denormalised copies; the stored bytes
    are the authority. A disagreement is corrupt data: the caller sees the same
    unresolved answer as for an unknown hash, and the operator gets a log line
    naming the skill and version only.
    """
    contents = dict(
        HubSkillBlob.objects.filter(
            pk__in={source.blob_id for source in sources.values()},
            organization_id=skill.organization_id,
        ).values_list("pk", "content")
    )
    found: dict[str, str] = {}
    for sha256, source in sources.items():
        content = contents.get(source.blob_id)
        if content is None:
            continue
        if (
            file_sha256(content) == sha256
            and len(content.encode("utf-8")) == source.size_bytes
        ):
            found[sha256] = content
        else:
            logger.warning(
                "skill_file_ref_corrupt skill_id=%s version_id=%s",
                skill.pk,
                source.version_id,
            )
    return found


def _stand_in(file: FileInput | FileRef) -> FileInput:
    """An inline item as sent; a reference as its path with a short placeholder."""
    content = file.get("content")
    return {
        "path": file["path"],
        "content": content if isinstance(content, str) else _PLACEHOLDER,
    }


def _refuse_over_limit(items: list[FileInput]) -> NoReturn:
    """Refuse a push that is over a size limit with the checks a content push gets.

    The items are the bounded list the limit was found on. run_checks reports
    too_many_files and bundle_too_large as errors, so this is the checks_failed a
    content push of the same size returns. It always raises: the bounded list is
    never returned, so nothing short of the whole push can be stored.
    """
    raise SkillsHubError(
        "checks_failed",
        "Fix the errors before publishing.",
        status=422,
        detail=run_checks(items),
    )


def expand_file_refs(
    organization: Organization,
    workspace: Workspace,
    files: Sequence[FileInput | FileRef],
) -> tuple[list[FileInput], FileRefSources | None]:
    """Replace every {path, sha256} item by {path, content}, or refuse the push.

    With no hash item this is a no-op: the same list comes back and nothing is
    read, so a content push keeps its exact errors. Otherwise the second value
    names the skill and source versions, for recheck_file_refs under the lock.
    An unknown hash, one held only by another skill, workspace or organization,
    and one held only by an ineligible (for example quarantined) version are all
    refused alike, listing every unresolved item in input order.

    The size limits are applied before the work they bound. A push of more files
    than MAX_FILES is refused before any lookup. Referenced bytes are counted in
    input order from the stored file sizes, and only the blobs up to the item
    that passes MAX_VERSION_BYTES are read. Either way the refusal is the
    checks_failed a content push of that size gets, so a request does no more
    work than the bytes it could hold in a content push.
    """
    if not any("sha256" in file for file in files):
        return cast("list[FileInput]", files), None
    refs = [file for file in files if _is_ref(file)]
    for ref in refs:
        check_item_shape(ref)
    if len(files) > skill_checks.MAX_FILES:
        _refuse_over_limit([_stand_in(file) for file in files])
    missing_all = [{"path": ref["path"], "sha256": ref["sha256"]} for ref in refs]
    name = _skill_md_name(files)
    if name is None:
        _refuse_unreadable_skill_md(files, missing_all)
    skill = skills_for_request_scope(organization, workspace).filter(name=name).first()
    if skill is None:
        # No skill under the name resolves nothing, so every item is missing.
        raise _unresolved(missing_all)
    located = _locate(skill, list(dict.fromkeys(ref["sha256"] for ref in refs)))
    # Count each located reference's bytes, repeats included, and stop at the item
    # that passes the limit: later references are neither read nor expanded.
    wanted: dict[str, _Source] = {}
    counted = 0
    total = 0
    over_limit = False
    for ref in refs:
        counted += 1
        source = located.get(ref["sha256"])
        if source is None:
            continue
        wanted[ref["sha256"]] = source
        total += source.size_bytes
        if total > skill_checks.MAX_VERSION_BYTES:
            over_limit = True
            break
    contents = _load(skill, wanted)
    # Every unresolved item in input order, whether it was not found or its stored
    # bytes were refused. A reference past the limit is not read, so not listed.
    missing = [
        item
        for item in missing_all
        if item["sha256"] not in located
        or (item["sha256"] in wanted and item["sha256"] not in contents)
    ]
    if missing:
        raise _unresolved(missing)
    expanded: list[FileInput] = []
    expanded_refs = 0
    for file in files:
        if _is_ref(file):
            if expanded_refs < counted:
                expanded_refs += 1
                expanded.append(
                    {"path": file["path"], "content": contents[file["sha256"]]}
                )
        else:
            expanded.append(cast(FileInput, file))
    if over_limit:
        # The list is bounded, so it is never returned: it only carries the refusal.
        _refuse_over_limit(expanded)
    return expanded, FileRefSources(
        skill_id=skill.pk,
        version_ids=frozenset(located[ref["sha256"]].version_id for ref in refs),
    )


def recheck_file_refs(skill: HubSkill | None, sources: FileRefSources) -> None:
    """Under the skill lock, confirm the refs still resolve against this skill.

    The expansion read without a lock. An archive that replaced the name, or a
    quarantine of a source version, committed since then is refused with
    stale_file_refs before anything is written.
    """
    if skill is None or skill.pk != sources.skill_id:
        raise stale_file_refs()
    sources_now = list(skill.versions.filter(pk__in=sources.version_ids))
    if len(sources_now) != len(sources.version_ids) or not all(
        _is_eligible(version) for version in sources_now
    ):
        raise stale_file_refs()
