import contextlib
import contextvars
import copy
import functools
import ipaddress
import re
import secrets
import string
import time
import uuid
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from functools import lru_cache
from typing import Any, NamedTuple, TypeGuard, TypeVar

from django.db.models import Q
from drf_yasg.utils import swagger_serializer_method
from pydantic import TypeAdapter
from pydantic import ValidationError as ContractValidationError
from rest_framework import serializers

from agentcc.contracts import gateway_admin as contract
from agentcc.guardrail_collision_merge import (
    collision_unmerged_fields_for_guardrails,
    drop_replaced_aliases,
    enforce_policy_check_names,
    global_policy_checks_to_merge,
)
from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_ALIASES,
    BUILTIN_CONFIG_NAMES,
    canonical_check_name,
    check_collision_error,
    go_pattern_error,
    guardrail_check_collisions,
    guardrail_check_config_error,
    guardrails_empty_pattern_error,
    guardrails_remediation_error,
    mask_guardrail_config_secrets,
    redact_action_error,
    runtime_check_actions,
)
from agentcc.guardrail_settings import (
    normalize_guardrail_settings,
    normalize_saved_guardrail_settings,
)
from agentcc.mcp_settings import masked_mcp_settings
from agentcc.models import AgentccAPIKey, AgentccGuardrailPolicy, AgentccOrgConfig
from agentcc.org_config_defaults import (
    cache_default_ttl_error,
    cache_semantic_threshold_error,
    default_cache_config,
    default_cost_tracking_config,
    normalize_cache_config,
    normalize_cost_tracking_config,
)
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.services import guardrail_urls
from agentcc.services.budget_validation import (
    active_org_keys,
    budget_hard_limit_error,
    budget_keys_validation_error,
    budget_limits_error,
    match_budget_keys,
)
from agentcc.services.config_push import (
    SecretInConfig,
    field_input_names,
    push_only_secret_paths,
)
from agentcc.services.guardrail_mistakes import guardrail_notes, new_check_error
from agentcc.services.mcp_default_server import policy_members
from agentcc.services.org_budget import effective_org_budget
from agentcc.services.org_config_secrets import (
    MASKED_SECTIONS,
    mask_guardrail_secrets,
    mask_org_config_secrets,
)
from agentcc.services.outbound_settings import (
    ENCRYPTED_SENTINEL,
    alert_rule_windows_error,
    alerting_settings_error,
    guardrail_settings_error,
)

# The gateway resolves these names before consulting config.provider.
_BUILTINS = BUILTIN_CONFIG_NAMES | {
    "system-prompt-protection",
    "hallucination-detection",
    "data-leakage-prevention",
}
_ENABLED = TypeAdapter(bool)
_Identity = TypeVar("_Identity")

# Keep in step with agentcc-gateway (mcpServerIDPattern / serverIDPattern)
# and the console dialog validator.
_MCP_SERVER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_ALERT_CHANNEL_TYPES = frozenset(
    ("webhook", "slack", "teams", "google_chat", "pagerduty", "log")
)


def mcp_server_id_error(mcp: object, *, stored_mcp: object = None) -> str | None:
    """Return an error message if ``mcp.servers`` introduces an invalid server ID."""
    if not isinstance(mcp, dict):
        return None
    servers = mcp.get("servers")
    if servers is None:
        return None
    if not isinstance(servers, dict):
        return "mcp.servers must be a JSON object"
    stored_servers = stored_mcp.get("servers") if isinstance(stored_mcp, dict) else None
    existing = stored_servers if isinstance(stored_servers, dict) else {}
    for server_id in servers:
        if server_id in existing and existing[server_id] is not None:
            continue
        if not (isinstance(server_id, str) and _MCP_SERVER_ID.fullmatch(server_id)):
            return (
                f"mcp.servers.{server_id}: "
                f"a server id must match {_MCP_SERVER_ID.pattern}"
            )
    return None


def _turned_on(section: object) -> TypeGuard[dict[str, Any]]:
    """Whether a section with an ``enabled`` switch is in force."""
    if not isinstance(section, dict):
        return False
    try:
        return _ENABLED.validate_python(section.get("enabled"))
    except ValueError:
        # Null is off; the gateway contract refuses any other value.
        return False


def _patterns_in_use(privacy: object) -> Iterator[tuple[int, object, str]]:
    """The number, name and text of each redaction pattern that is in force."""
    if not _turned_on(privacy) or privacy.get("mode") not in (None, "", "patterns"):
        return
    for key in ("redact_patterns", "redactPatterns"):
        entries = privacy.get(key)
        if not isinstance(entries, list):
            continue
        for number, entry in enumerate(entries, 1):
            pattern = entry.get("pattern") if isinstance(entry, dict) else None
            if isinstance(pattern, str):
                yield number, entry.get("name"), pattern


def privacy_patterns_error(privacy: object, *, stored: object = None) -> str | None:
    """Return an error naming the first redaction pattern the gateway cannot run.

    Checked only while the patterns are in use, so redaction with a bad pattern
    stored can still be turned off or moved to another mode. ``stored`` is the
    active version's section: a pattern that it has in force can be saved again.
    """
    in_force = {pattern for _, _, pattern in _patterns_in_use(stored)}
    for number, name, pattern in _patterns_in_use(privacy):
        if pattern in in_force:
            continue
        if reason := go_pattern_error(pattern):
            label = f"'{str(name)[:64]}'" if name else f"number {number}"
            return (
                f"Redaction pattern {label} cannot run on the gateway: "
                f"{reason}. Correct it or remove it."
            )
    return None


def _gateway_reads_ip(entry: object) -> bool:
    """Whether the gateway's IP list parser (ipacl.go parseCIDROrIP) reads ``entry``."""
    if not isinstance(entry, str):
        return False
    address, slash, prefix = entry.strip(string.whitespace).partition("/")
    # Python also reads an IPv6 zone and a netmask after the slash; Go does not.
    if "%" in address or (slash and not (prefix.isascii() and prefix.isdigit())):
        return False
    try:
        ipaddress.ip_network(f"{address}{slash}{prefix}", strict=False)
    except ValueError:
        return False
    return True


def ip_acl_error(ip_acl: object, *, stored: object = None) -> str | None:
    """Return an error naming the first entry the gateway cannot use.

    A list that is turned off is not checked: it blocks nothing, and one stored
    with a bad entry must stay possible to turn off. ``stored`` is the active
    version's section: what it has in force can be saved again.
    """
    if not _turned_on(ip_acl):
        return None
    in_force = stored if _turned_on(stored) else {}
    for key in ("allow", "deny"):
        entries = ip_acl.get(key)
        if not isinstance(entries, list):
            continue
        kept = in_force.get(key)
        for entry in entries:
            if isinstance(kept, list) and entry in kept:
                continue
            if not _gateway_reads_ip(entry):
                return (
                    f"The IP {key} list has an entry that is not an IP address or "
                    f"CIDR range: '{str(entry)[:64]}'. "
                    "Remove it, or enter it like 203.0.113.7 or 203.0.113.0/24."
                )
    return None


class MissingEvalId(serializers.ValidationError):
    default_code = "missing_eval_id"
    default_detail = (
        "Select at least one Protect Template for this Future AGI guardrail "
        "(config.eval_ids or config.eval_id)."
    )

    def __init__(self, path: str) -> None:
        self.field = f"{path}.config.eval_ids"
        super().__init__({self.field: self.default_detail})


class MissingGuardrailCredentials(serializers.ValidationError):
    default_code = "missing_guardrail_credentials"

    def __init__(self, path: str, field_key: str, label: str) -> None:
        self.field = f"{path}.config.{field_key}"
        detail = f"{label} is required to enable this guardrail check."
        super().__init__({self.field: detail})


class InvalidKeyPolicy(serializers.ValidationError):
    pass


class _EvalCheck(NamedTuple):
    enabled: bool
    path: str
    row: dict[str, Any]
    config: dict[str, Any]


def futureagi_check_config(
    name: str,
    row: dict[str, Any],
    *,
    rule: bool,
    attaching_policy: bool = False,
    inline: bool = False,
) -> dict[str, Any] | None:
    # Inline checks already use wire names: push does not map their aliases.
    if name in _BUILTINS and not (inline and name in BUILTIN_CONFIG_ALIASES):
        return None
    cfg = row.get("config")
    config = cfg if isinstance(cfg, dict) else {}
    default = "futureagi" if name == "futureagi-eval" else None
    provider = config.get("provider", default)
    if provider == ENCRYPTED_SENTINEL and (attaching_policy or row.get("_policy")):
        provider = default  # Policy projection removes unresolved placeholders.
    return config if provider == "futureagi" else None


def futureagi_checks(
    guardrails: object,
    *,
    attaching_policy: bool = False,
    inline_path: str | None = None,
    prefix: str = "guardrails.",
) -> dict[str, _EvalCheck]:
    """Snapshot Future AGI check identities and enabled flags as projected by push."""
    if not isinstance(guardrails, dict):
        return {}
    checks = guardrails.get("checks")
    entries: Iterable[tuple[Any, Any, str]]
    if isinstance(checks, dict) and checks:
        is_map = True
        prefix = inline_path or "guardrails"
        entries = ((k, v, f"{prefix}.checks.{k}") for k, v in checks.items())
    else:
        is_map = False
        field = "checks" if isinstance(checks, list) and checks else "rules"
        rules = guardrails.get(field)
        if not isinstance(rules, list):
            return {}
        entries = (
            (r.get("name", ""), r, f"{prefix}{field}[{i}]")
            for i, r in enumerate(rules)
            if isinstance(r, dict)
        )

    result: dict[str, _EvalCheck] = {}
    for name, row, path in entries:
        if not isinstance(name, str) or not isinstance(row, dict):
            continue
        # List projection keeps the last row of a name, regardless of provider.
        result.pop(name, None)
        config = futureagi_check_config(
            name,
            row,
            rule=not is_map,
            attaching_policy=attaching_policy,
            inline=inline_path is not None,
        )
        if config is None:
            continue
        try:
            enabled = _ENABLED.validate_python(row.get("enabled", not is_map))
        except ValueError:
            # Null on the wire is off; existing preflight rejects invalid flags.
            enabled = False
        result[name] = _EvalCheck(enabled, path, row, config)
    return result


def _usable_eval_id(value: object) -> bool:
    return type(value) is int or (
        isinstance(value, str) and bool(value.strip()) and value != ENCRYPTED_SENTINEL
    )


def _selected_as_stored(config: dict[str, Any], *, inline: bool) -> bool:
    ids = config.get("eval_ids")
    if inline:
        # The gateway reads an inline config as stored: string IDs, then eval_id.
        if isinstance(ids, list) and any(
            isinstance(item, str) and _usable_eval_id(item) for item in ids
        ):
            return True
        eval_id = config.get("eval_id")
        return isinstance(eval_id, str) and _usable_eval_id(eval_id)
    if ids is None:
        return _usable_eval_id(config.get("eval_id"))
    # Push sends a present plural alone, even when none of its IDs is usable.
    items = ids if isinstance(ids, list) else [ids]
    return any(_usable_eval_id(item) for item in items)


def prepare_guardrail_eval_ids(
    previous: dict[_Identity, _EvalCheck],
    result: dict[_Identity, _EvalCheck],
    *,
    inline: bool = False,
    rewrite: bool = True,
) -> None:
    """Require a selection only on creation (even if disabled) or off-to-on.

    Rows this write stores are rewritten so push keeps their selection. With
    ``rewrite=False`` the rows are pushed as already stored (an activated
    version, another policy's checks), so only a selection that works as
    stored counts.
    """
    for name, check in result.items():
        old = previous.get(name)
        if old is not None and (old.enabled or not check.enabled):
            continue
        if not rewrite:
            if not _selected_as_stored(check.config, inline=inline):
                raise MissingEvalId(check.path)
            continue
        ids = check.config.get("eval_ids")
        if ids is not None and not isinstance(ids, list):
            ids = [ids]  # Push wraps a single plural value in a list.
        if ids:
            selected = [str(item) for item in ids if _usable_eval_id(item)]
            if selected:
                if inline:  # Inline policies bypass push's ID-to-string conversion.
                    check.config["eval_ids"] = selected
                continue
        elif _usable_eval_id(check.config.get("eval_id")):
            if inline:
                check.config["eval_id"] = str(check.config["eval_id"])
            # Push normalizes any present plural before the scalar. Keep the
            # selected legacy ID effective when the editor also sent an empty list.
            if "eval_ids" in check.config:
                check.row["config"] = {
                    k: v for k, v in check.config.items() if k != "eval_ids"
                }
            continue
        raise MissingEvalId(check.path)


