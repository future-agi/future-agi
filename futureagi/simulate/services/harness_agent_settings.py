"""Single-field updates to editable environment and agent settings."""

from __future__ import annotations

import copy
from typing import Any

from django.db import transaction
from django.utils import timezone

from simulate.constants.run_plan import RunPlanEditableField
from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob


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


def patch_environment_settings(
    environment: HostedHarnessJob,
    *,
    name: str | None = None,
    start_command: str | None = None,
    session_id: str | None = None,
) -> HostedHarnessJob:
    """Atomically update only the requested editable field(s), leaving every other setting untouched."""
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

    with transaction.atomic():
        locked: HostedHarnessJob = (
            HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=environment.id
            )
        )
        update_fields = ["content_updated_at", "updated_at"]
        if cleaned_name is not None:
            locked.name = cleaned_name
            update_fields.append("name")
        if config_updates:
            locked.payload = _merge_agent_config(
                locked.payload, config_updates, nested_key="agent"
            )
            update_fields.append("payload")
        locked.content_updated_at = timezone.now()
        locked.save(update_fields=update_fields)

        if config_updates and locked.agent_version_id is not None:
            runtime = (
                HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
                .filter(
                    agent_version_id=locked.agent_version_id,
                    organization_id=locked.organization_id,
                )
                .first()
            )
            if runtime is not None:
                runtime.agent_payload = _merge_agent_config(
                    runtime.agent_payload, config_updates, nested_key=None
                )
                runtime.save(update_fields=["agent_payload", "updated_at"])

    return locked


__all__ = ["patch_environment_settings"]
