"""Read helpers for per-agent Epoch Constraints (no service imports so serializers
and selectors can read stored rules without circular imports)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from simulate.models import (
    AgentDefinition,
    AgentEpochConstraint,
    AgentVersion,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import (
    AgentEpochConstraints,
    default_epoch_constraints,
    parse_epoch_constraints,
    stored_budget_in_usd_credits,
)

__all__ = [
    "agent_configured_model",
    "agent_for_environment",
    "agent_for_version",
    "default_epoch_constraints",
    "merge_locked_paths",
    "read_epoch_constraints",
    "stored_epoch_constraints",
]


def stored_epoch_constraints(
    agent: AgentDefinition | None,
) -> dict[str, Any] | None:
    """Return the raw stored constraints dict for ``agent``, or ``None`` for defaults.

    Uses Django's relation cache when ``epoch_constraints_record`` was
    ``select_related`` or updated in the same request so callers pay zero
    extra queries.
    """
    if agent is None or agent.pk is None:
        return None
    cache = agent._state.fields_cache
    if "epoch_constraints_record" in cache:
        record = cache["epoch_constraints_record"]
        if record is None or not isinstance(record.constraints, Mapping):
            return None
        return stored_budget_in_usd_credits(dict(record.constraints))
    raw = (
        AgentEpochConstraint.objects.filter(agent_definition_id=agent.pk)
        .values_list("constraints", flat=True)
        .first()
    )
    return stored_budget_in_usd_credits(dict(raw)) if isinstance(raw, Mapping) else None


def read_epoch_constraints(raw: object) -> AgentEpochConstraints:
    """Resolve effective Constraints from an ``AgentDefinition`` or raw JSON dict.

    Missing or null always resolves to safe defaults (Prompt and Tools only).
    """
    if isinstance(raw, AgentDefinition):
        return parse_epoch_constraints(stored_epoch_constraints(raw))
    return parse_epoch_constraints(raw)


def merge_locked_paths(
    agent_locked: Sequence[str],
    *extra: Sequence[str] | None,
) -> list[str]:
    """Combine agent-protected paths with additional locked paths without unlocking
    any path, preserving first-seen order."""
    combined: list[str] = list(agent_locked)
    for group in extra:
        if group:
            combined.extend(group)
    return list(dict.fromkeys(combined))


def agent_for_version(base_version_id: Any) -> AgentDefinition | None:
    """Resolve the ``AgentDefinition`` for ``base_version_id``."""
    if base_version_id is None:
        return None
    version = (
        AgentVersion.no_workspace_objects.select_related(
            "agent_definition__epoch_constraints_record"
        )
        .filter(id=base_version_id)
        .first()
    )
    return version.agent_definition if version is not None else None


def agent_for_environment(
    environment: HostedHarnessJob | None,
) -> AgentDefinition | None:
    """Resolve the ``AgentDefinition`` tested by ``environment``."""
    if environment is None:
        return None
    if environment.agent_version_id is not None:
        agent = agent_for_version(environment.agent_version_id)
        if agent is not None:
            return agent
    if environment.run_test_id is not None:
        run_test = getattr(environment, "run_test", None)
        if run_test is not None and run_test.agent_definition_id is not None:
            return (
                AgentDefinition.no_workspace_objects.select_related(
                    "epoch_constraints_record"
                )
                .filter(id=run_test.agent_definition_id)
                .first()
            )
    return None


def agent_configured_model(agent: AgentDefinition | None) -> str | None:
    """Configured model name on ``agent``, if present."""
    if agent is None:
        return None
    raw = (agent.model or "").strip()
    if raw:
        return raw
    details = agent.model_details if isinstance(agent.model_details, Mapping) else {}
    detail_model = str(details.get("model") or "").strip()
    return detail_model or None
