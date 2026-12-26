"""Validation and lookup helpers for per-key gateway budget identifiers."""

from __future__ import annotations

from typing import Any

from agentcc.models.api_key import AgentccAPIKey


def _active_org_keys(org) -> list[AgentccAPIKey]:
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


def match_budget_keys(org, budgets: Any) -> dict[str, dict[str, Any]]:
    """Map each identifier in ``budgets.keys`` / ``budgets.key_limits`` to the
    matching organization gateway API key by ``gateway_key_id`` or ``name``.

    These are the only key identities the gateway budget plugin can match: the
    auth plugin sets ``auth_key_id`` (the gateway key id) and ``auth_key_name``
    and nothing else. A Django key UUID or a key prefix would save as matched
    but never be enforced, so neither counts as a match.
    """
    entries = _budget_key_entries(budgets)
    if not entries:
        return {}
    keys = _active_org_keys(org)
    by_token: dict[str, AgentccAPIKey] = {}
    for key in keys:
        for candidate in (
            (key.gateway_key_id or "").strip(),
            (key.name or "").strip(),
        ):
            if candidate and candidate not in by_token:
                by_token[candidate] = key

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


def budget_keys_validation_error(
    org, budgets: Any, *, stored_budgets: Any = None
) -> str | None:
    """Return an error string if ``budgets.keys`` references unknown gateway keys.

    An identifier already in ``stored_budgets`` is not refused: one saved earlier
    (by key id or prefix, or for a key since deleted) must not block other saves.
    """
    matches = match_budget_keys(org, budgets)
    stored = _budget_key_entries(stored_budgets)
    unmatched = [
        ident
        for ident, info in matches.items()
        if not info["matched"] and ident not in stored
    ]
    if not unmatched:
        return None
    joined = ", ".join(sorted(unmatched))
    return (
        f"Budget key identifier(s) do not match any gateway API key in this "
        f"organization: {joined}"
    )
