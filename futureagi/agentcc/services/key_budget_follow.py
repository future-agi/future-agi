"""Keep per-key and per-owner budgets following their keys across renames and creations."""

from __future__ import annotations

import copy
from typing import Any

from django.db import transaction

from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.services import org_config_writer
from agentcc.services.budget_periods import PERIOD_RANK, canonical_period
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


_ACTION_STRICTNESS: dict[str, int] = {
    "warn": 1,
    "throttle": 2,
    "block": 3,
}
_ACTION_KEYS = ("action", "action_mode", "on_exceed")


def _is_positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _stricter_positive(left: Any, right: Any) -> Any:
    if _is_positive_number(left) and _is_positive_number(right):
        return min(left, right)
    if _is_positive_number(left):
        return left
    if _is_positive_number(right):
        return right
    return left if left is not None else right


def _entry_period(entry: dict[str, Any], default_period: str) -> str:
    raw = entry.get("period")
    if isinstance(raw, str) and raw.strip():
        return canonical_period(raw)
    return default_period


def _entry_action(entry: dict[str, Any]) -> str:
    for key in _ACTION_KEYS:
        raw = entry.get(key)
        if isinstance(raw, str):
            normalized = raw.strip().lower()
            if normalized in _ACTION_STRICTNESS:
                return normalized
    if entry.get("hard") is False:
        return "warn"
    return "block"


def _as_budget_dict(entry: Any) -> dict[str, Any]:
    if isinstance(entry, dict):
        return copy.deepcopy(entry)
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return {"limit": entry}
    return {}


def _merge_stricter_budget_entry(
    target_entry: Any,
    source_entry: Any,
    *,
    default_period: str | None = None,
) -> Any:
    """Merge two colliding key budget entries without weakening enforcement.

    Resolves missing periods against ``default_period`` (or ``monthly``), maps
    unrecognized periods to ``monthly`` to match the gateway, and resolves
    missing actions to ``block`` before ranking so omitted fields never loosen
    an enforced cap. Pairs the lowest positive limit with the longest reset
    period (``total`` longest), the strictest exceed action (block > throttle >
    warn), the lowest throttle rate, and the tightest per-model limits.
    """
    target = _as_budget_dict(target_entry)
    source = _as_budget_dict(source_entry)
    if not target:
        return copy.deepcopy(source_entry)
    if not source:
        return copy.deepcopy(target_entry)

    merged = copy.deepcopy(target)
    if "limit" in target or "limit" in source:
        merged["limit"] = _stricter_positive(target.get("limit"), source.get("limit"))

    fallback_period = canonical_period(default_period or "monthly")
    target_period = _entry_period(target, fallback_period)
    source_period = _entry_period(source, fallback_period)
    merged["period"] = (
        source_period
        if PERIOD_RANK[source_period] > PERIOD_RANK[target_period]
        else target_period
    )

    t_action = _entry_action(target)
    s_action = _entry_action(source)
    effective_action = (
        s_action
        if _ACTION_STRICTNESS[s_action] > _ACTION_STRICTNESS[t_action]
        else t_action
    )
    preferred_key = next((k for k in _ACTION_KEYS if k in merged), None) or next(
        (k for k in _ACTION_KEYS if k in source), None
    )
    for key in _ACTION_KEYS:
        merged.pop(key, None)
    if preferred_key is not None:
        merged[preferred_key] = effective_action
        if "hard" in merged:
            merged["hard"] = effective_action == "block"
    elif "hard" in merged or "hard" in source:
        if effective_action in ("block", "warn"):
            merged["hard"] = effective_action == "block"
        else:
            merged.pop("hard", None)
            merged["on_exceed"] = effective_action
    else:
        merged["on_exceed"] = effective_action

    if effective_action == "throttle":
        rpm = _stricter_positive(target.get("throttle_rpm"), source.get("throttle_rpm"))
        if rpm is not None:
            merged["throttle_rpm"] = rpm

    raw_t_models = target.get("per_model")
    raw_s_models = source.get("per_model")
    if isinstance(raw_t_models, dict) or isinstance(raw_s_models, dict):
        t_models: dict[str, Any] = (
            raw_t_models if isinstance(raw_t_models, dict) else {}
        )
        s_models: dict[str, Any] = (
            raw_s_models if isinstance(raw_s_models, dict) else {}
        )
        combined_models: dict[str, Any] = copy.deepcopy(t_models)
        for model, limit in s_models.items():
            if model in combined_models:
                combined_models[model] = _stricter_positive(
                    combined_models[model], limit
                )
            else:
                combined_models[model] = copy.deepcopy(limit)
        merged["per_model"] = combined_models

    if "alert_threshold" in source:
        merged["alert_threshold"] = _stricter_positive(
            target.get("alert_threshold"), source.get("alert_threshold")
        )
    if isinstance(source.get("alert_thresholds"), list):
        if isinstance(target.get("alert_thresholds"), list):
            merged["alert_thresholds"] = sorted(
                set(target["alert_thresholds"]) | set(source["alert_thresholds"])
            )
        else:
            merged["alert_thresholds"] = copy.deepcopy(source["alert_thresholds"])

    return merged


