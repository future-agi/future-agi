from collections import Counter
from collections.abc import Iterable, Iterator
from typing import Any, NamedTuple, TypeVar

from pydantic import TypeAdapter
from rest_framework import serializers

from agentcc.guardrail_collision_merge import collision_unmerged_fields_for_guardrails
from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_ALIASES,
    BUILTIN_CONFIG_NAMES,
    canonical_check_name,
    check_collision_error,
    guardrail_check_collisions,
    guardrail_check_config_error,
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
from agentcc.models import AgentccAPIKey, AgentccOrgConfig
from agentcc.org_config_defaults import (
    default_cache_config,
    default_cost_tracking_config,
    normalize_cache_config,
    normalize_cost_tracking_config,
)
from agentcc.serializers.guardrail_policy import AgentccGuardrailPolicySerializer
from agentcc.services.budget_validation import (
    budget_keys_validation_error,
    match_budget_keys,
)
from agentcc.services.org_config_secrets import (
    MASKED_SECTIONS,
    mask_guardrail_secrets,
    mask_org_config_secrets,
)
from agentcc.services.outbound_settings import (
    ENCRYPTED_SENTINEL,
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


class MissingEvalId(serializers.ValidationError):
    default_code = "missing_eval_id"
    default_detail = (
        "Select at least one Protect Template for this Future AGI guardrail "
        "(config.eval_ids or config.eval_id)."
    )

    def __init__(self, path: str) -> None:
        super().__init__({f"{path}.config.eval_ids": self.default_detail})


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
            (r.get("name", ""), r, f"guardrails.{field}[{i}]")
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


def prepare_guardrail_eval_ids(
    previous: dict[_Identity, _EvalCheck],
    result: dict[_Identity, _EvalCheck],
    *,
    inline: bool = False,
) -> None:
    """Require a selection only on creation (even if disabled) or off-to-on."""
    for name, check in result.items():
        old = previous.get(name)
        if old is not None and (old.enabled or not check.enabled):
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


def prepare_inline_policy_eval_ids(
    previous: dict[str, Any], result: dict[str, Any]
) -> None:
    # Validated even while a DB-backed assignment replaces the inline list at
    # push time: the stored list is pushed again once that assignment ends.
    checks = dict(_inline_policy_checks(result))
    if checks:
        prepare_guardrail_eval_ids(
            dict(_inline_policy_checks(previous)), checks, inline=True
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
    context = {"organization": organization, "lookups": lookups}
    for index, policy in enumerate(policies):
        if isinstance(policy, dict):
            _validate_inline_key_policy(policy, f"guardrails.{field}[{index}]", context)


class AgentccOrgConfigSerializer(serializers.ModelSerializer):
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
        # Mask any guardrail secrets (both nested config.* and one-level-up
        # fields) on all org-config reads and gateway config responses.
        data["guardrails"] = mask_guardrail_secrets(data["guardrails"])
        data["budget_key_matches"] = match_budget_keys(
            getattr(instance, "organization", None),
            data.get("budgets"),
        )
        return data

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
        return value

    def validate_cache(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("cache must be a JSON object")
        return normalize_cache_config(value)

    def validate_rate_limiting(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("rate_limiting must be a JSON object")
        return value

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
        org = self.context.get("organization")
        if org is not None:
            key_error = budget_keys_validation_error(org, value)
            if key_error:
                raise serializers.ValidationError({"keys": key_error})
        return value

    def validate_cost_tracking(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("cost_tracking must be a JSON object")
        return normalize_cost_tracking_config(value)

    def validate_ip_acl(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("ip_acl must be a JSON object")
        return value

    def validate_alerting(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("alerting must be a JSON object")
        lookups = self.context.get("lookups")
        if reason := alerting_settings_error(value, lookups=lookups):
            raise serializers.ValidationError(reason)
        return value

    def validate_privacy(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("privacy must be a JSON object")
        return value

    def validate_tool_policy(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("tool_policy must be a JSON object")
        return value

    def validate_mcp(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("mcp must be a JSON object")
        return value

    def validate_a2a(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("a2a must be a JSON object")
        return value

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
