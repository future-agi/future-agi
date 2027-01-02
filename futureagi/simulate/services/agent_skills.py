"""Library skill bindings on agent versions: validation, copying, resolution, and reverse lookups."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import UUID

from django.db.models import Case, IntegerField, Subquery, Value, When

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import HubSkill, HubSkillLabel, HubSkillVersion
from model_hub.services.skills_hub.limits import LABEL_RE, RESERVED_LABELS
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    AgentVersionSkill,
    HarnessAgentVersionRuntime,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.voice_binding import workspace_scope_q

CODE_SOURCE_KINDS = (
    HarnessAgentVersionRuntime.SourceKind.GITHUB,
    HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
)


def _latest_runtime(definition: AgentDefinition) -> HarnessAgentVersionRuntime | None:
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=definition.id,
            agent_version__deleted=False,
        )
        .defer("credential_blob", "diff")
        .order_by("-agent_version__version_number")
        .first()
    )


def supports_library_skills(
    definition: AgentDefinition,
    runtime: HarnessAgentVersionRuntime | None = None,
) -> bool:
    """Only code (GitHub) and upload (archive) agents can attach library skills."""
    rt = runtime if runtime is not None else _latest_runtime(definition)
    if rt is None:
        return False
    if rt.source_kind not in CODE_SOURCE_KINDS:
        return False
    source = rt.source or {}
    access = (rt.agent_payload or {}).get("source_access") or {}
    if source.get("kind") == "remote" or access.get("kind") == "remote":
        return False
    return True


def normalize_selector(selector: Mapping[str, Any]) -> dict[str, str]:
    """Validate and normalize a skill selector to either {label} or {version_id}."""
    if not isinstance(selector, Mapping):
        raise HostedHarnessError(
            "invalid_skill_selector",
            "Choose a skill label or pinned version.",
            status_code=400,
        )
    keys = {k for k, v in selector.items() if v not in (None, "")}
    if keys == {"label"}:
        label = str(selector["label"]).strip()
        if not re.fullmatch(LABEL_RE, label) or label in RESERVED_LABELS:
            raise HostedHarnessError(
                "invalid_skill_selector",
                "Use a lowercase label name other than latest.",
                status_code=400,
            )
        return {"label": label}
    if keys == {"version_id"}:
        try:
            version_uuid = UUID(str(selector["version_id"]))
        except (ValueError, TypeError) as exc:
            raise HostedHarnessError(
                "invalid_skill_selector",
                "Choose a valid skill version.",
                status_code=400,
            ) from exc
        return {"version_id": str(version_uuid)}
    raise HostedHarnessError(
        "invalid_skill_selector",
        "Selector must specify exactly one of label or version_id.",
        status_code=400,
    )


def canonical_bindings_digest(
    bindings: Mapping[UUID, Mapping[str, Any]],
) -> str:
    """Stable digest of an agent version's library skill bindings; empty string when none."""
    if not bindings:
        return ""
    items = [
        [str(skill_id), dict(sorted(selector.items()))]
        for skill_id, selector in sorted(
            bindings.items(), key=lambda entry: str(entry[0])
        )
    ]
    return canonical_digest(items)


def version_bindings_map(
    version: AgentVersion | None,
    *,
    exclude_deleted: bool = False,
) -> dict[UUID, dict[str, str]]:
    """Return {skill_id: selector} for an agent version.

    Pass exclude_deleted=True on copy-forward and rollback paths so archived
    (soft-deleted) skills are never resurrected onto a newly created version.
    """
    if version is None:
        return {}
    qs = AgentVersionSkill.objects.filter(agent_version_id=version.id)
    if exclude_deleted:
        qs = qs.filter(skill__deleted=False)
    return {row.skill_id: dict(row.selector or {}) for row in qs}


def write_version_skills(
    version: AgentVersion,
    bindings: Mapping[UUID, Mapping[str, str]],
) -> list[AgentVersionSkill]:
    """Persist the exact library skill bindings onto a newly created agent version."""
    if not bindings:
        return []
    rows = [
        AgentVersionSkill(
            agent_version=version,
            skill_id=skill_id,
            selector=dict(selector),
        )
        for skill_id, selector in sorted(
            bindings.items(), key=lambda entry: str(entry[0])
        )
    ]
    return list(AgentVersionSkill.objects.bulk_create(rows))


def copy_version_skills(
    source_version: AgentVersion | None,
    target_version: AgentVersion,
) -> list[AgentVersionSkill]:
    """Copy every library skill binding from source_version onto target_version."""
    if source_version is None or source_version.id == target_version.id:
        return []
    return write_version_skills(
        target_version, version_bindings_map(source_version, exclude_deleted=True)
    )


