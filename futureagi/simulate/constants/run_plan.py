"""Canonical blocker codes, editable fields, and copy for the simulation run plan."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from django.db import models

RUN_PLAN_CANCEL_PREFIX = "Run can be stopped"
RUN_PLAN_DETAIL_MAX_LENGTH = 500


class RunPlanBlockerCode(models.TextChoices):
    RUNTIME_NATIVE_COMMAND_MISSING = (
        "runtime_native_command_missing",
        "Runtime native command missing",
    )
    CONTINUITY_SESSION_ID_MISSING = (
        "continuity_session_id_missing",
        "Continuity session ID missing",
    )
    TARGET_RUNTIME_CONFIGURATION_MISSING = (
        "target_runtime_configuration_missing",
        "Target runtime configuration missing",
    )
    ENGINE_UNSUPPORTED = "engine_unsupported", "Engine unsupported"
    RUNTIME_UNSUPPORTED = "runtime_unsupported", "Runtime unsupported"


class RunPlanEditableField(models.TextChoices):
    START_COMMAND = "start_command", "Start command"
    SESSION_ID = "session_id", "Session ID"


@dataclass(frozen=True)
class RunPlanBlockerSpec:
    code: RunPlanBlockerCode
    field: RunPlanEditableField | None
    message: str
    fix: str
    readiness_check: str


RUN_PLAN_BLOCKER_SPECS: Mapping[RunPlanBlockerCode, RunPlanBlockerSpec] = {
    RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING: RunPlanBlockerSpec(
        code=RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING,
        field=RunPlanEditableField.START_COMMAND,
        message="No start command configured for this agent.",
        fix="Add the command that starts your agent server, then save and re-check.",
        readiness_check="start",
    ),
    RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING: RunPlanBlockerSpec(
        code=RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
        field=RunPlanEditableField.SESSION_ID,
        message="The conversation resets every turn because no session ID field is configured.",
        fix="Provide the session ID field name so turns keep conversation context, then save and re-check.",
        readiness_check="continuity",
    ),
    RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING: RunPlanBlockerSpec(
        code=RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING,
        field=None,
        message="Required runtime environment variables are missing for this agent.",
        fix="Add the missing runtime configuration variables in the agent's settings, then re-check.",
        readiness_check="start",
    ),
    RunPlanBlockerCode.ENGINE_UNSUPPORTED: RunPlanBlockerSpec(
        code=RunPlanBlockerCode.ENGINE_UNSUPPORTED,
        field=None,
        message="This environment requires a runtime engine not supported by the hosted runner.",
        fix="Use a supported engine version or connect a packaged environment, then re-check.",
        readiness_check="start",
    ),
    RunPlanBlockerCode.RUNTIME_UNSUPPORTED: RunPlanBlockerSpec(
        code=RunPlanBlockerCode.RUNTIME_UNSUPPORTED,
        field=None,
        message="This bundle has no executable agent runtime supported by the hosted runner.",
        fix="Connect an executable agent runtime or supported interpreter version, then re-check.",
        readiness_check="start",
    ),
}

RUN_PLAN_BLOCKER_ORDER: tuple[RunPlanBlockerCode, ...] = (
    RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING,
    RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
    RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING,
    RunPlanBlockerCode.ENGINE_UNSUPPORTED,
    RunPlanBlockerCode.RUNTIME_UNSUPPORTED,
)

RUN_PLAN_BLOCKER_CODE_ALIASES: Mapping[str, RunPlanBlockerCode] = {
    RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING.value: (
        RunPlanBlockerCode.RUNTIME_NATIVE_COMMAND_MISSING
    ),
    RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING.value: (
        RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING
    ),
    "continuity_failed": RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
    "session_id_missing": RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
    "conversation_resets": RunPlanBlockerCode.CONTINUITY_SESSION_ID_MISSING,
    RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING.value: (
        RunPlanBlockerCode.TARGET_RUNTIME_CONFIGURATION_MISSING
    ),
    RunPlanBlockerCode.ENGINE_UNSUPPORTED.value: RunPlanBlockerCode.ENGINE_UNSUPPORTED,
    RunPlanBlockerCode.RUNTIME_UNSUPPORTED.value: (
        RunPlanBlockerCode.RUNTIME_UNSUPPORTED
    ),
}

__all__ = [
    "RUN_PLAN_BLOCKER_CODE_ALIASES",
    "RUN_PLAN_BLOCKER_ORDER",
    "RUN_PLAN_BLOCKER_SPECS",
    "RUN_PLAN_CANCEL_PREFIX",
    "RUN_PLAN_DETAIL_MAX_LENGTH",
    "RunPlanBlockerCode",
    "RunPlanBlockerSpec",
    "RunPlanEditableField",
]
