"""Setting adapter protocol and canonical content hashing."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from workspace_config.types import ApplyCtx, CurrentResource, PlanChange, UpdateOutcome


def canonical_json(value: Any) -> str:
    """Serialize ``value`` deterministically for content fingerprinting."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_hash(spec: Mapping[str, Any]) -> str:
    """Return a SHA-256 hex digest of a normalized user-declared spec."""
    return hashlib.sha256(canonical_json(spec).encode("utf-8")).hexdigest()


class SettingAdapter(Protocol):
    """Per-kind adapter bridging settings files and platform services."""

    kind: str

    def normalize(self, key: str, spec: Mapping[str, Any]) -> dict[str, Any]:
        """Validate and return canonical user-declared fields, raising SpecError."""
        ...

    def read(
        self,
        workspace: Any,
        *,
        keys: Iterable[str] = (),
        ids: Iterable[UUID] = (),
    ) -> dict[str, CurrentResource]:
        """Read live workspace resources explicitly scoped to ``workspace``."""
        ...

    def describe_change(
        self,
        op: str,
        before_spec: dict[str, Any] | None,
        after_spec: dict[str, Any] | None,
        *,
        drift_note: str | None = None,
    ) -> str:
        """Return a short plain-language description for the plan diff table."""
        ...

    def create(self, ctx: ApplyCtx, key: str, spec: dict[str, Any]) -> UpdateOutcome:
        """Create a new resource in ``ctx.workspace``."""
        ...

    def update(
        self,
        ctx: ApplyCtx,
        current: CurrentResource,
        spec: dict[str, Any],
    ) -> UpdateOutcome:
        """Update an existing resource in ``ctx.workspace``."""
        ...

    def remove(self, ctx: ApplyCtx, current: CurrentResource) -> datetime:
        """Soft-delete an existing resource and return the stamped ``deleted_at``."""
        ...

    def revert(
        self,
        ctx: ApplyCtx,
        object_id: UUID,
        before_version_id: UUID,
        before_spec: dict[str, Any] | None = None,
    ) -> None:
        """Roll back an update without creating a new version."""
        ...

    def restore(
        self,
        ctx: ApplyCtx,
        key: str,
        object_id: UUID,
        removed_at: datetime,
    ) -> None:
        """Undelete a removed resource and versions sharing ``removed_at``."""
        ...

    def undo(
        self,
        op: str,
        *,
        before_version_label: str | None = None,
        content_changed: bool = True,
    ) -> tuple[bool, str]:
        """Return ``(reversible, plain_note)`` for an operation."""
        ...

    def version_exists(self, object_id: UUID, version_id: UUID) -> bool:
        """Return True if ``version_id`` is still live on ``object_id``."""
        ...

    def read_by_id(self, workspace: Any, object_id: UUID) -> CurrentResource | None:
        """Read one live resource by primary key scoped to ``workspace``."""
        ...

    def is_change_reversible(self, change: PlanChange) -> bool:
        """Check whether an applied change can still be rolled back."""
        ...