def plan_skills_change(
    definition: AgentDefinition,
    parent: AgentVersion,
    *,
    attach: Iterable[Mapping[str, Any]] = (),
    detach: Iterable[UUID] = (),
    workspace_id: UUID | None = None,
    lock_skills: bool = False,
) -> tuple[dict[UUID, dict[str, str]], bool, str]:
    """Validate attach/detach operations within the agent's workspace and return
    (next_bindings, changed, summary_text)."""
    if definition.workspace_id is None:
        raise HostedHarnessError(
            "workspace_required",
            "Assign this agent to a workspace before attaching skills.",
            status_code=400,
        )
    target_workspace_id = definition.workspace_id
    if workspace_id is not None and definition.workspace_id != workspace_id:
        raise HostedHarnessError(
            "skill_not_found",
            "Skill not found in this workspace.",
            status_code=404,
        )

    attach_list = list(attach)
    detach_ids = [UUID(str(sid)) for sid in detach]
    current = version_bindings_map(parent, exclude_deleted=True)
    next_bindings = dict(current)
    notes: list[str] = []

    if detach_ids:
        detached_names = {
            row.skill_id: row.skill.name
            for row in AgentVersionSkill.objects.filter(
                agent_version_id=parent.id, skill_id__in=detach_ids
            ).select_related("skill")
        }
        for skill_id in detach_ids:
            if skill_id in next_bindings:
                next_bindings.pop(skill_id)
                notes.append(f"detached {detached_names.get(skill_id, str(skill_id))}")

    if attach_list:
        requested_ids = sorted({UUID(str(item["skill_id"])) for item in attach_list})
        skills_qs = HubSkill.no_workspace_objects.filter(
            id__in=requested_ids,
            organization_id=definition.organization_id,
            workspace_id=target_workspace_id,
            workspace__organization_id=definition.organization_id,
            deleted=False,
            kind=HubSkill.Kind.SKILL,
        ).order_by("id")
        if lock_skills:
            skills_qs = skills_qs.select_for_update(of=("self",))
        skills_by_id = {skill.id: skill for skill in skills_qs}
        version_ids_to_check: list[UUID] = []
        parsed_items: list[tuple[HubSkill, dict[str, str]]] = []
        for item in attach_list:
            skill_id = UUID(str(item["skill_id"]))
            skill = skills_by_id.get(skill_id)
            if skill is None:
                raise HostedHarnessError(
                    "skill_not_found",
                    "Skill not found in this workspace.",
                    status_code=404,
                )
            selector = normalize_selector(item["selector"])
            if "version_id" in selector:
                version_ids_to_check.append(UUID(selector["version_id"]))
            parsed_items.append((skill, selector))

        valid_versions: dict[UUID, HubSkillVersion] = {}
        if version_ids_to_check:
            valid_versions = {
                ver.id: ver
                for ver in HubSkillVersion.objects.filter(
                    id__in=version_ids_to_check,
                    skill_id__in=list(skills_by_id.keys()),
                )
            }
        labels_by_key: dict[tuple[UUID, str], int] = {}
        label_skill_ids = [
            skill.id for skill, selector in parsed_items if "label" in selector
        ]
        if label_skill_ids:
            for label_row in HubSkillLabel.objects.filter(
                skill_id__in=label_skill_ids
            ).select_related("version"):
                labels_by_key[(label_row.skill_id, label_row.name)] = (
                    label_row.version.number
                )

        for skill, selector in parsed_items:
            if "version_id" in selector:
                vid = UUID(selector["version_id"])
                ver = valid_versions.get(vid)
                if ver is None or ver.skill_id != skill.id:
                    raise HostedHarnessError(
                        "skill_version_not_found",
                        f"Version not found for skill {skill.name}.",
                        status_code=404,
                    )
                display = f"Pinned · v{ver.number}"
            else:
                label_name = selector["label"]
                resolved_num = labels_by_key.get((skill.id, label_name))
                display = (
                    f"Follows {label_name} · v{resolved_num}"
                    if resolved_num is not None
                    else f"Follows {label_name}"
                )
            if next_bindings.get(skill.id) != selector:
                next_bindings[skill.id] = selector
                notes.append(f"attached {skill.name} ({display})")

    changed = next_bindings != current
    summary = ", ".join(notes) if notes else "Skills unchanged"
    return next_bindings, changed, summary


