"""A key that replaces another one: what it takes over, and when it cannot.

A replacement is a new key with an id of its own. It takes every setting of the
old key that the request does not give. What the organization set for the old
key under its id (a budget, a rate limit, a guardrail policy, MCP access, an
alert) stays with that id, together with what was counted for it. So a key with
such a rule is not replaced: a new secret on the same key keeps all of it. The
same holds for a key of a deleted workspace, in which no new key can be made.
"""

from typing import Any

from django.db.models import JSONField

from agentcc.models import (
    AgentccAPIKey,
    AgentccEmailAlert,
    AgentccGuardrailPolicy,
    AgentccOrgConfig,
    AgentccWebhook,
)
from agentcc.services.key_metadata import (
    KEY_LIMITS,
    KEY_LIMITS_ENFORCED,
    PLATFORM_ALLOWED_IPS,
    held_limits,
    key_allowed_ips,
    reserved_key_metadata_names,
)

REFUSED_CODE = "key_cannot_be_replaced"
CHANGED_CODE = "key_changed_meanwhile"
BUDGET_NOT_MOVED_CODE = "key_budget_not_moved"
BUDGET_NOT_MOVED = (
    "This key was not replaced, because its budget could not be moved to the new "
    "key. The current key still works. Try again."
)
# Added to a refusal when the gateway did not confirm that the new key has ended.
NEW_KEY_NOT_CONFIRMED_ENDED = (
    "The gateway did not confirm that it ended the new key. Nobody was given its "
    "secret, and the gateway drops it at its next key sync."
)

# Rows that make a key what it is to another part of the product.
_LINKED_ROWS = {
    "ee_agent_key": "it belongs to Omega EE",
    "deployment_grant": "a deployment uses it",
    "mcp_personal": "it is the personal key of a user",
}

_CONFIG_FIELDS = [
    field.name
    for field in AgentccOrgConfig._meta.get_fields()
    if isinstance(field, JSONField)
]
_CONFIG_WORDS = {
    "alerting": "alert rules",
    "mcp": "MCP access",
    "rate_limiting": "rate limits",
}


def settings_of(key: AgentccAPIKey) -> dict[str, Any]:
    """The settings of ``key``, as the create request takes them."""
    stored = key.metadata or {}
    reserved = reserved_key_metadata_names(stored)
    metadata = {name: value for name, value in stored.items() if name not in reserved}
    allowed_ips = key_allowed_ips(stored)
    if allowed_ips:
        # The plain copy is from the key's creation. Without an applied list it
        # is only a note, and the new key gets that note too.
        metadata.pop("allowed_ips", None)
    # Limits that the old key is not held to stay notes on the new one.
    limits = dict.fromkeys(KEY_LIMITS) | held_limits(metadata)
    for name in (*held_limits(metadata), KEY_LIMITS_ENFORCED):
        metadata.pop(name, None)
    return {
        "owner": key.owner,
        "allowed_models": list(key.allowed_models or []),
        "allowed_providers": list(key.allowed_providers or []),
        "allowed_ips": allowed_ips,
        "metadata_enforcement": key.metadata_enforcement or "off",
        "expires_at": key.expires_at,
        "log_content": metadata.pop("log_content", None),
        **limits,
        "metadata": metadata,
    }


def changed_limits(key: AgentccAPIKey, asked: dict[str, Any]) -> set[str]:
    """The limits of ``key`` that a replacement with the settings ``asked`` has not."""
    had = settings_of(key)
    changed = {
        field
        for field in ("allowed_models", "allowed_providers", "allowed_ips")
        if list(asked[field] or []) != had[field]
    }
    if asked["metadata_enforcement"] != had["metadata_enforcement"]:
        changed.add("metadata_enforcement")
    changed |= {
        name
        for name in KEY_LIMITS
        if had[name] and str(asked.get(name) or "") != had[name]
    }
    if had["expires_at"] is not None and (
        asked["expires_at"] is None or asked["expires_at"] > had["expires_at"]
    ):
        changed.add("expires_at")
    return changed


def _names(value: Any, ids: set[str]) -> bool:
    if isinstance(value, dict):
        return any(name in ids or _names(item, ids) for name, item in value.items())
    if isinstance(value, list):
        return any(_names(item, ids) for item in value)
    return isinstance(value, str) and value in ids


def _rules_naming(key: AgentccAPIKey) -> list[str]:
    """What the organization set for ``key`` under its id."""
    ids = {str(key.pk), key.gateway_key_id} - {""}

    def rows(model):
        return model.no_workspace_objects.filter(
            organization_id=key.organization_id, deleted=False
        )

    rules = {
        _CONFIG_WORDS.get(field, field.replace("_", " "))
        for config in rows(AgentccOrgConfig).filter(is_active=True)
        for field in _CONFIG_FIELDS
        if _names(getattr(config, field), ids)
    }
    for words, model, field in (
        ("a guardrail policy", AgentccGuardrailPolicy, "applied_keys"),
        ("a webhook", AgentccWebhook, "filters"),
        ("an email alert", AgentccEmailAlert, "filters"),
    ):
        if any(
            _names(value, ids) for value in rows(model).values_list(field, flat=True)
        ):
            rules.add(words)
    return sorted(rules)


def refusal(key: AgentccAPIKey) -> str | None:
    """Why ``key`` cannot be replaced by a new one, or None when it can."""
    reasons = [words for row, words in _LINKED_ROWS.items() if hasattr(key, row)]
    if rules := _rules_naming(key):
        reasons.append(f"these name it: {', '.join(rules)}")
    # The new key gets these as well: its organization, its user, its addresses.
    given = {"org_id", "user_id", PLATFORM_ALLOWED_IPS}
    if marks := set(reserved_key_metadata_names(key.metadata)) - given:
        reasons.append(f"the platform set {', '.join(sorted(marks))} on it")
    if reasons:
        why = f"{'; '.join(reasons)}. A new key would work without that"
    elif key.workspace is not None and not key.workspace.is_active:
        # A replacement belongs to the workspace of the old key.
        why = "its workspace was deleted, and no new key can be made in it"
    else:
        return None
    return (
        f"This key cannot be replaced: {why}. Use Rotate secret instead: the key "
        "gets a new secret and keeps everything else."
    )
