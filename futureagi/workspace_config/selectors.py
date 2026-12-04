"""Read-side selectors for workspace settings as code."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from django.db.models import Q
from django.utils import timezone
from rest_framework import status

from tfc.utils.api_errors import ApiErrorCode
from workspace_config.adapters import ADAPTERS, get_adapter
from workspace_config.adapters.base import canonical_hash
from workspace_config.models import ConfigPlan, ManagedSetting, format_plan_ref
from workspace_config.permissions import can_read_workspace_settings
from workspace_config.types import (
    ABSENT_HASH,
    STALE_APPLYING_TIMEOUT,
    ChangeResult,
    ManagedSettingItemPayload,
    ManagedState,
    PlanChange,
    PlanListPayload,
    PlanOrigin,
    PlanPayload,
    PlanStatus,
    PlanSummary,
    SettingKind,
    StaleItem,
    UserSummaryPayload,
    WorkspaceConfigError,
    WorkspaceSettingsDocumentPayload,
    WorkspaceStatePayload,
)

SHORT_REF_PATTERN = re.compile(r"^plan-([0-9a-f]{8})$")


def recover_stale_applying_plans(workspace: Any) -> int:
    """Mark any ``applying`` plan older than 15 minutes as ``failed``."""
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


def _ref_filter(ref: str) -> Q | None:
    cleaned = ref.strip().lower()
    if not cleaned:
        return None
    short_match = SHORT_REF_PATTERN.match(cleaned)
    if short_match:
        prefix = short_match.group(1)
        low = UUID(f"{prefix}{'0' * 24}")
        high = UUID(f"{prefix}{'f' * 24}")
        return Q(id__gte=low, id__lte=high)
    try:
        parsed = UUID(cleaned)
        return Q(id=parsed)
    except ValueError:
        return None


def resolve_plan_ref(
    workspace: Any,
    ref: str,
    *,
    allow_org_mismatch_check: bool = False,
    user: Any = None,
) -> ConfigPlan:
    """Resolve a plan by full UUID or ``plan-xxxxxxxx`` short ref.

    Raises 404 when absent, 409 ``ambiguous_plan_ref`` when a short prefix hits
    multiple plans, and (when ``allow_org_mismatch_check=True``) 409
    ``workspace_mismatch`` when the plan exists in another workspace of the
    same organization.
    """
    id_q = _ref_filter(ref)
    if id_q is None:
        raise WorkspaceConfigError(
            code=ApiErrorCode.NOT_FOUND,
            message=f"Plan '{ref}' was not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    ws_matches = list(
        ConfigPlan.no_workspace_objects.filter(
            id_q,
            workspace=workspace,
            organization_id=workspace.organization_id,
            deleted=False,
        ).select_related(
            "workspace",
            "source_workspace",
            "source_plan",
            "created_by",
            "applied_by",
        )[:2]
    )
    if len(ws_matches) > 1:
        raise WorkspaceConfigError(
            code=ApiErrorCode.AMBIGUOUS_PLAN_REF,
            message=f"Multiple plans match '{ref}'. Pass the full plan UUID.",
            status_code=status.HTTP_409_CONFLICT,
        )
    if len(ws_matches) == 1:
        return ws_matches[0]

    if allow_org_mismatch_check:
        org_matches = list(
            ConfigPlan.no_workspace_objects.filter(
                id_q,
                organization_id=workspace.organization_id,
                deleted=False,
            ).select_related("workspace", "workspace__organization")[:2]
        )
        if len(org_matches) > 1:
            raise WorkspaceConfigError(
                code=ApiErrorCode.AMBIGUOUS_PLAN_REF,
                message=f"Multiple plans match '{ref}'. Pass the full plan UUID.",
                status_code=status.HTTP_409_CONFLICT,
            )
        if len(org_matches) == 1:
            target = org_matches[0]
            if user is None or can_read_workspace_settings(user, target.workspace):
                raise WorkspaceConfigError(
                    code=ApiErrorCode.WORKSPACE_MISMATCH,
                    message=(
                        f"Plan {target.ref} targets workspace '{target.workspace.name}', "
                        f"not '{workspace.name}'."
                    ),
                    status_code=status.HTTP_409_CONFLICT,
                )

    raise WorkspaceConfigError(
        code=ApiErrorCode.NOT_FOUND,
        message=f"Plan '{ref}' was not found in this workspace.",
        status_code=status.HTTP_404_NOT_FOUND,
    )


def summarize_changes(changes: list[PlanChange]) -> PlanSummary:
    add_count = 0
    change_count = 0
    remove_count = 0
    adopt_count = 0
    for item in changes:
        op = item["op"]
        if op in ("add", "restore"):
            add_count += 1
        elif op in ("change", "revert"):
            change_count += 1
        elif op in ("remove", "release"):
            remove_count += 1
        elif op == "adopt":
            adopt_count += 1
    return {
        "add": add_count,
        "change": change_count,
        "remove": remove_count,
        "adopt": adopt_count,
    }


def compute_diff_changes(
    workspace: Any,
    normalized_document: dict[str, Any],
) -> list[PlanChange]:
    """Compute the deterministic ordered diff between ``normalized_document`` and live workspace state."""
    managed_rows = list(
        ManagedSetting.no_workspace_objects.filter(
            workspace=workspace,
            organization_id=workspace.organization_id,
            deleted=False,
        ).select_related("last_plan")
    )
    non_removes: list[PlanChange] = []
    removes: list[PlanChange] = []

    for kind in sorted(ADAPTERS.keys()):
        adapter = get_adapter(kind)
        desired_map: dict[str, dict[str, Any]] = normalized_document.get(kind, {}) or {}
        managed_by_key = {m.key: m for m in managed_rows if m.kind == kind}

        all_keys = set(desired_map.keys()) | set(managed_by_key.keys())
        all_ids = {m.object_id for m in managed_by_key.values()}
        live_by_key = adapter.read(workspace, keys=all_keys, ids=all_ids)

        for key in sorted(all_keys):
            live = live_by_key.get(key)
            if live is not None and live.ambiguous:
                ids_str = ", ".join(live.ambiguous_ids)
                raise WorkspaceConfigError(
                    code=ApiErrorCode.AMBIGUOUS_NAME,
                    message=(
                        f"Multiple live {kind} are named '{key}' in this workspace "
                        f"({ids_str}); rename one before planning."
                    ),
                    status_code=status.HTTP_409_CONFLICT,
                    extra={
                        "kind": kind,
                        "key": key,
                        "object_ids": list(live.ambiguous_ids),
                    },
                )

        for key in sorted(desired_map.keys()):
            spec = desired_map[key]
            target_hash = canonical_hash(spec)
            managed = managed_by_key.get(key)
            current = live_by_key.get(key)

            if current is None:
                drift = managed is not None
                drift_note = (
                    f"Deleted in console since {managed.last_plan.ref}"
                    if managed is not None and managed.last_plan is not None
                    else ("Deleted in console" if managed is not None else None)
                )
                reversible, undo_note = adapter.undo("add")
                non_removes.append(
                    {
                        "kind": kind,
                        "key": key,
                        "op": "add",
                        "summary": adapter.describe_change(
                            "add", None, spec, drift_note=drift_note
                        ),
                        "object_id": None,
                        "base_hash": ABSENT_HASH,
                        "target_hash": target_hash,
                        "before_spec": None,
                        "before_version_id": None,
                        "removed_at": None,
                        "reversible": reversible,
                        "undo_note": undo_note,
                        "drift": drift,
                    }
                )
                continue

            assert current.hash is not None
            if managed is None:
                content_changed = current.hash != target_hash
                reversible, undo_note = adapter.undo(
                    "adopt",
                    before_version_label=current.version_label,
                    content_changed=content_changed,
                )
                non_removes.append(
                    {
                        "kind": kind,
                        "key": key,
                        "op": "adopt",
                        "summary": adapter.describe_change("adopt", current.spec, spec),
                        "object_id": str(current.object_id)
                        if current.object_id
                        else None,
                        "base_hash": current.hash,
                        "target_hash": target_hash,
                        "before_spec": current.spec,
                        "before_version_id": (
                            str(current.version_id) if current.version_id else None
                        ),
                        "removed_at": None,
                        "reversible": reversible,
                        "undo_note": undo_note,
                        "drift": False,
                    }
                )
                continue

            drifted = current.hash != managed.applied_hash
            if current.hash == target_hash and not drifted:
                continue

            drift_note = None
            if drifted:
                last_ref = (
                    managed.last_plan.ref
                    if managed.last_plan is not None
                    else "the last plan"
                )
                drift_note = (
                    f"Edited in the console since {last_ref}; "
                    "applying puts the file's value back"
                )
            reversible, undo_note = adapter.undo(
                "change", before_version_label=current.version_label
            )
            non_removes.append(
                {
                    "kind": kind,
                    "key": key,
                    "op": "change",
                    "summary": adapter.describe_change(
                        "change", current.spec, spec, drift_note=drift_note
                    ),
                    "object_id": str(current.object_id) if current.object_id else None,
                    "base_hash": current.hash,
                    "target_hash": target_hash,
                    "before_spec": current.spec,
                    "before_version_id": (
                        str(current.version_id) if current.version_id else None
                    ),
                    "removed_at": None,
                    "reversible": reversible,
                    "undo_note": undo_note,
                    "drift": drifted,
                }
            )

        for key in sorted(set(managed_by_key.keys()) - set(desired_map.keys())):
            managed = managed_by_key[key]
            current = live_by_key.get(key)
            if current is None:
                reversible, undo_note = adapter.undo("release")
                removes.append(
                    {
                        "kind": kind,
                        "key": key,
                        "op": "remove",
                        "summary": "Already deleted in console; removing from managed settings",
                        "object_id": str(managed.object_id),
                        "base_hash": ABSENT_HASH,
                        "target_hash": ABSENT_HASH,
                        "before_spec": managed.applied_spec,
                        "before_version_id": None,
                        "removed_at": None,
                        "reversible": False,
                        "undo_note": "Already deleted outside settings as code",
                        "drift": True,
                    }
                )
                continue

            assert current.hash is not None
            drifted = current.hash != managed.applied_hash
            reversible, undo_note = adapter.undo("remove")
            removes.append(
                {
                    "kind": kind,
                    "key": key,
                    "op": "remove",
                    "summary": adapter.describe_change("remove", current.spec, None),
                    "object_id": str(current.object_id) if current.object_id else None,
                    "base_hash": current.hash,
                    "target_hash": ABSENT_HASH,
                    "before_spec": current.spec,
                    "before_version_id": (
                        str(current.version_id) if current.version_id else None
                    ),
                    "removed_at": None,
                    "reversible": reversible,
                    "undo_note": undo_note,
                    "drift": drifted,
                }
            )

    non_removes.sort(key=lambda c: (c["kind"], c["key"]))
    removes.sort(key=lambda c: (c["kind"], c["key"]))
    return [*non_removes, *removes]


def find_superseding_plan(plan: ConfigPlan) -> tuple[str | None, list[str]]:
    """Return ``(later_plan_ref, overlapping_keys)`` if a later applied plan touched any key applied by ``plan``."""
    applied_keys = {
        (r["kind"], r["key"])
        for r in (plan.results or [])
        if r.get("status") == "applied"
    }
    if not applied_keys:
        return None, []

    later_qs = ConfigPlan.no_workspace_objects.filter(
        workspace_id=plan.workspace_id,
        organization_id=plan.organization_id,
        status__in=[PlanStatus.APPLIED, PlanStatus.PARTIALLY_APPLIED],
        deleted=False,
    ).exclude(id=plan.id)
    if plan.applied_at is not None:
        later_qs = later_qs.filter(
            Q(applied_at__gt=plan.applied_at)
            | Q(applied_at=plan.applied_at, created_at__gt=plan.created_at)
        )
    else:
        later_qs = later_qs.filter(created_at__gt=plan.created_at)

    for later in later_qs.order_by("-applied_at", "-created_at"):
        later_keys = {
            (r["kind"], r["key"])
            for r in (later.results or [])
            if r.get("status") == "applied"
        }
        overlap = sorted(f"{k}/{key}" for k, key in (applied_keys & later_keys))
        if overlap:
            return later.ref, overlap
    return None, []


def compute_staleness(plan: ConfigPlan) -> list[StaleItem]:
    """Check whether a pending plan still matches live workspace state."""
    if plan.status != PlanStatus.PENDING:
        return []

    stale: list[StaleItem] = []

    if plan.origin == PlanOrigin.ROLLBACK:
        if plan.source_plan is not None:
            later_ref, overlap = find_superseding_plan(plan.source_plan)
            if later_ref is not None:
                for path in overlap:
                    kind, _, key = path.partition("/")
                    stale.append(
                        {
                            "kind": kind,
                            "key": key,
                            "reason": f"{later_ref} changed this setting after; roll back {later_ref} first.",
                        }
                    )
                return stale

        changes_by_kind: dict[str, list[PlanChange]] = {}
        for change in plan.changes or []:
            changes_by_kind.setdefault(change["kind"], []).append(change)

        for kind, kind_changes in changes_by_kind.items():
            adapter = get_adapter(kind)
            live_by_key = adapter.read(
                plan.workspace,
                keys=[c["key"] for c in kind_changes],
            )
            for change in kind_changes:
                live = live_by_key.get(change["key"])
                if live is not None and live.ambiguous:
                    stale.append(
                        {
                            "kind": kind,
                            "key": change["key"],
                            "reason": "Multiple prompts share this name in the workspace.",
                        }
                    )
                    continue
                live_hash = (
                    live.hash
                    if live is not None and live.hash is not None
                    else ABSENT_HASH
                )
                if live_hash != change["base_hash"]:
                    stale.append(
                        {
                            "kind": kind,
                            "key": change["key"],
                            "reason": "Edited in the workspace after this rollback plan was created.",
                        }
                    )
        return stale

    try:
        fresh_changes = compute_diff_changes(plan.workspace, plan.document or {})
    except WorkspaceConfigError as exc:
        if exc.code == ApiErrorCode.AMBIGUOUS_NAME:
            return [
                {
                    "kind": str(exc.extra.get("kind", SettingKind.PROMPTS)),
                    "key": str(exc.extra.get("key", "")),
                    "reason": exc.message,
                }
            ]
        raise

    planned_map = {(c["kind"], c["key"]): c for c in (plan.changes or [])}
    fresh_map = {(c["kind"], c["key"]): c for c in fresh_changes}

    for pair in sorted(set(planned_map.keys()) | set(fresh_map.keys())):
        kind, key = pair
        old = planned_map.get(pair)
        new = fresh_map.get(pair)
        if old is None and new is not None:
            stale.append(
                {
                    "kind": kind,
                    "key": key,
                    "reason": "Changed in the workspace after this plan was created.",
                }
            )
        elif old is not None and new is None:
            stale.append(
                {
                    "kind": kind,
                    "key": key,
                    "reason": "Workspace already matches or no longer needs this change.",
                }
            )
        elif old is not None and new is not None:
            old_sig = (old["op"], old["base_hash"], old["target_hash"])
            new_sig = (new["op"], new["base_hash"], new["target_hash"])
            if old_sig != new_sig:
                if old["op"] == "add" and new["op"] == "adopt":
                    reason = "A setting with this name was created after the plan."
                else:
                    reason = "Changed in the workspace after this plan was created."
                stale.append({"kind": kind, "key": key, "reason": reason})

    return stale


def _user_summary(user: Any) -> UserSummaryPayload | None:
    if user is None:
        return None
    display = (
        (getattr(user, "name", "") or "").strip()
        or (getattr(user, "email", "") or "").strip()
        or str(user.id)
    )
    return {"id": str(user.id), "name": display}


def _can_plan_be_rolled_back(plan: ConfigPlan) -> bool:
    if plan.origin == PlanOrigin.ROLLBACK:
        return False
    if plan.status not in (PlanStatus.APPLIED, PlanStatus.PARTIALLY_APPLIED):
        return False
    applied_pairs = {
        (r["kind"], r["key"])
        for r in (plan.results or [])
        if r.get("status") == "applied"
    }
    if not applied_pairs:
        return False
    changes_by_pair = {(c["kind"], c["key"]): c for c in (plan.changes or [])}
    has_reversible = False
    for pair in applied_pairs:
        change = changes_by_pair.get(pair)
        if change is None:
            continue
        if change["op"] in ("revert", "restore", "release"):
            continue
        adapter = get_adapter(change["kind"])
        if adapter.is_change_reversible(change):
            has_reversible = True
            break
    if not has_reversible:
        return False
    later_ref, _ = find_superseding_plan(plan)
    return later_ref is None


def serialize_plan_payload(
    plan: ConfigPlan,
    *,
    include_staleness: bool = True,
    include_rollback_check: bool = True,
) -> PlanPayload:
    changes: list[PlanChange] = list(plan.changes or [])
    results: list[ChangeResult] = list(plan.results or [])
    stale_items = compute_staleness(plan) if include_staleness else []
    can_rollback = _can_plan_be_rolled_back(plan) if include_rollback_check else False
    return {
        "id": str(plan.id),
        "ref": plan.ref,
        "workspace": {
            "id": str(plan.workspace_id),
            "name": plan.workspace.name,
        },
        "origin": plan.origin,
        "source_label": plan.source_label or "",
        "source_workspace": (
            {
                "id": str(plan.source_workspace_id),
                "name": plan.source_workspace.name,
            }
            if plan.source_workspace is not None
            else None
        ),
        "source_plan_ref": (
            plan.source_plan.ref if plan.source_plan is not None else None
        ),
        "status": plan.status,
        "summary": summarize_changes(changes),
        "has_irreversible": any(not c.get("reversible", True) for c in changes),
        "can_rollback": can_rollback,
        "changes": changes,
        "results": results,
        "is_stale": len(stale_items) > 0,
        "stale_items": stale_items,
        "created_by": _user_summary(plan.created_by),
        "created_at": plan.created_at,
        "applied_by": _user_summary(plan.applied_by),
        "applied_at": plan.applied_at,
    }


def get_plan(workspace: Any, ref: str) -> PlanPayload:
    recover_stale_applying_plans(workspace)
    plan = resolve_plan_ref(workspace, ref)
    return serialize_plan_payload(plan, include_staleness=True)


def list_plans(
    workspace: Any,
    *,
    applied_only: bool = False,
    status_filter: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> PlanListPayload:
    recover_stale_applying_plans(workspace)
    qs = ConfigPlan.no_workspace_objects.filter(
        workspace=workspace,
        organization_id=workspace.organization_id,
        deleted=False,
    ).select_related(
        "workspace",
        "source_workspace",
        "source_plan",
        "created_by",
        "applied_by",
    )
    if applied_only:
        qs = qs.filter(
            status__in=[PlanStatus.APPLIED, PlanStatus.PARTIALLY_APPLIED]
        ).order_by("-applied_at", "-created_at")
    elif status_filter:
        qs = qs.filter(status=status_filter).order_by("-created_at")
    else:
        qs = qs.order_by("-created_at")

    total = qs.count()
    page = list(qs[offset : offset + limit])
    return {
        "count": total,
        "results": [
            serialize_plan_payload(
                plan,
                include_staleness=(plan.status == PlanStatus.PENDING),
                include_rollback_check=(
                    plan.status in (PlanStatus.APPLIED, PlanStatus.PARTIALLY_APPLIED)
                ),
            )
            for plan in page
        ],
    }


def get_state(workspace: Any) -> WorkspaceStatePayload:
    recover_stale_applying_plans(workspace)
    managed_rows = list(
        ManagedSetting.no_workspace_objects.filter(
            workspace=workspace,
            organization_id=workspace.organization_id,
            deleted=False,
        )
        .select_related("last_plan")
        .order_by("kind", "key")
    )

    items: list[ManagedSettingItemPayload] = []
    prompts_doc: dict[str, dict[str, Any]] = {}

    by_kind: dict[str, list[ManagedSetting]] = {}
    for row in managed_rows:
        by_kind.setdefault(row.kind, []).append(row)

    for kind, rows in sorted(by_kind.items()):
        adapter = get_adapter(kind)
        live_by_key = adapter.read(
            workspace,
            keys=[r.key for r in rows],
            ids=[r.object_id for r in rows],
        )
        kind_doc: dict[str, dict[str, Any]] = {}
        for row in rows:
            current = live_by_key.get(row.key)
            state: ManagedState
            if current is None:
                state = "missing"
            elif current.ambiguous or current.hash != row.applied_hash:
                state = "drift"
            else:
                state = "in_sync"

            last_plan_ref = (
                format_plan_ref(row.last_plan_id) if row.last_plan_id else None
            )
            items.append(
                {
                    "kind": row.kind,
                    "key": row.key,
                    "object_id": str(row.object_id),
                    "state": state,
                    "last_plan": last_plan_ref,
                }
            )
            kind_doc[row.key] = row.applied_spec
        if kind == SettingKind.PROMPTS:
            prompts_doc = kind_doc

    document: WorkspaceSettingsDocumentPayload = {
        "version": 1,
        "prompts": prompts_doc,
    }
    return {
        "workspace": {
            "id": str(workspace.id),
            "name": workspace.name,
        },
        "items": items,
        "document": document,
    }