def _inline_policy_checks(
    guardrails: object,
) -> Iterator[tuple[tuple[str, tuple[str, ...], str, int], _EvalCheck]]:
    if not isinstance(guardrails, dict):
        return
    field = "key_policies" if "key_policies" in guardrails else "keyPolicies"
    policies = guardrails.get(field)
    if not isinstance(policies, list) or not policies:
        return
    # _transform_guardrails rebuilds list-shaped checks/rules without siblings.
    checks = guardrails.get("checks")
    if not isinstance(checks, dict | list) or not checks:
        checks = guardrails.get("rules")
    if isinstance(checks, list):
        return
    occurrences: Counter[tuple[str, tuple[str, ...], str]] = Counter()
    for index, policy in enumerate(policies):
        if (
            isinstance(policy, dict)
            and isinstance(policy.get("id"), str)
            and isinstance(policy.get("checks"), dict)
        ):
            path = f"guardrails.{field}[{index}]"
            # Same precedence as the policy field: snake_case wins when present.
            key_ids = policy["key_ids"] if "key_ids" in policy else policy.get("keyIds")
            keys = (
                tuple(sorted(str(k) for k in key_ids))
                if isinstance(key_ids, list)
                else ()
            )
            for name, check in futureagi_checks(policy, inline_path=path).items():
                # Keys are part of the identity, so reordering policies that
                # share an ID cannot move an enabled flag to another policy.
                key = (policy["id"], keys, name)
                occurrences[key] += 1
                yield (*key, occurrences[key]), check


_PROVIDER_REQUIRED_CREDENTIALS: dict[str, tuple[tuple[str, str], ...]] = {
    "futureagi": (("api_key", "API key"), ("secret_key", "Secret key")),
    "llama_guard": (("endpoint", "Endpoint URL"), ("api_key", "API key")),
    "azure_content_safety": (("endpoint", "Endpoint URL"), ("api_key", "API key")),
    "presidio": (("endpoint", "Endpoint URL"),),
    "lakera": (("api_key", "API key"),),
    "bedrock_guardrails": (
        ("access_key", "Access key"),
        ("secret_key", "Secret key"),
    ),
    "hiddenlayer": (("api_key", "API key"),),
    "aporia": (("api_key", "API key"),),
    "pangea": (("token", "Pangea token"),),
    "dynamoai": (("api_key", "API key"),),
    "enkrypt": (("api_key", "API key"),),
    "ibm_ai": (("api_key", "API key"),),
    "grayswan": (("api_key", "API key"),),
    "lasso": (("api_key", "API key"),),
    "crowdstrike": (
        ("client_id", "Client ID"),
        ("client_secret", "Client secret"),
    ),
    "zscaler": (("api_key", "API key"),),
}

_CHECK_NAME_DEFAULT_PROVIDER: dict[str, str] = {
    "futureagi-eval": "futureagi",
    "llama-guard": "llama_guard",
    "azure-content-safety": "azure_content_safety",
    "presidio-pii": "presidio",
    "lakera-guard": "lakera",
    "bedrock-guardrails": "bedrock_guardrails",
    "hiddenlayer-guard": "hiddenlayer",
    "aporia-guard": "aporia",
    "pangea-guard": "pangea",
    "dynamoai-guard": "dynamoai",
    "enkrypt-guard": "enkrypt",
    "ibm-ai-detector": "ibm_ai",
    "grayswan-guard": "grayswan",
    "lasso-guard": "lasso",
    "crowdstrike-aidr": "crowdstrike",
    "zscaler-guard": "zscaler",
}


class _ProviderCheck(NamedTuple):
    provider: str
    enabled: bool
    path: str
    row: dict[str, Any]
    config: dict[str, Any]
    policy_backed: bool


def _has_credential_value(value: object, *, allow_sentinel: bool) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    if stripped == ENCRYPTED_SENTINEL:
        return allow_sentinel
    return True


def _check_credential_value(check: _ProviderCheck, key: str) -> bool:
    allow_sentinel = check.policy_backed
    if key in check.config:
        return _has_credential_value(
            check.config.get(key), allow_sentinel=allow_sentinel
        )
    return _has_credential_value(check.row.get(key), allow_sentinel=allow_sentinel)


def _provider_checks(
    guardrails: object,
    *,
    attaching_policy: bool = False,
    inline_path: str | None = None,
    prefix: str = "guardrails.",
) -> dict[str, _ProviderCheck]:
    if not isinstance(guardrails, dict):
        return {}
    checks = guardrails.get("checks")
    entries: Iterable[tuple[Any, Any, str]]
    if isinstance(checks, dict) and checks:
        is_map = True
        map_prefix = inline_path or "guardrails"
        entries = ((k, v, f"{map_prefix}.checks.{k}") for k, v in checks.items())
    else:
        is_map = False
        field = "checks" if isinstance(checks, list) and checks else "rules"
        rules = guardrails.get(field)
        if not isinstance(rules, list):
            return {}
        entries = (
            (r.get("name", ""), r, f"{prefix}{field}[{i}]")
            for i, r in enumerate(rules)
            if isinstance(r, dict)
        )

    result: dict[str, _ProviderCheck] = {}
    for name, row, path in entries:
        if not isinstance(name, str) or not isinstance(row, dict):
            continue
        result.pop(name, None)
        if name in _BUILTINS and not (
            inline_path is not None and name in BUILTIN_CONFIG_ALIASES
        ):
            continue
        cfg = row.get("config")
        config = cfg if isinstance(cfg, dict) else {}
        default_provider = _CHECK_NAME_DEFAULT_PROVIDER.get(name)
        raw_provider = config.get("provider", row.get("provider", default_provider))
        policy_backed = attaching_policy or bool(row.get("_policy"))
        if raw_provider == ENCRYPTED_SENTINEL and policy_backed:
            raw_provider = default_provider
        provider = raw_provider if isinstance(raw_provider, str) else ""
        if provider not in _PROVIDER_REQUIRED_CREDENTIALS:
            continue
        try:
            enabled = _ENABLED.validate_python(row.get("enabled", not is_map))
        except ValueError:
            enabled = False
        result[name] = _ProviderCheck(
            provider=provider,
            enabled=enabled,
            path=path,
            row=row,
            config=config,
            policy_backed=policy_backed,
        )
    return result


def _futureagi_targets_local_platform(config: dict[str, Any]) -> bool:
    from django.conf import settings as django_settings

    from agentcc.services.config_push import (
        _platform_eval_base_url,
        _urls_match_local,
    )

    raw_base_url = str(config.get("base_url") or "").strip()
    if not raw_base_url:
        return True
    platform_base = _platform_eval_base_url()
    return _urls_match_local(
        raw_base_url, getattr(django_settings, "BASE_URL", "")
    ) or _urls_match_local(raw_base_url, platform_base)


def _org_has_inherited_fi_credentials(organization_id: Any) -> bool:
    if not organization_id:
        return False
    from accounts.models.user import OrgApiKey

    org_key = OrgApiKey.no_workspace_objects.filter(
        organization_id=organization_id,
        type="system",
        enabled=True,
        deleted=False,
    ).first()
    return bool(org_key and org_key.api_key and org_key.secret_key)


def _validate_provider_check_map(
    previous_map: dict[str, _ProviderCheck],
    current_map: dict[str, _ProviderCheck],
    *,
    organization_id: Any = None,
) -> None:
    inherited_fi: bool | None = None
    for name, check in current_map.items():
        if not check.enabled:
            continue
        required = _PROVIDER_REQUIRED_CREDENTIALS[check.provider]
        missing = [
            (key, label)
            for key, label in required
            if not _check_credential_value(check, key)
        ]
        if not missing:
            continue

        if check.provider == "futureagi":
            has_api = _check_credential_value(check, "api_key")
            has_secret = _check_credential_value(check, "secret_key")
            if (
                not has_api
                and not has_secret
                and _futureagi_targets_local_platform(check.config)
            ):
                if inherited_fi is None:
                    inherited_fi = _org_has_inherited_fi_credentials(organization_id)
                if inherited_fi:
                    continue

        old = previous_map.get(name)
        if (
            old is not None
            and old.policy_backed
            and old.provider == check.provider
            and all(
                (
                    check.config.get(key) == ENCRYPTED_SENTINEL
                    and old.config.get(key) == ENCRYPTED_SENTINEL
                )
                or (
                    check.row.get(key) == ENCRYPTED_SENTINEL
                    and old.row.get(key) == ENCRYPTED_SENTINEL
                )
                for key, _ in missing
            )
        ):
            continue
        if old is not None and old.enabled and old.provider == check.provider:
            old_missing = {
                key for key, _ in required if not _check_credential_value(old, key)
            }
            new_missing = {key for key, _ in missing}
            if new_missing <= old_missing and all(
                check.config.get(key) == old.config.get(key)
                and check.row.get(key) == old.row.get(key)
                for key, _ in required
            ):
                continue

        missing_key, missing_label = missing[0]
        raise MissingGuardrailCredentials(check.path, missing_key, missing_label)


def validate_guardrail_credentials(
    previous: object,
    guardrails: object,
    *,
    organization_id: Any = None,
    attaching_policy: bool = False,
) -> None:
    """Require provider credentials on enabled AI-powered guardrail checks."""
    _validate_provider_check_map(
        _provider_checks(previous),
        _provider_checks(guardrails, attaching_policy=attaching_policy),
        organization_id=organization_id,
    )
    if not isinstance(guardrails, dict):
        return
    field = "key_policies" if "key_policies" in guardrails else "keyPolicies"
    policies = guardrails.get(field)
    if not isinstance(policies, list):
        return
    raw_prev = previous.get(field) if isinstance(previous, dict) else None
    prev_policies_raw: list[Any] = raw_prev if isinstance(raw_prev, list) else []
    prev_by_id = {
        p["id"]: p
        for p in prev_policies_raw
        if isinstance(p, dict) and isinstance(p.get("id"), str)
    }
    for index, policy in enumerate(policies):
        if not isinstance(policy, dict):
            continue
        pid = policy.get("id")
        prev_policy = (
            prev_by_id.get(pid)
            if isinstance(pid, str) and pid in prev_by_id
            else (prev_policies_raw[index] if index < len(prev_policies_raw) else None)
        )
        inline_path = f"guardrails.{field}[{index}]"
        _validate_provider_check_map(
            _provider_checks(
                prev_policy,
                inline_path=inline_path,
                prefix=f"{inline_path}.",
            ),
            _provider_checks(
                policy,
                inline_path=inline_path,
                prefix=f"{inline_path}.",
            ),
            organization_id=organization_id,
        )


def prepare_inline_policy_eval_ids(
    previous: dict[str, Any], result: dict[str, Any], *, rewrite: bool = True
) -> None:
    # Validated even while a DB-backed assignment replaces the inline list at
    # push time: the stored list is pushed again once that assignment ends.
    checks = dict(_inline_policy_checks(result))
    if checks:
        prepare_guardrail_eval_ids(
            dict(_inline_policy_checks(previous)),
            checks,
            inline=True,
            rewrite=rewrite,
        )


def _policy_checks(raw: object) -> object:
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return raw
    # An omitted flag on a map entry is off, as push reads it.
    return [
        {**row, "name": name, "enabled": row.get("enabled", False)}
        if isinstance(row, dict)
        else row
        for name, row in raw.items()
    ]


def _policy_key_ids(
    policy: dict[str, Any], organization: Any
) -> tuple[object, list[str]]:
    """The policy's key refs as the key-policy API names them, and the refs
    that did not name a gateway key ID of the organization."""
    key_ids = policy["key_ids"] if "key_ids" in policy else policy.get("keyIds", [])
    if not isinstance(key_ids, list) or organization is None:
        return key_ids, []
    # An inline policy is pushed as saved, and the gateway matches its refs
    # to gateway key IDs only. The key-policy API names dashboard key IDs, so
    # each gateway key ID is mapped to its key's dashboard ID for its checks.
    refs = [ref for ref in key_ids if isinstance(ref, str) and ref]
    known = dict(
        AgentccAPIKey.no_workspace_objects.filter(
            organization=organization, deleted=False, gateway_key_id__in=refs
        ).values_list("gateway_key_id", "id")
    )
    unmapped = list(dict.fromkeys(ref for ref in refs if ref not in known))
    mapped = [
        str(known[ref]) if isinstance(ref, str) and ref in known else ref
        for ref in key_ids
    ]
    return mapped, unmapped