def _format_binding(
    binding: AgentVersionSkill,
    *,
    labels_map: Mapping[tuple[UUID, str], HubSkillLabel],
    versions_map: Mapping[UUID, HubSkillVersion],
) -> dict[str, Any]:
    selector = dict(binding.selector or {})
    if "label" in selector:
        label_name = str(selector["label"])
        label_row = labels_map.get((binding.skill_id, label_name))
        resolved_version_id = str(label_row.version_id) if label_row else None
        resolved_version_number = label_row.version.number if label_row else None
        display = (
            f"Follows {label_name} · v{resolved_version_number}"
            if resolved_version_number is not None
            else f"Follows {label_name}"
        )
        selector_kind = "label"
    else:
        raw_vid = selector.get("version_id")
        ver: HubSkillVersion | None = None
        if raw_vid:
            try:
                ver = versions_map.get(UUID(str(raw_vid)))
            except (ValueError, TypeError):
                ver = None
        if ver is not None and ver.skill_id != binding.skill_id:
            ver = None
        label_name = None
        resolved_version_id = str(ver.id) if ver else None
        resolved_version_number = ver.number if ver else None
        display = (
            f"Pinned · v{resolved_version_number}"
            if resolved_version_number is not None
            else "Pinned"
        )
        selector_kind = "version"

    return {
        "id": str(binding.id),
        "skill_id": str(binding.skill_id),
        "skill_name": binding.skill.name,
        "skill_description": binding.skill.description,
        "selector": selector,
        "selector_kind": selector_kind,
        "label": label_name,
        "resolved_version_id": resolved_version_id,
        "resolved_version_number": resolved_version_number,
        "display": display,
        "attached_at": binding.created_at,
    }


def resolve_version_skills(
    versions: Iterable[AgentVersion],
) -> dict[UUID, list[dict[str, Any]]]:
    """Batched selector resolving attached library skills for each version."""
    version_ids = [v.id for v in versions]
    if not version_ids:
        return {}
    bindings = list(
        AgentVersionSkill.objects.filter(agent_version_id__in=version_ids)
        .select_related("skill")
        .order_by("skill__name", "id")
    )
    if not bindings:
        return {vid: [] for vid in version_ids}

    skill_ids = {b.skill_id for b in bindings}
    pinned_version_ids: set[UUID] = set()
    for binding in bindings:
        raw_vid = (binding.selector or {}).get("version_id")
        if raw_vid:
            try:
                pinned_version_ids.add(UUID(str(raw_vid)))
            except (ValueError, TypeError):
                pass

    labels_map = {
        (row.skill_id, row.name): row
        for row in HubSkillLabel.objects.filter(skill_id__in=skill_ids).select_related(
            "version"
        )
    }
    versions_map = (
        {
            ver.id: ver
            for ver in HubSkillVersion.objects.filter(id__in=pinned_version_ids)
        }
        if pinned_version_ids
        else {}
    )

    by_version: dict[UUID, list[dict[str, Any]]] = {vid: [] for vid in version_ids}
    for binding in bindings:
        by_version.setdefault(binding.agent_version_id, []).append(
            _format_binding(binding, labels_map=labels_map, versions_map=versions_map)
        )
    return by_version


