"""Write-side services for workspace settings as code."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.permissions.utils import get_effective_workspace_level
from tfc.utils.api_errors import ApiErrorCode
from workspace_config.adapters import ADAPTERS, get_adapter
from workspace_config.adapters.base import canonical_hash
from workspace_config.models import ConfigPlan, ManagedSetting
from workspace_config.permissions import can_apply_workspace_settings
from workspace_config.selectors import (
    compute_diff_changes,
    compute_staleness,
    find_superseding_plan,
)
from workspace_config.types import (
    ABSENT_HASH,
    MAX_DOCUMENT_BYTES,
    MAX_RESOURCES_PER_KIND,
    STALE_APPLYING_TIMEOUT,
    UNSUPPORTED_KIND_RELEASES,
    ApplyCtx,
    ApplyItemError,
    ChangeResult,
    PlanChange,
    PlanOrigin,
    PlanStatus,
    SettingKind,
    SpecError,
    SpecValidationIssue,
    WorkspaceConfigError,
)

logger = structlog.get_logger(__name__)


def recover_stale_applying_plans(workspace: Any) -> int:
    """Mark any ``applying`` plan older than 15 minutes as ``failed`` (write paths only)."""
    cutoff = timezone.now() - STALE_APPLYING_TIMEOUT
    return (
        ConfigPlan.no_workspace_objects.filter(
            workspace=workspace,
            organization_id=workspace.organization_id,
            status=PlanStatus.APPLYING,
        )
        .filter(
            Q(apply_started_at__lt=cutoff)
            | Q(apply_started_at__isnull=True, created_at__lt=cutoff)
        )
        .update(status=PlanStatus.FAILED)
    )


def normalize_document(raw_document: Any) -> dict[str, Any]:
    """Validate and normalize a settings document.

    Collects every ``SpecError`` and raises 400 ``invalid_document`` with all
    issues at once, or 400 ``kind_not_supported`` when a future kind is present.
    """
    if not isinstance(raw_document, Mapping):
        raise WorkspaceConfigError(
            code=ApiErrorCode.INVALID_DOCUMENT,
            message="Settings document must be a JSON object.",
            status_code=status.HTTP_400_BAD_REQUEST,
            extra={
                "errors": [
                    {
                        "path": "document",
                        "message": "Settings document must be a JSON object.",
                    }
                ]
            },
        )

    encoded_size = len(json.dumps(raw_document, ensure_ascii=True).encode("utf-8"))
    if encoded_size > MAX_DOCUMENT_BYTES:
        raise WorkspaceConfigError(
            code=ApiErrorCode.INVALID_DOCUMENT,
            message="Settings document exceeds the 1 MiB size limit.",
            status_code=status.HTTP_400_BAD_REQUEST,
            extra={
                "errors": [
                    {
                        "path": "document",
                        "message": "Settings document exceeds the 1 MiB size limit.",
                    }
                ]
            },
        )

    unsupported_found = [
        kind
        for kind in sorted(UNSUPPORTED_KIND_RELEASES.keys())
        if kind in raw_document
    ]
    if unsupported_found:
        issues: list[SpecValidationIssue] = [
            {
                "path": kind,
                "message": (
                    f"Settings kind '{kind}' is not supported in v1 "
                    f"(planned for {UNSUPPORTED_KIND_RELEASES[kind]}). "
                    "Only 'prompts' is supported today."
                ),
            }
            for kind in unsupported_found
        ]
        raise WorkspaceConfigError(
            code=ApiErrorCode.KIND_NOT_SUPPORTED,
            message=issues[0]["message"],
            status_code=status.HTTP_400_BAD_REQUEST,
            extra={
                "errors": issues,
                "unsupported_kinds": unsupported_found,
            },
        )

    errors: list[SpecValidationIssue] = []

    if "workspace" in raw_document:
        errors.append(
            {
                "path": "workspace",
                "message": (
                    "Remove the 'workspace' key from the file; "
                    "select the target workspace with --profile instead."
                ),
            }
        )

    allowed_top_level = {"version", *ADAPTERS.keys()}
    for top_key in sorted(set(raw_document.keys()) - allowed_top_level - {"workspace"}):
        errors.append(
            {
                "path": str(top_key),
                "message": f"Unknown top-level key '{top_key}'.",
            }
        )

    version = raw_document.get("version")
    if isinstance(version, bool) or version != 1:
        errors.append(
            {
                "path": "version",
                "message": "Field 'version' is required and must be 1.",
            }
        )

    normalized: dict[str, Any] = {"version": 1}
    for kind in sorted(ADAPTERS.keys()):
        adapter = get_adapter(kind)
        raw_section = raw_document.get(kind, {})
        if raw_section is None:
            raw_section = {}
        if not isinstance(raw_section, Mapping):
            errors.append(
                {
                    "path": kind,
                    "message": f"Section '{kind}' must be a mapping of name to definition.",
                }
            )
            continue
        if len(raw_section) > MAX_RESOURCES_PER_KIND:
            errors.append(
                {
                    "path": kind,
                    "message": (
                        f"Section '{kind}' has {len(raw_section)} items; "
                        f"the limit is {MAX_RESOURCES_PER_KIND}."
                    ),
                }
            )
            continue

        normalized_section: dict[str, dict[str, Any]] = {}
        for key in sorted(raw_section.keys(), key=str):
            spec = raw_section[key]
            try:
                normalized_section[str(key)] = adapter.normalize(str(key), spec)
            except SpecError as exc:
                errors.append({"path": exc.path, "message": exc.message})
        normalized[kind] = normalized_section

    if errors:
        raise WorkspaceConfigError(
            code=ApiErrorCode.INVALID_DOCUMENT,
            message=f"Settings document has {len(errors)} validation error(s).",
            status_code=status.HTTP_400_BAD_REQUEST,
            extra={"errors": errors},
        )

    return normalized


def create_plan(
    *,
    workspace: Any,
    user: Any,
    document: Any,
    origin: str = PlanOrigin.FILE,
    source_label: str = "",
    source_workspace: Any = None,
    source_plan: ConfigPlan | None = None,
) -> ConfigPlan:
    """Validate ``document``, diff against ``workspace``, and store a pending ConfigPlan."""
    recover_stale_applying_plans(workspace)
    normalized = normalize_document(document)
    changes = compute_diff_changes(workspace, normalized)
    return ConfigPlan.no_workspace_objects.create(
        organization_id=workspace.organization_id,
        workspace=workspace,
        origin=origin,
        source_label=(source_label or "")[:255],
        source_workspace=source_workspace,
        source_plan=source_plan,
        document=normalized,
        changes=changes,
        results=[],
        status=PlanStatus.PENDING,
        created_by=user,
    )


def create_promote_plan(
    *,
    target_ws: Any,
    source_workspace_id: UUID,
    user: Any,
    org_api_key: Any = None,
) -> ConfigPlan:
    """Create a promote plan copying ``source_ws``'s last applied settings to ``target_ws``."""
    if (
        org_api_key is not None
        and getattr(org_api_key, "workspace_id", None) is not None
    ):
        raise WorkspaceConfigError(
            code=ApiErrorCode.KEY_BOUND_TO_WORKSPACE,
            message=(
                "This API key is bound to one workspace. "
                "Promote requires a user key with access to both workspaces."
            ),
            status_code=status.HTTP_403_FORBIDDEN,
        )

    source_ws = (
        Workspace.no_workspace_objects.filter(
            id=source_workspace_id,
            organization_id=target_ws.organization_id,
            is_active=True,
            deleted=False,
        )
        .select_related("organization")
        .first()
    )
    if source_ws is None:
        raise WorkspaceConfigError(
            code=ApiErrorCode.NOT_FOUND,
            message="Source workspace was not found in this organization.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if source_ws.id == target_ws.id:
        raise WorkspaceConfigError(
            code=ApiErrorCode.INVALID_DOCUMENT,
            message="Source and target workspaces must be different.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    source_level = get_effective_workspace_level(
        user,
        source_ws.id,
        organization=target_ws.organization,
    )
    if source_level is None or source_level < Level.WORKSPACE_VIEWER:
        raise WorkspaceConfigError(
            code=ApiErrorCode.PERMISSION_DENIED,
            message=f"You do not have access to read settings from workspace '{source_ws.name}'.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    if not user.can_write_to_workspace(target_ws):
        raise WorkspaceConfigError(
            code=ApiErrorCode.PERMISSION_DENIED,
            message=f"You do not have permission to plan changes in workspace '{target_ws.name}'.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    managed_rows = list(
        ManagedSetting.no_workspace_objects.filter(
            workspace=source_ws,
            organization_id=source_ws.organization_id,
            deleted=False,
        ).order_by("kind", "key")
    )
    if not managed_rows:
        raise WorkspaceConfigError(
            code=ApiErrorCode.SOURCE_HAS_NO_MANAGED_SETTINGS,
            message=f"'{source_ws.name}' has no managed settings to promote.",
            status_code=status.HTTP_409_CONFLICT,
        )

    # Refuse promote if source has drifted or missing managed resources.
    drifted_keys: list[str] = []
    document: dict[str, Any] = {"version": 1, SettingKind.PROMPTS: {}}
    by_kind: dict[str, list[ManagedSetting]] = {}
    for row in managed_rows:
        by_kind.setdefault(row.kind, []).append(row)

    for kind, rows in sorted(by_kind.items()):
        adapter = get_adapter(kind)
        live_by_key = adapter.read(
            source_ws,
            keys=[r.key for r in rows],
            ids=[r.object_id for r in rows],
        )
        kind_doc: dict[str, Any] = {}
        for row in rows:
            current = live_by_key.get(row.key)
            if current is None or current.ambiguous or current.hash != row.applied_hash:
                drifted_keys.append(f"{kind}/{row.key}")
            kind_doc[row.key] = row.applied_spec
        document[kind] = kind_doc

    if drifted_keys:
        drifted_keys.sort()
        raise WorkspaceConfigError(
            code=ApiErrorCode.SOURCE_DRIFTED,
            message=(
                f"{source_ws.name} has console edits that no plan applied "
                f"({', '.join(drifted_keys)}); plan {source_ws.name} first."
            ),
            status_code=status.HTTP_409_CONFLICT,
            extra={"drifted_keys": drifted_keys},
        )

    source_plan = (
        ConfigPlan.no_workspace_objects.filter(
            workspace=source_ws,
            organization_id=source_ws.organization_id,
            status__in=[PlanStatus.APPLIED, PlanStatus.PARTIALLY_APPLIED],
            deleted=False,
        )
        .order_by("-applied_at", "-created_at")
        .first()
    )
    source_label = (
        f"from {source_ws.name} @ {source_plan.ref}"
        if source_plan is not None
        else f"from {source_ws.name}"
    )
    return create_plan(
        workspace=target_ws,
        user=user,
        document=document,
        origin=PlanOrigin.PROMOTE,
        source_label=source_label,
        source_workspace=source_ws,
        source_plan=source_plan,
    )


def create_rollback_plan(*, plan: ConfigPlan, user: Any) -> ConfigPlan:
    """Build a rollback plan with explicit inverse ops for ``plan``'s applied items."""
    recover_stale_applying_plans(plan.workspace)
    if plan.origin == PlanOrigin.ROLLBACK:
        raise WorkspaceConfigError(
            code=ApiErrorCode.NOTHING_TO_ROLL_BACK,
            message="Rollback plans cannot be rolled back; run fagi settings plan instead.",
            status_code=status.HTTP_409_CONFLICT,
        )
    if plan.status not in (PlanStatus.APPLIED, PlanStatus.PARTIALLY_APPLIED):
        raise WorkspaceConfigError(
            code=ApiErrorCode.NOTHING_TO_ROLL_BACK,
            message="Only applied or partially applied plans can be rolled back.",
            status_code=status.HTTP_409_CONFLICT,
        )

    later_ref, later_origin, overlap = find_superseding_plan(plan)
    if later_ref is not None:
        if later_origin == PlanOrigin.ROLLBACK:
            superseded_msg = (
                f"{later_ref} already rolled back {', '.join(overlap)} after {plan.ref}; "
                "run fagi settings plan to make further changes."
            )
        else:
            superseded_msg = (
                f"{later_ref} changed {', '.join(overlap)} after {plan.ref}; "
                f"roll back {later_ref} first."
            )
        raise WorkspaceConfigError(
            code=ApiErrorCode.SUPERSEDED,
            message=superseded_msg,
            status_code=status.HTTP_409_CONFLICT,
            extra={"superseded_by": later_ref, "keys": overlap},
        )

    applied_results = [r for r in (plan.results or []) if r.get("status") == "applied"]
    changes_by_pair = {(c["kind"], c["key"]): c for c in (plan.changes or [])}

    inverse_changes: list[PlanChange] = []
    # Reverse applied order so unwind mirrors application.
    for res in reversed(applied_results):
        kind = res["kind"]
        key = res["key"]
        orig = changes_by_pair.get((kind, key))
        if orig is None:
            continue
        adapter = get_adapter(kind)
        orig_op = orig["op"]

        if orig_op in ("revert", "restore", "release"):
            continue
        if not adapter.is_change_reversible(orig):
            continue

        after_hash = res.get("after_hash") or ABSENT_HASH
        if orig_op == "add":
            obj_id = res.get("object_id")
            if not obj_id:
                continue
            reversible, undo_note = adapter.undo("remove")
            inverse_changes.append(
                {
                    "kind": kind,
                    "key": key,
                    "op": "remove",
                    "summary": f"Remove prompt added by {plan.ref}",
                    "object_id": obj_id,
                    "base_hash": after_hash,
                    "target_hash": ABSENT_HASH,
                    "before_spec": None,
                    "before_version_id": None,
                    "removed_at": None,
                    "reversible": reversible,
                    "undo_note": undo_note,
                    "drift": False,
                }
            )
        elif orig_op == "change":
            obj_id = orig.get("object_id") or res.get("object_id")
            before_ver_id = orig.get("before_version_id")
            if not obj_id or not before_ver_id:
                continue
            reversible, undo_note = adapter.undo("revert")
            inverse_changes.append(
                {
                    "kind": kind,
                    "key": key,
                    "op": "revert",
                    "summary": "Restore previous default version (no new version created)",
                    "object_id": obj_id,
                    "base_hash": after_hash,
                    "target_hash": orig["base_hash"],
                    "before_spec": orig.get("before_spec"),
                    "before_version_id": before_ver_id,
                    "removed_at": None,
                    "reversible": reversible,
                    "undo_note": undo_note,
                    "drift": False,
                }
            )
        elif orig_op == "remove":
            obj_id = orig.get("object_id")
            removed_at = res.get("removed_at")
            if not obj_id or not removed_at:
                continue
            # Refuse up front if another live resource now owns this name.
            live_now = adapter.read(plan.workspace, keys=[key]).get(key)
            if live_now is not None:
                raise WorkspaceConfigError(
                    code=ApiErrorCode.NAME_TAKEN,
                    message=(
                        f"Cannot restore {kind}/{key}: a live resource with that name "
                        "already exists in this workspace."
                    ),
                    status_code=status.HTTP_409_CONFLICT,
                )
            reversible, undo_note = adapter.undo("restore")
            inverse_changes.append(
                {
                    "kind": kind,
                    "key": key,
                    "op": "restore",
                    "summary": "Restore prompt and its versions",
                    "object_id": obj_id,
                    "base_hash": ABSENT_HASH,
                    "target_hash": orig["base_hash"],
                    "before_spec": orig.get("before_spec"),
                    "before_version_id": orig.get("before_version_id"),
                    "removed_at": removed_at,
                    "reversible": reversible,
                    "undo_note": undo_note,
                    "drift": False,
                }
            )
        elif orig_op == "adopt":
            obj_id = orig.get("object_id") or res.get("object_id")
            content_changed = orig.get("base_hash") != orig.get("target_hash")
            before_ver_id = orig.get("before_version_id") if content_changed else None
            reversible, undo_note = adapter.undo("release")
            summary = (
                "Stop managing prompt and restore previous default version"
                if before_ver_id
                else "Stop managing prompt (prompt left unchanged)"
            )
            inverse_changes.append(
                {
                    "kind": kind,
                    "key": key,
                    "op": "release",
                    "summary": summary,
                    "object_id": obj_id,
                    "base_hash": after_hash,
                    "target_hash": orig["base_hash"],
                    "before_spec": orig.get("before_spec"),
                    "before_version_id": before_ver_id,
                    "removed_at": None,
                    "reversible": reversible,
                    "undo_note": undo_note,
                    "drift": False,
                }
            )

    if not inverse_changes:
        raise WorkspaceConfigError(
            code=ApiErrorCode.NOTHING_TO_ROLL_BACK,
            message=f"Plan {plan.ref} has no reversible applied changes to roll back.",
            status_code=status.HTTP_409_CONFLICT,
        )

    return ConfigPlan.no_workspace_objects.create(
        organization_id=plan.organization_id,
        workspace=plan.workspace,
        origin=PlanOrigin.ROLLBACK,
        source_label=f"Rollback {plan.ref}",
        source_workspace=None,
        source_plan=plan,
        document={},
        changes=inverse_changes,
        results=[],
        status=PlanStatus.PENDING,
        created_by=user,
    )


def _upsert_managed_setting(
    *,
    plan: ConfigPlan,
    kind: str,
    key: str,
    object_id: UUID,
    applied_spec: dict[str, Any],
    applied_hash: str,
) -> None:
    existing = ManagedSetting.no_workspace_objects.filter(
        workspace=plan.workspace,
        organization_id=plan.organization_id,
        kind=kind,
        key=key,
        deleted=False,
    ).first()
    if existing is not None:
        existing.object_id = object_id
        existing.applied_spec = applied_spec
        existing.applied_hash = applied_hash
        existing.last_plan = plan
        existing.save(
            update_fields=[
                "object_id",
                "applied_spec",
                "applied_hash",
                "last_plan",
                "updated_at",
            ]
        )
        return

    ManagedSetting.no_workspace_objects.create(
        organization_id=plan.organization_id,
        workspace=plan.workspace,
        kind=kind,
        key=key,
        object_id=object_id,
        applied_spec=applied_spec,
        applied_hash=applied_hash,
        last_plan=plan,
    )


def _soft_delete_managed_setting(*, plan: ConfigPlan, kind: str, key: str) -> None:
    ManagedSetting.no_workspace_objects.filter(
        workspace=plan.workspace,
        organization_id=plan.organization_id,
        kind=kind,
        key=key,
        deleted=False,
    ).update(deleted=True, deleted_at=timezone.now())


def _apply_single_change(
    *,
    plan: ConfigPlan,
    ctx: ApplyCtx,
    change: PlanChange,
) -> ChangeResult:
    kind = change["kind"]
    key = change["key"]
    op = change["op"]
    adapter = get_adapter(kind)
    desired_spec = ((plan.document or {}).get(kind) or {}).get(key)

    if op == "add":
        if desired_spec is None:
            raise ApplyItemError("invalid_document", "Missing desired spec for add.")
        outcome = adapter.create(ctx, key, desired_spec)
        after_hash = canonical_hash(desired_spec)
        _upsert_managed_setting(
            plan=plan,
            kind=kind,
            key=key,
            object_id=outcome.object_id,
            applied_spec=desired_spec,
            applied_hash=after_hash,
        )
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": str(outcome.object_id),
            "after_hash": after_hash,
            "new_version_id": (
                str(outcome.new_version_id) if outcome.new_version_id else None
            ),
            "removed_at": None,
        }

    if op == "change":
        if desired_spec is None:
            raise ApplyItemError("invalid_document", "Missing desired spec for change.")
        current = adapter.read(plan.workspace, keys=[key]).get(key)
        if current is None or current.object_id is None:
            raise ApplyItemError("not_found", f"{kind}/{key} no longer exists.")
        after_hash = canonical_hash(desired_spec)
        new_version_id: str | None = None
        if current.hash != after_hash:
            outcome = adapter.update(ctx, current, desired_spec)
            new_version_id = (
                str(outcome.new_version_id) if outcome.new_version_id else None
            )
            object_id = outcome.object_id
        else:
            object_id = current.object_id
        _upsert_managed_setting(
            plan=plan,
            kind=kind,
            key=key,
            object_id=object_id,
            applied_spec=desired_spec,
            applied_hash=after_hash,
        )
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": str(object_id),
            "after_hash": after_hash,
            "new_version_id": new_version_id,
            "removed_at": None,
        }

    if op == "adopt":
        if desired_spec is None:
            raise ApplyItemError("invalid_document", "Missing desired spec for adopt.")
        current = adapter.read(plan.workspace, keys=[key]).get(key)
        if current is None or current.object_id is None:
            raise ApplyItemError("not_found", f"{kind}/{key} no longer exists.")
        after_hash = canonical_hash(desired_spec)
        new_version_id = None
        if current.hash != after_hash:
            outcome = adapter.update(ctx, current, desired_spec)
            new_version_id = (
                str(outcome.new_version_id) if outcome.new_version_id else None
            )
            object_id = outcome.object_id
        else:
            object_id = current.object_id
        _upsert_managed_setting(
            plan=plan,
            kind=kind,
            key=key,
            object_id=object_id,
            applied_spec=desired_spec,
            applied_hash=after_hash,
        )
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": str(object_id),
            "after_hash": after_hash,
            "new_version_id": new_version_id,
            "removed_at": None,
        }

    if op == "remove":
        current = adapter.read(plan.workspace, keys=[key]).get(key)
        removed_at_iso: str | None = None
        obj_id_str = change.get("object_id")
        if current is not None and current.object_id is not None:
            removed_at = adapter.remove(ctx, current)
            removed_at_iso = removed_at.isoformat()
            obj_id_str = str(current.object_id)
        _soft_delete_managed_setting(plan=plan, kind=kind, key=key)
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": obj_id_str,
            "after_hash": ABSENT_HASH,
            "new_version_id": None,
            "removed_at": removed_at_iso,
        }

    if op == "revert":
        obj_id_str = change.get("object_id")
        before_ver_str = change.get("before_version_id")
        if not obj_id_str or not before_ver_str:
            raise ApplyItemError(
                "version_not_found",
                "Missing target version reference for rollback.",
            )
        obj_id = UUID(obj_id_str)
        adapter.revert(
            ctx,
            obj_id,
            UUID(before_ver_str),
            before_spec=change.get("before_spec"),
        )
        reverted = adapter.read_by_id(plan.workspace, obj_id)
        restored_spec = (
            reverted.spec
            if reverted is not None and reverted.spec is not None
            else (change.get("before_spec") or {})
        )
        restored_hash = (
            reverted.hash
            if reverted is not None and reverted.hash is not None
            else change["target_hash"]
        )
        _upsert_managed_setting(
            plan=plan,
            kind=kind,
            key=key,
            object_id=obj_id,
            applied_spec=restored_spec,
            applied_hash=restored_hash,
        )
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": str(obj_id),
            "after_hash": restored_hash,
            "new_version_id": None,
            "removed_at": None,
        }

    if op == "restore":
        obj_id_str = change.get("object_id")
        removed_at_str = change.get("removed_at")
        if not obj_id_str or not removed_at_str:
            raise ApplyItemError("not_found", "Missing removal record for restore.")
        obj_id = UUID(obj_id_str)
        removed_at = datetime.fromisoformat(removed_at_str)
        adapter.restore(ctx, key, obj_id, removed_at)
        restored = adapter.read_by_id(plan.workspace, obj_id)
        restored_spec = (
            restored.spec
            if restored is not None and restored.spec is not None
            else (change.get("before_spec") or {})
        )
        restored_hash = (
            restored.hash
            if restored is not None and restored.hash is not None
            else change["target_hash"]
        )
        _upsert_managed_setting(
            plan=plan,
            kind=kind,
            key=key,
            object_id=obj_id,
            applied_spec=restored_spec,
            applied_hash=restored_hash,
        )
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": str(obj_id),
            "after_hash": restored_hash,
            "new_version_id": None,
            "removed_at": None,
        }

    if op == "release":
        obj_id_str = change.get("object_id")
        before_ver_str = change.get("before_version_id")
        if obj_id_str and before_ver_str:
            adapter.revert(
                ctx,
                UUID(obj_id_str),
                UUID(before_ver_str),
                before_spec=change.get("before_spec"),
            )
        _soft_delete_managed_setting(plan=plan, kind=kind, key=key)
        return {
            "kind": kind,
            "key": key,
            "status": "applied",
            "error_code": None,
            "message": None,
            "object_id": obj_id_str,
            "after_hash": change["target_hash"],
            "new_version_id": None,
            "removed_at": None,
        }

    raise ApplyItemError("invalid_op", f"Unsupported operation '{op}'.")


