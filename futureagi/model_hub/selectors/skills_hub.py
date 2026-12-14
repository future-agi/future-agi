"""Explicit tenant boundaries for every Skills lookup."""

from __future__ import annotations

import re
from datetime import timedelta
from uuid import UUID

from django.db.models import (
    Count,
    Exists,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Sum,
    TextField,
    Value,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Coalesce
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import (
    HubSkill,
    HubSkillDraft,
    HubSkillUsageDaily,
    HubSkillVersion,
)
from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.errors import SkillsHubError

# Bounded search token: frontmatter.<key>:<value>, separated by whitespace.
_FRONTMATTER_TERM = re.compile(
    rf"(?<!\S)frontmatter\.([A-Za-z0-9_.-]{{1,{limits.MAX_FRONTMATTER_KEY}}})"
    rf":(\S{{1,{limits.MAX_FRONTMATTER_VALUE}}})(?!\S)"
)


def skills_for_request_scope(
    organization: Organization | None, workspace: Workspace | None
) -> QuerySet[HubSkill]:
    """Return live skills in the authenticated, explicitly resolved tenant."""
    if organization is None or workspace is None:
        raise SkillsHubError(
            "workspace_required", "Select a workspace to use Skills.", status=403
        )
    return HubSkill.no_workspace_objects.filter(
        organization_id=organization.pk,
        workspace_id=workspace.pk,
        workspace__organization_id=organization.pk,
        kind=HubSkill.Kind.SKILL,
    )


def get_skill_for_scope(
    organization: Organization | None, workspace: Workspace | None, skill_id: UUID
) -> HubSkill:
    """Fetch an identity without revealing objects in another tenant."""
    try:
        return (
            skills_for_request_scope(organization, workspace)
            .select_related("created_by", "updated_by")
            .get(pk=skill_id)
        )
    except HubSkill.DoesNotExist as exc:
        raise SkillsHubError("skill_not_found", "Skill not found.", status=404) from exc


def scoped_skill(skill: HubSkill, *, lock: bool = False) -> HubSkill:
    """Recheck a caller's tenant-scoped object; optionally serialize its writes."""
    queryset = HubSkill.no_workspace_objects.filter(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
        workspace__organization_id=skill.organization_id,
        kind=HubSkill.Kind.SKILL,
    )
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    try:
        return queryset.get(pk=skill.pk)
    except HubSkill.DoesNotExist as exc:
        raise SkillsHubError("skill_not_found", "Skill not found.", status=404) from exc


def version_for_skill(skill: HubSkill, number: int) -> HubSkillVersion:
    """Reach a version only through the supplied live, tenant-scoped skill."""
    skill = scoped_skill(skill)
    try:
        return skill.versions.get(number=number)
    except HubSkillVersion.DoesNotExist as exc:
        raise SkillsHubError(
            "version_not_found", "Version not found.", status=404
        ) from exc


def _frontmatter_q(key: str, op: str, value: str) -> Q:
    """Match the latest version's frontmatter through one correlated EXISTS."""
    *parents, last = key.split(".")
    # Build transforms, never lookup strings: a key may itself contain "__".
    parent: str | KeyTransform = "frontmatter"
    for part in parents:
        parent = KeyTransform(part, parent)
    latest = HubSkillVersion.objects.filter(
        skill_id=OuterRef("pk"), number=OuterRef("latest_version_number")
    )
    if op.removeprefix("not_") in {"equals", "contains"}:
        # ->> / #>> yield SQL NULL for a JSON null; a present key compares by
        # its JSON text "null" instead, while an absent key never matches.
        present = latest.alias(fm_json=KeyTransform(last, parent)).filter(
            fm_json__isnull=False
        )
        present = present.alias(
            fm=Coalesce(
                KeyTextTransform(last, parent),
                Value("null"),
                output_field=TextField(),
            )
        )
        if op.removeprefix("not_") == "equals":
            matched = Exists(present.filter(fm=value))
        else:
            matched = Exists(present.filter(fm__icontains=value))
    elif op in {"is_set", "is_not_set"}:
        # A present key whose YAML value is null still counts as set.
        matched = Exists(
            latest.alias(fm=KeyTransform(last, parent)).filter(fm__isnull=False)
        )
    else:
        raise SkillsHubError(
            "invalid_selector", "Choose a valid frontmatter match.", status=400
        )
    if op.startswith("not_") or op == "is_not_set":
        # Skills without a published version never match a frontmatter filter.
        return Q(latest_version_number__gt=0) & Q(~matched)
    return Q(matched)


def _split_frontmatter_terms(search: str) -> tuple[str, list[tuple[str, str]]]:
    """Move valid frontmatter.<key>:<value> tokens out of the text search."""
    terms: list[tuple[str, str]] = []

    def take(match: re.Match[str]) -> str:
        if not re.fullmatch(limits.FRONTMATTER_KEY_RE, match.group(1)):
            return match.group(0)
        terms.append((match.group(1), match.group(2)))
        return " "

    remaining = _FRONTMATTER_TERM.sub(take, search)
    if not terms:
        return search, terms
    if len(terms) > limits.MAX_FRONTMATTER_TERMS:
        raise SkillsHubError(
            "invalid_selector",
            f"Use up to {limits.MAX_FRONTMATTER_TERMS} frontmatter terms.",
            status=400,
        )
    return " ".join(remaining.split()), terms


def list_skills(
    organization: Organization | None,
    workspace: Workspace | None,
    *,
    search: str = "",
    tag: str = "",
    label: str = "",
    sort: str = "updated",
    order: str = "desc",
    frontmatter_key: str = "",
    frontmatter_op: str = "equals",
    frontmatter_value: str = "",
) -> QuerySet[HubSkill]:
    """Filter the library; pagination stays at the API boundary."""
    queryset = skills_for_request_scope(organization, workspace)
    if frontmatter_key:
        queryset = queryset.filter(
            _frontmatter_q(frontmatter_key, frontmatter_op, frontmatter_value)
        )
    search, terms = _split_frontmatter_terms(search)
    for key, value in terms:
        queryset = queryset.filter(_frontmatter_q(key, "contains", value))
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search)
            | Q(description__icontains=search)
            | Q(tags__icontains=search)
        )
    if tag:
        queryset = queryset.filter(tags__contains=[tag])
    if label == "latest":
        queryset = queryset.filter(latest_version_number__gt=0)
    elif label:
        queryset = queryset.filter(labels__name=label)
    fields = {"updated": "updated_at", "name": "name", "created": "created_at"}
    if sort not in fields or order not in {"asc", "desc"}:
        raise SkillsHubError(
            "invalid_selector", "Choose a valid sort order.", status=400
        )
    ordering = ("-" if order == "desc" else "") + fields[sort]
    return (
        queryset.select_related("created_by", "updated_by")
        .prefetch_related(
            "labels__version",
            "labels__updated_by",
            Prefetch(
                "drafts",
                queryset=HubSkillDraft.objects.only("id", "skill_id", "user_id"),
            ),
        )
        .order_by(ordering, "id")
    )


def workspace_stats(
    organization: Organization | None, workspace: Workspace | None, user: User | None
) -> dict[str, int]:
    """Workspace-wide metrics, independent of library search and paging."""
    skills = skills_for_request_scope(organization, workspace)
    counts = skills.aggregate(
        total=Count("id", distinct=True),
        in_production=Count("id", filter=Q(labels__name="production"), distinct=True),
        my_drafts=Count(
            "drafts",
            filter=Q(drafts__user=user, drafts__discarded_at__isnull=True),
            distinct=True,
        ),
    )
    today = timezone.now().date()
    counts["fetches_7d"] = (
        HubSkillUsageDaily.objects.filter(
            skill__in=skills, day__gte=today - timedelta(days=6), day__lte=today
        ).aggregate(total=Sum("count"))["total"]
        or 0
    )
    return counts