def _has_sibling_with_name(org: Any, name: str, *, exclude_pk: Any) -> bool:
    target = name.strip()
    if not target:
        return False
    siblings = (
        AgentccAPIKey.no_workspace_objects.filter(
            organization=org,
            deleted=False,
            status=AgentccAPIKey.ACTIVE,
        )
        .exclude(pk=exclude_pk)
        .values_list("name", flat=True)
    )
    return any((sibling_name or "").strip() == target for sibling_name in siblings)


def _rekey_buckets(
    budgets: Any,
    *,
    source_ident: str,
    target_ident: str,
    keep_source: bool,
    merge_on_collision: bool = True,
) -> tuple[Any, bool]:
    """Copy or move ``source_ident`` to ``target_ident`` across key budget buckets.

    When ``target_ident`` already has a budget and ``merge_on_collision`` is
    True, preserves the stricter combined budget on ``target_ident`` and still
    removes ``source_ident`` when ``keep_source`` is False so no stale revoked
    source entry remains.
    """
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
        target_matches = [
            (raw_key, entry)
            for raw_key, entry in raw_bucket.items()
            if str(raw_key).strip() == target_ident and entry is not None
        ]
        if target_matches and not merge_on_collision:
            continue
        new_bucket = {**raw_bucket}
        _raw_key, source_entry = matches[0]
        if target_matches:
            target_raw_key, target_entry = target_matches[0]
            new_bucket[target_raw_key] = _merge_stricter_budget_entry(
                target_entry,
                source_entry,
                default_period=updated.get("default_period"),
            )
        else:
            new_bucket[target_ident] = copy.deepcopy(source_entry)
        if not keep_source:
            for matched_key, _ in matches:
                new_bucket.pop(matched_key, None)
        if new_bucket != raw_bucket:
            updated[bucket_name] = new_bucket
            changed = True
    return updated, changed


class KeyBudgetNotOnGateway(Exception):
    """The gateway did not take the config that gives a new key its budget."""


def _apply_rekey(
    org: Any,
    *,
    source_ident: str,
    target_ident: str,
    keep_source: bool,
    description: str,
    user: Any = None,
    merge_on_collision: bool = True,
    require_gateway: bool = False,
) -> bool:
    """Write ``_rekey_buckets`` as a new config version; False when nothing changed.

    With ``require_gateway``, a version that the gateway does not take raises
    KeyBudgetNotOnGateway and is not kept.
    """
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
            merge_on_collision=merge_on_collision,
        )
        if not changed:
            raise _NoBudgetChange
        config.budgets = next_budgets

    try:
        with transaction.atomic():
            _config, warnings = org_config_writer.write_config_version_with(
                org,
                updater,
                description=description,
                user=user,
                ledger_status="unknown",
                allow_budget_period_tightening=merge_on_collision,
            )
            if require_gateway and any(
                warning["code"] == org_config_writer.GATEWAY_SYNC_FAILED
                for warning in warnings
            ):
                raise KeyBudgetNotOnGateway(
                    "The gateway did not take the budget of the new key."
                )
    except _NoBudgetChange:
        return False
    return True


def _drop_key_budget(org: Any, ident: str, *, description: str, user: Any) -> bool:
    """Remove the budget entries kept under ``ident``, that of a key that ended."""

    def updater(config: AgentccOrgConfig) -> None:
        budgets = config.budgets if isinstance(config.budgets, dict) else {}
        kept = {
            name: {
                raw_key: entry
                for raw_key, entry in bucket.items()
                if str(raw_key).strip() != ident or entry is None
            }
            for name, bucket in budgets.items()
            if name in _KEY_BUCKETS and isinstance(bucket, dict)
        }
        if all(kept[name] == budgets[name] for name in kept):
            raise _NoBudgetChange
        config.budgets = {**budgets, **kept}

    try:
        org_config_writer.write_config_version_with(
            org, updater, description=description, user=user, ledger_status="unknown"
        )
    except _NoBudgetChange:
        return False
    return True


def _give_budget_to_new_key(
    org: Any, *, source_ident: str, target_ident: str, keep_source: bool, user: Any
) -> bool:
    """Give a new key the budget kept under ``source_ident``.

    The entry is copied first, and the gateway must take that version. Undone
    here, it may still stand on a gateway: both keys then have their budget
    there, which a move would have taken from the old one. Only then is the old
    entry removed. If the gateway misses that, it keeps a budget that no key
    matches until its next sync.
    """
    description = "Follow key budget across key rotation"
    changed = _apply_rekey(
        org,
        source_ident=source_ident,
        target_ident=target_ident,
        keep_source=True,
        description=description,
        user=user,
        require_gateway=True,
    )
    if keep_source:
        return changed
    return (
        _drop_key_budget(org, source_ident, description=description, user=user)
        or changed
    )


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
        merge_on_collision=False,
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
    """Keep a key's budget following the replacement key on rotation.

    Raises KeyBudgetNotOnGateway when the gateway does not take it.
    """
    changed = False
    old_gw_id = (source_key.gateway_key_id or "").strip()
    new_gw_id = (new_key.gateway_key_id or "").strip()
    if old_gw_id and new_gw_id and old_gw_id != new_gw_id:
        changed = _give_budget_to_new_key(
            org,
            source_ident=old_gw_id,
            target_ident=new_gw_id,
            keep_source=not revoke_rotated_key,
            user=user,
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
            _give_budget_to_new_key(
                org,
                source_ident=old_name,
                target_ident=new_gw_id,
                keep_source=keep_source,
                user=user,
            )
            or changed
        )
    return changed
