"""Explicit tenant boundaries for every Skills lookup."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID

from django.db.models import (
    Count,
    Exists,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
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
    HubSkillLabel,
    HubSkillUsageDaily,
    HubSkillVersion,
)
from model_hub.services.skills_hub import limits
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.principals import require_scope_access
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope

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
    if op in {
        "equals",
        "not_equals",
        "contains",
        "not_contains",
        "starts_with",
        "ends_with",
    }:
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
        elif op == "starts_with":
            matched = Exists(present.filter(fm__istartswith=value))
        elif op == "ends_with":
            matched = Exists(present.filter(fm__iendswith=value))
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


def _filter_values(value: str | Sequence[str]) -> list[str]:
    """One value or several, in order, without blanks or repeats."""
    values = [value] if isinstance(value, str) else value
    return list(dict.fromkeys(item for item in values if item))


def any_tag_q(tags: Sequence[str]) -> Q:
    """Match a skill or agent context that carries any of ``tags``."""
    matched = Q()
    for tag in tags:
        matched |= Q(tags__contains=[tag])
    return matched


def any_label_q(names: Sequence[str]) -> Q:
    """Match any of these label names through one correlated EXISTS.

    A join on labels would repeat a row holding two of the names, and the
    repeats would shift rows across pages and inflate the count.
    """
    labels = HubSkillLabel.objects.filter(skill_id=OuterRef("pk"), name__in=names)
    return Q(Exists(labels))


@dataclass
class LibraryEvidence:
    principal: SkillPrincipal
    hits: dict = field(default_factory=dict)
    # Skills left out of content search because their file text holds
    # credential-like content.
    content_withheld: int = 0
    # Skills left out of content search for any reason, including a header or
    # a .json file that does not parse. The API reports this total.
    content_skipped: int = 0


def list_skills(
    organization: Organization | None,
    workspace: Workspace | None,
    *,
    search: str = "",
    tag: str | Sequence[str] = "",
    label: str | Sequence[str] = "",
    sort: str = "updated",
    order: str = "desc",
    frontmatter_key: str = "",
    frontmatter_op: str = "equals",
    frontmatter_value: str = "",
    content_search: str = "",
    latest_test_failed: bool = False,
    no_runtime_load_days: int | None = None,
    regressed_after_last_label_move: bool = False,
    used_by_agent_id: UUID | None = None,
    evidence: LibraryEvidence | None = None,
) -> QuerySet[HubSkill]:
    """Filter the library; pagination stays at the API boundary.

    Several tags or labels match a skill with any of them; filters on different
    fields all apply.
    """
    tags, labels = _filter_values(tag), _filter_values(label)
    if regressed_after_last_label_move and len(labels) > 1:
        raise SkillsHubError(
            "invalid_selector",
            "Choose one label to check for regressions.",
            status=400,
        )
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
    if tags:
        queryset = queryset.filter(any_tag_q(tags))
    if labels:
        # The virtual latest label matches any published skill.
        named = [name for name in labels if name != "latest"]
        matched = any_label_q(named) if named else Q()
        if "latest" in labels:
            matched |= Q(latest_version_number__gt=0)
        queryset = queryset.filter(matched)
    runtime = no_runtime_load_days is not None or regressed_after_last_label_move
    if content_search or latest_test_failed or used_by_agent_id or runtime:
        if (
            evidence is None
            or evidence.principal is None
            or organization is None
            or workspace is None
            or workspace.organization_id != organization.pk
            or evidence.principal.scope != SkillScope(organization.pk, workspace.pk)
        ):
            raise SkillsHubError(
                "access_revoked", "A matching workspace is required.", status=403
            )
        principal = evidence.principal
        if latest_test_failed:
            from model_hub.models.skills_hub_v11 import HubSkillJob
            from model_hub.selectors.skills_hub_v11 import visible_test_runs_queryset

            latest_run = (
                visible_test_runs_queryset(principal)
                .filter(job__skill_id=OuterRef("pk"))
                .order_by("-job__created_at", "-job_id")
            )
            queryset = queryset.alias(
                latest_status=Subquery(latest_run.values("job__status")[:1])
            ).filter(latest_status=HubSkillJob.Status.FAILED)
        elif content_search or used_by_agent_id:
            require_scope_access(principal=principal, write=False)
        if used_by_agent_id:
            from simulate.services.agent_skills import skill_ids_for_current_agent

            queryset = queryset.filter(
                pk__in=skill_ids_for_current_agent(
                    organization_id=organization.pk,
                    workspace_id=workspace.pk,
                    agent_id=used_by_agent_id,
                )
            )
        if content_search:
            from model_hub.selectors.skills_library_content import (
                find_latest_content_hits,
            )

            try:
                phrase = limits.clean_content_query(content_search)
            except ValueError as exc:
                raise SkillsHubError("invalid_selector", str(exc), status=400) from exc
            queryset, withheld, skipped = find_latest_content_hits(
                queryset, principal.scope, phrase, evidence.hits
            )
            evidence.content_withheld = withheld
            evidence.content_skipped = skipped
        if runtime:
            from model_hub.services.skills_hub.runtime_api import library_evidence_ids

            candidates = queryset.filter(latest_version_number__gt=0).order_by()
            ids = library_evidence_ids(
                principal=principal,
                workspace=workspace,
                as_of=timezone.now(),
                candidate_ids=candidates.values_list("pk", flat=True),
                no_runtime_load_days=no_runtime_load_days,
                regressed=regressed_after_last_label_move,
                label=labels[0] if labels else "",
            )
            queryset = queryset.filter(pk__in=ids)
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
