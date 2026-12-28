"""Keep per-key and per-owner budgets following their keys across renames and creations."""

from __future__ import annotations

import copy
from typing import Any

from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.services import org_config_writer
from agentcc.services.budget_validation import (
    budget_key_identifiers,
    budget_user_identifiers,
)

_KEY_BUCKETS = ("keys", "key_limits")


class _NoBudgetChange(Exception):
    """Raised inside an org-config writer callback when no budget entry changed."""


def active_org_budgets(org: Any) -> dict[str, Any]:
    """Return the active config's ``budgets`` mapping for ``org``, or ``{}``."""
    if org is None:
        return {}
    budgets = (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization_id=getattr(org, "id", org),
            is_active=True,
            deleted=False,
        )
        .values_list("budgets", flat=True)
        .first()
    )
    return budgets if isinstance(budgets, dict) else {}


def key_name_budget_conflict(
    org: Any,
    new_name: str,
    *,
    allow_name: str | None = None,
) -> str | None:
    """Return an error if ``new_name`` matches an existing key budget entry.

    Prevents a renamed or newly created key from activating a stored key budget
    entry (whether dormant or belonging to another key). Keeping the same name
    on an edit or key rotation (``allow_name``) is permitted.
    """
    target = (new_name or "").strip()
    if not target:
        return None
    if allow_name is not None and target == allow_name.strip():
        return None
    if target in budget_key_identifiers(active_org_budgets(org)):
        return (
            f"The key name '{target}' is already used by a key budget. Choose a "
            "different key name, or update that budget to use a gateway key ID first."
        )
    return None


def owner_budget_refusal(
    is_admin: bool,
    org: Any,
    *,
    old_owner: str = "",
    new_owner: str = "",
) -> str | None:
    """Return a 403 reason when a non-admin changes or assigns a budgeted owner."""
    if is_admin:
        return None
    old_norm = (old_owner or "").strip()
    new_norm = (new_owner or "").strip()
    if old_norm == new_norm:
        return None
    user_budgets = budget_user_identifiers(active_org_budgets(org))
    if not user_budgets:
        return None
    if old_norm and old_norm in user_budgets:
        return (
            "Only an organization Owner or Admin can change the owner of a key "
            "when a user budget applies to it."
        )
    if new_norm and new_norm in user_budgets:
        return (
            "Only an organization Owner or Admin can assign an owner that has a "
            "user budget."
        )
    return None


def _has_sibling_with_name(org: Any, name: str, *, exclude_pk: Any) -> bool:
    target = name.strip()
    if not target:
        return False
    siblings = (
        AgentccAPIKey.no_workspace_objects.filter(
            organization_id=getattr(org, "id", org),
            deleted=False,
            status=AgentccAPIKey.ACTIVE,
        )
        .exclude(pk=exclude_pk)
        .values_list("name", flat=True)
    )
    return any((sibling_name or "").strip() == target for sibling_name in siblings)


def _bucket_has_ident(bucket: dict[str, Any], ident: str) -> bool:
    return any(str(k).strip() == ident and v is not None for k, v in bucket.items())


def _rekey_buckets(
    budgets: Any,
    *,
    source_ident: str,
    target_ident: str,
    keep_source: bool,
) -> tuple[Any, bool]:
    """Copy or move ``source_ident`` to ``target_ident`` across key budget buckets."""
    if not isinstance(budgets, dict) or not source_ident or not target_ident:
        return budgets, False
    if source_ident == target_ident:
        return budgets, False
    updated = {**budgets}
    changed = False
    for bucket_name in _KEY_BUCKETS:
        raw_bucket = updated.get(bucket_name)
        if not isinstance(raw_bucket, dict):
            continue
        matches = [
            (raw_key, entry)
            for raw_key, entry in raw_bucket.items()
            if str(raw_key).strip() == source_ident and entry is not None
        ]
        if not matches:
            continue
        if _bucket_has_ident(raw_bucket, target_ident):
            continue
        new_bucket = {**raw_bucket}
        _raw_key, entry = matches[0]
        new_bucket[target_ident] = copy.deepcopy(entry)
        if not keep_source:
            for matched_key, _ in matches:
                new_bucket.pop(matched_key, None)
        updated[bucket_name] = new_bucket
        changed = True
    return updated, changed


