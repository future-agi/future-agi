"""Bounded release summary. A verdict describes the last move, never a new candidate."""

from accounts.models.workspace import Workspace
from model_hub.models.skills_hub import HubSkill, HubSkillLabelEvent, HubSkillVersion
from model_hub.selectors.skills_hub import scoped_skill, version_for_skill
from model_hub.services.skills_hub import labels, rollback, runtime_api
from model_hub.services.skills_hub.consequences import trigger_summary
from model_hub.services.skills_hub.errors import SkillsHubError
from model_hub.services.skills_hub.v11.principals import (
    require_private_principal,
    require_scope_access,
)
from model_hub.services.skills_hub.v11.types import SkillPrincipal
from model_hub.services.skills_hub.v12.resolution_leases import (
    require_distribution_eligibility,
)


def _promotion_blocked(
    principal: SkillPrincipal,
    candidate: HubSkillVersion | None,
    current: int | None,
    protected: bool,
) -> str | None:
    if not candidate:
        return "no_candidate"
    if current == candidate.number:
        return "already_current"
    try:
        require_scope_access(principal=principal, write=True)
        if protected:
            require_private_principal(principal=principal)
        require_distribution_eligibility(candidate)
    except SkillsHubError as exc:
        return exc.code
    return None


def _comparison(
    principal: SkillPrincipal,
    workspace: Workspace,
    skill: HubSkill,
    label: str,
    event: HubSkillLabelEvent,
) -> dict:
    data = runtime_api.comparison(
        principal=principal,
        workspace=workspace,
        query={
            "kind": "skill",
            "resource_id": skill.pk,
            "label": label,
            "event_id": event.pk,
            "window": "24h",
            "limit": 1,
        },
    )
    same = data["same_agents"]
    return {
        **{
            key: data[key]
            for key in (
                "event_id",
                "from_version",
                "to_version",
                "moved_at",
                "window",
                "complete",
                "verdict",
                "truncated",
            )
        },
        "trigger": trigger_summary(data["trigger"]),
        "agents": same["agents"],
        "metrics": [
            {key: row[key] for key in ("metric", "before", "after", "low_sample")}
            for row in same["metrics"]
            if row["metric"]
            in ("traces", "failed_requests", "latency_p95", "cost_per_trace")
        ],
    }


def release_verdict(
    *, principal: SkillPrincipal, workspace: Workspace, skill: HubSkill, label: str
) -> dict:
    """Project the latest move without including trace links or review packets."""
    number = skill.latest_version_number
    labels._validate_name(label)
    protected = label in (skill.protected_label_names or [])
    candidate = version_for_skill(skill, number) if number else None
    current = (
        skill.labels.filter(name=label)
        .values_list("version__number", flat=True)
        .first()
    )
    event = (
        skill.label_events.filter(label=label).order_by("-created_at", "-id").first()
    )
    comparison = undo = None
    if event and current is not None and event.to_version == current:
        comparison = _comparison(principal, workspace, skill, label, event)
        if event.from_version is not None:
            preview = rollback.rollback_preview(
                principal=principal, skill=skill, label=label, event_id=event.pk
            )
            undo = {
                **preview["to"],
                "event_id": event.pk,
                "blocked": preview["reason"],
            }
    if scoped_skill(skill).release_revision != skill.release_revision:
        raise SkillsHubError(
            "stale_release", "The label changed. Refresh and try again.", status=409
        )
    return {
        "skill_id": skill.pk,
        "name": skill.name,
        "label": label,
        "protected": protected,
        "release_revision": skill.release_revision,
        "current_version": current,
        "candidate": {
            "version": number,
            "version_id": candidate.pk,
            "digest": candidate.digest,
        }
        if candidate
        else None,
        "promotion_blocked": _promotion_blocked(
            principal, candidate, current, protected
        ),
        "rollback": undo,
        "comparison": comparison,
    }
