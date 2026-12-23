"""Save-time ownership immutability guard for ``AgentccAPIKey``."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

IMMUTABLE_API_KEY_OWNERSHIP_FIELDS: tuple[str, ...] = (
    "organization_id",
    "workspace_id",
    "user_id",
)

_OWNERSHIP_FIELD_LABELS: dict[str, str] = {
    "organization_id": "organization",
    "workspace_id": "workspace",
    "user_id": "user",
}


class ApiKeyOwnershipImmutableError(ValueError):
    """Raised when an existing ``AgentccAPIKey`` attempts to change owner scope."""


def apply_api_key_insert_scope_defaults(instance: Any) -> None:
    """Resolve thread-local organization/workspace context prior to INSERT.

    Because ``AgentccAPIKey.id`` defaults to ``uuid.uuid4``, ``instance.pk`` is
    already populated before ``pre_save`` and ``tfc.utils.signals`` skips
    pre-save auto-assignment. Binding context scope here prior to INSERT keeps
    creation atomic (single SQL INSERT) so post-save signals never perform a
    post-creation ``workspace`` UPDATE that violates ownership immutability.
    """
    from tfc.middleware.workspace_context import (
        get_current_organization,
        get_current_workspace,
    )

    if not instance.organization_id and not getattr(
        instance, "disable_auto_organization_assignment", False
    ):
        current_organization = get_current_organization()
        if current_organization is not None:
            instance.organization = current_organization

    if not instance.workspace_id and not getattr(
        instance, "disable_auto_workspace_assignment", False
    ):
        current_workspace = get_current_workspace()
        if current_workspace is not None and (
            not instance.organization_id
            or current_workspace.organization_id == instance.organization_id
        ):
            instance.workspace = current_workspace


def enforce_api_key_ownership_immutable(
    instance: Any,
    *,
    force_insert: bool = False,
    force_update: bool = False,
    using: str | None = None,
    update_fields: Iterable[str] | None = None,
) -> None:
    """Refuse save-time changes to ``organization``, ``workspace``, or ``user``.

    Creation (INSERT) is unrestricted. On UPDATE, any checked ownership column
    whose value differs from the persisted row raises
    ``ApiKeyOwnershipImmutableError`` before the write executes. Deferred
    ownership fields and ``update_fields`` lists that do not touch ownership
    columns are skipped cleanly without extra queries.
    """
    if force_insert:
        return
    if instance._state.adding and not force_update:
        return
    pk = instance.pk
    if pk is None:
        return

    deferred = instance.get_deferred_fields()
    update_set = set(update_fields) if update_fields is not None else None

    fields_to_check: list[str] = []
    for attname in IMMUTABLE_API_KEY_OWNERSHIP_FIELDS:
        relname = _OWNERSHIP_FIELD_LABELS[attname]
        if update_set is not None and (
            attname not in update_set and relname not in update_set
        ):
            continue
        if attname in deferred or relname in deferred:
            continue
        fields_to_check.append(attname)

    if not fields_to_check:
        return

    db_alias = using or instance._state.db or "default"
    persisted = (
        type(instance)
        ._base_manager.using(db_alias)
        .filter(pk=pk)
        .values(*fields_to_check)
        .first()
    )
    if persisted is None:
        return

    changed = [
        _OWNERSHIP_FIELD_LABELS[attname]
        for attname in fields_to_check
        if persisted[attname] != getattr(instance, attname)
    ]
    if changed:
        fields_list = ", ".join(changed)
        raise ApiKeyOwnershipImmutableError(
            f"AgentccAPIKey ownership fields are immutable after creation: {fields_list}"
        )
