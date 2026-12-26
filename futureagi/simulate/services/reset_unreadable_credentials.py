"""Safely reset unreadable endpoint credential sets for a single agent."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from django.db import transaction

from simulate.models import AgentDefinition
from simulate.models.harness_versioning import HarnessAgentVersionRuntime
from simulate.services.harness_agent_versions import (
    _runtime_hash,
    credential_set_readable,
)
from simulate.services.harness_versioning import hashing

logger = logging.getLogger(__name__)

_NON_COLLIDING_EXCLUDED_STATUSES = ("failed", "discarded", "legacy")


class UnreadableCredentialsResetError(Exception):
    """Raised when resetting unreadable agent credentials is unsafe or invalid."""


def _non_empty_runtimes():
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(deleted=False)
        .exclude(credential_blob__isnull=True)
        .exclude(credential_blob="")
    )


def _next_non_colliding_hash(runtime: HarnessAgentVersionRuntime, agent_id: Any) -> str:
    live = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=agent_id, deleted=False
        )
        .exclude(id=runtime.id)
        .exclude(preflight_status__in=_NON_COLLIDING_EXCLUDED_STATUSES)
    )
    candidate = _runtime_hash(runtime)
    met: set[Any] = set()
    while (colliding := live.filter(hash=candidate).first()) is not None:
        if colliding.agent_version_id in met:
            raise UnreadableCredentialsResetError(
                f"Agent {agent_id}: runtime hash rotation encountered a cycle."
            )
        met.add(colliding.agent_version_id)
        candidate = _runtime_hash(runtime, after=colliding.agent_version_id)
    return candidate


def _clear_unreadable_runtime(
    runtime: HarnessAgentVersionRuntime, agent_id: Any
) -> None:
    existing_names = set(runtime.credential_names or ())
    preserved_fingerprints = {
        name: fp
        for name, fp in (runtime.credential_fingerprints or {}).items()
        if name in hashing.PROVIDER_CREDENTIAL_ALIASES and name not in existing_names
    }
    runtime.credential_blob = None
    runtime.credential_fingerprints = preserved_fingerprints
    runtime.credential_names = []
    runtime.credential_set_hash = hashing.credential_set_hash(preserved_fingerprints)
    runtime.credential_names_hash = hashing.credential_names_hash([])
    runtime.hash = _next_non_colliding_hash(runtime, agent_id)
    runtime.save(
        update_fields=[
            "credential_blob",
            "credential_fingerprints",
            "credential_names",
            "credential_set_hash",
            "credential_names_hash",
            "hash",
        ]
    )


def reset_unreadable_agent_credentials(
    agent_id: str | UUID,
    *,
    provider: str | None = None,
    apply: bool = False,
    allow_multi_agent: bool = False,
    expected_runtime_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Inspect and optionally clear unreadable runtime credential sets for one agent.

    Defaults to dry-run (``apply=False``). Refuses to write if other agents also
    have unreadable credential sets (possible deployment-wide encryption key
    misconfiguration) unless ``allow_multi_agent=True``. Never logs credential
    values.
    """
    agent = AgentDefinition.no_workspace_objects.filter(id=agent_id).first()
    if agent is None:
        raise UnreadableCredentialsResetError(f"Agent {agent_id} not found.")

    resolved_provider = provider if provider is not None else agent.provider
    if provider is not None and agent.provider != provider:
        raise UnreadableCredentialsResetError(
            f"Agent {agent.id} has provider {agent.provider!r}, expected {provider!r}."
        )

    other_rows = _non_empty_runtimes().exclude(agent_definition_id=agent.id)
    other_unreadable_agent_ids = sorted(
        {
            str(row.agent_definition_id)
            for row in other_rows
            if not credential_set_readable(row)
        }
    )
    multi_agent_blocked = bool(other_unreadable_agent_ids) and not allow_multi_agent
    if apply and multi_agent_blocked:
        raise UnreadableCredentialsResetError(
            "Refusing to write: other agents also have unreadable credential sets "
            f"(count={len(other_unreadable_agent_ids)}). Pass --allow-multi-agent to override."
        )

    with transaction.atomic():
        if apply:
            AgentDefinition.no_workspace_objects.select_for_update().get(id=agent.id)
        target_qs = _non_empty_runtimes().filter(agent_definition_id=agent.id)
        if apply:
            target_qs = target_qs.select_for_update()
        target_rows = list(target_qs.order_by("id"))

        unreadable_rows = [
            row for row in target_rows if not credential_set_readable(row)
        ]
        skipped_readable_count = len(target_rows) - len(unreadable_rows)
        unreadable_runtime_ids = [str(row.id) for row in unreadable_rows]

        if expected_runtime_ids is not None:
            expected_set = {str(item) for item in expected_runtime_ids}
            actual_set = set(unreadable_runtime_ids)
            if expected_set != actual_set:
                raise UnreadableCredentialsResetError(
                    "Refusing to write: expected runtime IDs do not match unreadable "
                    f"runtime IDs for agent {agent.id} "
                    f"(expected_count={len(expected_set)}, actual_count={len(actual_set)})."
                )

        cleared_runtime_ids: list[str] = []
        if apply and unreadable_rows:
            for row in unreadable_rows:
                _clear_unreadable_runtime(row, agent.id)
                cleared_runtime_ids.append(str(row.id))

    logger.info(
        "reset_unreadable_agent_credentials agent_id=%s provider=%s dry_run=%s "
        "unreadable_count=%d cleared_count=%d skipped_readable_count=%d "
        "other_unreadable_agent_count=%d runtime_ids=%s",
        agent.id,
        resolved_provider,
        not apply,
        len(unreadable_runtime_ids),
        len(cleared_runtime_ids),
        skipped_readable_count,
        len(other_unreadable_agent_ids),
        unreadable_runtime_ids,
    )

    return {
        "agent_id": str(agent.id),
        "provider": resolved_provider,
        "dry_run": not apply,
        "applied": bool(apply),
        "unreadable_runtime_ids": unreadable_runtime_ids,
        "cleared_runtime_ids": cleared_runtime_ids,
        "skipped_readable_count": skipped_readable_count,
        "other_unreadable_agent_ids": other_unreadable_agent_ids,
        "multi_agent_blocked": multi_agent_blocked,
    }
