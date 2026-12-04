"""Single-field updates to editable environment and agent settings."""

from __future__ import annotations

import copy
from typing import Any

from django.db import transaction
from django.utils import timezone

from simulate.constants.run_plan import RunPlanEditableField
from simulate.models import AgentVersion, HarnessAgentVersionRuntime, HostedHarnessJob


def _merge_agent_config(
    container: Any, updates: dict[str, str], *, nested_key: str | None
) -> dict[str, Any]:
    copied = copy.deepcopy(container) if isinstance(container, dict) else {}
    if nested_key is not None:
        raw_target = copied.get(nested_key)
        target = dict(raw_target) if isinstance(raw_target, dict) else {}
        raw_config = target.get("config")
        config = dict(raw_config) if isinstance(raw_config, dict) else {}
        config.update(updates)
        target["config"] = config
        copied[nested_key] = target
        return copied
    raw_config = copied.get("config")
    config = dict(raw_config) if isinstance(raw_config, dict) else {}
    config.update(updates)
    copied["config"] = config
    return copied


def _create_config_agent_version(
    environment: HostedHarnessJob,
    default_version: AgentVersion,
    config_updates: dict[str, str],
    *,
    user: Any,
) -> AgentVersion:
    from simulate.services.harness_agent_versions import (
        _outstanding_request,
        create_agent_version,
    )
    from simulate.services.harness_versioning.assembly import legacy_runtime
    from simulate.services.harness_versioning.backfill import effective_runtime

    parent = _outstanding_request(environment, default_version) or default_version
    parent_runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=parent.id
        )
        .defer("credential_blob")
        .first()
    )
    facts = effective_runtime(
        environment,
        parent_runtime,
        version=parent if environment.agent_version_id == parent.id else None,
    )
    raw_base = (
        facts.agent_payload
        if facts is not None and isinstance(facts.agent_payload, dict)
        else (environment.payload or {}).get("agent")
    )
    updated_agent_payload = _merge_agent_config(
        raw_base, config_updates, nested_key=None
    )
    source: dict[str, Any] | None = None
    if parent_runtime is None or legacy_runtime(parent_runtime):
        raw_source = (environment.payload or {}).get("source")
        if isinstance(raw_source, dict) and raw_source:
            source = copy.deepcopy(raw_source)

    return create_agent_version(
        parent.agent_definition,
        parent=parent,
        env=environment,
        agent_payload=updated_agent_payload,
        source=source,
        trigger=HarnessAgentVersionRuntime.Trigger.AGENT_PAYLOAD,
        user=user,
        activate=True,
    )


def patch_environment_settings(
    environment: HostedHarnessJob,
    *,
    name: str | None = None,
    start_command: str | None = None,
    session_id: str | None = None,
    user: Any = None,
) -> HostedHarnessJob:
    """Update only the requested editable field(s), leaving every other setting untouched.

    For versioned environments, ``start_command`` and ``session_id`` create a new
    ``AgentVersion`` through ``create_agent_version`` with preflight queued and
    activation scoped exclusively to ``environment``, leaving any sibling environment
    pinned to the previous version untouched and keeping blockers active until fresh
    preflight evidence passes.
    """
    from simulate.services.harness_versioning.versions import versioning_enabled

    cleaned_name = name.strip() if name is not None else None
    config_updates: dict[str, str] = {}
    if start_command is not None:
        cleaned_start_command = start_command.strip()
        if not cleaned_start_command:
            raise ValueError("start_command must not be blank")
        config_updates[RunPlanEditableField.START_COMMAND.value] = cleaned_start_command
    if session_id is not None:
        cleaned_session_id = session_id.strip()
        if not cleaned_session_id:
            raise ValueError("session_id must not be blank")
        config_updates[RunPlanEditableField.SESSION_ID.value] = cleaned_session_id

    if cleaned_name is None and not config_updates:
        raise ValueError("Provide at least one editable setting to update")
    if cleaned_name is not None and not cleaned_name:
        raise ValueError("name must not be blank")

    if cleaned_name is not None:
        with transaction.atomic():
            locked: HostedHarnessJob = (
                HostedHarnessJob.no_workspace_objects.select_for_update().get(
                    id=environment.id
                )
            )
            locked.name = cleaned_name
            locked.content_updated_at = timezone.now()
            locked.save(update_fields=["name", "content_updated_at", "updated_at"])
        environment = locked

    if not config_updates:
        return environment

    default_version: AgentVersion | None = None
    if versioning_enabled() and environment.agent_version_id is not None:
        default_version = (
            AgentVersion.no_workspace_objects.select_related("agent_definition")
            .filter(
                id=environment.agent_version_id,
                organization_id=environment.organization_id,
            )
            .first()
        )

    if default_version is not None:
        _create_config_agent_version(
            environment,
            default_version,
            config_updates,
            user=user,
        )
        refreshed: HostedHarnessJob = HostedHarnessJob.no_workspace_objects.get(
            id=environment.id
        )
        return refreshed

    with transaction.atomic():
        unversioned: HostedHarnessJob = (
            HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=environment.id
            )
        )
        unversioned.payload = _merge_agent_config(
            unversioned.payload, config_updates, nested_key="agent"
        )
        unversioned.content_updated_at = timezone.now()
        unversioned.save(update_fields=["payload", "content_updated_at", "updated_at"])
        return unversioned


__all__ = ["patch_environment_settings"]