def _current_versions_for_scope(
    *, organization_id: UUID, workspace_id: UUID, agent_id: UUID | None = None
):
    """Select the current version of each live definition in scope.

    An agent's current version is its highest-numbered ACTIVE version, or its
    highest-numbered live version when no version is active yet.
    """
    workspace = Workspace.no_workspace_objects.filter(
        pk=workspace_id, organization_id=organization_id
    ).first()
    if workspace is None:
        return AgentVersion.no_workspace_objects.none()
    live_agents = (
        AgentDefinition.no_workspace_objects.filter(
            organization_id=organization_id,
            deleted=False,
        )
        .filter(workspace_scope_q(workspace, organization_id))
        .values_list("id", flat=True)
    )
    if agent_id is not None:
        live_agents = live_agents.filter(pk=agent_id)
    return (
        AgentVersion.no_workspace_objects.filter(
            agent_definition_id__in=Subquery(live_agents),
            organization_id=organization_id,
            deleted=False,
        )
        .filter(workspace_scope_q(workspace, organization_id))
        .annotate(
            _active_rank=Case(
                When(status=AgentVersion.StatusChoices.ACTIVE, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        )
        .order_by("agent_definition_id", "_active_rank", "-version_number")
        .distinct("agent_definition_id")
    )


def _current_version_ids_for_scope(
    *, organization_id: UUID, workspace_id: UUID
) -> dict[UUID, UUID]:
    versions = _current_versions_for_scope(
        organization_id=organization_id, workspace_id=workspace_id
    )
    return dict(versions.values_list("agent_definition_id", "id"))


def skill_ids_for_current_agent(
    *, organization_id: UUID, workspace_id: UUID, agent_id: UUID
):
    versions = _current_versions_for_scope(
        organization_id=organization_id, workspace_id=workspace_id, agent_id=agent_id
    )
    return AgentVersionSkill.objects.filter(
        agent_version_id__in=Subquery(versions.values("id")),
        skill__organization_id=organization_id,
        skill__workspace_id=workspace_id,
    ).values("skill_id")


def skills_used_by_counts(
    skill_ids: Iterable[UUID],
    *,
    organization_id: UUID,
    workspace_id: UUID,
) -> dict[UUID, int]:
    """Count distinct live agents in scope whose current version attaches each skill."""
    ids = list(skill_ids)
    if not ids:
        return {}
    current_versions = _current_version_ids_for_scope(
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    if not current_versions:
        return dict.fromkeys(ids, 0)
    rows = AgentVersionSkill.objects.filter(
        skill_id__in=ids,
        agent_version_id__in=list(current_versions.values()),
    ).values_list("skill_id", "agent_version__agent_definition_id")
    seen: dict[UUID, set[UUID]] = {sid: set() for sid in ids}
    for skill_id, agent_id in rows:
        seen.setdefault(skill_id, set()).add(agent_id)
    return {sid: len(seen.get(sid, ())) for sid in ids}


def agents_using_skill(skill: HubSkill) -> list[dict[str, Any]]:
    """List live agents in the skill's workspace whose current version attaches this skill."""
    from simulate.services.agent_overview import observe_project

    current_versions = _current_version_ids_for_scope(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
    )
    if not current_versions:
        return []
    bindings = list(
        AgentVersionSkill.objects.filter(
            skill_id=skill.pk,
            agent_version_id__in=list(current_versions.values()),
        )
        .select_related(
            "skill",
            "agent_version",
            "agent_version__agent_definition",
            "agent_version__agent_definition__production_project",
        )
        .order_by("agent_version__agent_definition__agent_name", "id")
    )
    if not bindings:
        return []

    labels_map = {
        (row.skill_id, row.name): row
        for row in HubSkillLabel.objects.filter(skill_id=skill.pk).select_related(
            "version"
        )
    }
    pinned_version_ids: set[UUID] = set()
    for binding in bindings:
        raw_vid = (binding.selector or {}).get("version_id")
        if raw_vid:
            try:
                pinned_version_ids.add(UUID(str(raw_vid)))
            except (ValueError, TypeError):
                pass
    versions_map = (
        {
            ver.id: ver
            for ver in HubSkillVersion.objects.filter(
                id__in=pinned_version_ids, skill_id=skill.pk
            )
        }
        if pinned_version_ids
        else {}
    )
    runtimes = {
        rt.agent_version_id: rt.source_kind
        for rt in HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id__in=[b.agent_version_id for b in bindings]
        ).only("agent_version_id", "source_kind")
    }
    agent_ids = {b.agent_version.agent_definition_id for b in bindings}
    managed_agent_ids = set(
        HarnessAgentVersionRuntime._base_manager.filter(
            agent_definition_id__in=agent_ids,
            agent_payload__definition_owner="environment",
        ).values_list("agent_definition_id", flat=True)
    )

    result: list[dict[str, Any]] = []
    for binding in bindings:
        formatted = _format_binding(
            binding, labels_map=labels_map, versions_map=versions_map
        )
        version = binding.agent_version
        agent = version.agent_definition
        result.append(
            {
                "agent_id": str(agent.id),
                "agent_name": agent.agent_name,
                "agent_version_id": str(version.id),
                "agent_version_number": version.version_number,
                "source": runtimes.get(version.id) or agent.provider,
                "managed_by_environment": agent.id in managed_agent_ids,
                "observe_project": observe_project(agent),
                "selector": formatted["selector"],
                "selector_kind": formatted["selector_kind"],
                "label": formatted["label"],
                "resolved_version_id": formatted["resolved_version_id"],
                "resolved_version_number": formatted["resolved_version_number"],
                "display": formatted["display"],
                "attached_at": formatted["attached_at"],
            }
        )
    return result


def blocking_agents_for_skill(skill: HubSkill) -> list[dict[str, str]]:
    """Live agents whose current version attaches this skill."""
    current_versions = _current_version_ids_for_scope(
        organization_id=skill.organization_id,
        workspace_id=skill.workspace_id,
    )
    if not current_versions:
        return []
    rows = (
        AgentVersionSkill.objects.filter(
            skill_id=skill.pk,
            agent_version_id__in=list(current_versions.values()),
        )
        .values_list(
            "agent_version__agent_definition_id",
            "agent_version__agent_definition__agent_name",
        )
        .distinct()
        .order_by("agent_version__agent_definition__agent_name")
    )
    return [{"id": str(agent_id), "name": name} for agent_id, name in rows]