def _validate_inline_key_policy(
    policy: dict[str, Any], path: str, context: dict[str, Any]
) -> None:
    checks = _policy_checks(policy.get("checks"))
    key_ids, unmapped = _policy_key_ids(policy, context["organization"])
    serializer = AgentccGuardrailPolicySerializer(
        data={"scope": "key", "checks": checks, "applied_keys": key_ids},
        context=context,
    )
    field = "checks"
    try:
        checks = serializer.validate_checks(checks)
        field = "applied_keys"
        keys = serializer.validate_applied_keys(key_ids)
        if unmapped:
            # Every ref left unmapped passed the check above, so it is the
            # dashboard ID of one of the organization's keys. The gateway
            # never matches a dashboard ID, so the policy would never run.
            raise serializers.ValidationError(
                "Inline key policies name keys by gateway_key_id; the gateway "
                f"does not match these dashboard key IDs: {unmapped}"
            )
        serializer.validate({"scope": "key", "checks": checks, "applied_keys": keys})
    except serializers.ValidationError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {field: exc.detail}
        raise InvalidKeyPolicy(
            {f"{path}.{name}": message for name, message in detail.items()}
        ) from exc


def validate_inline_key_policies(
    guardrails: object, *, organization: object, lookups: object = None
) -> None:
    """Refuse an inline key policy that the key-policy API would refuse, or
    that names a key by its dashboard ID, which the gateway never matches."""
    if not isinstance(guardrails, dict):
        return
    field = "key_policies" if "key_policies" in guardrails else "keyPolicies"
    policies = guardrails.get(field)
    if not isinstance(policies, list):
        return
    context = {
        "organization": organization,
        "lookups": lookups,
        "policy_in_settings": True,
    }
    for index, policy in enumerate(policies):
        if isinstance(policy, dict):
            _validate_inline_key_policy(policy, f"guardrails.{field}[{index}]", context)


def _guardrail_policy_checks(
    policy: AgentccGuardrailPolicy, prefix: str
) -> dict[str, _EvalCheck]:
    # Push projects every policy row like a rule; its secrets stay attached.
    checks = policy.checks
    if not isinstance(checks, list) or not checks:
        return {}
    return futureagi_checks({"checks": checks}, attaching_policy=True, prefix=prefix)


def _key_policy_checks(policy: AgentccGuardrailPolicy | None) -> dict[str, _EvalCheck]:
    # _build_key_policies sends each active key policy saved through the API.
    # Every matching key policy runs, so no other policy shadows its checks.
    if (
        policy is None
        or not policy.is_active
        or policy.deleted
        or policy.scope != AgentccGuardrailPolicy.SCOPE_KEY
        or not policy.runs_on_gateway
    ):
        return {}
    return _guardrail_policy_checks(policy, "")


def _reached_keys(policy: AgentccGuardrailPolicy) -> set[str]:
    """Gateway key IDs a key policy reaches, as _build_key_policies sends them."""
    raw = policy.applied_keys if isinstance(policy.applied_keys, list) else []
    key_ids: set[str] = set()
    for raw_id in raw:
        try:
            key_ids.add(str(uuid.UUID(raw_id)))
        except (ValueError, AttributeError, TypeError):
            continue
    if not key_ids:
        return set()
    keys = AgentccAPIKey.no_workspace_objects.filter(
        organization_id=policy.organization_id,
        id__in=key_ids,
        deleted=False,
        status=AgentccAPIKey.ACTIVE,
    )
    return {key.gateway_key_id for key in keys if key.gateway_key_id}


def _turned_off(
    result: dict[str, _EvalCheck], before: AgentccGuardrailPolicy | None
) -> set[str]:
    """Rows ``before`` stored enabled that ``result`` disables, run or not."""
    if before is None:
        return set()
    stored = _guardrail_policy_checks(before, "")
    return {
        name
        for name, check in result.items()
        if not check.enabled and name in stored and stored[name].enabled
    }


def prepare_key_policy_eval_ids(
    written: AgentccGuardrailPolicy, before: AgentccGuardrailPolicy | None
) -> None:
    """Validate ``written`` (rewritten in place) against the row as it ran."""
    if before is not None and before.organization_id != written.organization_id:
        before = None
    previous = _key_policy_checks(before)
    result = _key_policy_checks(written)
    if result and previous:
        reached = _reached_keys(before) if before is not None else set()
        if _reached_keys(written) - reached:
            # A check that ran only for other keys starts running for the new
            # ones, so their enabled checks are turned on there. Removing keys
            # stays allowed: the key set is not part of the identity.
            previous = {
                name: check._replace(enabled=False) for name, check in previous.items()
            }
    # Disabling is always allowed, even on a dormant policy's first save.
    off = _turned_off(result, before)
    prepare_guardrail_eval_ids(
        previous, {name: check for name, check in result.items() if name not in off}
    )


def _runs_org_wide(
    policy: AgentccGuardrailPolicy | None, organization_id: uuid.UUID | str
) -> bool:
    return (
        policy is not None
        and policy.organization_id == organization_id
        and policy.scope == AgentccGuardrailPolicy.SCOPE_GLOBAL
        and policy.is_active
        and not policy.deleted
    )


def _global_policy_checks(
    organization_id: uuid.UUID | str,
    written: AgentccGuardrailPolicy,
    leaving: Iterable[object] = (),
) -> dict[str, tuple[str, _EvalCheck]]:
    """Org-wide (owner, check) winners as sync_guardrail_policies merges them."""
    global_ = AgentccGuardrailPolicy.SCOPE_GLOBAL
    others = AgentccGuardrailPolicy.no_workspace_objects.filter(
        organization_id=organization_id, scope=global_, is_active=True, deleted=False
    ).exclude(pk__in=[written.pk, *leaving])
    policies = list(others.order_by("priority", "name"))
    if _runs_org_wide(written, organization_id):
        # ``written`` may be unsaved, so the database places it: the name
        # collation is then the one sync's query orders by.
        ahead = Q(priority=written.priority, name__lt=written.name)
        ahead |= Q(priority__lt=written.priority)
        policies.insert(others.filter(ahead).count(), written)
    enforce_names = enforce_policy_check_names(policies)
    winners: dict[str, tuple[str, _EvalCheck]] = {}
    for policy in policies:
        rows = policy.checks if isinstance(policy.checks, list) else []
        # A monitor policy's row gives way to an enforce policy's of that name.
        merged_rows = global_policy_checks_to_merge(policy, rows, enforce_names)
        merged_names = {
            row["name"]
            for row in merged_rows
            if isinstance(row, dict) and isinstance(row.get("name"), str)
        }
        for name in merged_names:
            # A later policy's row of a name wins, whatever its provider.
            winners.pop(name, None)
        drop_replaced_aliases(winners, merged_rows)
        owner = str(policy.pk)
        prefix = "" if policy.pk == written.pk else f"guardrail_policies.{policy.name}."
        for name, check in _guardrail_policy_checks(policy, prefix).items():
            if name in merged_names:
                winners[name] = (owner, check)
    return winners


def _definition(row: dict[str, Any]) -> dict[str, Any]:
    # Sync and the editor add underscore metadata; names and flags compare apart.
    return {
        k: v
        for k, v in row.items()
        if k not in ("name", "enabled") and not str(k).startswith("_")
    }


def prepare_global_policy_eval_ids(
    organization_id: uuid.UUID | str,
    written: AgentccGuardrailPolicy,
    running: object,
    before: AgentccGuardrailPolicy | None = None,
    *,
    leaving: Iterable[object] = (),
) -> None:
    """Validate the org-wide winners after a write against what ran before it.

    ``running`` is the active config's guardrails, which hold the org-wide
    checks that ran: org-config saves replace them without a policy sync.
    A winner is the check that ran only if the same policy owned it or its
    definition is unchanged, so a priority or name change cannot hand a
    running name to a definition that was never validated. A running check
    that selects a Protect Template is never the check that ran for a
    definition that selects none, since that would run it without one: an
    enabled one is refused, whoever owns it. Only ``written``'s
    rows are rewritten in place. Other policies' rows are pushed as stored,
    and only one that would run is refused: turning on a disabled one is
    validated where it is turned on.

    ``before`` is ``written`` as saved. The settings editor stores every row
    it saves under its own policy, so a running row is also ``written``'s own
    when it matches ``written``'s saved row of that name.

    ``leaving`` names other policies the same write removes, such as the
    other rows of a bulk delete.
    """
    winners = _global_policy_checks(organization_id, written, leaving)
    mine = str(written.pk)
    saved: dict[str, _EvalCheck] = {}
    if before is not None and _runs_org_wide(before, organization_id):
        saved = _guardrail_policy_checks(before, "")
    running_checks = futureagi_checks(running)
    previous: dict[str, _EvalCheck] = {}
    for name, old in running_checks.items():
        winner = winners.get(name)
        if winner is None:
            continue  # Removed: never refused.
        owner, check = winner
        if (
            old.enabled
            and _selected_as_stored(old.config, inline=False)
            and not _selected_as_stored(check.config, inline=False)
        ):
            # A gateway edit can select a template on a policy's running row.
            # A definition without one is validated as new, even the owner's.
            continue
        # Gateway edits write rows without an owner, and the editor copies
        # other policies' rows under its own.
        same_owner = str(old.row.get("_policy")) == owner
        if not same_owner and owner == mine and name in saved:
            same_owner = _definition(old.row) == _definition(saved[name].row)
        if same_owner or _definition(old.row) == _definition(check.row):
            previous[name] = old
    others = {
        name: check
        for name, (owner, check) in winners.items()
        if owner != mine and check.enabled
    }
    prepare_guardrail_eval_ids(previous, others, rewrite=False)
    own = {name: check for name, (owner, check) in winners.items() if owner == mine}
    if before is not None and before.organization_id != organization_id:
        before = None
    # A disabled row of ``written`` only stops a running name it takes over,
    # as another policy's disabled row would. Disabling is always allowed, and
    # a disabled row ``written`` ran is not created here once the config stops
    # listing it.
    kept = saved.keys() | _turned_off(own, before)
    prepare_guardrail_eval_ids(
        previous,
        {
            name: check
            for name, check in own.items()
            if check.enabled
            or (name not in kept and (name not in running_checks or name in previous))
        },
    )


class EffectiveOrgBudgetSerializer(serializers.Serializer):
    """Server-computed effective organization budget enforced by the gateway."""

    level = serializers.CharField()
    limit = serializers.FloatField()
    period = serializers.CharField()
    action = serializers.CharField()
    throttle_rpm = serializers.IntegerField(required=False)


