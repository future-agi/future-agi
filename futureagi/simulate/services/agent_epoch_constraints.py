"""Per-agent Epoch constraints: partial updates and hard server-side enforcement
across every Epoch entry point."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from django.db import transaction

from simulate.models import AgentDefinition, AgentEpochConstraint
from simulate.pydantic_schemas.agent_fix import (
    AgentEpochConstraints,
    Surface,
    default_epoch_constraints,
    mark_budget_in_usd_credits,
    model_key,
    stored_budget_in_usd_credits,
)
from simulate.selectors.agent_epoch_constraints import (
    agent_configured_model,
    agent_for_environment,
    agent_for_version,
    merge_locked_paths,
    read_epoch_constraints,
    stored_epoch_constraints,
)
from simulate.services.hosted_harness import HostedHarnessError

__all__ = [
    "agent_configured_model",
    "agent_for_environment",
    "agent_for_version",
    "default_epoch_constraints",
    "enforce_agent_epoch_constraints",
    "merge_epoch_constraints",
    "merge_locked_paths",
    "read_epoch_constraints",
    "set_epoch_constraints",
    "stored_epoch_constraints",
]


def set_epoch_constraints(
    agent: AgentDefinition,
    patch: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Apply a partial ``patch`` (or ``None`` to reset) to ``agent``'s stored
    Constraints row inside an atomic transaction."""
    with transaction.atomic():
        # Serialize concurrent first-writes on the same agent row; re-locking
        # inside EditAgentDefinitionView.put's transaction is a no-op.
        AgentDefinition.no_workspace_objects.select_for_update().filter(
            pk=agent.pk
        ).exists()
        if patch is None:
            AgentEpochConstraint.objects.filter(agent_definition_id=agent.pk).delete()
            agent._state.fields_cache["epoch_constraints_record"] = None
            return None
        existing = (
            AgentEpochConstraint.objects.select_for_update()
            .filter(agent_definition_id=agent.pk)
            .first()
        )
        merged = merge_epoch_constraints(
            stored_budget_in_usd_credits(dict(existing.constraints))
            if existing is not None and isinstance(existing.constraints, Mapping)
            else None,
            patch,
        )
        if merged is None:
            AgentEpochConstraint.objects.filter(agent_definition_id=agent.pk).delete()
            agent._state.fields_cache["epoch_constraints_record"] = None
            return None
        record, _ = AgentEpochConstraint.objects.update_or_create(
            agent_definition_id=agent.pk,
            defaults={"constraints": mark_budget_in_usd_credits(merged)},
        )
        agent._state.fields_cache["epoch_constraints_record"] = record
        return merged


def merge_epoch_constraints(
    existing: Mapping[str, Any] | None,
    patch: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Apply a partial ``patch`` onto ``existing`` constraints and validate.

    Passing ``patch=None`` resets the stored record to safe defaults.
    """
    if patch is None:
        return None
    base = (
        AgentEpochConstraints.model_validate(existing)
        if existing is not None
        else default_epoch_constraints()
    ).model_dump(mode="json")
    merged: dict[str, Any] = {**base}
    for key, value in patch.items():
        if key == "model" and isinstance(value, Mapping):
            current_model = merged.get("model") or {}
            merged["model"] = {**current_model, **value}
        else:
            merged[key] = value
    return AgentEpochConstraints.model_validate(merged).model_dump(mode="json")


def _coerce_surface(raw: Surface | str) -> Surface:
    if isinstance(raw, Surface):
        return raw
    return Surface(str(raw))


def enforce_agent_epoch_constraints(
    agent: AgentDefinition | None,
    *,
    surfaces: Sequence[Surface | str],
    locked_paths: Sequence[str],
    allowed_models: Sequence[str] | None,
    seen_models: Sequence[str] = (),
) -> None:
    """Refuse any Epoch request wider than ``agent``'s Constraints with HTTP 400
    ``epoch_wider_than_agent``. Never clamps silently."""
    constraints = read_epoch_constraints(agent)

    allowed_surfaces = set(constraints.surfaces)
    requested_surfaces = [_coerce_surface(one) for one in surfaces]
    wider_surfaces = [
        one.value for one in requested_surfaces if one not in allowed_surfaces
    ]
    if wider_surfaces:
        raise HostedHarnessError(
            "epoch_wider_than_agent",
            "This agent's Constraints do not allow changing: "
            f"{', '.join(dict.fromkeys(wider_surfaces))}.",
            status_code=400,
            details={"wider_surfaces": list(dict.fromkeys(wider_surfaces))},
        )

    requested_locked = set(locked_paths)
    unlocked_paths = [
        path for path in constraints.locked_paths if path not in requested_locked
    ]
    if unlocked_paths:
        raise HostedHarnessError(
            "epoch_wider_than_agent",
            "This agent's Constraints protect these paths: "
            f"{', '.join(unlocked_paths)}.",
            status_code=400,
            details={"unlocked_paths": unlocked_paths},
        )

    if allowed_models:
        current_models = list(seen_models)
        configured = agent_configured_model(agent)
        if configured:
            current_models.append(configured)
        current_keys = {model_key(name) for name in current_models if name.strip()}
        if constraints.model.mode == "approved":
            permitted_keys = current_keys | {
                model_key(name) for name in constraints.model.approved if name.strip()
            }
        else:
            permitted_keys = current_keys
        unapproved = [
            name
            for name in allowed_models
            if name.strip() and model_key(name) not in permitted_keys
        ]
        if unapproved:
            raise HostedHarnessError(
                "epoch_wider_than_agent",
                "This agent's Constraints do not allow these models: "
                f"{', '.join(dict.fromkeys(unapproved))}.",
                status_code=400,
                details={"unapproved_models": list(dict.fromkeys(unapproved))},
            )
