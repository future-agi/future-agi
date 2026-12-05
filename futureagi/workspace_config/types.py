"""Typed domain structures and constants for workspace settings as code."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, TypedDict
from uuid import UUID

from django.db import models

from tfc.utils.api_errors import ApiErrorCode

MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_RESOURCES_PER_KIND = 200
STALE_APPLYING_TIMEOUT = timedelta(minutes=15)
ABSENT_HASH = "absent"

KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,199}$")

UNSUPPORTED_KIND_RELEASES: dict[str, str] = {
    "evals": "v1.1",
    "alerts": "v1.2",
    "datasets": "v1.3",
    "integrations": "v1.2 (with alerts)",
}


class PlanOrigin(models.TextChoices):
    FILE = "file", "File"
    PROMOTE = "promote", "Promote"
    ROLLBACK = "rollback", "Rollback"


class PlanStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    APPLYING = "applying", "Applying"
    APPLIED = "applied", "Applied"
    PARTIALLY_APPLIED = "partially_applied", "Partially applied"
    FAILED = "failed", "Failed"


class SettingKind(models.TextChoices):
    PROMPTS = "prompts", "Prompts"


ChangeOp = Literal[
    "add",
    "change",
    "remove",
    "adopt",
    "revert",
    "restore",
    "release",
]
ChangeResultStatus = Literal["applied", "failed", "not_started"]
ManagedState = Literal["in_sync", "drift", "missing"]


class PlanChange(TypedDict):
    kind: str
    key: str
    op: ChangeOp
    summary: str
    object_id: str | None
    base_hash: str
    target_hash: str
    before_spec: dict[str, Any] | None
    before_version_id: str | None
    removed_at: str | None
    reversible: bool
    undo_note: str
    drift: bool


class ChangeResult(TypedDict):
    kind: str
    key: str
    status: ChangeResultStatus
    error_code: str | None
    message: str | None
    object_id: str | None
    after_hash: str | None
    new_version_id: str | None
    removed_at: str | None


class StaleItem(TypedDict):
    kind: str
    key: str
    reason: str


class PlanSummary(TypedDict):
    add: int
    change: int
    remove: int
    adopt: int


class SpecValidationIssue(TypedDict):
    path: str
    message: str


class WorkspaceRefPayload(TypedDict):
    id: str
    name: str


class UserSummaryPayload(TypedDict):
    id: str
    name: str


class PlanPayload(TypedDict):
    id: str
    ref: str
    workspace: WorkspaceRefPayload
    origin: str
    source_label: str
    source_workspace: WorkspaceRefPayload | None
    source_plan_ref: str | None
    status: str
    summary: PlanSummary
    has_irreversible: bool
    can_rollback: bool
    changes: list[PlanChange]
    results: list[ChangeResult]
    is_stale: bool
    stale_items: list[StaleItem]
    created_by: UserSummaryPayload | None
    created_at: datetime
    applied_by: UserSummaryPayload | None
    applied_at: datetime | None


class PlanListPayload(TypedDict):
    count: int
    results: list[PlanPayload]


class ManagedSettingItemPayload(TypedDict):
    kind: str
    key: str
    object_id: str
    state: ManagedState
    last_plan: str | None


class WorkspaceSettingsDocumentPayload(TypedDict):
    version: int
    prompts: dict[str, dict[str, Any]]


class WorkspaceStatePayload(TypedDict):
    workspace: WorkspaceRefPayload
    items: list[ManagedSettingItemPayload]
    document: WorkspaceSettingsDocumentPayload


@dataclass(frozen=True)
class CurrentResource:
    object_id: UUID | None
    spec: dict[str, Any] | None
    hash: str | None
    version_id: UUID | None = None
    version_label: str | None = None
    ambiguous: bool = False
    ambiguous_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ApplyCtx:
    organization: Any
    workspace: Any
    user: Any
    plan_id: UUID
    plan_ref: str


@dataclass(frozen=True)
class UpdateOutcome:
    object_id: UUID
    new_version_id: UUID | None = None
    version_label: str | None = None


class SpecError(Exception):
    """Validation error on one field or resource in a settings document."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


class ApplyItemError(Exception):
    """Expected failure while applying a single resource change."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class WorkspaceConfigError(Exception):
    """Typed domain refusal mapped cleanly to an HTTP error envelope."""

    def __init__(
        self,
        *,
        code: ApiErrorCode,
        message: str,
        status_code: int,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.extra = extra or {}


@dataclass
class StateItem:
    kind: str
    key: str
    object_id: str
    state: ManagedState
    last_plan_ref: str | None
    last_applied_at: datetime | None = field(default=None)