def apply_plan(
    *,
    plan: ConfigPlan,
    workspace: Any,
    user: Any,
    acknowledge_irreversible: bool = False,
) -> ConfigPlan:
    """Execute a pending ConfigPlan against ``workspace`` with stale & lock guards."""
    recover_stale_applying_plans(workspace)

    if plan.workspace_id != workspace.id:
        raise WorkspaceConfigError(
            code=ApiErrorCode.WORKSPACE_MISMATCH,
            message=(
                f"Plan {plan.ref} targets workspace '{plan.workspace.name}', "
                f"not '{workspace.name}'."
            ),
            status_code=status.HTTP_409_CONFLICT,
        )

    if not can_apply_workspace_settings(user, plan.workspace):
        raise WorkspaceConfigError(
            code=ApiErrorCode.PERMISSION_DENIED,
            message="Workspace admin or organization admin access is required to apply settings plans.",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    plan.refresh_from_db()
    if plan.status == PlanStatus.APPLYING:
        raise WorkspaceConfigError(
            code=ApiErrorCode.APPLY_IN_PROGRESS,
            message="Another settings plan is currently applying in this workspace.",
            status_code=status.HTTP_409_CONFLICT,
        )
    if plan.status != PlanStatus.PENDING:
        raise WorkspaceConfigError(
            code=ApiErrorCode.PLAN_ALREADY_APPLIED,
            message=f"Plan {plan.ref} has already been applied ({plan.status}).",
            status_code=status.HTTP_409_CONFLICT,
            extra={
                "plan_status": plan.status,
                "results": list(plan.results or []),
            },
        )

    changes: list[PlanChange] = list(plan.changes or [])
    has_irreversible = any(not c.get("reversible", True) for c in changes)
    if has_irreversible and not acknowledge_irreversible:
        raise WorkspaceConfigError(
            code=ApiErrorCode.IRREVERSIBLE_NOT_ACKNOWLEDGED,
            message="This plan includes an irreversible change. Confirm it before applying.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    now = timezone.now()
    try:
        with transaction.atomic():
            updated = ConfigPlan.no_workspace_objects.filter(
                id=plan.id,
                status=PlanStatus.PENDING,
            ).update(status=PlanStatus.APPLYING, apply_started_at=now)
    except IntegrityError as exc:
        raise WorkspaceConfigError(
            code=ApiErrorCode.APPLY_IN_PROGRESS,
            message="Another settings plan is currently applying in this workspace.",
            status_code=status.HTTP_409_CONFLICT,
        ) from exc

    if updated == 0:
        plan.refresh_from_db()
        if plan.status == PlanStatus.APPLYING:
            raise WorkspaceConfigError(
                code=ApiErrorCode.APPLY_IN_PROGRESS,
                message="Another settings plan is currently applying in this workspace.",
                status_code=status.HTTP_409_CONFLICT,
            )
        raise WorkspaceConfigError(
            code=ApiErrorCode.PLAN_ALREADY_APPLIED,
            message=f"Plan {plan.ref} has already been applied ({plan.status}).",
            status_code=status.HTTP_409_CONFLICT,
            extra={
                "plan_status": plan.status,
                "results": list(plan.results or []),
            },
        )

    # Re-check staleness while holding the workspace apply lock.
    # Release the lock back to PENDING on any error so a transient failure cannot wedge the workspace.
    try:
        plan.status = PlanStatus.PENDING
        stale_items = compute_staleness(plan)
    except Exception:
        ConfigPlan.no_workspace_objects.filter(id=plan.id).update(
            status=PlanStatus.PENDING,
            apply_started_at=None,
        )
        raise

    if stale_items:
        ConfigPlan.no_workspace_objects.filter(id=plan.id).update(
            status=PlanStatus.PENDING,
            apply_started_at=None,
        )
        raise WorkspaceConfigError(
            code=ApiErrorCode.PLAN_STALE,
            message="This plan is out of date because the workspace changed. Run plan again.",
            status_code=status.HTTP_409_CONFLICT,
            extra={"stale_items": stale_items},
        )

    plan.status = PlanStatus.APPLYING
    ctx = ApplyCtx(
        organization=plan.organization,
        workspace=plan.workspace,
        user=user,
        plan_id=plan.id,
        plan_ref=plan.ref,
    )

    results: list[ChangeResult] = []
    failed_index: int | None = None

    for idx, change in enumerate(changes):
        try:
            with transaction.atomic():
                item_result = _apply_single_change(plan=plan, ctx=ctx, change=change)
                next_results = [*results, item_result]
                ConfigPlan.no_workspace_objects.filter(id=plan.id).update(
                    results=next_results
                )
            results = next_results
        except ApplyItemError as exc:
            failed_index = idx
            results.append(
                {
                    "kind": change["kind"],
                    "key": change["key"],
                    "status": "failed",
                    "error_code": exc.code,
                    "message": exc.message,
                    "object_id": change.get("object_id"),
                    "after_hash": None,
                    "new_version_id": None,
                    "removed_at": None,
                }
            )
            break
        except Exception as exc:
            failed_index = idx
            logger.exception(
                "workspace_settings_apply_item_error",
                plan_ref=plan.ref,
                workspace_id=str(plan.workspace_id),
                kind=change["kind"],
                key=change["key"],
                error_type=type(exc).__name__,
            )
            results.append(
                {
                    "kind": change["kind"],
                    "key": change["key"],
                    "status": "failed",
                    "error_code": "apply_failed",
                    "message": "Could not apply this setting. Plan again and retry.",
                    "object_id": change.get("object_id"),
                    "after_hash": None,
                    "new_version_id": None,
                    "removed_at": None,
                }
            )
            break

    if failed_index is not None:
        for remaining in changes[failed_index + 1 :]:
            results.append(
                {
                    "kind": remaining["kind"],
                    "key": remaining["key"],
                    "status": "not_started",
                    "error_code": None,
                    "message": None,
                    "object_id": remaining.get("object_id"),
                    "after_hash": None,
                    "new_version_id": None,
                    "removed_at": None,
                }
            )

    applied_count = sum(1 for r in results if r["status"] == "applied")
    failed_count = sum(1 for r in results if r["status"] == "failed")
    not_started_count = sum(1 for r in results if r["status"] == "not_started")

    if failed_count == 0:
        final_status = PlanStatus.APPLIED
    elif applied_count > 0:
        final_status = PlanStatus.PARTIALLY_APPLIED
    else:
        final_status = PlanStatus.FAILED

    finished_at = timezone.now()
    ConfigPlan.no_workspace_objects.filter(id=plan.id).update(
        status=final_status,
        results=results,
        applied_by=user,
        applied_at=finished_at,
    )
    plan.refresh_from_db()

    logger.info(
        "workspace_settings_applied",
        plan_ref=plan.ref,
        workspace_id=str(plan.workspace_id),
        organization_id=str(plan.organization_id),
        origin=plan.origin,
        status=final_status,
        applied_count=applied_count,
        failed_count=failed_count,
        not_started_count=not_started_count,
    )
    return plan