def _apply_rekey(
    org: Any,
    *,
    source_ident: str,
    target_ident: str,
    keep_source: bool,
    description: str,
    user: Any = None,
) -> bool:
    if not source_ident or not target_ident or source_ident == target_ident:
        return False
    if source_ident not in budget_key_identifiers(active_org_budgets(org)):
        return False

    def updater(config: AgentccOrgConfig) -> None:
        next_budgets, changed = _rekey_buckets(
            config.budgets,
            source_ident=source_ident,
            target_ident=target_ident,
            keep_source=keep_source,
        )
        if not changed:
            raise _NoBudgetChange
        config.budgets = next_budgets

    try:
        org_config_writer.write_config_version_with(
            org,
            updater,
            description=description,
            user=user,
            ledger_status="unknown",
        )
    except _NoBudgetChange:
        return False
    return True


def prepare_key_budget_before_rename(
    org: Any,
    api_key: AgentccAPIKey,
    old_name: str,
    new_name: str,
    *,
    user: Any = None,
) -> bool:
    """Move a name-keyed budget to ``api_key.gateway_key_id`` before a rename.

    Because the gateway matches ``gateway_key_id`` both before and after the
    rename, moving first leaves no window where the key is unbudgeted. When
    another active key in the organization still shares ``old_name``, the
    original entry is kept for that sibling key while ``api_key`` receives its
    own copy under ``gateway_key_id``.
    """
    old_norm = (old_name or "").strip()
    new_norm = (new_name or "").strip()
    gw_id = (api_key.gateway_key_id or "").strip()
    if not old_norm or old_norm == new_norm or not gw_id:
        return False
    if old_norm not in budget_key_identifiers(active_org_budgets(org)):
        return False
    keep_source = _has_sibling_with_name(org, old_norm, exclude_pk=api_key.pk)
    return _apply_rekey(
        org,
        source_ident=old_norm,
        target_ident=gw_id,
        keep_source=keep_source,
        description="Follow key budget across key rename",
        user=user,
    )


def follow_key_budget_after_rename(
    org: Any,
    api_key: AgentccAPIKey,
    old_name: str,
    new_name: str,
    *,
    user: Any = None,
) -> bool:
    """Fallback when the key already had a separate ``gateway_key_id`` budget.

    Preserves both budgets by moving the name-keyed entry to ``new_name`` after
    the rename succeeds (keeping ``old_name`` if another active key shares it).
    """
    old_norm = (old_name or "").strip()
    new_norm = (new_name or "").strip()
    if not old_norm or not new_norm or old_norm == new_norm:
        return False
    if old_norm not in budget_key_identifiers(active_org_budgets(org)):
        return False
    keep_source = _has_sibling_with_name(org, old_norm, exclude_pk=api_key.pk)
    return _apply_rekey(
        org,
        source_ident=old_norm,
        target_ident=new_norm,
        keep_source=keep_source,
        description="Follow key budget across key rename",
        user=user,
    )


def follow_key_budget_on_rotation(
    org: Any,
    source_key: AgentccAPIKey,
    new_key: AgentccAPIKey,
    *,
    revoke_rotated_key: bool,
    user: Any = None,
) -> bool:
    """Keep a key's budget following the replacement key on rotation."""
    changed = False
    old_gw_id = (source_key.gateway_key_id or "").strip()
    new_gw_id = (new_key.gateway_key_id or "").strip()
    if old_gw_id and new_gw_id and old_gw_id != new_gw_id:
        changed = (
            _apply_rekey(
                org,
                source_ident=old_gw_id,
                target_ident=new_gw_id,
                keep_source=not revoke_rotated_key,
                description="Follow key budget across key rotation",
                user=user,
            )
            or changed
        )
    old_name = (source_key.name or "").strip()
    new_name = (new_key.name or "").strip()
    if (
        old_name
        and new_name
        and old_name != new_name
        and new_gw_id
        and old_name in budget_key_identifiers(active_org_budgets(org))
    ):
        keep_source = (not revoke_rotated_key) or _has_sibling_with_name(
            org, old_name, exclude_pk=source_key.pk
        )
        changed = (
            _apply_rekey(
                org,
                source_ident=old_name,
                target_ident=new_gw_id,
                keep_source=keep_source,
                description="Follow key budget across key rotation",
                user=user,
            )
            or changed
        )
    return changed
