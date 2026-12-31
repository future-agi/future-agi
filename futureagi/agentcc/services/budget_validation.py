"""Validation and lookup helpers for per-key gateway budget identifiers."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from accounts.models.organization import Organization
from agentcc.models.api_key import AgentccAPIKey

_BUDGET_GROUPS = {"teams": "team", "users": "user", "keys": "key", "tags": "tag"}


def active_org_keys(org: Organization | None) -> list[AgentccAPIKey]:
    """Return non-deleted gateway API keys belonging to ``org``."""
    if org is None:
        return []
    return list(
        AgentccAPIKey.no_workspace_objects.filter(
            organization=org,
            deleted=False,
        ).only("id", "gateway_key_id", "name", "key_prefix", "status")
    )


def _budget_key_entries(budgets: Any) -> dict[str, Any]:
    if not isinstance(budgets, dict):
        return {}
    entries: dict[str, Any] = {}
    for bucket in ("keys", "key_limits"):
        raw = budgets.get(bucket)
        if isinstance(raw, dict):
            for key_id, cfg in raw.items():
                if cfg is not None:
                    entries[str(key_id)] = cfg
    return entries


def match_budget_keys(
    org,
    budgets: Any,
    keys_of: Callable[[Any], list[AgentccAPIKey]] = active_org_keys,
) -> dict[str, dict[str, Any]]:
    """Map each identifier in ``budgets.keys`` / ``budgets.key_limits`` to the
    matching organization gateway API key by ``gateway_key_id`` or ``name``.

    These are the only key identities the gateway budget plugin can match: the
    auth plugin sets ``auth_key_id`` (the gateway key id) and ``auth_key_name``
    and nothing else. A Django key UUID or a key prefix would save as matched
    but never be enforced, so neither counts as a match.

    ``keys_of`` reads the organization's keys; a list of configs passes one
    that remembers them.
    """
    entries = _budget_key_entries(budgets)
    if not entries:
        return {}
    keys = keys_of(org)
    live_keys = [
        key
        for key in keys
        if getattr(key, "status", AgentccAPIKey.ACTIVE) == AgentccAPIKey.ACTIVE
    ]
    other_keys = [
        key
        for key in keys
        if getattr(key, "status", AgentccAPIKey.ACTIVE) != AgentccAPIKey.ACTIVE
    ]
    by_token: dict[str, AgentccAPIKey] = {}
    for group in (live_keys, other_keys):
        for key in group:
            gw_id = (key.gateway_key_id or "").strip()
            if gw_id and gw_id not in by_token:
                by_token[gw_id] = key
    for group in (live_keys, other_keys):
        for key in group:
            name = (key.name or "").strip()
            if name and name not in by_token:
                by_token[name] = key

    result: dict[str, dict[str, Any]] = {}
    for raw_ident in entries:
        ident = str(raw_ident).strip()
        found = by_token.get(ident)
        if found is not None:
            result[raw_ident] = {
                "matched": True,
                "key_id": str(found.id),
                "gateway_key_id": found.gateway_key_id or "",
                "key_name": found.name or found.key_prefix or str(found.id),
            }
        else:
            result[raw_ident] = {
                "matched": False,
                "key_id": None,
                "gateway_key_id": None,
                "key_name": None,
            }
    return result


def _unmatched_budget_keys(org, budgets: Any) -> list[str]:
    matches = match_budget_keys(org, budgets)
    return sorted(ident for ident, info in matches.items() if not info["matched"])


def budget_key_identifiers(budgets: Any) -> set[str]:
    """Stripped non-empty key budget identifiers across keys and key_limits."""
    return {ident.strip() for ident in _budget_key_entries(budgets) if ident.strip()}


def budget_user_identifiers(budgets: Any) -> set[str]:
    """Stripped non-empty user budget identifiers in ``budgets.users``."""
    if not isinstance(budgets, dict):
        return set()
    raw = budgets.get("users")
    if not isinstance(raw, dict):
        return set()
    return {
        str(user_id).strip()
        for user_id, cfg in raw.items()
        if cfg is not None and str(user_id).strip()
    }


def _same_hard_limit_value(a: Any, b: Any) -> bool:
    if isinstance(a, bool) is not isinstance(b, bool):
        return False
    return bool(a == b)


def budget_hard_limit_error(budgets: Any, stored: Any = None) -> str | None:
    """Return an error when a save writes ``hardLimit`` as a non-boolean or
    ``hard_limit`` as a value that is neither a boolean nor a budget object.

    Released clients may send boolean ``hard_limit`` or ``hardLimit`` (flat mode),
    ``None`` (to remove the field), or a ``hard_limit`` object (budget entry).
    An untouched value already present in ``stored`` does not block unrelated saves.
    """
    if not isinstance(budgets, dict):
        return None
    prior = stored if isinstance(stored, dict) else {}
    if "hardLimit" in budgets:
        val = budgets["hardLimit"]
        unchanged = "hardLimit" in prior and _same_hard_limit_value(
            prior["hardLimit"], val
        )
        if not unchanged and val is not None and not isinstance(val, bool):
            return (
                "Use 'hard_limit' (not 'hardLimit') for a hard limit budget "
                "object, or pass a boolean true/false for 'hardLimit'."
            )
    if "hard_limit" in budgets:
        val = budgets["hard_limit"]
        unchanged = "hard_limit" in prior and _same_hard_limit_value(
            prior["hard_limit"], val
        )
        if not unchanged and val is not None and not isinstance(val, (bool, dict)):
            return (
                "budgets.hard_limit must be a boolean or an object with a limit "
                '(for example {"limit": 25, "on_exceed": "block"}).'
            )
    return None


def budget_keys_validation_error(
    org, budgets: Any, stored: Any = None, *, stored_budgets: Any = None
) -> str | None:
    """Return an error string if a save adds or changes a budget of a gateway key
    that this organization does not have, or names a duplicate key name.

    ``stored`` (or ``stored_budgets``) is the section the save starts from. An
    entry that it holds as it is does not stop the save: its key was deleted or
    renamed since, or an older release took the key's prefix.
    ``budget_keys_note`` says that it is not in force."""
    before = _budget_key_entries(stored if stored is not None else stored_budgets)
    entries = _budget_key_entries(budgets)
    if not entries:
        return None
    keys = active_org_keys(org)
    matches = match_budget_keys(org, budgets, keys_of=lambda _org: keys)
    changed = [
        ident
        for ident in entries
        if ident not in before or before[ident] != entries[ident]
    ]
    unmatched = sorted(
        ident for ident in changed if not matches.get(ident, {}).get("matched")
    )
    if unmatched:
        joined = ", ".join(unmatched)
        return (
            f"Budget key identifier(s) do not match any gateway API key in this "
            f"organization: {joined}"
        )
    gw_ids = {
        (k.gateway_key_id or "").strip()
        for k in keys
        if (k.gateway_key_id or "").strip()
    }
    name_counts: dict[str, int] = {}
    for k in keys:
        if getattr(k, "status", AgentccAPIKey.ACTIVE) != AgentccAPIKey.ACTIVE:
            continue
        name = (k.name or "").strip()
        if name:
            name_counts[name] = name_counts.get(name, 0) + 1
    ambiguous = sorted(
        {
            ident.strip()
            for ident in changed
            if ident.strip() not in gw_ids and name_counts.get(ident.strip(), 0) > 1
        }
    )
    if ambiguous:
        joined = ", ".join(ambiguous)
        return (
            f"Multiple gateway API keys in this organization share the name "
            f"{joined}. Save the budget under the gateway key ID instead."
        )
    return None


def budget_keys_note(org, budgets: Any) -> dict[str, str]:
    """What the answer to a save says about key budgets that no key matches."""
    unmatched = _unmatched_budget_keys(org, budgets)
    if not unmatched:
        return {}
    return {
        "budget_warning": (
            "Not in force, because no gateway API key in this organization has "
            f"this name or ID: {', '.join(unmatched)}. Remove the budget, or save "
            "it under the name or the ID of a key."
        )
    }


def _is_limit(value: Any) -> bool:
    try:
        return value is None or float(value) >= 0
    except (TypeError, ValueError, OverflowError):
        return False


def budget_limits_error(budgets: Any) -> str | None:
    """Return an error naming the first limit that is not a number of 0 or more.

    The gateway skips a limit of 0 or less, so a negative one would look saved
    and never apply.
    """
    if not isinstance(budgets, dict):
        return None
    limits: list[tuple[str, Any]] = []
    # A boolean hard_limit is a mode, not a level, and is skipped below.
    levels = [
        ("the organization", budgets.get(k))
        for k in ("organization", "org", "hard_limit", "hardLimit")
    ]
    for key in ("org_limit", "orgLimit"):
        # The console stores a number here, set-budget the whole level.
        value = budgets.get(key)
        (levels if isinstance(value, dict) else limits).append(
            ("the organization", value)
        )
    for group, label in _BUDGET_GROUPS.items():
        entries = budgets.get(group)
        if isinstance(entries, dict):
            levels += [(f"{label} '{name}'", entry) for name, entry in entries.items()]
    for owner, level in levels:
        if not isinstance(level, dict):
            continue
        limits.append((owner, level.get("limit")))
        for key in ("per_model", "perModel"):
            models = level.get(key)
            if isinstance(models, dict):
                limits += [(f"{owner}, model '{m}'", v) for m, v in models.items()]
    for owner, limit in limits:
        if not _is_limit(limit):
            return (
                f"The budget limit for {owner} must be a number of 0 or more. "
                "Use 0 for no limit."
            )
    return None