class AgentccOrgConfigSerializer(serializers.ModelSerializer):
    effective_org_budget = serializers.SerializerMethodField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A list of versions reads the organization's keys once.
        self._keys_of = lru_cache(maxsize=None)(active_org_keys)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["cost_tracking"] = normalize_cost_tracking_config(
            data.get("cost_tracking")
        )
        data["cache"] = normalize_cache_config(data.get("cache"))
        # Saved MCP server credentials read as the placeholder, for every role.
        data["mcp"] = masked_mcp_settings(data.get("mcp"))
        # Legacy aliases must not survive hydration: UI edits use canonical keys.
        # Saved versions are read, never refused, so every version stays loadable.
        normalized_guardrails = normalize_saved_guardrail_settings(
            data.get("guardrails") or {}
        )
        # Inspect unmasked colliding entries for differing identity/undefined
        # field names (never returning values) before secret masking replaces
        # distinct credentials with the same sentinel.
        unmerged_conflict_fields = collision_unmerged_fields_for_guardrails(
            normalized_guardrails
        )
        data["guardrails"] = mask_guardrail_config_secrets(normalized_guardrails)
        # The credentials in MCP server URLs and their header values, and those
        # in the A2A, cache, alerting and audit sections, read as the same
        # placeholder, after the normalising above; a save that sends it back
        # keeps the stored value.
        data["mcp"] = mask_org_config_secrets("mcp", data["mcp"])
        for section in MASKED_SECTIONS:
            data[section] = mask_org_config_secrets(section, data.get(section))
        # Read-only, never saved back: what the gateway runs for each check
        # (a map entry with no action runs as log), and the checks a stored
        # config names twice, which a push merges into one entry until one is
        # removed.
        data["guardrail_runtime_actions"] = runtime_check_actions(data["guardrails"])
        conflicts = []
        for section, first, later in guardrail_check_collisions(data["guardrails"]):
            item: dict[str, Any] = {"section": section, "keys": [first, later]}
            fields = unmerged_conflict_fields.get(
                (section, canonical_check_name(first))
            )
            if fields:
                item["fields"] = fields
            conflicts.append(item)
        data["guardrail_conflicts"] = conflicts
        # Read-only: a stored remediation the gateway does not support, described
        # the same way a save refuses it, so older versions stay loadable.
        data["guardrail_remediation_error"] = guardrails_remediation_error(
            data["guardrails"]
        )
        # Read-only too: the rules and patterns with a mistake, and what comes of it.
        data["guardrail_notes"] = guardrail_notes(
            data["guardrails"], org_id=getattr(instance, "organization_id", None)
        )
        # Mask any guardrail secrets (both nested config.* and one-level-up
        # fields) on all org-config reads and gateway config responses.
        data["guardrails"] = mask_guardrail_secrets(data["guardrails"])
        if isinstance(data.get("routing"), dict):
            data["routing"] = mask_guardrail_secrets(data["routing"])
        data["budget_key_matches"] = match_budget_keys(
            getattr(instance, "organization", None),
            data.get("budgets"),
            self._keys_of,
        )
        return data

    @swagger_serializer_method(
        serializer_or_field=EffectiveOrgBudgetSerializer(allow_null=True)
    )
    def get_effective_org_budget(self, obj: AgentccOrgConfig) -> dict[str, Any] | None:
        return effective_org_budget(getattr(obj, "budgets", None))

    class Meta:
        model = AgentccOrgConfig
        fields = [
            "id",
            "organization",
            "version",
            "guardrails",
            "routing",
            "cache",
            "rate_limiting",
            "budgets",
            "effective_org_budget",
            "cost_tracking",
            "ip_acl",
            "alerting",
            "privacy",
            "tool_policy",
            "mcp",
            "a2a",
            "audit",
            "model_database",
            "model_map",
            "managed_models",
            "tools",
            "identity",
            "is_active",
            "created_by",
            "change_description",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "version",
            "is_active",
            "created_by",
            "created_at",
            "updated_at",
        ]


class OrgConfigActivationSerializer(serializers.Serializer):
    at = serializers.DateTimeField()
    by = serializers.CharField(
        allow_null=True,
        help_text="The person's name, or the email of an account without one. "
        "Null for readers who are no Owner or Admin, and when the account no "
        "longer exists.",
    )
    from_version = serializers.IntegerField(
        allow_null=True, help_text="The version that was in use before."
    )


class OrgConfigGuardrailChangeSerializer(serializers.Serializer):
    at = serializers.DateTimeField()
    by = serializers.CharField(
        allow_null=True, help_text="Who it was, by the same rule as last_activation.by."
    )


class OrgConfigVersionSerializer(AgentccOrgConfigSerializer):
    """A version as the history lists it (org_config_history.with_history)."""

    created_by_name = serializers.CharField(
        read_only=True,
        allow_null=True,
        help_text="Who saved the version, by the same rule as last_activation.by.",
    )
    last_activation = OrgConfigActivationSerializer(
        read_only=True,
        allow_null=True,
        help_text="The last time the version was put back into use, null when it "
        "never was.",
    )
    last_guardrail_change = OrgConfigGuardrailChangeSerializer(
        read_only=True,
        allow_null=True,
        help_text="The last time a guardrail policy changed the checks of the "
        "version while it was in use, which saves no new one. Null when none did.",
    )

    class Meta(AgentccOrgConfigSerializer.Meta):
        fields = [
            *AgentccOrgConfigSerializer.Meta.fields,
            "created_by_name",
            "last_activation",
            "last_guardrail_change",
        ]


ORG_CONFIG_LIST_MAX_PAGE_SIZE = 100


class OrgConfigListQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=ORG_CONFIG_LIST_MAX_PAGE_SIZE,
        help_text="Most versions to return in one page, newest first. Without "
        "it, every version is returned in one answer.",
    )
    before_version = serializers.IntegerField(
        required=False,
        min_value=1,
        help_text="Return the versions older than this one: the "
        "next_before_version of the page before. Needs limit.",
    )

    def validate(self, attrs):
        if "before_version" in attrs and "limit" not in attrs:
            raise serializers.ValidationError(
                {"limit": "limit is required with before_version."}
            )
        return attrs


class OrgConfigListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = OrgConfigVersionSerializer(many=True)
    next_before_version = serializers.IntegerField(
        required=False,
        help_text="The before_version of the next page. Sent only with limit, "
        "while older versions remain.",
    )


class AgentccOrgConfigActiveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccOrgConfigSerializer(allow_null=True)


def _allowed_as_stored(validate):
    """Let through a section this save sends back just as it is stored.

    The guardrail, cache and routing pages send every section with their own
    change, so a value stored before a check existed must not refuse that
    change. A section the save edits, turns on or brings back is checked.
    """
    section = validate.__name__.removeprefix("validate_")

    @functools.wraps(validate)
    def checked(self, value):
        try:
            return validate(self, value)
        except serializers.ValidationError:
            if not self._is_as_stored(section, value):
                raise
            return value

    return checked


class AgentccOrgConfigWriteSerializer(serializers.Serializer):
    """Serializer for creating a new org config version."""

    guardrails = serializers.JSONField(required=False, default=dict)
    routing = serializers.JSONField(required=False, default=dict)
    cache = serializers.JSONField(required=False, default=default_cache_config)
    rate_limiting = serializers.JSONField(required=False, default=dict)
    budgets = serializers.JSONField(required=False, default=dict)
    cost_tracking = serializers.JSONField(
        required=False, default=default_cost_tracking_config
    )
    ip_acl = serializers.JSONField(required=False, default=dict)
    alerting = serializers.JSONField(required=False, default=dict)
    privacy = serializers.JSONField(required=False, default=dict)
    tool_policy = serializers.JSONField(required=False, default=dict)
    mcp = serializers.JSONField(required=False, default=dict)
    a2a = serializers.JSONField(required=False, default=dict)
    audit = serializers.JSONField(required=False, default=dict)
    model_database = serializers.JSONField(required=False, default=dict)
    model_map = serializers.JSONField(required=False, default=dict)
    change_description = serializers.CharField(
        required=False, default="", allow_blank=True
    )

    @classmethod
    def _same_json_value(cls, left, right):
        """Compare parsed JSON values without treating bools as ints."""
        if type(left) is bool or type(right) is bool:
            return type(left) is type(right) and left == right
        if isinstance(left, dict) and isinstance(right, dict):
            return left.keys() == right.keys() and all(
                cls._same_json_value(left[k], right[k]) for k in left
            )
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(
                cls._same_json_value(a, b) for a, b in zip(left, right, strict=True)
            )
        return left == right

    def _is_as_stored(self, section, value):
        """Whether ``value`` is the active version's ``section``, as a read
        shows it: with each credential as the placeholder."""
        org = self.context.get("organization")
        if org is None:
            return False
        stored = (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            )
            .values_list(section, flat=True)
            .first()
        )
        if not isinstance(stored, dict):
            return False
        return self._same_json_value(value, stored) or self._same_json_value(
            value, mask_org_config_secrets(section, stored)
        )

    def validate_guardrails(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("guardrails must be a JSON object")
        lookups = self.context.get("lookups")
        if reason := guardrail_settings_error(value, lookups=lookups):
            raise serializers.ValidationError(reason)
        if reason := check_collision_error(value):
            raise serializers.ValidationError(reason)
        if reason := guardrail_check_config_error(value):
            raise serializers.ValidationError(reason)
        if reason := redact_action_error(value):
            raise serializers.ValidationError(reason)
        if reason := guardrails_remediation_error(value):
            raise serializers.ValidationError(reason)
        if reason := guardrails_empty_pattern_error(value) or new_check_error(
            value, self.context.get("organization")
        ):
            raise serializers.ValidationError(reason)
        validate_inline_key_policies(
            value, organization=self.context.get("organization"), lookups=lookups
        )
        try:
            return normalize_guardrail_settings(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_routing(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("routing must be a JSON object")
        paths = push_only_secret_paths(routing=value)
        if paths:
            raise serializers.ValidationError(
                str(SecretInConfig(paths)), code=SECRET_IN_CONFIG
            )
        return value

    def validate_cache(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("cache must be a JSON object")
        semantic = value.get("semantic")
        if (
            isinstance(semantic, dict)
            and "enabled" in semantic
            and not isinstance(semantic["enabled"], bool)
        ):
            raise serializers.ValidationError(
                "cache.semantic.enabled must be a boolean"
            )
        if reason := cache_default_ttl_error(value):
            raise serializers.ValidationError(reason)
        if reason := cache_semantic_threshold_error(value):
            raise serializers.ValidationError(reason)
        return normalize_cache_config(value)

    def validate_rate_limiting(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("rate_limiting must be a JSON object")
        return value

    @_allowed_as_stored
    def validate_budgets(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("budgets must be a JSON object")
        valid_periods = {"daily", "weekly", "monthly", "total"}
        # Validate hierarchical budget levels: teams, users, keys, tags.
        for level_key in ("teams", "users", "keys", "tags"):
            level_map = value.get(level_key)
            if level_map is None:
                continue
            if not isinstance(level_map, dict):
                raise serializers.ValidationError(
                    f"budgets.{level_key} must be a JSON object"
                )
            for name, entry in level_map.items():
                if not isinstance(entry, dict):
                    raise serializers.ValidationError(
                        f"budgets.{level_key}.{name} must be a JSON object"
                    )
                if "limit" in entry:
                    try:
                        float(entry["limit"])
                    except (TypeError, ValueError):
                        raise serializers.ValidationError(
                            f"budgets.{level_key}.{name}.limit must be a number"
                        ) from None
                if "period" in entry and entry["period"] not in valid_periods:
                    raise serializers.ValidationError(
                        f"budgets.{level_key}.{name}.period must be one of: "
                        f"{', '.join(sorted(valid_periods))}"
                    )
                if "hard" in entry and not isinstance(entry["hard"], bool):
                    raise serializers.ValidationError(
                        f"budgets.{level_key}.{name}.hard must be a boolean"
                    )
                per_model = entry.get("per_model")
                if per_model is not None:
                    if not isinstance(per_model, dict):
                        raise serializers.ValidationError(
                            f"budgets.{level_key}.{name}.per_model must be a JSON object"
                        )
                    for model_name, model_limit in per_model.items():
                        try:
                            float(model_limit)
                        except (TypeError, ValueError):
                            raise serializers.ValidationError(
                                f"budgets.{level_key}.{name}.per_model.{model_name} must be a number"
                            ) from None
        if reason := budget_limits_error(value):
            raise serializers.ValidationError(reason)
        if reason := budget_hard_limit_error(value, self.context.get("stored_budgets")):
            raise serializers.ValidationError(reason)
        org = self.context.get("organization")
        if org is not None:
            key_error = budget_keys_validation_error(
                org, value, self.context.get("stored_budgets")
            )
            if key_error:
                # The guardrail, cache and routing pages send the stored budgets
                # back with their own change: refuse only identifiers they add.
                stored_budgets = (
                    AgentccOrgConfig.no_workspace_objects.filter(
                        organization=org, is_active=True, deleted=False
                    )
                    .values_list("budgets", flat=True)
                    .first()
                )
                key_error = budget_keys_validation_error(
                    org, value, stored_budgets=stored_budgets
                )
            if key_error:
                raise serializers.ValidationError({"keys": key_error})
        return value

    def validate_cost_tracking(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("cost_tracking must be a JSON object")
        return normalize_cost_tracking_config(value)

    def _active_section(self, field):
        """``field`` of the organization's active version, None without one."""
        org = self.context.get("organization")
        if org is None:
            return None
        return (
            AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            )
            .values_list(field, flat=True)
            .first()
        )

    @_allowed_as_stored
    def validate_ip_acl(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("ip_acl must be a JSON object")
        if reason := ip_acl_error(value, stored=self._active_section("ip_acl")):
            raise serializers.ValidationError(reason)
        return value

    @_allowed_as_stored
    def validate_alerting(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("alerting must be a JSON object")
        channels = value.get("channels")
        entries: Iterable[tuple[object, object]]
        if isinstance(channels, dict):
            entries = channels.items()
        elif isinstance(channels, list):
            entries = enumerate(channels)
        else:
            entries = ()
        for key, channel in entries:
            if not isinstance(channel, dict):
                continue
            channel_type = channel.get("type", "webhook")
            if (
                not isinstance(channel_type, str)
                or channel_type not in _ALERT_CHANNEL_TYPES
            ):
                raise serializers.ValidationError(
                    f"alerting.channels[{key}].type must be one of: "
                    f"{', '.join(sorted(_ALERT_CHANNEL_TYPES))}"
                )
        lookups = self.context.get("lookups")
        reason = alerting_settings_error(value, lookups=lookups)
        reason = reason or alert_rule_windows_error(value)
        if reason:
            raise serializers.ValidationError(reason)
        return value

    @_allowed_as_stored
    def validate_privacy(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("privacy must be a JSON object")
        stored = self._active_section("privacy")
        if reason := privacy_patterns_error(value, stored=stored):
            raise serializers.ValidationError(reason)
        return value

    def validate_tool_policy(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("tool_policy must be a JSON object")
        return value

    def validate_mcp(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("mcp must be a JSON object")
        stored_mcp = self.context.get("stored_mcp")
        if stored_mcp is None:
            stored_mcp = self._active_section("mcp")
        if reason := mcp_server_id_error(value, stored_mcp=stored_mcp):
            raise serializers.ValidationError(reason)
        return value

    def validate_a2a(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("a2a must be a JSON object")
        return value

    @_allowed_as_stored
    def validate_audit(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("audit must be a JSON object")
        valid_severities = {"info", "warn", "error", "critical"}
        if value.get("min_severity") and value["min_severity"] not in valid_severities:
            raise serializers.ValidationError(
                f"min_severity must be one of: {', '.join(sorted(valid_severities))}"
            )
        valid_sink_types = {"stdout", "file", "webhook"}
        for sink in value.get("sinks", []):
            if not isinstance(sink, dict):
                raise serializers.ValidationError("Each sink must be a JSON object")
            sink_type = sink.get("type", "stdout")
            if sink_type not in valid_sink_types:
                raise serializers.ValidationError(
                    f"Sink type must be one of: {', '.join(sorted(valid_sink_types))}"
                )
        return value

    def validate_model_database(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("model_database must be a JSON object")
        overrides = value.get("overrides", {})
        if overrides and not isinstance(overrides, dict):
            raise serializers.ValidationError(
                "model_database.overrides must be a JSON object"
            )
        for model_id, override in overrides.items():
            if not isinstance(override, dict):
                raise serializers.ValidationError(
                    f"Override for model '{model_id}' must be a JSON object"
                )
        return value

    def validate_model_map(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("model_map must be a JSON object")
        for model_name, provider_id in value.items():
            if not isinstance(model_name, str) or not isinstance(provider_id, str):
                raise serializers.ValidationError(
                    "model_map must be a mapping of string model names to string provider IDs"
                )
        return value


_CATALOG_REF_KEYS = ("catalog_ref", "catalogRef")


def connector_catalog_ref(entry: object) -> str | None:
    """Return a server entry's catalog_ref under the first spelling present."""
    if not isinstance(entry, dict):
        return None
    for key in _CATALOG_REF_KEYS:
        if key in entry:
            value = entry[key]
            return value if isinstance(value, str) and value else None
    return None


def has_catalog_ref_key(entry: object) -> bool:
    """Return whether an entry carries a catalog_ref key under any spelling."""
    return isinstance(entry, dict) and any(key in entry for key in _CATALOG_REF_KEYS)


# --- Gateway V2 additive helpers ---


SECRET_IN_CONFIG = "secret_in_config"

MCP_CREDENTIAL_VAULT_OWNED = "mcp_credential_vault_owned"

MCP_CREDENTIAL_ORIGIN_CHANGED = "mcp_credential_origin_changed"

MCP_CREDENTIAL_KIND_INVALID = "mcp_credential_kind_invalid"

VS_ID_IMMUTABLE = "vs_id_immutable"

FORWARD_HEADER_REFUSED = "forward_header_refused"

CAPABILITY_MANAGED_NOT_ALLOWED = "capability_managed_not_allowed"

CONNECTOR_SERVER_NOT_OWN_VIRTUAL_SERVER = "connector_server_not_own_virtual_server"

CONNECTOR_CATALOG_REF_LOCKED = "connector_catalog_ref_locked"

CONNECTOR_CATALOG_REF_RESERVED = "connector_catalog_ref_reserved"

_V2_MCP_KEYS = (
    "access",
    "virtual_servers",
    "managed_tools",
    "pinning",
    "scanning",
    "flow_control",
    "policy",
    "shaping",
)

_V2_MCP_SERVER_KEYS = (
    "era",
    "credential",
    "trusted_annotations",
    "timeout_ms",
    "tools_cache_ttl_seconds",
    "forward_headers",
    "propagate_depth",
    "enabled",
    "oauth",
    "labels",
    # AM-C9: a server added from the connector catalog.
    "catalog_ref",
    "url_variables",
    # A catalog server's customer-set key part values.
    "part_values",
)

_MCP_SERVER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

_MCP_CATALOG_REF = re.compile(
    r"^[a-z][a-z0-9-]{1,39}/[a-z][a-z0-9-]{1,23}"
    r"@(0|[1-9][0-9]*)[.](0|[1-9][0-9]*)[.](0|[1-9][0-9]*)$"
)

_MCP_URL_VARIABLE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,31}$")

_MCP_URL_VARIABLE_VALUE = re.compile(r"^[!-~]{1,253}$")

_MCP_URL_VARIABLES_MAX = 16

_MCP_PART_VALUE_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$")

_MCP_PART_VALUES_MAX = 8

CONNECTOR_PART_VALUES_LOCKED = "connector_part_values_locked"

_MCP_VIRTUAL_SERVER_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

_MCP_MANAGED_GLOB = re.compile(
    r"^(fagi\.[a-z0-9*][a-z0-9_.*-]*|[a-z*][a-z0-9_.*]*)/[^/\s]+$"
)

_MCP_REFUSED_FORWARD_HEADERS = frozenset(
    {
        "authorization",
        "cookie",
        "x-api-key",
        "proxy-authorization",
        "mcp-session-id",
        "mcp-protocol-version",
    }
)

_MCP_REFUSED_FORWARD_PREFIXES = ("x-agentcc-", "x-omega-")

_HTTP_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")

_MCP_TENANT_TRANSPORTS = ("http", "sse")

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

BYOK_ONLY_TOOL_CARDS = frozenset(
    f"{capability}/{vendor}"
    for capability, vendors in {
        "browsers": (
            "bright_data",
            "browserless",
            "cloudflare_browser",
            "e2b_desktop",
            "hyperbrowser",
            "steel",
        ),
        "connectors": ("arcade", "composio", "merge", "nango", "pipedream", "zapier"),
        "data": (
            "apollo",
            "fmp",
            "mapbox",
            "massive",
            "newsapi",
            "open_meteo",
            "openweather",
            "pdl",
            "tomorrow_io",
        ),
        "documents": (
            "aws_textract",
            "azure_document_intelligence",
            "google_document_ai",
            "llamaparse",
            "unstructured",
        ),
        "fetch": (
            "apify",
            "bright_data",
            "cloudflare_browser",
            "jina",
            "scrapingbee",
            "spider",
            "zyte",
        ),
        "guardrails": (
            "azure_content_safety",
            "bedrock_guardrails",
            "google_model_armor",
            "lakera",
            "llama_guard",
            "openai_moderation",
        ),
        "media": ("gemini_media", "ideogram", "kling", "openai_images", "replicate"),
        "memory": ("letta", "mixedbread", "pinecone", "qdrant", "supermemory"),
        "payments": (
            "blockrun",
            "coinbase_cdp",
            "lithic",
            "mastercard",
            "ramp",
            "skyfire",
            "stripe",
            "visa",
        ),
        "sandboxes": (
            "cloudflare_sandbox",
            "daytona",
            "e2b",
            "modal",
            "runloop",
            "vercel_sandbox",
        ),
        "search": (
            "brave",
            "gemini_grounding",
            "jina",
            "linkup",
            "searxng",
            "serpapi",
            "serper",
            "youcom",
        ),
        "speech": ("gladia", "google_speech"),
    }.items()
    for vendor in vendors
)

_TOOL_CAPABILITY = re.compile(r"^[a-z][a-z0-9_.]*$")

_TOOL_VENDOR = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

_TOOL_OPTION = re.compile(r"^[a-z][a-z0-9_]*$")

_DOMAIN_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _contract_messages(path, error):
    return [
        f"{'.'.join([path, *(str(part) for part in item['loc'])])}: {item['msg']}"
        for item in error.errors()
    ]


def _validate_contract(path, value, contract_model, fields=None):
    """
    Validate `value` strictly against `contract_model`. With `fields`, only
    those keys (in any accepted spelling) are checked.
    """
    if not isinstance(value, dict):
        return
    if fields is not None:
        names = frozenset().union(
            *(field_input_names(contract_model, field) for field in fields)
        )
        value = {key: item for key, item in value.items() if key in names}
        if not value:
            return
    try:
        contract_model.model_validate(value, strict=True)
    except ContractValidationError as e:
        raise serializers.ValidationError(_contract_messages(path, e)) from None


def _tools_problems(tools):
    """validate_tools' checks beyond the contract, as messages."""
    problems = []
    capabilities = tools.get("capabilities") or {}
    for name in sorted(capabilities):
        path = f"tools.capabilities.{name}"
        if not _TOOL_CAPABILITY.match(name):
            problems.append(
                f"{path}: a capability name must match {_TOOL_CAPABILITY.pattern}"
            )
        capability = capabilities[name] or {}
        providers = capability.get("providers") or []
        for vendor in providers:
            if not _TOOL_VENDOR.match(vendor):
                problems.append(
                    f"{path}.providers: {vendor!r} must match {_TOOL_VENDOR.pattern}"
                )
        if len(set(providers)) != len(providers):
            problems.append(f"{path}.providers lists a vendor twice")
        problems += _tool_option_problems(
            path,
            capability.get("defaults") or {},
            capability.get("pinned") or {},
            providers,
        )
    domains = (tools.get("policy") or {}).get("domains") or {}
    return problems + _domain_policy_problems(domains)


def _tool_option_problems(path, defaults, pinned, providers):
    problems = []
    for kind, options in (("defaults", defaults), ("pinned", pinned)):
        for key in sorted(options):
            if not _TOOL_OPTION.match(key):
                problems.append(
                    f"{path}.{kind}: option {key!r} must match {_TOOL_OPTION.pattern}"
                )
            if options[key] is None:
                problems.append(f"{path}.{kind}.{key} must not be null")
    for key in sorted(pinned.keys() & defaults.keys()):
        pinned_type, default_type = _json_type(pinned[key]), _json_type(defaults[key])
        if None not in (pinned[key], defaults[key]) and pinned_type != default_type:
            problems.append(
                f"{path}.pinned.{key} is a {pinned_type} but its default is a {default_type}"
            )
    if "provider" in pinned:
        vendor = pinned["provider"]
        if not isinstance(vendor, str) or not _TOOL_VENDOR.match(vendor):
            problems.append(f"{path}.pinned.provider must be a vendor id")
        elif providers and vendor not in providers:
            problems.append(
                f"{path}.pinned.provider {vendor!r} is not in {path}.providers"
            )
    return problems


def _json_type(value):
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


def _domain_policy_problems(domains):
    problems = []
    named = {}
    for kind in ("allow", "deny"):
        entries = domains.get(kind) or []
        for entry in entries:
            if not _is_domain_pattern(entry):
                problems.append(
                    f"tools.policy.domains.{kind}: {entry!r} is not a host name or *.<host name>"
                )
        named[kind] = {entry.lower() for entry in entries if isinstance(entry, str)}
    both = named["allow"] & named["deny"]
    if both:
        problems.append(
            f"tools.policy.domains: {', '.join(sorted(both))} is both allowed and denied"
        )
    return problems


def _is_domain_pattern(entry):
    if not isinstance(entry, str):
        return False
    host = entry.removeprefix("*.")
    if not host or len(host) > 253:
        return False
    return all(_DOMAIN_LABEL.match(label) for label in host.lower().split("."))


def _refuse_managed_byok_only(mcp):
    """Refuse an mcp.managed_tools.allow glob that names a byok_only card
    (``search/brave``, ``*/brave``, ``search/brav[e]``), under every spelling
    the contract accepts for managed_tools: config_push pushes ``managedTools``
    as managed_tools, so both are read. A vendor glob with * or ?
    (``search/*``) is a wildcard and names no vendor; the gateway never admits
    a byok_only vendor as managed. The gateway's CheckOrgConfig applies the
    same rule."""
    named = [glob for glob in _managed_tools_allow(mcp) if _names_byok_only(glob)]
    if named:
        raise serializers.ValidationError(
            f"mcp.managed_tools.allow names a byok_only vendor ({', '.join(named)}): "
            "its terms allow only the org's own key, so it cannot be managed.",
            code=CAPABILITY_MANAGED_NOT_ALLOWED,
        )


def _managed_tools_sections(mcp):
    """mcp.managed_tools under each of the contract's spellings, in a fixed
    order; only the ones that are objects."""
    if not isinstance(mcp, Mapping):
        return []
    return [
        mcp[key]
        for key in sorted(field_input_names(contract.MCPOrgConfig, "managed_tools"))
        if isinstance(mcp.get(key), Mapping)
    ]


def _managed_tools_allow(mcp):
    """Every allow glob of mcp.managed_tools, read under each of the
    contract's spellings of managed_tools and allow."""
    globs = []
    for managed in _managed_tools_sections(mcp):
        for allow_key in sorted(
            field_input_names(contract.MCPManagedToolsConfig, "allow")
        ):
            allow = managed.get(allow_key)
            if isinstance(allow, list):
                globs += [glob for glob in allow if isinstance(glob, str)]
    return globs


def _names_byok_only(glob):
    """Whether a <capability-glob>/<vendor-glob> names a byok_only card under
    the gateway's glob syntax (Go's path.Match)."""
    capability_glob, slash, vendor_glob = glob.partition("/")
    if not slash or capability_glob.startswith("fagi."):
        return False
    if any(char in vendor_glob for char in "*?"):
        return False
    capability_re, vendor_re = _go_glob(capability_glob), _go_glob(vendor_glob)
    if capability_re is None or vendor_re is None:
        return False
    return any(
        capability_re.fullmatch(capability) and vendor_re.fullmatch(vendor)
        for capability, vendor in (card.split("/", 1) for card in BYOK_ONLY_TOOL_CARDS)
    )


def _go_glob(pattern):
    """Go's path.Match pattern syntax, the gateway's glob matcher, as a
    regex: * and ? within a segment, [...] classes with ^ and ranges, and \\
    escapes. None for a malformed pattern, which path.Match matches nothing
    with. Python's fnmatch differs (a literal \\, [!...] negation), so it is
    not used for a glob the gateway also reads."""
    pieces = [""]  # what stands between the stars
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "[":
            parsed = _go_glob_class(pattern, i + 1)
            if parsed is None:
                return None
            regex, i = parsed
            pieces[-1] += regex
            continue
        if char == "\\":
            i += 1
            if i == len(pattern):
                return None
            pieces[-1] += re.escape(pattern[i])
        elif char == "*":
            pieces.append("")
        else:
            pieces[-1] += "[^/]" if char == "?" else re.escape(char)
        i += 1
    regex, *others = pieces
    if others:
        # Compared from left to right, as path.Match does.
        *between, end = others
        regex += "".join(f"(?>[^/]*?{piece})" for piece in between) + f"[^/]*{end}"
    return re.compile(regex, re.DOTALL)


def _go_glob_class(pattern, i):
    """The [...] class whose body starts at i, as (regex, index after its
    ]), or None when it is malformed."""
    negated = pattern.startswith("^", i)
    i += negated
    ranges, count = [], 0
    while not (pattern.startswith("]", i) and count):
        low, i = _go_glob_class_char(pattern, i)
        high = low
        if low is not None and pattern.startswith("-", i):
            high, i = _go_glob_class_char(pattern, i + 1)
        if low is None or high is None:
            return None
        if low <= high:
            ranges.append(f"{re.escape(low)}-{re.escape(high)}")
        count += 1
    if not ranges:
        return ("." if negated else "(?!)"), i + 1
    return f"[{'^' if negated else ''}{''.join(ranges)}]", i + 1


def _go_glob_class_char(pattern, i):
    """One class character at i (path.Match's getEsc), unescaped, and the
    index after it; None for a -, a ], a dangling \\ or a class that ends
    there."""
    if i >= len(pattern) or pattern[i] in "-]":
        return None, i
    if pattern[i] == "\\":
        i += 1
    if i + 1 >= len(pattern):
        return None, i
    return pattern[i], i + 1


_ISSUED_VS_IDS = contextvars.ContextVar("agentcc_issued_vs_ids", default=frozenset())  # type: ignore[var-annotated]


def _checked_mcp(value, stored):
    """``value`` (an mcp section) checked against the org's stored one, with
    every virtual server's id: the rules of validate_mcp."""
    stored = stored if isinstance(stored, dict) else {}
    servers = value.get("servers")
    if servers is not None and not isinstance(servers, dict):
        raise serializers.ValidationError("mcp.servers must be a JSON object")
    stored_servers = stored.get("servers")
    stored_servers = stored_servers if isinstance(stored_servers, dict) else {}
    for server_id, entry in (servers or {}).items():
        _validate_mcp_server(
            server_id, entry, stored_entry=stored_servers.get(server_id)
        )
    _validate_contract("mcp", value, contract.MCPOrgConfig, _V2_MCP_KEYS)
    # The byok_only refusal first, so a glob that names such a vendor gets its
    # own code even when its spelling ([s]earch/brave) also fails the shape
    # check; then the shape check under every spelling the contract reads
    # (and config_push pushes) as managed_tools (W2c integration, V4 IR-6).
    _refuse_managed_byok_only(value)
    for managed_tools in _managed_tools_sections(value):
        _validate_managed_tool_globs(managed_tools)
    if value.get("virtual_servers") is None:
        return value
    value = copy.deepcopy(value)
    value["virtual_servers"] = _with_virtual_server_ids(
        value["virtual_servers"],
        stored.get("virtual_servers"),
        issued=_ISSUED_VS_IDS.get(),
    )
    return value


def enforce_mcp_write(value, stored):
    """The mcp rules, rerun by every config write under the org lock against
    the locked active version.

    update-config and the single-section MCP actions (update-mcp-server and
    the rest) never run validate_mcp, and POST org-configs/ runs it before
    the lock. So the writer reruns the server, header and glob rules, and the
    id rule against the version it is about to replace: an existing slug
    keeps its stored id, a new slug gets one, and an id a client set on a new
    slug or changed is refused. It also refuses an MCP secret in the config
    (``refuse_mcp_secrets``, M14), a change to a credential reference the
    vault owns (``refuse_vault_owned_changes``, M14) and a server moved to
    another origin with its stored credential (``refuse_credential_origin_moves``,
    M14 IR-9). A credential kind oauth is saved on a shared credential only
    (``refuse_misplaced_oauth_kind``, CN24). Raises serializers.ValidationError.
    """
    from agentcc.mcp_release_gates import refuse_disabled_config

    try:
        refuse_disabled_config(value, stored)
        # Before the return on an empty section: clearing the section deletes
        # every connector's server too.
        refuse_connector_changes(value, stored)
        if not isinstance(value, dict) or not value:
            return value
        refuse_mcp_secrets(value, stored)
        refuse_misplaced_oauth_kind(value, stored)
        refuse_vault_owned_changes(value, stored)
        refuse_credential_origin_moves(value, stored)
        return _checked_mcp(reset_part_values(value, stored), stored)
    finally:
        _ISSUED_VS_IDS.set(frozenset())


def reset_part_values(value, stored):
    """``value`` (an mcp section) with the part_values of each connector server
    whose url the write changes removed: the values were set for the url the
    server had, so a server moved to another url takes none until they are
    set again (the gateway refuses its calls until then). A server with no
    stored url or catalog_ref, and every other entry, is left as it is.
    Returns ``value`` itself when nothing resets."""
    servers = _section_servers(value)
    held = _section_servers(stored if isinstance(stored, Mapping) else {})
    moved = [
        server_id
        for server_id, entry in servers.items()
        if connector_catalog_ref(held.get(server_id)) is not None
        and _part_values_of(entry)
        and _url_of(entry) != _url_of(held[server_id])
    ]
    if not moved:
        return value
    value = copy.deepcopy(value)
    for server_id in moved:
        entry = value["servers"][server_id]
        for key in field_input_names(contract.MCPServerOrgConfig, "part_values"):
            entry.pop(key, None)
    return value


class ConnectorConfigRefused(serializers.ValidationError):
    """A refusal of refuse_connector_changes, naming the config key at fault
    as ``param``."""

    def __init__(self, message, code, param):
        super().__init__(message, code=code)
        self.param = param


_CATALOG_REF_KEYS = tuple(
    sorted(
        field_input_names(contract.MCPServerOrgConfig, "catalog_ref"),
        key=lambda key: key != "catalog_ref",
    )
)

_REMOVED_SERVER_IDS = contextvars.ContextVar("agentcc_removed_server_ids", default=None)

_ADDED_SERVERS = contextvars.ContextVar("agentcc_added_servers", default=None)


def _catalog_ref_keys(entry):
    """Every catalog_ref key an entry carries, under every spelling and with
    any value (null, blank or not a string included), as {key: value}."""
    if not isinstance(entry, Mapping):
        return {}
    return {key: entry[key] for key in _CATALOG_REF_KEYS if key in entry}


def member_server(member):
    """The server a virtual server's member names, as the gateway composes
    it: ``<server>@<account>`` is cut at the first @ when both sides are set;
    any other member names a server by itself."""
    member = str(member)
    server, at, account = member.partition("@")
    return server if at and server and account else member


def connector_member_refused(server_id):
    """What a write that puts a connector's server in another virtual server
    is told."""
    return (
        f"{server_id} is a connector, so only its own virtual server "
        f"({server_id}) can include it. Its approvals and denied tools apply "
        "only there."
    )


@contextlib.contextmanager
def connector_server_removal():
    """Wrap the whole config write of a remove that deletes servers on
    purpose (the connector remove and remove-mcp-server, which revoke their
    credentials in the same write). Its updater names each server it deletes
    with allow_server_removal(); refuse_connector_changes lets those go. The
    permission ends with the block, the write refused or not."""
    token = _REMOVED_SERVER_IDS.set(set())  # type: ignore[arg-type]
    try:
        yield
    finally:
        _REMOVED_SERVER_IDS.reset(token)


def allow_server_removal(server_id):
    """Let the write inside connector_server_removal() delete ``server_id``,
    a connector's server included."""
    removed = _REMOVED_SERVER_IDS.get()
    if removed is None:
        raise RuntimeError("allow_server_removal runs inside connector_server_removal")
    removed.add(server_id)  # type: ignore[unreachable]


_EDITED_PART_VALUES = contextvars.ContextVar("agentcc_edited_part_values", default=None)


@contextlib.contextmanager
def connector_part_values_edit():
    """Wrap the whole config write of a part_values edit, the only write that
    may change a connector server's part_values once it is added (the edit
    probes the provider with the new values first). Its updater names each
    server with allow_part_values_edit(). The permission ends with the block,
    the write refused or not."""
    token = _EDITED_PART_VALUES.set(set())  # type: ignore[arg-type]
    try:
        yield
    finally:
        _EDITED_PART_VALUES.reset(token)


def allow_part_values_edit(server_id):
    """Let the write inside connector_part_values_edit() change the
    part_values of ``server_id``."""
    edited = _EDITED_PART_VALUES.get()
    if edited is None:
        raise RuntimeError(
            "allow_part_values_edit runs inside connector_part_values_edit"
        )
    edited.add(server_id)  # type: ignore[unreachable]


def _part_values_of(entry):
    """A server entry's part_values under every spelling the contract reads,
    as {key: value} (any value, null included): compared whole, so a change,
    a drop or another spelling all read as a change."""
    if not isinstance(entry, Mapping):
        return {}
    return {
        key: entry[key]
        for key in sorted(field_input_names(contract.MCPServerOrgConfig, "part_values"))
        if key in entry and entry[key] not in (None, {})
    }


def _url_of(entry):
    return entry.get("url") if isinstance(entry, Mapping) else None


@contextlib.contextmanager
def connector_server_addition():
    """Wrap the whole config write of a catalog add, the only write that may
    give a server a catalog_ref. Its updater names each (server, record) it
    adds with allow_server_addition(); refuse_connector_changes lets exactly
    those through. The permission ends with the block, the write refused or
    not."""
    token = _ADDED_SERVERS.set(set())  # type: ignore[arg-type]
    try:
        yield
    finally:
        _ADDED_SERVERS.reset(token)


def allow_server_addition(server_id, catalog_ref):
    """Let the write inside connector_server_addition() give ``server_id``
    the record ``catalog_ref``, as a new server or one that had none."""
    added = _ADDED_SERVERS.get()
    if added is None:
        raise RuntimeError(
            "allow_server_addition runs inside connector_server_addition"
        )
    added.add((server_id, catalog_ref))  # type: ignore[unreachable]


_BUNDLE_MEMBERS = contextvars.ContextVar("agentcc_bundle_members", default=None)


@contextlib.contextmanager
def connector_virtual_bundle():
    """Wrap a validated Virtual MCP bundle config write that composes multiple
    connected catalog connectors into one virtual server while preserving every
    member's tool exclusions and write-approval policy."""
    token = _BUNDLE_MEMBERS.set(set())  # type: ignore[arg-type]
    try:
        yield
    finally:
        _BUNDLE_MEMBERS.reset(token)


def allow_bundle_members(slug, members):
    """Allow ``slug`` to compose ``members`` inside connector_virtual_bundle()."""
    allowed = _BUNDLE_MEMBERS.get()
    if allowed is None:
        raise RuntimeError("allow_bundle_members runs inside connector_virtual_bundle")
    for member in members:  # type: ignore[unreachable]
        allowed.add((slug, member))


def refuse_connector_changes(value, stored):
    """Keep each connector's server to its own virtual server, and its
    catalog record to Connectors.

    A server with a catalog_ref (connector_catalog_ref) is a connector's. Its
    own virtual server is ``mcp.virtual_servers.<server id>``, which carries
    the connector's approvals and denied tools; any other would run its
    tools without them. Against the locked stored mcp section:

    - A stored record stays the same record, under either spelling. A write
      that changes or drops it, or deletes the server (its entry, the
      servers key or the whole section), answers 400
      connector_catalog_ref_locked, unless the server is one the write
      deletes inside connector_server_removal().
    - A write that puts such a server in another virtual server, a new
      member or one whose server it gives a record, answers 400
      connector_server_not_own_virtual_server. A member stored before stays,
      so a write that leaves it as it is passes. The virtual server served at
      /mcp may have every connector: the push gives it their approvals and
      denied tools (mcp_default_server.with_connector_policies). It keeps
      none once a write stops serving it there, unless it is a bundle (it has
      a mode), which carries its own copy of them.

    A section that is not an object, or is empty, reads as {}. Raises
    ConnectorConfigRefused."""
    value = value if isinstance(value, Mapping) else {}
    stored = stored if isinstance(stored, Mapping) else {}
    servers = _section_servers(value)
    held = _section_servers(stored)
    removed = _REMOVED_SERVER_IDS.get() or set()
    for server_id in sorted(held):
        ref = connector_catalog_ref(held[server_id])
        if ref is None:
            continue
        if server_id not in servers and server_id in removed:
            continue
        if connector_catalog_ref(servers.get(server_id)) != ref:
            raise ConnectorConfigRefused(
                f"{server_id} is a connector, so its catalog record cannot be "
                "changed or removed here. Remove the connector from Connectors "
                "instead.",
                CONNECTOR_CATALOG_REF_LOCKED,
                f"mcp.servers.{server_id}.catalog_ref",
            )
    held_pairs = {
        (slug, server_id)
        for slug, server_id in _member_pairs(stored)
        if connector_catalog_ref(held.get(server_id)) is not None
    }
    held_vs = _mapping_of(stored.get("virtual_servers"))
    held_pairs -= {
        (slug, server_id)
        for slug, server_id in policy_members(stored)
        if not _mapping_of(held_vs.get(slug)).get("mode")
    }
    allowed_pairs = held_pairs | (_BUNDLE_MEMBERS.get() or set())
    allowed_pairs |= policy_members(value)
    for slug, server_id in _member_pairs(value):
        if (
            server_id != slug
            and connector_catalog_ref(servers.get(server_id)) is not None
            and (slug, server_id) not in allowed_pairs
        ):
            raise ConnectorConfigRefused(
                connector_member_refused(server_id),
                CONNECTOR_SERVER_NOT_OWN_VIRTUAL_SERVER,
                f"mcp.virtual_servers.{slug}.members",
            )
    edited = _EDITED_PART_VALUES.get() or set()
    for server_id in sorted(held):
        if connector_catalog_ref(held[server_id]) is None or server_id not in servers:
            continue
        before, after = (
            _part_values_of(held[server_id]),
            _part_values_of(servers[server_id]),
        )
        if after == before or server_id in edited:
            continue
        if _url_of(servers[server_id]) != _url_of(held[server_id]) and not after:
            continue  # the url moved: the values are reset (reset_part_values)
        raise ConnectorConfigRefused(
            f"{server_id} is a connector, so its part values are not changed "
            "here. Edit them from Connectors, which checks them with the "
            "provider first.",
            CONNECTOR_PART_VALUES_LOCKED,
            f"mcp.servers.{server_id}.part_values",
        )
    added = _ADDED_SERVERS.get() or set()
    for server_id in sorted(servers):
        keys = _catalog_ref_keys(servers[server_id])
        if not keys or keys == _catalog_ref_keys(held.get(server_id)):
            continue
        held_ref = connector_catalog_ref(held.get(server_id))
        if held_ref is not None and all(value == held_ref for value in keys.values()):
            # The stored record, written under another spelling.
            continue
        ref = connector_catalog_ref(servers[server_id])
        if keys == {"catalog_ref": ref} and (server_id, ref) in added:
            continue
        raise ConnectorConfigRefused(
            f"{server_id} cannot be given a catalog record here. Only "
            "Connectors adds a connector.",
            CONNECTOR_CATALOG_REF_RESERVED,
            f"mcp.servers.{server_id}.catalog_ref",
        )


def _mapping_of(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _section_servers(mcp) -> dict:
    return dict(_mapping_of(mcp.get("servers")))


def _member_pairs(mcp) -> list[tuple[str, str]]:
    """(slug, server) for each member of each virtual server, in slug
    order, from the section the contract reads (virtual_servers before
    virtualServers, even when null)."""
    virtual_servers = mcp.get("virtual_servers", mcp.get("virtualServers"))
    if not isinstance(virtual_servers, Mapping):
        return []
    pairs = []  # type: ignore[var-annotated]
    for slug in sorted(virtual_servers, key=str):
        entry = virtual_servers[slug]
        members = entry.get("members") if isinstance(entry, Mapping) else None
        if isinstance(members, list):
            pairs.extend((str(slug), member_server(m)) for m in members)
    return pairs


def refuse_mcp_secrets(value, stored):
    """400 secret_in_config for an MCP secret a write puts into the config
    (M14, C0's rule): a server's ``auth.token`` or ``auth.key``, its
    ``credential.secret``, or a managed server's
    ``managed_tools.credentials.<id>.secret``. MCP secrets live in the
    credential vault and reach the gateway only in the push payload.

    A secret the locked stored version already holds at the same path, with
    the same value, is a legacy one that ``agentcc_mcp_migrate_secrets`` moves
    into the vault; it does not block a save of the rest of the config. The
    check runs where every write path passes (update-config, POST
    org-configs/, the MCP console actions), under the org lock, so it compares
    against the version the write replaces. Activation runs it too
    (org_config_writer._refuse_activated_mcp_secrets, M14 IR-1)."""
    from agentcc.services.mcp_credentials import config_secrets

    held = config_secrets(stored)
    added = sorted(
        path
        for path, secret in config_secrets(value).items()
        if path not in held or held[path] != secret
    )
    if added:
        raise serializers.ValidationError(
            f"{', '.join(added)} cannot be saved in an org config. MCP secrets "
            "are stored in the MCP credential vault (/agentcc/mcp/credentials/, "
            "or a server's auth in update-mcp-server) and added at push time.",
            code=SECRET_IN_CONFIG,
        )


def refuse_misplaced_oauth_kind(value, stored=None):
    """400 mcp_credential_kind_invalid for a server credential whose ``kind``
    is set on another mode than ``shared`` (CN24): kind oauth says the
    organization's one account is signed in over OAuth, which a per-user or
    any other credential is not; the gateway refuses such a config whole.

    Also for a write that changes a server's ``kind`` against the locked
    stored version while its credential names an active account
    (``credential_id``, state active): a stored key would silently stop being
    sent, or a signed-in account be read as a stored key. The key is removed,
    or the account signed out, first."""
    servers = _credential_entries(value)
    held = _credential_entries(stored)
    misplaced = sorted(
        f"mcp.servers.{server_id}.credential.kind"
        for server_id, credential in servers.items()
        if "kind" in credential and credential.get("mode") != "shared"
    )
    if misplaced:
        raise serializers.ValidationError(
            f"{', '.join(misplaced)} is set only on a shared credential: kind oauth "
            "means an Owner or Admin signs in the organization's one account.",
            code=MCP_CREDENTIAL_KIND_INVALID,
        )
    switched = sorted(
        f"mcp.servers.{server_id}.credential.kind"
        for server_id, credential in servers.items()
        if credential.get("kind") != held.get(server_id, {}).get("kind")
        and credential.get("credential_id")
        and credential.get("state", "active") == "active"
    )
    if switched:
        raise serializers.ValidationError(
            f"{', '.join(switched)} cannot change while the server's credential names "
            "an active account: remove its stored key, or sign its account out, first.",
            code=MCP_CREDENTIAL_KIND_INVALID,
        )


def changed_mcp_server_error(value, stored) -> str | None:
    """Why a server that ``value`` (an mcp section) adds or changes would, once
    it is stored, block every save of the others, or None. update-config and
    POST org-configs/ ask this, because they do not run enforce_mcp_write, which
    checks the whole section on each save of one server. A bad one that is
    stored already is left alone, so a request can still change or remove
    another one."""
    held = _section_servers(stored if isinstance(stored, Mapping) else {})
    for server_id, entry in _section_servers(value).items():
        if server_id in held and entry == held[server_id]:
            continue
        section = {"servers": {server_id: entry}}
        try:
            refuse_misplaced_oauth_kind(section)
            # Against itself: as the next save of another server finds it.
            _checked_mcp(section, section)
        except serializers.ValidationError as exc:
            detail = exc.detail
            return str(detail[0] if isinstance(detail, list) else detail)
    return None


def _credential_entries(mcp) -> dict:
    """``{server_id: credential}`` for each server entry with a credential."""
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    return {
        server_id: entry["credential"]
        for server_id, entry in (servers if isinstance(servers, dict) else {}).items()
        if isinstance(entry, dict) and isinstance(entry.get("credential"), dict)
    }


def refuse_vault_owned_changes(value, stored):
    """400 mcp_credential_vault_owned for a generic write that changes an MCP
    credential reference the vault owns (M14): removing a referenced
    ``managed_tools.credentials.<fagi.id>`` entry or changing its
    ``credential_id``, ``mode`` or ``state`` (only use-managed moves a managed
    server to managed billing, decision 27), or setting or changing a
    ``credential_id`` or ``state`` anywhere. The vault's own writers pass
    (``mcp_credentials.vault_write``). Kept apart from ``refuse_mcp_secrets``:
    activating an older version changes references and must not be refused by
    this rule (M14 IR-1)."""
    from agentcc.services.mcp_credentials import vault_owned_changes

    changed = vault_owned_changes(value, stored)
    if changed:
        raise serializers.ValidationError(
            f"{', '.join(changed)} is set by the MCP credential vault and cannot "
            "be changed by a config save. Use /agentcc/mcp/credentials/ (create, "
            "rotate, revoke, use-managed) or a server's auth in update-mcp-server.",
            code=MCP_CREDENTIAL_VAULT_OWNED,
        )


def refuse_credential_origin_moves(value, stored):
    """400 mcp_credential_origin_changed for a generic write that moves an
    MCP server's url to another scheme, host or port while keeping the
    credential the push would send there: keep-on-blank
    does not follow an origin change, so an editor who cannot read a secret
    cannot send it to a host they control. A path or query change, and a
    write that drops the server's reference with the move, pass; the
    console's own saves are checked in ``console_server_entry``, and an
    activation of an older version runs this check against the active one,
    then ``refuse_credentials_sent_elsewhere``
    (org_config_writer._refuse_activated_origin_moves)."""
    from agentcc.services.mcp_credentials import (
        ORIGIN_CHANGED_MESSAGE,
        credential_origin_moves,
    )

    moved = credential_origin_moves(value, stored)
    if moved:
        raise serializers.ValidationError(
            f"{', '.join(moved)} {ORIGIN_CHANGED_MESSAGE}.",
            code=MCP_CREDENTIAL_ORIGIN_CHANGED,
        )


def refuse_credentials_sent_elsewhere(value, org_id):
    """400 mcp_credential_origin_changed when a version references a missing,
    inactive or wrong-origin credential. The activation must
    refuse even a grant revoked by removal, not push the server without its
    referenced credential. The error names the server and asks to reconnect.
    Servers without a credential reference are unaffected."""
    from agentcc.services.mcp_credentials import (
        BOUND_ORIGIN_MESSAGE,
        credentials_sent_elsewhere,
    )

    paths = credentials_sent_elsewhere(value, org_id)
    if paths:
        raise serializers.ValidationError(
            f"{', '.join(paths)} {BOUND_ORIGIN_MESSAGE}.",
            code=MCP_CREDENTIAL_ORIGIN_CHANGED,
        )


def enforce_tools_write(value):
    """validate_tools' rules, rerun by every config write under the org lock
    (W2c integration, V4 IR-5): update-config never runs the write
    serializer, so the writer reruns the strict contract and the name,
    domain and pinned-option checks on a changed tools section. Raises
    serializers.ValidationError."""
    if not isinstance(value, dict) or not value:
        return value
    _validate_contract("tools", value, contract.ToolsConfig)
    problems = _tools_problems(value)
    if problems:
        raise serializers.ValidationError(problems)
    return value


def _validate_mcp_server(server_id, entry, *, stored_entry):
    path = f"mcp.servers.{server_id}"
    is_new = stored_entry is None
    if is_new and not _MCP_SERVER_ID.fullmatch(server_id):
        raise serializers.ValidationError(
            f"{path}: a server id must match {_MCP_SERVER_ID.pattern}"
        )
    if not isinstance(entry, dict):
        raise serializers.ValidationError(f"{path} must be a JSON object")
    if "private_network" in entry:
        raise serializers.ValidationError(
            f"{path}.private_network is not an org setting. Private upstream "
            "addresses are reachable only through the operator list "
            "mcp.egress.private_allow."
        )
    _validate_contract(path, entry, contract.MCPServerOrgConfig, _V2_MCP_SERVER_KEYS)
    _validate_mcp_server_endpoint(path, entry, stored_entry)
    _validate_forward_headers(path, entry.get("forward_headers") or [])
    _validate_catalog_record(path, entry)


def _validate_part_values(path, entry):
    """part_values: a JSON object of at most 8 customer-set key part values,
    for a server with a catalog_ref only, under the one spelling the gateway
    reads. Each message names a part, never a value."""
    for key in sorted(field_input_names(contract.MCPServerOrgConfig, "part_values")):
        if key not in entry:
            continue
        if key != "part_values":
            raise serializers.ValidationError(
                f"{path}.{key} must be spelled part_values: the gateway reads no "
                "other spelling"
            )
        values = entry[key]
        if values is None:
            continue
        if not isinstance(values, dict):
            raise serializers.ValidationError(
                f"{path}.part_values must be a JSON object"
            )
        if values and connector_catalog_ref(entry) is None:
            raise serializers.ValidationError(
                f"{path}.part_values is for a server added from the catalog, and "
                "this one has no catalog_ref"
            )
        if len(values) > _MCP_PART_VALUES_MAX:
            raise serializers.ValidationError(
                f"{path}.part_values holds at most {_MCP_PART_VALUES_MAX} parts"
            )
        bad_names = [
            name
            for name in values
            if not (isinstance(name, str) and _MCP_PART_VALUE_NAME.fullmatch(name))
        ]
        if bad_names:
            raise serializers.ValidationError(
                f"{path}.part_values: a name must match {_MCP_PART_VALUE_NAME.pattern}"
            )
        bad_values = [
            name
            for name, value in values.items()
            if not (isinstance(value, str) and _MCP_URL_VARIABLE_VALUE.fullmatch(value))
        ]
        if bad_values:
            raise serializers.ValidationError(
                f"{path}.part_values: the value of {', '.join(bad_values)} must "
                "be 1-253 printable ASCII characters with no space"
            )


def _validate_catalog_record(path, entry):
    """AM-C9: catalog_ref and url_variables, under every spelling the
    contract reads, follow the admin schema's patterns. The contract check
    types only the spelling it keeps, so each value is type-checked here too.
    part_values follows its own rule (``_validate_part_values``)."""
    _validate_part_values(path, entry)
    for key in sorted(field_input_names(contract.MCPServerOrgConfig, "catalog_ref")):
        ref = entry.get(key)
        if ref is not None and not (
            isinstance(ref, str) and _MCP_CATALOG_REF.fullmatch(ref)
        ):
            raise serializers.ValidationError(
                f"{path}.catalog_ref must be <app-id>/<provider-id>@<version> "
                f"and match {_MCP_CATALOG_REF.pattern}"
            )
    for key in sorted(field_input_names(contract.MCPServerOrgConfig, "url_variables")):
        variables = entry.get(key)
        if variables is None:
            continue
        if not isinstance(variables, dict):
            raise serializers.ValidationError(
                f"{path}.url_variables must be a JSON object"
            )
        if len(variables) > _MCP_URL_VARIABLES_MAX:
            raise serializers.ValidationError(
                f"{path}.url_variables holds at most {_MCP_URL_VARIABLES_MAX} variables"
            )
        bad_names = [
            name
            for name in variables
            if not (isinstance(name, str) and _MCP_URL_VARIABLE_NAME.fullmatch(name))
        ]
        if bad_names:
            raise serializers.ValidationError(
                f"{path}.url_variables: {', '.join(repr(n) for n in bad_names)} "
                f"must match {_MCP_URL_VARIABLE_NAME.pattern}"
            )
        bad_values = [
            name
            for name, value in variables.items()
            if not (isinstance(value, str) and _MCP_URL_VARIABLE_VALUE.fullmatch(value))
        ]
        if bad_values:
            raise serializers.ValidationError(
                f"{path}.url_variables: the value of {', '.join(bad_values)} must "
                "be 1-253 printable ASCII characters with no space"
            )


def _validate_mcp_server_endpoint(path, entry, stored_entry):
    """A server is reached over http or sse at an absolute http(s) URL; stdio
    and command servers are operator-only (decision 34). A server the org's
    active config already holds keeps its saved values, so a legacy value
    still saves unchanged, but a changed transport or url is checked like a
    new server's."""
    stored = stored_entry if isinstance(stored_entry, dict) else None
    transport = entry.get("transport")
    if (
        transport is not None
        and transport not in _MCP_TENANT_TRANSPORTS
        and (stored is None or transport != stored.get("transport"))
    ):
        raise serializers.ValidationError(
            f"{path}.transport must be one of {', '.join(_MCP_TENANT_TRANSPORTS)}; "
            "stdio servers are defined only in the operator's gateway config."
        )
    url = entry.get("url")
    if (
        url is not None
        and (stored is None or url != stored.get("url"))
        and not _is_http_url(url)
    ):
        raise serializers.ValidationError(
            f"{path}.url must be an absolute http or https URL with no user "
            "or password in it; store the credential in /agentcc/mcp/credentials/ "
            "or send it as auth in update-mcp-server."
        )


def _is_http_url(url):
    # One source of truth with the guardrail/alert callback check: an
    # absolute http(s) URL, a host, no user or password, no control bytes (DEL
    # and others break Go's net/url). _MCP_URL_SCHEMES is ("http", "https").
    return guardrail_urls.is_http_url(url)


def _validate_forward_headers(path, headers):
    """Refused names are compared trimmed and case-folded, so ' Authorization'
    is refused as Authorization; any other name must be an HTTP token."""
    refused = [
        header
        for header in headers
        if header.strip().lower() in _MCP_REFUSED_FORWARD_HEADERS
        or header.strip().lower().startswith(_MCP_REFUSED_FORWARD_PREFIXES)
    ]
    if refused:
        raise serializers.ValidationError(
            f"{path}.forward_headers cannot forward {', '.join(refused)}: "
            "credentials, MCP session headers and the gateway's own "
            "x-agentcc-* and x-omega-* headers are never sent upstream.",
            code=FORWARD_HEADER_REFUSED,
        )
    malformed = [h for h in headers if not _HTTP_HEADER_NAME.fullmatch(h)]
    if malformed:
        raise serializers.ValidationError(
            f"{path}.forward_headers: {', '.join(repr(h) for h in malformed)} "
            "is not an HTTP header name."
        )


def _validate_managed_tool_globs(managed_tools):
    if not isinstance(managed_tools, Mapping):
        return
    for key in ("allow", "deny"):
        bad = [
            glob
            for glob in managed_tools.get(key) or []
            if not isinstance(glob, str) or not _MCP_MANAGED_GLOB.fullmatch(glob)
        ]
        if bad:
            raise serializers.ValidationError(
                f"mcp.managed_tools.{key}: {', '.join(bad)} must name "
                "fagi.<id>/<tool> or <capability>/<vendor>."
            )


def _with_virtual_server_ids(virtual_servers, stored, *, issued=frozenset()):
    """Every virtual server with its id: the stored one for an existing slug,
    a new one for a new slug. A client-set id is refused unless it is the
    slug's stored id. A stored slug or id that does not have today's form is
    kept, so it does not block a write to another server. ``issued`` are ids
    this request already assigned (the writer's rerun of an id validate_mcp
    gave a new slug): such an id is kept for a slug still new, and replaced by
    the stored one when a concurrent write stored the slug first."""
    if not isinstance(virtual_servers, dict):
        raise serializers.ValidationError("mcp.virtual_servers must be a JSON object")
    stored = stored if isinstance(stored, dict) else {}
    out = {}
    seen_ids: dict[str, str] = {}
    for slug, entry in virtual_servers.items():
        path = f"mcp.virtual_servers.{slug}"
        if slug not in stored and not _MCP_VIRTUAL_SERVER_SLUG.fullmatch(slug):
            raise serializers.ValidationError(
                f"{path}: a virtual server slug must match "
                f"{_MCP_VIRTUAL_SERVER_SLUG.pattern}"
            )
        stored_entry = stored.get(slug)
        stored_id = stored_entry.get("id") if isinstance(stored_entry, dict) else None
        if not isinstance(stored_id, str) or not stored_id:
            stored_id = None
        if not isinstance(entry, dict):
            raise serializers.ValidationError(f"{path} must be a JSON object")
        sent_id = entry.get("id") or None
        if sent_id is not None and sent_id in issued:
            sent_id = None if stored_id else sent_id
        if sent_id is not None and sent_id != stored_id and sent_id not in issued:
            raise serializers.ValidationError(
                f"{path}.id is assigned when the virtual server is created and "
                "never changes; leave it out of a new virtual server and do not "
                "change an existing one's.",
                code=VS_ID_IMMUTABLE,
            )
        vs_id = stored_id or sent_id
        if vs_id is None:
            vs_id = _new_virtual_server_id()
            while vs_id in seen_ids:
                vs_id = _new_virtual_server_id()
        elif vs_id in seen_ids:
            prior_slug = seen_ids[vs_id]
            raise serializers.ValidationError(
                f"{path}.id duplicates mcp.virtual_servers.{prior_slug}.id",
                code="virtual_server_id_duplicate",
            )
        seen_ids[vs_id] = slug
        out[slug] = {**entry, "id": vs_id}
    return out


def mcp_with_virtual_server_ids(value, stored):
    """``value`` (an mcp section) with every virtual server's id, for
    update-config, which does not run enforce_mcp_write. Call it under the org
    lock with the active version's section."""
    if not isinstance(value, dict) or value.get("virtual_servers") is None:
        return value
    stored = stored if isinstance(stored, dict) else {}
    try:
        servers = _with_virtual_server_ids(
            value["virtual_servers"], stored.get("virtual_servers")
        )
    finally:
        _ISSUED_VS_IDS.set(frozenset())
    return {**value, "virtual_servers": servers}


def _new_virtual_server_id() -> str:
    """vs_ plus a ULID: 48 bits of milliseconds, then 80 random bits, in
    Crockford base32. Recorded as issued by this request (_ISSUED_VS_IDS)."""
    value = (time.time_ns() // 1_000_000) << 80 | secrets.randbits(80)
    vs_id = "vs_" + "".join(
        _CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5)
    )
    _ISSUED_VS_IDS.set(_ISSUED_VS_IDS.get() | {vs_id})
    return vs_id
