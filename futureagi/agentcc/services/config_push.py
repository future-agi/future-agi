"""
Config Push Service — pushes per-org configs from Django to the Go gateway.
Called when org configs are created, activated, or deleted.
"""

import copy
import math
import sys
import uuid

import httpx
import structlog
from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.utils import timezone
from pydantic import ValidationError

from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_ALIASES,
    BUILTIN_CONFIG_NAMES,
)
from agentcc.contracts.gateway_admin import (
    AlertChannelConfig as GatewayAlertChannelConfig,
    GatewayAdminContractModel,
    KeyGuardrailPolicy as GatewayKeyGuardrailPolicy,
)
from agentcc.contracts.gateway_admin import AlertRuleConfig as GatewayAlertRuleConfig
from agentcc.contracts.gateway_admin import (
    DelegatedGrant as GatewayDelegatedGrant,
)
from agentcc.contracts.gateway_admin import IdentityConfig as GatewayIdentityConfig
from agentcc.contracts.gateway_admin import (
    IdentityIdPConfig as GatewayIdentityIdPConfig,
)
from agentcc.contracts.gateway_admin import (
    ManagedModelsConfig as GatewayManagedModelsConfig,
)
from agentcc.contracts.gateway_admin import (
    MCPCredentialSecret as GatewayMCPCredentialSecret,
)
from agentcc.contracts.gateway_admin import MCPOrgConfig as GatewayMCPOrgConfig
from agentcc.contracts.gateway_admin import (
    MCPServerOrgConfig as GatewayMCPServerOrgConfig,
)
from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
from agentcc.contracts.gateway_admin import ProviderConfig as GatewayProviderConfig
from agentcc.contracts.gateway_admin import RolloutConfig as GatewayRolloutConfig
from agentcc.contracts.gateway_admin import RoutingConfig as GatewayRoutingConfig
from agentcc.guardrail_settings import normalize_saved_guardrail_settings
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import normalize_cache_config
from agentcc.services import connector_catalog_parts, mcp_credential_placement
from agentcc.services.eval_backend import normalize_eval_origin
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.model_fallback_bounds import (
    dump_stored_org_config,
    validate_model_fallback_bounds,
)
from agentcc.services.provider_key_hint import strip_key_hint
from agentcc.services.provider_validation import PROVIDER_CREDENTIAL_ALIASES
import json
import types
from typing import Any, Union, get_args, get_origin
from pydantic import BaseModel
from rest_framework.settings import api_settings
from rest_framework.utils import encoders
import functools

logger = structlog.get_logger(__name__)

# What a save that is kept but does not reach every running gateway reports:
# the push failed, the organization's config could not be built or sent, or
# the bulk sync leaves the organization out (over its size limit, or over
# the response budget). The gateway keeps the last config it loaded for the
# organization, provider keys included. Nothing here promises that a later
# sync fixes it: one does only once the organization's config can be built
# and sent again.
GATEWAY_SYNC_WARNING = (
    "Saved, but not every running gateway was updated. Running gateways "
    "keep the previous config, previous provider keys included, until this "
    "organization's config is sent to them. If this keeps happening, the "
    "saved config may be one the gateway cannot load: make it smaller or "
    "correct it, then save again."
)

# What a routing-policy save reports when the policy is kept but the org
# config it makes is not one the gateway contract accepts, so nothing is
# sent. Running gateways keep the routing they have.
ROUTING_POLICY_NOT_SENT_WARNING = (
    "Policy saved, but not sent to the gateway: the gateway config cannot "
    "hold it, so running gateways keep their current routing. {reason}"
)

# What a routing-policy save reports when the organization has no active
# config to put the policy in: nothing is sent.
ROUTING_POLICY_NO_CONFIG_WARNING = (
    "Policy saved, but not sent to the gateway: the organization has no "
    "active gateway config to hold it."
)

# The gateway reads the whole bulk sync response, every organization's
# config in one body, through a 10 MiB limit (SyncFromControlPlane), and decodes
# none of it when the body is longer.
GATEWAY_BULK_READ_LIMIT = 10 << 20

# The most one organization's config may take of that response once built
# and rendered. No org-config section has a size limit of its own, and the
# gateway's other per-item limits are 1 MiB (one guardrail check's input, an
# HTTP header block). A tenth of the read limit keeps one organization from
# taking the response for every other one.
ORG_PAYLOAD_MAX_BYTES = 1 << 20


@functools.cache
def _contract_input_fields(contract_model):
    fields = dict(contract_model.model_fields)
    for field in contract_model.model_fields.values():
        if field.alias:
            fields[field.alias] = field
        validation_alias = field.validation_alias
        if validation_alias is None:
            continue
        choices = getattr(validation_alias, "choices", (validation_alias,))
        for choice in choices:
            if isinstance(choice, str):
                fields[choice] = field
    return fields

def _not_sendable_message(error):
    """The fixed message a save gets for an ``OrgPayloadUnbuildable``."""
    if error.reason == "too_large":
        return (
            "The gateway cannot accept this config: built, it is larger than "
            f"the {ORG_PAYLOAD_MAX_BYTES >> 20} MiB one organization may use. "
            "Make model_map, routing or other large settings smaller."
        )
    where = ", ".join(error.sections) or "the config"
    if error.reason == "out_of_range":
        return (
            f"The gateway cannot accept this config: {where} holds a number "
            "too large for the gateway to read."
        )
    if error.reason == "unencodable":
        return (
            f"The gateway cannot accept this config: {where} holds text that "
            "is not valid UTF-8."
        )
    return (
        f"The gateway cannot accept this config: {where} holds a number that "
        "is not finite (NaN or Infinity)."
    )

# What the configs in one bulk response may take together: the read limit
# less 1 MiB for the envelope, the org ids that key the configs and the
# unbuilt_org_ids list.
BULK_RESULT_MAX_BYTES = GATEWAY_BULK_READ_LIMIT - (1 << 20)


class UnsupportedProviderCredentialFields(ValueError):
    def __init__(self, provider_name, fields):
        self.provider_name = provider_name
        self.fields = tuple(sorted(fields))
        super().__init__(
            "Unsupported gateway credential fields for provider "
            f"{provider_name}: {', '.join(self.fields)}"
        )


class ProviderConfigRefused(ValueError):
    """The gateway contract refuses a provider's assembled config.

    It carries the provider name and the refused field names only: the
    contract's own error repeats the refused value, which can be a key.
    """

    def __init__(self, provider_name, fields):
        self.provider_name = provider_name
        self.fields = tuple(sorted(fields))
        super().__init__(
            f"The gateway contract refuses provider {provider_name}: "
            f"{', '.join(self.fields) or 'its config'}"
        )


def _extra_config_secrets_for(extra_config, held):
    """For each contract secret field not in ``held``, extra_config's value."""
    from agentcc.services.credential_manager import (
        CREDENTIAL_FIELD_SPELLINGS,
        SECRET_FIELD_SPELLINGS,
    )

    if not isinstance(extra_config, dict):
        return {}
    fallback = {}
    for spelling, field in CREDENTIAL_FIELD_SPELLINGS.items():
        if spelling not in SECRET_FIELD_SPELLINGS:
            continue
        if field in held or field in fallback:
            continue
        value = extra_config.get(spelling)
        if isinstance(value, str) and value.strip():
            fallback[field] = value
    return fallback


def extra_config_secret_fallback(extra_config, decrypted):
    """The secrets a config push takes from a row's extra_config, by field."""
    from agentcc.services.credential_manager import STORED_CREDENTIAL_FIELDS

    held = {
        PROVIDER_CREDENTIAL_ALIASES.get(key, key)
        for key, value in (decrypted or {}).items()
        if key in STORED_CREDENTIAL_FIELDS and value not in (None, "")
    }
    return _extra_config_secrets_for(extra_config, held)


def _provider_entry(provider_name, raw):
    """``raw`` as the contract dumps it, or ``ProviderConfigRefused``."""
    try:
        entry = GatewayProviderConfig.model_validate(raw).model_dump(
            by_alias=True, exclude_none=True
        )
    except ValidationError as e:
        fields = {str(error["loc"][0]) for error in e.errors() if error["loc"]}
        raise ProviderConfigRefused(provider_name, fields) from None
    found = _undecodable_paths(entry)
    bad = set(found["unencodable"]) | set(found["out_of_range"])
    int64: set[str] = set()
    _int64_paths(GatewayProviderConfig, entry, "", int64)
    bad |= int64
    if bad:
        fields = {_shown_path(p.split(".")[0].split("[")[0]) for p in bad}
        raise ProviderConfigRefused(provider_name, fields)
    not_finite = sorted(
        key
        for key, value in entry.items()
        if isinstance(value, float) and not math.isfinite(value)
    )
    if not_finite:
        logger.warning(
            "provider_setting_not_finite_left_out",
            provider=provider_name,
            fields=not_finite,
        )
        entry = {k: v for k, v in entry.items() if k not in not_finite}
    return entry


# Map org-config rule names → gateway registry names
_RULE_TO_REGISTRY = {
    **BUILTIN_CONFIG_ALIASES,
    # These are the same in both:
    "content-moderation": "content-moderation",
    "keyword-blocklist": "keyword-blocklist",
    "topic-restriction": "topic-restriction",
    "language-detection": "language-detection",
    "system-prompt-protection": "system-prompt-protection",
    "hallucination-detection": "hallucination-detection",
    "data-leakage-prevention": "data-leakage-prevention",
}

# External guardrail rules that need a "provider" key in their config
# for the gateway's dynamic factory to recognize them.
_RULE_PROVIDER_DEFAULTS = {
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
    "tool-permissions": "tool_permissions",
    "mcp-security": "mcp_security",
}


def field_input_names(contract_model, field_name):
    """Every spelling the contract accepts for one field (snake and camel)."""
    field = contract_model.model_fields[field_name]
    names = {field_name}
    if field.alias:
        names.add(field.alias)
    validation_alias = field.validation_alias
    if validation_alias is not None:
        choices = getattr(validation_alias, "choices", (validation_alias,))
        for choice in choices:
            if isinstance(choice, str):
                names.add(choice)
    return names


def _contract_input_names(contract_model):
    return frozenset().union(
        *(
            field_input_names(contract_model, name)
            for name in contract_model.model_fields
        )
    )


_PROVIDER_INPUT_FIELDS = _contract_input_names(GatewayProviderConfig)
_ALERT_RULE_INPUT_FIELDS = _contract_input_names(GatewayAlertRuleConfig)
_ALERT_CHANNEL_INPUT_FIELDS = _contract_input_names(GatewayAlertChannelConfig)

# Per-org managed upstream keys exist only in a pushed payload (contract
# managed-upstream-keys-push-v1): never in a saved config, under any spelling,
# including a rollout candidate's managed_models overlay.
_UPSTREAM_KEYS_INPUTS = field_input_names(GatewayManagedModelsConfig, "upstream_keys")
_ROLLOUT_INPUTS = field_input_names(GatewayRoutingConfig, "rollout")
# The identity section's push-only parts: never stored.
_IDENTITY_GRANTS_INPUTS = field_input_names(GatewayIdentityConfig, "delegated_grants")
_IDENTITY_IDP_INPUTS = field_input_names(GatewayIdentityConfig, "idp")
_IDP_SECRET_INPUTS = field_input_names(GatewayIdentityIdPConfig, "client_secret")
_ROLLOUT_MANAGED_INPUTS = field_input_names(GatewayRolloutConfig, "managed_models")
# mcp.managed_tools under every spelling the contract reads, managed_tools
# first (the order mcp_credentials._MANAGED_TOOLS_KEYS reads them in).
_MCP_MANAGED_TOOLS_KEYS = tuple(
    sorted(
        field_input_names(GatewayMCPOrgConfig, "managed_tools"),
        key=lambda key: (key != "managed_tools", key),
    )
)

# Keys the Monitoring UI stores on alert rules/channels for its own rendering
# (the Disabled status, a channel's old severity_filter). The gateway has no
# equivalent, so they are projected out here, unlogged as they are expected.
# A rule's severity is pushed (contract AlertRuleConfig.severity).
_UI_ONLY_ALERTING_KEYS = frozenset({"enabled", "severity_filter"})


_CONTRACT_MODELS_BY_TITLE = {
    model.__name__: model
    for model in GatewayAdminContractModel.__subclasses__()
    if model.__module__ == GatewayAdminContractModel.__module__
}


def _safe_error_location(annotation, location):
    """Keep declared fields and list indices; map keys are always input data.

    An unresolved annotation (such as a forward reference) is treated as
    unknown, so its components are replaced too: this errs towards hiding.
    """
    path: list[str | int] = []
    for part in location:
        if get_origin(annotation) in (Union, types.UnionType):
            choices = [arg for arg in get_args(annotation) if arg is not type(None)]
            annotation = choices[0] if len(choices) == 1 else None

        origin = get_origin(annotation)
        if origin is dict:
            path.append("<key>")
            annotation = get_args(annotation)[1]
        elif origin is list and isinstance(part, int):
            path.append(part)
            annotation = get_args(annotation)[0]
        elif (
            isinstance(annotation, type)
            and issubclass(annotation, GatewayAdminContractModel)
            and (field := _contract_input_fields(annotation).get(part)) is not None
        ):
            path.append(part)
            annotation = field.annotation
        else:
            path.append("<key>")
            annotation = None
    return path


def error_log_fields(exc):
    """Log fields for ``exc`` that repeat none of its text or input values.

    Its class, its status code if it has one, and for a contract validation
    error the location of each error. The message is left out: a validation
    error's repeats the input, which can be a provider key.
    """
    fields: dict[str, Any] = {"error_type": type(exc).__name__}
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        fields["status_code"] = status_code
    if isinstance(exc, ValidationError):
        model = _CONTRACT_MODELS_BY_TITLE.get(exc.title)
        fields["error_locations"] = [
            _safe_error_location(model, error["loc"])
            for error in exc.errors(include_input=False, include_context=False)
        ]
    return fields


def _normalize_eval_ids(cfg):
    """
    Normalize futureagi eval id config so the gateway receives both shapes:
    - eval_ids: ["76", "15", "22"] — array, what the new gateway iterates
    - eval_id: "76" — first id, fallback for older gateway builds

    Accepts either input shape. No-op if neither is present.
    """
    if not isinstance(cfg, dict):
        return
    raw = cfg.get("eval_ids")
    if raw is None and "eval_id" in cfg:
        raw = [cfg.get("eval_id")]
    if raw is None:
        return
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    eval_ids = [str(i) for i in raw if i not in (None, "")]
    if eval_ids:
        cfg["eval_ids"] = eval_ids
        cfg["eval_id"] = eval_ids[0]
    else:
        cfg.pop("eval_ids", None)
        cfg.pop("eval_id", None)


def guardrail_check_items(checks):
    """(name, check) pairs of a guardrail checks list, or of a map keyed by
    name. A list entry is named by its "name" key; anything else yields none."""
    if isinstance(checks, list):
        return [
            (check.get("name"), check) for check in checks if isinstance(check, dict)
        ]
    if isinstance(checks, dict):
        return [
            (name, check) for name, check in checks.items() if isinstance(check, dict)
        ]
    return []


def guardrail_policy_id(check):
    """The canonical id of the policy a check's `_policy` names, or None when
    it names none. A value that is not a UUID names no policy."""
    try:
        return str(uuid.UUID(str(check.get("_policy"))))
    except ValueError:
        return None


_POLICY_REF_PREFIX_CHARS = 8


def guardrail_policy_ref(check):
    """How a log or a message names the policy a check's `_policy` names: its
    canonical id. A string that is not a UUID is named by its first 8
    characters and its length, any other value by its type, so a value
    pasted there by mistake never reaches a log whole."""
    pid = guardrail_policy_id(check)
    if pid is not None:
        return pid
    value = check.get("_policy")
    if isinstance(value, str):
        return f"{value[:_POLICY_REF_PREFIX_CHARS]}... ({len(value)} chars)"
    return f"<{type(value).__name__}>"


def org_guardrail_policies(org_id, policy_ids):
    """The org's own live guardrail policies among `policy_ids`.

    `_policy` comes from a stored config a client can write, so a policy is
    read only when it belongs to the org being pushed. With no org, none is.
    """
    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

    if org_id is None or not policy_ids:
        return AgentccGuardrailPolicy.no_workspace_objects.none()
    return AgentccGuardrailPolicy.no_workspace_objects.filter(
        id__in=policy_ids, organization_id=org_id, deleted=False
    )


def _inject_guardrail_credentials(checks, org_id, *, policies=None):
    """
    Decrypt and inject real credentials into guardrail checks, replacing
    "__encrypted__" sentinel values with actual secrets from the
    encrypted_check_configs blob of the org's own policy that the check names.

    A `_policy` that is not one of `org_id`'s live policies (another org's, a
    deleted or unknown one, or not a UUID at all) is never loaded: its check
    gets no credential, and the log names only the policy id. A check without
    `_policy` is left as it is.
    """
    from agentcc.serializers.guardrail_policy import ENCRYPTED_SENTINEL
    from integrations.services.credentials import CredentialManager

    items = [
        (name, check)
        for name, check in guardrail_check_items(checks)
        if check.get("_policy")
    ]
    if not items:
        return

    policy_ids = {pid for _, check in items if (pid := guardrail_policy_id(check))}
    if policies is not None:
        org_key = str(org_id) if org_id is not None else None
        matched_policies = [
            policy
            for policy in policies
            if org_key is not None
            and str(getattr(policy, "id", "")) in policy_ids
            and str(getattr(policy, "organization_id", "")) == org_key
            and not getattr(policy, "deleted", False)
        ]
    else:
        matched_policies = list(
            org_guardrail_policies(org_id, policy_ids).only(
                "id", "encrypted_check_configs"
            )
        )
    decrypted_map = {}  # {policy_id: {check_name: {key: value}}}
    for policy in matched_policies:
        if policy.encrypted_check_configs:
            try:
                decrypted_map[str(policy.id)] = CredentialManager.decrypt(
                    bytes(policy.encrypted_check_configs)
                )
            except Exception:
                logger.warning(
                    "guardrail_credential_decrypt_failed",
                    policy_id=str(policy.id),
                )
    for pid in sorted(policy_ids - {str(policy.id) for policy in matched_policies}):
        logger.warning("guardrail_policy_not_in_org", policy_id=pid)
    not_ids = {
        guardrail_policy_ref(check)
        for _, check in items
        if guardrail_policy_id(check) is None
    }
    for ref in sorted(not_ids):
        logger.warning(
            "guardrail_policy_not_in_org", policy_id=ref, reason="not_a_uuid"
        )

    for check_name, check in items:
        cfg = check.get("config")
        if not check_name or not isinstance(cfg, dict):
            continue
        policy_secrets = decrypted_map.get(guardrail_policy_id(check), {})
        check_secrets = policy_secrets.get(check_name, {})
        for key, value in list(cfg.items()):
            if value == ENCRYPTED_SENTINEL:
                if key in check_secrets:
                    cfg[key] = check_secrets[key]
                else:
                    # No decrypted value available — remove sentinel
                    del cfg[key]


# What an output check judges, as the admin sets it in the check's config
# ("judges"): what the text says, which reads a model's refusal, or the
# answer's shape, which does not. Unset, the gateway derives a Future AGI
# eval's kind from its system eval ids, and reads the answer of any other
# evaluation, webhook or external check as production did. The gateway
# refuses any other value: the check fails closed.
_CHECK_JUDGES = ("says", "shape")


def _log_check_kinds(checks, org_id):
    """Log the kind each pushed guardrail check runs with: the org, the
    check's name and its "judges" ("says", "shape", "unset" when the gateway
    decides, or "invalid"). Never a config value."""
    for name, check in (checks or {}).items():
        cfg = check.get("config") if isinstance(check, dict) else None
        judges = cfg.get("judges") if isinstance(cfg, dict) else None
        if judges is None:
            kind = "unset"
        elif isinstance(judges, str) and judges in _CHECK_JUDGES:
            kind = judges
        else:
            kind = "invalid"
        logger.info("guardrail_check_kind", org_id=org_id, check=name, judges=kind)


def _transform_guardrails(guardrails_data, org_id=None, *, policies=None):
    """
    Transform Django org-config guardrails (rules array) into gateway tenant
    format (checks object map with registry names).

    Django stores: {"rules": [{"name": "pii-detector", "action": "block", ...}], "enabled": true}
    Gateway expects: {"checks": {"pii-detection": {"enabled": true, "action": "block", ...}}}

    Deep-copies the input because downstream helpers (_inject_guardrail_credentials,
    _inject_fi_credentials) mutate sub-dicts in place — without the copy those
    mutations would leak back into the caller's Django model instance and the
    next AgentccOrgConfigSerializer(config).data would render decrypted secrets.
    """
    if not guardrails_data:
        return guardrails_data

    guardrails_data = normalize_saved_guardrail_settings(copy.deepcopy(guardrails_data))
    # An organization that never saved Fail Open is pushed false, so a check
    # that errors or times out refuses the request whatever the gateway
    # node's own guardrails.fail_open says (the node defaults to true). The
    # default goes on this copy only: the stored section keeps no fail_open
    # the organization did not save. Every section returned below carries it.
    guardrails_data.setdefault("fail_open", False)
    raw_checks = guardrails_data.get("checks")
    rules = guardrails_data.get("rules")

    # Checks as list (from guardrail_sync — merged policies)
    if isinstance(raw_checks, list) and raw_checks:
        # Inject decrypted guardrail credentials (replaces __encrypted__ sentinels)
        _inject_guardrail_credentials(raw_checks, org_id, policies=policies)

        checks = {}
        for rule in raw_checks:
            rule_name = rule.get("name", "")
            registry_name = _RULE_TO_REGISTRY.get(rule_name, rule_name)
            cfg = dict(rule.get("config") or {})
            if rule_name in _RULE_PROVIDER_DEFAULTS and "provider" not in cfg:
                cfg["provider"] = _RULE_PROVIDER_DEFAULTS[rule_name]
            _normalize_eval_ids(cfg)
            checks[registry_name] = {
                "enabled": rule.get("enabled", True),
                "action": rule.get("action", "block"),
                "confidence_threshold": rule.get("threshold", 0.8),
                "config": cfg,
            }
        if org_id:
            _inject_fi_credentials(checks, org_id)
        _log_check_kinds(checks, org_id)
        return _rebuilt_guardrails(guardrails_data, checks)

    # Checks as dict (from frontend saves via OrgConfig)
    if isinstance(raw_checks, dict) and raw_checks:
        # Inject decrypted guardrail credentials (replaces __encrypted__ sentinels)
        _inject_guardrail_credentials(raw_checks, org_id, policies=policies)

        mapped = {}
        for name, cfg in raw_checks.items():
            registry_name = _RULE_TO_REGISTRY.get(name, name)
            # Strip internal metadata keys before forwarding to gateway
            clean_cfg = (
                {k: v for k, v in cfg.items() if not k.startswith("_")}
                if isinstance(cfg, dict)
                else cfg
            )
            inner = clean_cfg.get("config") if isinstance(clean_cfg, dict) else None
            if isinstance(clean_cfg, dict) and name in _RULE_PROVIDER_DEFAULTS:
                if not isinstance(inner, dict):
                    inner = {}
                    clean_cfg["config"] = inner
                inner.setdefault("provider", _RULE_PROVIDER_DEFAULTS[name])
            _normalize_eval_ids(inner)
            mapped[registry_name] = clean_cfg
        if org_id:
            _inject_fi_credentials(mapped, org_id)
        _log_check_kinds(mapped, org_id)
        return {**guardrails_data, "checks": mapped}

    # Convert rules array → checks map. A populated rules array takes
    # precedence over an empty checks placeholder; a section with no rule and
    # no check (an empty rules array or checks list included) goes to the
    # gateway as an empty checks map beside its settings.
    if not isinstance(rules, list) or not rules:
        return _section_without_checks(guardrails_data)

    # Inject decrypted guardrail credentials before transformation
    _inject_guardrail_credentials(rules, org_id, policies=policies)

    checks = {}
    for rule in rules:
        rule_name = rule.get("name", "")
        registry_name = _RULE_TO_REGISTRY.get(rule_name, rule_name)
        cfg = dict(rule.get("config") or {})
        if rule_name in _RULE_PROVIDER_DEFAULTS and "provider" not in cfg:
            cfg["provider"] = _RULE_PROVIDER_DEFAULTS[rule_name]
        _normalize_eval_ids(cfg)
        checks[registry_name] = {
            "enabled": rule.get("enabled", True),
            "action": rule.get("action", "block"),
            "confidence_threshold": rule.get("threshold", 0.8),
            "config": cfg,
        }

    # Local evals use person-bound service auth, never an injected org pair.
    if org_id:
        _inject_fi_credentials(checks, org_id)

    _log_check_kinds(checks, org_id)
    return _rebuilt_guardrails(guardrails_data, checks)


# The keys a stored section may hold that the gateway contract does not take,
# when the section holds no check: guardrail_sync's "enabled" flag (written
# by earlier releases next to an empty checks list) and an emptied rules
# list (the rules editor's save once its last rule is deleted).
_EMPTY_SECTION_EXTRA_KEYS = ("enabled", "rules")


def _section_without_checks(guardrails_data):
    """The gateway section for a stored section that holds no check: no rule
    in its rules list and no check in its checks list or map.

    Such a section is sent as an empty checks map beside its section-level
    settings, which the contract accepts and the gateway reads as "no org
    check", so the gateway stops running the checks it had. A section with a
    key the contract would refuse (an "enabled" flag, an emptied rules list,
    an empty checks list) used to be sent as stored, the contract refused the
    whole org config, and every later save of that org answered 400 until a
    guardrails save repaired it. A section that is
    already valid is sent as stored, and one whose rules or checks are not a
    list or a map is left for the contract to refuse.
    """
    rules = guardrails_data.get("rules")
    checks = guardrails_data.get("checks")
    if rules is not None and rules != []:
        return guardrails_data
    if checks is not None and not (isinstance(checks, (list, dict)) and not checks):
        return guardrails_data
    if not any(key in guardrails_data for key in _EMPTY_SECTION_EXTRA_KEYS) and (
        not isinstance(checks, list)
    ):
        return guardrails_data
    section = {
        key: value
        for key, value in guardrails_data.items()
        if key not in _EMPTY_SECTION_EXTRA_KEYS
    }
    section["checks"] = {}
    return section


def _rebuilt_guardrails(guardrails_data, checks):
    """The gateway guardrail section for a rebuilt checks map, keeping the
    section-level settings (including tool_calls) that sit beside the checks."""
    result = {"checks": checks}
    # The section is already canonical here, and always holds fail_open
    # (_transform_guardrails pushes false for an organization that never saved
    # it). The pipeline mode travels only when the organization saved one; the
    # gateway uses its node's own otherwise.
    for key in ("fail_open", "pipeline_mode"):
        if key in guardrails_data:
            result[key] = guardrails_data[key]
    if guardrails_data.get("timeout_ms"):
        result["timeout_ms"] = guardrails_data["timeout_ms"]
    for key in ("tool_calls", "toolCalls"):
        if key in guardrails_data:
            result[key] = guardrails_data[key]
    return result


def _inject_fi_credentials(checks, org_id):
    """Select authentication without reading or minting an OrgApiKey.

    Rules aimed at this deployment use the request's person principal through
    gateway_service. Strip old pairs even from disabled rules, so a later toggle
    cannot resurrect a retired credential. Other destinations keep the supplied
    personal pair; a stale service-auth selector must not follow a URL change.
    The caller deep-copies persisted configuration before this transformation.
    """
    for name, check in checks.items():
        if isinstance(check, dict) and (
            name == "futureagi-eval"
            or (check.get("config") or {}).get("provider") == "futureagi"
        ):
            _configure_fi_auth(check)


def _configure_fi_auth(fi_check):
    cfg = fi_check.get("config")
    if cfg is None:
        cfg = {}
    cfg.setdefault("call_type", "protect")
    fi_check["config"] = cfg

    local = normalize_eval_origin(django_settings.BASE_URL)
    if not local:
        raise ImproperlyConfigured(
            "Django BASE_URL must be an HTTP(S) origin for gateway_service; "
            "run agentcc_check_eval_backend with the gateway FI_BASE_URL."
        )
    base = cfg.get("base_url")
    if base in (None, "") or normalize_eval_origin(base) == local:
        cfg["base_url"] = local
        cfg["auth"] = "gateway_service"
        cfg.pop("api_key", None)
        cfg.pop("secret_key", None)
    elif cfg.get("auth") == "gateway_service":
        cfg["auth"] = "pair"


def _normalize_provider_credentials(provider_name, decrypted):
    """``(credentials, unsupported)`` for the row's encrypted credentials.

    ``credentials`` holds the credential fields, under the contract's names.
    A row saved before names were checked can hold provider settings there
    (base_url, models, timeout, api_path_prefix, ...) or a non-secret setting
    such as the Google project and location: each is left out, with
    a log line that names the provider and the field names, never their
    values, and the push takes it from the row's own column or extra_config
    instead, so the provider is still sent and its own settings, its path
    prefix rules included, apply. ``unsupported`` lists, sorted, every other
    name holding a value (one the gateway has no field for, such as
    api_secret, or another spelling of a credential field). Such a name may
    hold the row's only key, so the push leaves the row out
    (``_assemble_providers``); a write to the row is not refused for it.
    Nothing is raised here.
    """
    normalized = {}
    ignored = []
    unsupported = []
    # Keep legacy stored contract fields working. New saves accept only the
    # credential subset; changing that must not silently unpublish old rows.
    for key, value in decrypted.items():
        if value in (None, ""):
            continue
        canonical_key = PROVIDER_CREDENTIAL_ALIASES.get(key, key)
        if canonical_key in GatewayProviderConfig.model_fields:
            normalized[canonical_key] = value
        else:
            unsupported.append(str(key))

    if ignored:
        logger.warning(
            "provider_credential_fields_ignored",
            provider=provider_name,
            fields=sorted(ignored),
        )
    return normalized, sorted(unsupported)


def _provider_log_label(provider_name):
    """A provider as a log line names it: its name when FA knows the provider,
    else "custom". An org can name a custom provider anything, so that name is
    never logged; the credential row id identifies the row instead."""
    from agentcc.services.provider_validation import KNOWN_PROVIDER_NAMES

    return provider_name if provider_name in KNOWN_PROVIDER_NAMES else "custom"


def _normalize_provider_extra_config(provider_name, extra_config):
    if not isinstance(extra_config, dict):
        return {}

    normalized = {}
    ignored = []
    # The saved key's hint is for the console, never the gateway or a log.
    for key, value in strip_key_hint(extra_config).items():
        if key in _PROVIDER_INPUT_FIELDS:
            normalized[key] = value
        elif value not in (None, "", [], {}):
            ignored.append(key)

    if ignored:
        logger.warning(
            "provider_extra_config_ignored",
            provider=_provider_log_label(provider_name),
            keys=sorted(ignored),
        )
    return normalized


class ProviderPushRefused(Exception):
    """A push would leave out a provider the org has configured.

    A push replaces the org's whole config at the gateway, so an omitted
    provider is dropped there. Carries provider labels and reason codes only.
    """

    def __init__(self, skipped):
        self.skipped = list(skipped)
        super().__init__("provider skipped")


def _provider_raw(cred, decrypted):
    """``(raw, unsupported)``: the provider config the push assembles for
    ``cred``, before the contract reads it, and the credential names it has
    no field for (``_normalize_provider_credentials``). ``decrypted`` is the
    row's decrypted credentials."""
    saved, unsupported = _normalize_provider_credentials(cred.provider_name, decrypted)
    raw = {
        **_normalize_provider_extra_config(cred.provider_name, cred.extra_config),
        **_extra_config_secrets_for(cred.extra_config, saved),
        **saved,
        "base_url": cred.base_url,
        "api_format": cred.api_format,
        "models": cred.models_list,
        "enabled": True,
        "timeout": cred.default_timeout_seconds,
        "max_concurrent": cred.max_concurrent,
        "conn_pool_size": cred.conn_pool_size,
    }
    return raw, unsupported


PROVIDER_LEFT_OUT_ERROR = (
    "The gateway cannot accept this provider, so it would be left out of "
    "every config sent to the gateway: {fields} holds a value of the wrong "
    "type, text that is not valid UTF-8, or a number too large for the "
    "gateway to read."
)


def provider_row_error(cred):
    """A validation error for a row the push would leave out, or None."""
    from integrations.services.credentials import CredentialManager

    if not cred.is_active or cred.deleted:
        return None
    try:
        decrypted: object = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
    except (TypeError, ValueError):
        return None
    if not isinstance(decrypted, dict):
        return None
    raw, _unsupported = _provider_raw(cred, decrypted)
    try:
        _provider_entry(cred.provider_name, raw)
    except ProviderConfigRefused as e:
        if "weight" in e.fields:
            limit = sys.float_info.max
            return {
                field: (
                    f"Enter a finite number from -{limit} to {limit}, inclusive."
                    if field == "weight"
                    else PROVIDER_LEFT_OUT_ERROR.format(fields=field)
                )
                for field in e.fields
            }
        return PROVIDER_LEFT_OUT_ERROR.format(
            fields=", ".join(e.fields) or "its config"
        )
    return None


def _assemble_providers(org_id, skipped=None):
    """Build providers dict from AgentccProviderCredential rows for an org.

    A row that cannot be assembled is left out and logged; when `skipped` is a
    list, its (provider label, reason code) is appended so a push can refuse.
    """
    if skipped is None:
        skipped = []
    from agentcc.models.provider_credential import AgentccProviderCredential
    from agentcc.services.provider_model_safety import (
        InvalidProviderCredentialContext,
        filter_provider_model_ids,
    )
    from agentcc.services.provider_secret_policy import extra_config_secret_values
    from agentcc.services.provider_url_auth import provider_url_auth_values
    from integrations.services.credentials import CredentialManager

    credentials = AgentccProviderCredential.no_workspace_objects.filter(
        organization_id=org_id,
        is_active=True,
        deleted=False,
    )
    providers = {}
    for cred in credentials:
        try:
            decrypted = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
        except Exception:
            logger.warning(
                "provider_credential_decrypt_failed",
                org_id=str(org_id),
                provider=_provider_log_label(cred.provider_name),
                credential_id=str(cred.id),
            )
            skipped.append((_provider_log_label(cred.provider_name), "decrypt_failed"))
            continue

        try:
            if not isinstance(decrypted, dict):
                raise InvalidProviderCredentialContext
            projected = filter_provider_model_ids(
                cred.models_list,
                (
                    decrypted,
                    extra_config_secret_values(cred.extra_config),
                    provider_url_auth_values(cred.base_url),
                ),
                provider_name=cred.provider_name,
                api_format=cred.api_format,
                enforce_discovery_grammar=False,
                saved_projection=True,
            )
        except InvalidProviderCredentialContext:
            logger.warning(
                "provider_model_projection_refused",
                org_id=str(org_id),
                provider=_provider_log_label(cred.provider_name),
                credential_id=str(cred.id),
                code=InvalidProviderCredentialContext.code,
            )
            skipped.append(
                (_provider_log_label(cred.provider_name), "model_projection_refused")
            )
            continue

        creds, unsupported = _normalize_provider_credentials(
            cred.provider_name, decrypted
        )
        if unsupported:
            logger.warning(
                "provider_credential_unsupported_fields",
                org_id=str(org_id),
                provider=_provider_log_label(cred.provider_name),
                credential_id=str(cred.id),
                fields=unsupported,
            )
            skipped.append(
                (
                    _provider_log_label(cred.provider_name),
                    "unsupported_credential_fields",
                )
            )
            continue

        raw = {
            **_normalize_provider_extra_config(cred.provider_name, cred.extra_config),
            **creds,
            "base_url": cred.base_url,
            "api_format": cred.api_format,
            "models": projected["models"],
            "enabled": True,
            "timeout": cred.default_timeout_seconds,
            "max_concurrent": cred.max_concurrent,
            "conn_pool_size": cred.conn_pool_size,
        }
        try:
            providers[cred.provider_name] = _provider_entry(cred.provider_name, raw)
        except ProviderConfigRefused as e:
            # One row the contract refuses (one saved before its values were
            # checked) is left out, so the organization's other providers
            # still push.
            logger.warning(
                "provider_config_refused",
                org_id=str(org_id),
                provider=_provider_log_label(cred.provider_name),
                credential_id=str(cred.id),
                fields=list(e.fields),
            )
            skipped.append(
                (
                    _provider_log_label(cred.provider_name),
                    "provider_config_refused",
                )
            )
            continue
    return providers


def _as_named_entries(value):
    """
    Coerce an alerting rules/channels collection into a list of dicts.

    Two writers produce two shapes: Settings → Alerting saves an array, while
    Monitoring → Create Rule saves a name-keyed object so its patch can add one
    entry without clobbering the rest. Returns None when the value is neither.
    """
    if isinstance(value, dict):
        return [
            {"name": name, **entry} if isinstance(entry, dict) else {"name": name}
            for name, entry in value.items()
        ]
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    return None


def _literal_values(annotation):
    """The values of every Literal inside a contract field's annotation."""
    from typing import Literal, get_args, get_origin

    if get_origin(annotation) is Literal:
        return set(get_args(annotation))
    values = set()
    for arg in get_args(annotation):
        values |= _literal_values(arg)
    return values


# The severities the gateway contract takes on an alert rule.
_ALERT_RULE_SEVERITIES = frozenset(
    _literal_values(GatewayAlertRuleConfig.model_fields["severity"].annotation)
)


def _pushable_severity(rule):
    """
    Put a rule's stored severity in the contract's form, or leave it out.

    The UI writes info, warning or critical; a row written through the API
    before the contract had severity may hold any string. One the contract
    cannot take would fail the org's whole config, so it is left out (and
    logged): the gateway then sends its default, warning.
    """
    severity = rule.get("severity")
    if severity is None:
        rule.pop("severity", None)
        return rule
    if isinstance(severity, str) and severity.lower() in _ALERT_RULE_SEVERITIES:
        rule["severity"] = severity.lower()
        return rule
    logger.warning(
        "alerting_severity_ignored",
        rule=str(rule.get("name", ""))[:128],
        severity=str(severity)[:32],
    )
    del rule["severity"]
    return rule


def _project_alerting_entries(entries, allowed_fields, kind):
    """
    Drop disabled entries and any key the gateway's alerting contract forbids.

    The gateway evaluates every rule it is given — it has no per-rule enable
    switch — so a rule stored with `enabled: false` is omitted rather than
    forwarded with the flag stripped. A rule's severity is pushed in the
    contract's form (_pushable_severity).
    """
    projected = []
    unknown = set()
    for entry in entries:
        if entry.get("enabled") is False:
            continue
        item = {k: v for k, v in entry.items() if k in allowed_fields}
        projected.append(_pushable_severity(item) if kind == "rules" else item)
        unknown.update(
            k
            for k in entry
            if k not in allowed_fields and k not in _UI_ONLY_ALERTING_KEYS
        )

    if unknown:
        logger.warning("alerting_fields_ignored", kind=kind, keys=sorted(unknown))
    return projected


def _normalize_alerting(alerting):
    """
    Project stored alerting config onto the gateway admin contract.

    The `alerting` column is a free-form JSONField that the UI writes directly,
    but `AlertingConfig` is `extra="forbid"`. Without this projection any key
    the UI adds for its own use fails validation, and because the bulk sync
    endpoint validates every org in one pass, a single such rule takes the whole
    fleet's config sync down.
    """
    if not alerting or not isinstance(alerting, dict):
        return alerting

    result = {**alerting}
    for key, allowed_fields in (
        ("rules", _ALERT_RULE_INPUT_FIELDS),
        ("channels", _ALERT_CHANNEL_INPUT_FIELDS),
    ):
        entries = _as_named_entries(result.get(key))
        if entries is None:
            continue
        result[key] = _project_alerting_entries(entries, allowed_fields, key)
    return result


def _extract_budget_action(entry):
    if not isinstance(entry, dict):
        return None

    action = (
        entry.get("action")
        or entry.get("action_mode")
        or entry.get("actionMode")
        or entry.get("on_exceed")
        or entry.get("onExceed")
    )
    if isinstance(action, str) and action:
        return action.lower()
    return None


def _normalize_budget_action(entry, hard_key):
    if not isinstance(entry, dict):
        return entry

    result = {**entry}
    normalized_action = _extract_budget_action(result)
    if normalized_action:
        result["action"] = normalized_action
        result[hard_key] = normalized_action == "block"
    return result


def _budget_alert_fraction(entry):
    """Set Budget's Alert Threshold (%) as the gateway's fraction of the
    limit: a number in (0, 100] divided by 100, else None (not sent)."""
    if not isinstance(entry, dict):
        return None
    pct = entry.get("alert_threshold", entry.get("alertThreshold"))
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return None
    if not 0 < pct <= 100:
        return None
    return pct / 100


def _budget_throttle_rpm(entry):
    """A level's throttle_rpm when it is a whole number from 1, else None."""
    if not isinstance(entry, dict):
        return None
    rpm = entry.get("throttle_rpm", entry.get("throttleRpm"))
    if isinstance(rpm, bool) or not isinstance(rpm, int) or rpm < 1:
        return None
    return rpm


def _budget_saved_at(entry):
    """When a Set Budget save was made (its saved_at, UTC), or None for an
    entry saved before saves were stamped or with an unreadable stamp."""
    from datetime import UTC, datetime

    value = entry.get("saved_at") if isinstance(entry, dict) else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


_BUDGET_DIALOG_ORG_KEYS = ("org_limit", "hard_limit")


def _latest_stamped_org_budget_entry(budgets):
    """Of the Budgets page's two org-level entries (Organization = org_limit,
    Hard Limit = hard_limit), the one saved last, when either is stamped; a
    stamped save beats an unstamped one. None when neither is stamped."""
    latest = None
    for key in _BUDGET_DIALOG_ORG_KEYS:
        saved_at = _budget_saved_at(budgets.get(key))
        if saved_at is not None and (latest is None or saved_at > latest[1]):
            latest = (key, saved_at)
    return latest[0] if latest else None


def _transform_budget_level(entry):
    """One level (team, user, key, tag, organization) as the gateway's
    contract takes it: the action as action + hard, Alert Threshold (%) as
    alert_thresholds, throttle_rpm only when valid, no saved_at."""
    if not isinstance(entry, dict):
        return entry

    result = _normalize_budget_action(entry, "hard")
    fraction = _budget_alert_fraction(result)
    rpm = _budget_throttle_rpm(result)
    for key in ("alert_threshold", "alertThreshold", "saved_at", "throttleRpm"):
        result.pop(key, None)
    if fraction is not None and not result.get("alert_thresholds"):
        result["alert_thresholds"] = [fraction]
    if rpm is None:
        result.pop("throttle_rpm", None)
    else:
        result["throttle_rpm"] = rpm
    return result


def _transform_budget_levels(levels):
    if not isinstance(levels, dict):
        return levels

    return {name: _transform_budget_level(entry) for name, entry in levels.items()}


def _apply_org_budget_entry(result, key, entry):
    """Push one org-level dialog entry as the flat org budget, whole: its
    limit, period, action, alert threshold and throttle rate (a Hard Limit
    entry with neither an action nor a hard flag blocks)."""
    if entry.get("limit") is not None:
        result["org_limit"] = entry["limit"]
    if entry.get("period"):
        result["org_period"] = entry["period"]

    normalized_action = _extract_budget_action(entry)
    if normalized_action:
        result["action"] = normalized_action
        result["hard_limit"] = normalized_action == "block"
    elif "hard" in entry:
        result["hard_limit"] = bool(entry["hard"])
    elif key == "hard_limit":
        result["hard_limit"] = True

    fraction = _budget_alert_fraction(entry)
    if fraction is not None:
        result["warn_threshold"] = fraction
    rpm = _budget_throttle_rpm(entry)
    if rpm is not None:
        result["throttle_rpm"] = rpm


def _composite_org_budget(budgets):
    """The org budget as pushed before saves were stamped: the Organization
    entry's limit over Hard Limit's, the action of the last entry read, now
    with the alert threshold and throttle rate of those entries."""
    result = {**budgets}
    limit_entry = action_entry = None

    flat_org_budget = result.get("org_limit")
    if isinstance(flat_org_budget, dict):
        limit_entry = flat_org_budget
        if flat_org_budget.get("limit") is not None:
            result["org_limit"] = flat_org_budget["limit"]
        if flat_org_budget.get("period"):
            result["org_period"] = flat_org_budget["period"]

        normalized_action = _extract_budget_action(flat_org_budget)
        if normalized_action:
            action_entry = flat_org_budget
            result["action"] = normalized_action
            result["hard_limit"] = normalized_action == "block"
        elif "hard" in flat_org_budget and "hard_limit" not in result:
            result["hard_limit"] = bool(flat_org_budget["hard"])

    flat_hard_budget = result.get("hard_limit")
    if isinstance(flat_hard_budget, dict):
        if "org_limit" not in result and flat_hard_budget.get("limit") is not None:
            limit_entry = flat_hard_budget
            result["org_limit"] = flat_hard_budget["limit"]
        if "org_period" not in result and flat_hard_budget.get("period"):
            result["org_period"] = flat_hard_budget["period"]

        normalized_action = _extract_budget_action(flat_hard_budget)
        if normalized_action:
            action_entry = flat_hard_budget
            result["action"] = normalized_action
            result["hard_limit"] = normalized_action == "block"
        elif "hard" in flat_hard_budget:
            result["hard_limit"] = bool(flat_hard_budget["hard"])
        if isinstance(result.get("hard_limit"), dict):
            # A Hard Limit entry without an action or hard flag blocks.
            result["hard_limit"] = True

    for org_key in ("organization", "org"):
        org_budget = result.get(org_key)
        if not isinstance(org_budget, dict):
            continue

        if "org_limit" not in result and org_budget.get("limit") is not None:
            limit_entry = org_budget
            result["org_limit"] = org_budget["limit"]
        if "org_period" not in result and org_budget.get("period"):
            result["org_period"] = org_budget["period"]

        normalized_action = _extract_budget_action(org_budget)
        if normalized_action:
            action_entry = org_budget
            result["action"] = normalized_action
            result["hard_limit"] = normalized_action == "block"
        elif "hard" in org_budget and "hard_limit" not in result:
            result["hard_limit"] = bool(org_budget["hard"])
        break

    fraction = _budget_alert_fraction(limit_entry)
    if fraction is not None:
        result["warn_threshold"] = fraction
    rpm = _budget_throttle_rpm(action_entry)
    if rpm is not None:
        result["throttle_rpm"] = rpm
    return result


def _budget_levels_configured(result):
    """Whether any level of a pushed budgets section has a limit above 0."""

    def positive(value):
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        )

    if positive(result.get("org_limit")):
        return True
    for org_key in ("organization", "org"):
        entry = result.get(org_key)
        if isinstance(entry, dict) and positive(entry.get("limit")):
            return True
    for level_key in ("teams", "users", "keys", "tags"):
        levels = result.get(level_key)
        if isinstance(levels, dict) and any(
            isinstance(entry, dict) and positive(entry.get("limit"))
            for entry in levels.values()
        ):
            return True
    return False


def _transform_budgets(budgets):
    """The stored budgets section as the gateway's budget plugin reads it.

    - The Budgets page's Set Budget stores Organization (org_limit) and Hard
      Limit (hard_limit) as dialog entries; the one saved last is pushed as
      the org budget, whole (entries saved before saves were stamped keep the
      composite pushed before).
    - When Limit Exceeded becomes action + hard_limit (hard on a level);
      Throttle also sends its throttle_rpm; Alert Threshold (%) becomes
      warn_threshold (alert_thresholds on a level).
    - enabled: as stored when the org chose (an explicit off stays off), else
      on exactly when some level has a limit above 0.
    """
    if not budgets or not isinstance(budgets, dict):
        return budgets

    stamped = _latest_stamped_org_budget_entry(budgets)
    if stamped is not None:
        result = {
            key: value
            for key, value in budgets.items()
            if key not in _BUDGET_DIALOG_ORG_KEYS or not isinstance(value, dict)
        }
        _apply_org_budget_entry(result, stamped, budgets[stamped])
    else:
        result = _composite_org_budget(budgets)

    top_level = _normalize_budget_action(result, "hard_limit")
    if isinstance(top_level, dict):
        result = top_level
    if _budget_throttle_rpm(result) is None:
        result.pop("throttle_rpm", None)
    result.pop("throttleRpm", None)

    for org_key in ("organization", "org"):
        if isinstance(result.get(org_key), dict):
            result[org_key] = _transform_budget_level(result[org_key])
    for level_key in ("teams", "users", "keys", "tags"):
        result[level_key] = _transform_budget_levels(result.get(level_key))

    if budgets.get("enabled") is None:
        result["enabled"] = _budget_levels_configured(result)
    return result


def _section_present(section, names):
    return sorted(names & section.keys()) if isinstance(section, dict) else []


def push_only_secret_paths(*, managed_models=None, routing=None, identity=None):
    """Paths in saved config sections that hold push-only secrets: managed
    upstream keys, and the identity section's IdP
    client secret and delegated grants."""
    paths = [
        f"managed_models.{key}"
        for key in _section_present(managed_models, _UPSTREAM_KEYS_INPUTS)
    ]
    paths += [
        f"identity.{key}" for key in _section_present(identity, _IDENTITY_GRANTS_INPUTS)
    ]
    for idp_key in _section_present(identity, _IDENTITY_IDP_INPUTS):
        paths += [
            f"identity.{idp_key}.{key}"
            for key in _section_present(identity[idp_key], _IDP_SECRET_INPUTS)
        ]
    for rollout_key in _section_present(routing, _ROLLOUT_INPUTS):
        rollout = routing[rollout_key]
        for managed_key in _section_present(rollout, _ROLLOUT_MANAGED_INPUTS):
            paths += [
                f"routing.{rollout_key}.{managed_key}.{key}"
                for key in _section_present(rollout[managed_key], _UPSTREAM_KEYS_INPUTS)
            ]
    return paths


def _managed_models_enabled(config):
    """True when the org, or its rollout candidate, opts in to managed models."""
    managed_models = config.managed_models
    if isinstance(managed_models, dict) and managed_models.get("enabled") is True:
        return True
    routing = config.routing if isinstance(config.routing, dict) else {}
    for rollout_key in _section_present(routing, _ROLLOUT_INPUTS):
        for managed_key in _section_present(
            routing[rollout_key], _ROLLOUT_MANAGED_INPUTS
        ):
            overlay = routing[rollout_key][managed_key]
            if isinstance(overlay, dict) and overlay.get("enabled") is True:
                return True
    return False


_UPSTREAM_KEY_REQUIRED = ("api_key", "key_hash")
_UPSTREAM_KEY_FIELDS = frozenset({*_UPSTREAM_KEY_REQUIRED, "label"})


def _upstream_key_problem(provider_id, entry):
    """Why one upstream key entry breaks managed-upstream-keys-push-v1, or
    None. The reason names fields, never their values."""
    if not isinstance(provider_id, str) or not provider_id:
        return "provider id is not a non-empty string"
    if not isinstance(entry, dict):
        return "entry is not an object"
    if not _UPSTREAM_KEY_FIELDS.issuperset(entry):
        return "entry has fields other than api_key, key_hash and label"
    for field in _UPSTREAM_KEY_REQUIRED:
        value = entry.get(field)
        if not isinstance(value, str) or not value:
            return f"{field} is not a non-empty string"
    if entry.get("label") is not None and not isinstance(entry["label"], str):
        return "label is not a string"
    return None


def _valid_upstream_keys(org_id, upstream_keys):
    """The entries that match the push contract (plan 6.14). Each invalid one
    is dropped and logged by provider id and reason, so a malformed key can
    neither reach a log nor fail the org's whole config in the bulk sync."""
    if not isinstance(upstream_keys, dict):
        logger.warning(
            "managed_upstream_keys_invalid",
            org_id=str(org_id),
            reason="result is not an object keyed by provider id",
        )
        return {}
    valid = {}
    for provider_id, entry in upstream_keys.items():
        problem = _upstream_key_problem(provider_id, entry)
        if problem is None:
            valid[provider_id] = entry
            continue
        logger.warning(
            "managed_upstream_key_dropped",
            org_id=str(org_id),
            provider_id=(
                provider_id
                if isinstance(provider_id, str)
                else type(provider_id).__name__
            ),
            reason=problem,
        )
    return valid


def _assemble_managed_upstream_keys(org_id):
    """
    Per-org managed upstream keys for the push payload, from the managed
    upstream key service, keyed by managed provider id.

    Returns {} until that service exists. A failure is logged and pushes no
    keys rather than failing the push: the gateway then fails closed in
    per_org mode (503 managed_upstream_key_missing), and a raising service must
    not stop every opted-in org's config from syncing. The failure is logged by
    its type only, because the message could carry a key.
    """
    try:
        from agentcc.services.managed_upstream_keys import assemble_for_push
    except ImportError:
        return {}
    try:
        upstream_keys = assemble_for_push(org_id) or {}
    except Exception as e:
        logger.warning(
            "managed_upstream_keys_assemble_failed",
            org_id=str(org_id),
            error_type=type(e).__name__,
        )
        return {}
    return _valid_upstream_keys(org_id, upstream_keys)


# The contract's minimum for
# managed_models.default_max_tokens_estimate, the output a managed request
# that sets no max_tokens is held for. The gateway holds the same floor
# (billing.MinOrgDefaultMaxOut); test_managed_estimate_floor.py checks all
# three agree.
MANAGED_ESTIMATE_FLOOR = 1024
_ESTIMATE_INPUTS = field_input_names(
    GatewayManagedModelsConfig, "default_max_tokens_estimate"
)


def _floored_estimate(managed_models):
    """managed_models as pushed: a default_max_tokens_estimate stored before
    the floor (saves below it are refused now) at MANAGED_ESTIMATE_FLOOR, so
    the contract still accepts the org's config and the gateway's bulk sync
    keeps the org. A new dict when one changes; the stored one is untouched."""
    if not isinstance(managed_models, dict):
        return managed_models
    floored = None
    for key in _section_present(managed_models, _ESTIMATE_INPUTS):
        value = managed_models[key]
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and value < MANAGED_ESTIMATE_FLOOR
        ):
            floored = floored if floored is not None else dict(managed_models)
            floored[key] = MANAGED_ESTIMATE_FLOOR
    return floored if floored is not None else managed_models


def _floored_rollout_estimate(routing):
    """routing as pushed, with its rollout candidate's managed_models through
    _floored_estimate. New dicts only on the changed path."""
    if not isinstance(routing, dict):
        return routing
    out = routing
    for rollout_key in _section_present(routing, _ROLLOUT_INPUTS):
        rollout = routing[rollout_key]
        for managed_key in _section_present(rollout, _ROLLOUT_MANAGED_INPUTS):
            floored = _floored_estimate(rollout[managed_key])
            if floored is not rollout[managed_key]:
                if out is routing:
                    out = dict(routing)
                out[rollout_key] = {**out[rollout_key], managed_key: floored}
    return out


def _managed_models_payload(org_id, config, *, with_upstream_keys=True):
    managed_models = config.managed_models
    if not with_upstream_keys or not _managed_models_enabled(config):
        return managed_models
    upstream_keys = _assemble_managed_upstream_keys(org_id)
    if not upstream_keys:
        return managed_models
    # A new dict: the keys must never reach the model instance that is saved.
    return {**(managed_models or {}), "upstream_keys": upstream_keys}


def _assemble_mcp_credentials(org_id):
    """
    Push-only MCP secrets for the push payload, from the MCP credential vault:
    {server_id: {type, header, value}} for the org's active shared
    credentials, keyed by an mcp.servers id or a managed_tools.credentials id.

    Returns {} until that service exists. Like the managed upstream keys, a
    failure is logged by its type only and pushes no secrets, an entry that
    breaks the MCPCredentialSecret contract is dropped and logged by server id
    and field, never a value, and the rest of the org's config still pushes.
    """
    try:
        from agentcc.services.mcp_credentials import assemble_for_push
    except ImportError:
        return {}
    try:
        secrets = assemble_for_push(org_id) or {}
    except Exception as e:
        logger.warning(
            "mcp_credentials_assemble_failed",
            org_id=str(org_id),
            error_type=type(e).__name__,
        )
        return {}
    if not isinstance(secrets, dict):
        logger.warning(
            "mcp_credentials_invalid",
            org_id=str(org_id),
            reason="result is not an object keyed by server id",
        )
        return {}
    valid = {}
    for server_id, secret in secrets.items():
        problem = _contract_problem(GatewayMCPCredentialSecret, secret)
        if problem is None and isinstance(server_id, str) and server_id:
            valid[server_id] = secret
            continue
        logger.warning(
            "mcp_credential_dropped",
            org_id=str(org_id),
            server_id=server_id if isinstance(server_id, str) else "",
            reason=problem or "server id is not a non-empty string",
        )
    return valid


def _contract_problem(contract_model, value):
    """Why `value` breaks `contract_model`, naming fields and error types only
    (pydantic's own messages can quote the value), or None."""
    try:
        contract_model.model_validate(value, strict=True)
    except ValidationError as e:
        return "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'value'}: {error['type']}"
            for error in e.errors()
        )
    return None


def mcp_secret_header(secret, reference_header=None):
    """The header the gateway sends a pushed MCP secret in when it states no
    placement (MC.4; the gateway's tenant.MCPSecretHeader, credtemplate's
    SecretHeader): Authorization, as a bearer token, for type bearer or when
    neither the secret nor the server credential (``reference_header``) names
    a header; otherwise the secret's header, or failing that the
    credential's."""
    return mcp_credential_placement.secret_header(
        secret.get("type"), secret.get("header"), reference_header
    )


def _without_test_only_servers(mcp):
    """The mcp section without the servers saved from a test-only app (their
    catalog_ref names a record with lifecycle status test) when
    AGENTCC_ALLOW_TEST_CONNECTORS is not 1, and without the virtual servers made
    only of them; a mixed virtual server keeps its other members. The gateway
    never learns of them, so a call to one is refused as an unknown server.
    The stored section is never changed; with none to leave out the section
    itself is returned."""
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    if not isinstance(servers, dict) or not servers:
        return mcp
    from agentcc.services import connector_catalog

    dropped = {
        server_id
        for server_id, entry in servers.items()
        if isinstance(entry, dict) and connector_catalog.is_test_only_ref(entry)
    }
    if not dropped:
        return mcp
    out = copy.deepcopy(mcp)
    for server_id in dropped:
        del out["servers"][server_id]
    virtual_servers = out.get("virtual_servers")
    if isinstance(virtual_servers, dict):
        for name in list(virtual_servers):
            members = (virtual_servers[name] or {}).get("members")
            if not isinstance(members, list):
                continue
            kept = [member for member in members if member not in dropped]
            if members and not kept:
                del virtual_servers[name]
            elif len(kept) != len(members):
                virtual_servers[name]["members"] = kept
    logger.info("mcp_test_only_servers_left_out", count=len(dropped))
    return out


def _mcp_payload(
    org_id, config, *, with_upstream_keys=True, refuse_unapplied_placements=False
):
    """The mcp section, with each assembled secret put where the gateway reads
    it: mcp.servers.<id>.credential.secret, or for a managed server the org's
    mcp.managed_tools.credentials.<id>.secret. A secret whose id names neither
    is dropped and logged. The stored section is never changed.

    A secret the gateway cannot place as it states is never put in (see
    mcp_credential_placement.pushed_placement_problem, the gateway's
    own rule, held to it by the shared placement vectors): an org server's
    secret in a header, a query parameter or a URL variable of its url, in one
    part or several, and for a server added from the catalog by the parts its
    catalog_ref's provider declares in the connector catalog's Django copy; a managed
    tool credential's in a header only. With ``refuse_unapplied_placements``
    (a push) the first, by path, raises MCPCredentialPlacementRefused;
    otherwise (the bulk sync, which must serve every org) each is dropped and
    logged by its path.

    An org with no server and no managed credential has nowhere to put a
    secret, so the vault is not asked: the bulk sync builds every org's
    payload on each poll."""
    mcp = _without_test_only_servers(config.mcp)
    if not with_upstream_keys or not isinstance(mcp, dict):
        return mcp
    if not _mcp_credential_targets(mcp):
        return mcp
    try:
        from agentcc.services.mcp_credentials import with_current_lifetimes
    except ImportError:
        # The vault service is optional, as in _assemble_mcp_credentials.
        # Without it no real vault secret is assembled into the payload.
        merged = copy.deepcopy(mcp)
    else:
        merged = with_current_lifetimes(org_id, mcp)
    secrets = _assemble_mcp_credentials(org_id)
    if not secrets:
        return merged
    servers, managed = _mcp_credential_targets(merged)
    unapplied = []
    for server_id, secret in secrets.items():
        if isinstance(servers.get(server_id), dict):
            server = servers[server_id]
            credential = server.get("credential")
            credential = credential if isinstance(credential, dict) else {}
            if credential.get("state", "active") != "active":
                continue
            catalog_ref = _server_catalog_ref(server)
            problem = mcp_credential_placement.pushed_placement_problem(
                secret,
                server.get("url"),
                credential.get("header"),
                catalog_ref,
                _connector_catalog_parts() if catalog_ref else None,
                server.get("part_values") if catalog_ref else None,
            )
            if problem is not None:
                field = (
                    problem[0]
                    if problem[0] in ("url", "catalog_ref", "part_values")
                    else f"credential.secret.{problem[0]}"
                )
                path = f"mcp.servers.{server_id}.{field}"
                unapplied.append((path, server_id, problem[1]))
                continue
            server["credential"] = {**credential, "secret": secret}
        elif isinstance(managed.get(server_id), dict):
            if managed[server_id].get("state", "active") != "active":
                continue
            problem = mcp_credential_placement.pushed_placement_problem(secret, None)
            if problem is not None:
                path = f"mcp.managed_tools.credentials.{server_id}.secret.{problem[0]}"
                unapplied.append((path, server_id, problem[1]))
                continue
            managed[server_id]["secret"] = secret
        else:
            logger.warning(
                "mcp_credential_dropped",
                org_id=str(org_id),
                server_id=server_id,
                reason="no mcp.servers or mcp.managed_tools.credentials entry",
            )
    if unapplied and refuse_unapplied_placements:
        path, _, reason = min(unapplied)
        raise MCPCredentialPlacementRefused(path, reason)
    for path, server_id, reason in unapplied:
        logger.warning(
            "mcp_credential_dropped",
            org_id=str(org_id),
            server_id=server_id,
            reason=f"{path}: {reason}",
        )
    return merged


# Every spelling the contract reads a server's catalog_ref under, in the
# order its AliasChoices takes them (the first one present wins): the stored
# section keeps the spelling it was saved with, the push sends catalog_ref.
_CATALOG_REF_KEYS = tuple(
    GatewayMCPServerOrgConfig.model_fields["catalog_ref"].validation_alias.choices
)


def _server_catalog_ref(server):
    """The catalog_ref the gateway reads for a stored server entry, or None."""
    for key in _CATALOG_REF_KEYS:
        if key in server:
            return server[key]
    return None


def _connector_catalog_parts():
    """The connector catalog's declared credential parts, from its Django
    copy (connector_catalog.BUNDLE_PATH; imported here,
    since that module imports this one), or None when the copy cannot be
    read. agentcc-catalog check keeps the copy equal to the catalog the
    gateway embeds, so a deploy builds both from one commit."""
    from agentcc.services import connector_catalog

    return connector_catalog_parts.load(connector_catalog.BUNDLE_PATH)


def _mcp_credential_targets(mcp):
    """The server entries and managed credential entries of an mcp section
    that a secret can be put into, as (servers, managed); both empty when
    there are none. ``managed_tools`` is read under the spelling the section
    uses, managed_tools first, as the vault reads it when it assembles the
    secrets (``mcp_credentials._managed_tools``), so a credential referenced
    under the camelCase spelling gets its secret too."""
    servers = mcp.get("servers")
    managed_tools = next(
        (mcp[key] for key in _MCP_MANAGED_TOOLS_KEYS if isinstance(mcp.get(key), dict)),
        None,
    )
    managed = (
        managed_tools.get("credentials") if isinstance(managed_tools, dict) else None
    )
    servers = servers if isinstance(servers, dict) and servers else {}
    managed = managed if isinstance(managed, dict) and managed else {}
    if not servers and not managed:
        return ()
    return servers, managed


def _assemble_delegated_grants(org_id):
    """
    The push-only part of the identity section, from the delegated grants
    service: {"delegated_grants": {grant_id: grant}, "idp":
    {"client_secret": ...}}. Returns {} until that service exists.

    A failure is logged by its type only; a grant that breaks the
    DelegatedGrant contract, or a client secret that is not a non-empty
    string, is dropped and logged without its value, and the rest pushes.
    """
    try:
        from agentcc.services.delegated_grants import assemble_for_push
    except ImportError:
        return {}
    try:
        assembled = assemble_for_push(org_id) or {}
    except Exception as e:
        logger.warning(
            "delegated_grants_assemble_failed",
            org_id=str(org_id),
            error_type=type(e).__name__,
        )
        return {}
    if not isinstance(assembled, dict):
        logger.warning(
            "delegated_grants_invalid",
            org_id=str(org_id),
            reason="result is not an object",
        )
        return {}
    push_only = {}
    grants = assembled.get("delegated_grants")
    for grant_id, grant in (grants if isinstance(grants, dict) else {}).items():
        problem = _contract_problem(GatewayDelegatedGrant, grant)
        if problem is None and grant.get("grant_id") != grant_id:
            problem = "grant_id does not match its key"
        if problem is None:
            push_only.setdefault("delegated_grants", {})[grant_id] = grant
            continue
        logger.warning(
            "delegated_grant_dropped",
            org_id=str(org_id),
            grant_id=grant_id if isinstance(grant_id, str) else "",
            reason=problem,
        )
    idp = assembled.get("idp")
    client_secret = idp.get("client_secret") if isinstance(idp, dict) else None
    if isinstance(client_secret, str) and client_secret:
        push_only["idp"] = {"client_secret": client_secret}
    elif client_secret is not None:
        logger.warning(
            "identity_client_secret_dropped",
            org_id=str(org_id),
            reason="client_secret is not a non-empty string",
        )
    return push_only


def _with_delegated_grants(identity, push_only):
    """The identity section with the push-only parts merged in; the stored
    section is never changed."""
    merged = copy.deepcopy(identity) if isinstance(identity, dict) else {}
    if "idp" in push_only:
        idp = merged.get("idp")
        merged["idp"] = {**(idp if isinstance(idp, dict) else {}), **push_only["idp"]}
    if "delegated_grants" in push_only:
        merged["delegated_grants"] = push_only["delegated_grants"]
    return merged


def _config_meta(config, pushed_at):
    """
    Push-time metadata. pushed_at is set only by a push: the bulk sync builds
    the same payload on every poll, and a changing timestamp would make the
    gateway treat every org as changed each time.
    """
    meta = {"version": config.version, "config_id": str(config.id)}
    if pushed_at is not None:
        meta["pushed_at"] = pushed_at.isoformat()
    return meta


def _load_guardrail_policies(org_id):
    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

    return list(
        AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        )
    )


def _failed_key_check():
    return {
        "enabled": True,
        "action": "block",
        "confidence_threshold": 0.8,
        "config": {},
        "configuration_error": "invalid_config",
    }


def _key_policy_entry(policy, gateway_ids, checks):
    return {
        "id": str(policy.id),
        "name": policy.name,
        "mode": policy.mode,
        "priority": policy.priority,
        "key_ids": gateway_ids,
        "checks": checks,
    }


def _wire_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _wire_key_config(value: Any) -> bool:
    pending: list[tuple[Any, bool]] = [(value, False)]
    ancestors: set[int] = set()
    while pending:
        item, leaving = pending.pop()
        if leaving:
            ancestors.remove(id(item))
        elif isinstance(item, (dict, list)):
            if id(item) in ancestors:
                return False
            if isinstance(item, dict) and any(not isinstance(key, str) for key in item):
                return False
            ancestors.add(id(item))
            pending.append((item, True))
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, False) for child in children)
        elif item is None or isinstance(item, (str, bool)):
            continue
        elif not _wire_number(item):
            return False
    return True


def _copy_key_config(cfg):
    result: dict[str, Any] = {}
    memo: dict[int, Any] = {id(cfg): result}
    pending: list[tuple[Any, Any]] = [(cfg, result)]
    while pending:
        source, target = pending.pop()
        items = source.items() if isinstance(source, dict) else enumerate(source)
        for key, value in items:
            if isinstance(value, (dict, list)):
                if id(value) not in memo:
                    memo[id(value)] = (
                        {} if isinstance(value, dict) else [None] * len(value)
                    )
                    pending.append((value, memo[id(value)]))
                target[key] = memo[id(value)]
            else:
                target[key] = value
    return result


def _project_key_check(check):
    invalid = False
    enabled = check.get("enabled", True)
    if not isinstance(enabled, bool):
        enabled, invalid = True, True
    action = check.get("action", "block")
    if not isinstance(action, str):
        action, invalid = "block", True
    threshold = check.get("threshold", check.get("confidence_threshold", 0.8))
    if not _wire_number(threshold):
        threshold, invalid = 0.8, True
    cfg = check.get("config", {})
    if not isinstance(cfg, dict) or not _wire_key_config(cfg):
        cfg, invalid = {}, True
    else:
        cfg = _copy_key_config(cfg)
    result = {
        "enabled": enabled,
        "action": action,
        "confidence_threshold": threshold,
        "config": cfg,
    }
    if invalid:
        result["configuration_error"] = "invalid_config"
    return result


def _colliding_key_check(checks):
    enabled = [check for check in checks if check["enabled"]]
    actions = {check["action"] for check in enabled}
    marker = _failed_key_check()
    marker["enabled"] = bool(enabled)
    marker["action"] = (
        "block" if "block" in actions else "warn" if "warn" in actions else "log"
    )
    return marker


def _build_key_policy(org_id, policy, gateway_ids):
    checks = policy.checks if isinstance(policy.checks, list) else [None]
    named = []
    unusable = 0
    for check in checks:
        if (
            not isinstance(check, dict)
            or not isinstance(check.get("name"), str)
            or not check["name"].strip()
        ):
            unusable += 1
            continue
        projected = _project_key_check(check)
        projected["name"] = check["name"]
        projected["_policy"] = str(policy.id)
        named.append(projected)
    _inject_guardrail_credentials(named, org_id)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for projected in named:
        name = projected.pop("name")
        projected.pop("_policy")
        registry_name = _RULE_TO_REGISTRY.get(name, name)
        cfg = projected["config"]
        if not _wire_key_config(cfg):
            cfg = projected["config"] = {}
            projected["configuration_error"] = "invalid_config"
        else:
            cfg = projected["config"] = _copy_key_config(cfg)
        if name in _RULE_PROVIDER_DEFAULTS:
            cfg.setdefault("provider", _RULE_PROVIDER_DEFAULTS[name])
        if registry_name not in BUILTIN_CONFIG_NAMES:
            try:
                _normalize_eval_ids(cfg)
            except (TypeError, ValueError, OverflowError, RecursionError):
                projected["config"] = {}
                projected["configuration_error"] = "invalid_config"
        grouped.setdefault(registry_name, []).append(projected)
    mapped = {
        name: entries[0] if len(entries) == 1 else _colliding_key_check(entries)
        for name, entries in grouped.items()
    }
    for index in range(unusable):
        name = f"__invalid_config_{index}__"
        while name in mapped:
            name += "_"
        mapped[name] = _failed_key_check()
    _inject_fi_credentials(mapped, org_id)
    entry = _key_policy_entry(policy, gateway_ids, mapped)
    try:
        GatewayKeyGuardrailPolicy.model_validate(entry)
    except ValidationError:
        raise ValueError("invalid selected policy envelope") from None
    return entry


def _build_key_policies(org_id, policies):
    """Build live key-scoped policies; disabled checks remain disabled in the payload."""
    from agentcc.models import AgentccAPIKey

    policies = sorted(
        (p for p in policies if p.is_active and p.scope == "key" and p.runs_on_gateway),
        key=lambda p: (p.priority, p.name),
    )
    if not policies:
        return []
    keys = {
        str(key.id): key.gateway_key_id
        for key in AgentccAPIKey.no_workspace_objects.filter(
            organization_id=org_id, deleted=False, status=AgentccAPIKey.ACTIVE
        )
        if key.gateway_key_id
    }
    result = []
    for policy in policies:
        gateway_ids = []
        for raw_id in (
            policy.applied_keys if isinstance(policy.applied_keys, list) else []
        ):
            try:
                key_id = str(uuid.UUID(raw_id))
            except (ValueError, AttributeError, TypeError):
                continue
            gateway_id = keys.get(key_id)
            if gateway_id and gateway_id not in gateway_ids:
                gateway_ids.append(gateway_id)
        if not gateway_ids:
            continue
        try:
            entry = _build_key_policy(org_id, policy, gateway_ids)
        except (TypeError, ValueError, AttributeError):
            logger.warning(
                "guardrail_key_policy_invalid_config",
                org_id=str(org_id),
                policy_id=str(policy.id),
            )
            entry = _key_policy_entry(
                policy, gateway_ids, {"__invalid_config__": _failed_key_check()}
            )
        result.append(entry)
    return result


@functools.lru_cache(maxsize=1)
def _preflight_client():
    return httpx.Client()


def _serialize_org_payload(org_id, payload):
    from rest_framework.renderers import JSONRenderer
    from tfc.utils.general_methods import GeneralMethods

    body = dump_stored_org_config(payload)
    client_body = GatewayOrgConfig.model_validate(body).model_dump(
        by_alias=True, exclude_none=True
    )
    _preflight_client().build_request(
        "PUT", "http://gateway.invalid/", json=client_body
    )
    bulk = GeneralMethods().success_response({str(org_id): body}).data
    bulk["unbuilt_org_ids"] = []
    JSONRenderer().render(bulk)
    return body


def _transport_key_configs(org_id, payload, key_policies):
    try:
        return _serialize_org_payload(org_id, payload)
    except (TypeError, ValueError, OverflowError, RecursionError):
        pass
    configs = [
        (check, check["config"])
        for policy in key_policies
        for check in policy["checks"].values()
    ]
    for check, _ in configs:
        check["config"] = {}
    try:
        _serialize_org_payload(org_id, payload)
    except (TypeError, ValueError, OverflowError, RecursionError):
        for check, cfg in configs:
            check["config"] = cfg
        raise
    for check, cfg in configs:
        check["config"] = cfg
        try:
            _serialize_org_payload(org_id, payload)
        except (TypeError, ValueError, OverflowError, RecursionError):
            check["config"] = {}
            check["configuration_error"] = "invalid_config"
    return _serialize_org_payload(org_id, payload)


def _privacy_payload(org_id, privacy):
    """Return org privacy config augmented with gateway_log_storage_mode.

    Defaults to 'off' when no gateway_logs retention policy row exists yet and
    fails closed to 'off' with an error log if lookup fails so the gateway
    never receives an unguarded full-storage posture on a retention lookup error.
    """
    result = dict(privacy) if isinstance(privacy, dict) else {}
    resolved_mode = "off"
    try:
        from ee.usage.models.retention_policy import (
            GatewayLogStorageModeChoices,
            OrganizationRetentionPolicy,
            RetentionDataTypeChoices,
        )

        mode = (
            OrganizationRetentionPolicy.objects.filter(
                organization_id=org_id,
                data_type=RetentionDataTypeChoices.GATEWAY_LOGS,
                deleted=False,
            )
            .values_list("gateway_log_storage_mode", flat=True)
            .first()
        )
        if mode in GatewayLogStorageModeChoices.values:
            resolved_mode = mode
        else:
            resolved_mode = GatewayLogStorageModeChoices.OFF
    except Exception:
        logger.exception(
            "gateway_log_storage_mode_config_push_lookup_failed",
            org_id=str(org_id),
        )
        resolved_mode = "off"
    result["gateway_log_storage_mode"] = resolved_mode
    return result


def _build_payload(
    org_id,
    config,
    *,
    pushed_at=None,
    with_upstream_keys=True,
    refuse_unapplied_placements=False,
    refuse_skipped_providers=False,
):
    """
    Build the config payload for the gateway, assembling providers from credentials.

    with_upstream_keys=False leaves out every push-only secret (the per-org
    managed upstream keys, the MCP credential secrets and the delegated grants
    with the IdP client secret), so save-time validation never decrypts or
    assembles them: they are added, and each entry validated, only when a
    payload is pushed.

    refuse_unapplied_placements (a push) raises MCPCredentialPlacementRefused
    for an MCP secret the gateway cannot apply as it states; without it (the
    bulk sync) such a secret is left out and logged (see _mcp_payload).

    refuse_skipped_providers (a push, which replaces the org's whole config at
    the gateway) raises ProviderPushRefused when a configured provider could
    not be assembled, so a partial provider set is never sent.
    """
    skipped = []
    providers = _assemble_providers(org_id, skipped)
    if skipped and refuse_skipped_providers:
        raise ProviderPushRefused(skipped)
    policies = _load_guardrail_policies(org_id)
    guardrails = _transform_guardrails(
        config.guardrails, org_id=org_id, policies=policies
    )
    key_policies = _build_key_policies(org_id, policies)
    if key_policies:
        guardrails = {**(guardrails or {"checks": {}}), "key_policies": key_policies}
    payload = {
        "providers": providers,
        "guardrails": guardrails,
        "routing": _floored_rollout_estimate(config.routing),
        "cache": normalize_cache_config(config.cache),
        "rate_limiting": config.rate_limiting,
        "budgets": _transform_budgets(config.budgets),
        "cost_tracking": config.cost_tracking,
        "ip_acl": config.ip_acl,
        "alerting": _normalize_alerting(config.alerting),
        "privacy": _privacy_payload(org_id, config.privacy),
        "tool_policy": config.tool_policy,
        "mcp": _mcp_payload(
            org_id,
            config,
            with_upstream_keys=with_upstream_keys,
            refuse_unapplied_placements=refuse_unapplied_placements,
        ),
        "a2a": config.a2a,
        "audit": config.audit,
        "model_database": config.model_database,
        "model_map": config.model_map,
        "managed_models": _floored_estimate(
            _managed_models_payload(
                org_id, config, with_upstream_keys=with_upstream_keys
            )
        ),
        "meta": _config_meta(config, pushed_at),
    }
    # Pushed as stored when the org set them; an
    # empty section is left out, as it says nothing, so identity appears only
    # when stored or when its push-only parts are added below.
    for section in ("tools", "identity"):
        if getattr(config, section):
            payload[section] = getattr(config, section)
    if with_upstream_keys:
        delegated = _assemble_delegated_grants(org_id)
        if delegated:
            payload["identity"] = _with_delegated_grants(
                payload.get("identity"), delegated
            )
    if key_policies:
        dumped = _transport_key_configs(org_id, payload, key_policies)
    else:
        dumped = dump_stored_org_config(payload)
    if with_upstream_keys:
        # The gateway needs the real secrets; a save-time validation
        # (with_upstream_keys=False) never decrypts, leaving the `enc::`
        # ciphertext in place for the contract to accept as a plain string.
        from agentcc.services.org_config_secrets import decrypt_payload_secrets

        decrypt_payload_secrets(dumped, org_id=org_id)
    return dumped


def pushed_guardrails(config):
    """The guardrails section a push of `config` sends, as the gateway
    contract dumps it: credentials decrypted and injected, names and provider
    defaults as the gateway reads them, each check's `enabled` a bool.

    Raises pydantic's ValidationError when the contract cannot read the
    section; validate_org_config refuses such a version first.
    """
    section = _transform_guardrails(
        config.guardrails, org_id=str(config.organization_id)
    )
    dumped = GatewayOrgConfig.model_validate({"guardrails": section}).model_dump(
        by_alias=True, exclude_none=True
    )
    return dumped.get("guardrails") or {}


class OrgPayloadUnbuildable(ValueError):
    """A built org payload that cannot be sent to the gateway.

    ``reason`` is the reason class: "non_finite", "too_large", "out_of_range"
    (a number the gateway cannot decode) or "unencodable" (text that is not
    valid UTF-8). ``sections`` names where: top-level sections for
    "non_finite", dotted paths for the other two. None carries a value.
    """

    def __init__(self, reason, sections=()):
        self.reason = reason
        self.sections = tuple(sorted(sections))
        super().__init__(f"org payload not sendable: {reason}")


# The range of Go's int (int64 on the gateway's platforms), which every
# integer-typed contract field decodes into.
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

# The most paths a message or error names; each is cut to this many chars.
_MAX_PATHS = 5
_MAX_PATH_CHARS = 80


def _shown_path(path):
    """``path`` as safe text: any character UTF-8 cannot hold is escaped."""
    text = path.encode("utf-8", "backslashreplace").decode("utf-8")
    if len(text) > _MAX_PATH_CHARS:
        text = text[: _MAX_PATH_CHARS - 3] + "..."
    return text


def _encodes(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _undecodable_paths(body):
    """Paths in ``body`` the gateway's decoder cannot read, by reason.

    Walked without recursion, so a deep value cannot exhaust the stack.
    Text (a key or a value) that is not valid UTF-8, such as a lone
    surrogate, is "unencodable". An integer outside float64's range is
    "out_of_range": a value typed as any JSON value decodes as float64 in
    the gateway, the same bound key-policy configs are held to.
    """
    found: dict[str, list[str]] = {"unencodable": [], "out_of_range": []}
    pending = [(body, "")]
    while pending:
        item, path = pending.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                where = f"{path}.{key}" if path else str(key)
                if isinstance(key, str) and not _encodes(key):
                    found["unencodable"].append(where)
                    continue
                pending.append((value, where))
        elif isinstance(item, (list, tuple)):
            pending.extend((value, f"{path}[{i}]") for i, value in enumerate(item))
        elif isinstance(item, str):
            if not _encodes(item):
                found["unencodable"].append(path or "value")
        elif isinstance(item, int) and not isinstance(item, bool):
            try:
                float(item)
            except OverflowError:
                found["out_of_range"].append(path or "value")
    return found


def _int64_paths(annotation, value, path, found):
    """Add to ``found`` the paths in ``value`` outside int64 where the
    contract types the value as an integer, which the gateway decodes into
    Go's int. Values typed as any JSON value are not entered."""
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        for arg in get_args(annotation):
            if arg is not type(None):
                _int64_paths(arg, value, path, found)
        return
    if annotation is int:
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and not _INT64_MIN <= value <= _INT64_MAX
        ):
            found.add(path)
        return
    args = get_args(annotation)
    if origin is list and isinstance(value, list) and args:
        for i, item in enumerate(value):
            _int64_paths(args[0], item, f"{path}[{i}]", found)
    elif origin is dict and isinstance(value, dict) and len(args) == 2:
        for key, item in value.items():
            _int64_paths(args[1], item, f"{path}.{key}" if path else str(key), found)
    elif (
        isinstance(annotation, type)
        and issubclass(annotation, BaseModel)
        and isinstance(value, dict)
    ):
        for name, field in annotation.model_fields.items():
            key = field.alias or name
            if key in value:
                where = f"{path}.{key}" if path else key
                _int64_paths(field.annotation, value[key], where, found)


def _unsendable_error(body):
    """``OrgPayloadUnbuildable`` for a value the gateway cannot decode, or None."""
    found = _undecodable_paths(body)
    int64: set[str] = set()
    if isinstance(body, dict):
        _int64_paths(GatewayOrgConfig, body, "", int64)
    found["out_of_range"].extend(sorted(int64 - set(found["out_of_range"])))
    for reason in ("unencodable", "out_of_range"):
        paths = found[reason]
        if paths:
            shown = sorted({_shown_path(p) for p in paths})[:_MAX_PATHS]
            return OrgPayloadUnbuildable(reason, shown)
    return None


def _json_text(value):
    """``value`` as the JSON text the bulk response renders it as.

    What DRF's JSONRenderer writes, byte for byte: its encoder, and the
    character handling and separators its settings pick, with U+2028 and
    U+2029 escaped as it escapes them (six bytes each, not three). With
    ``allow_nan=False`` whatever the settings say: JSON has no inf or nan,
    and the gateway's decoder refuses them.
    """
    text = json.dumps(
        value,
        cls=encoders.JSONEncoder,
        allow_nan=False,
        ensure_ascii=not api_settings.UNICODE_JSON,
        separators=(",", ":") if api_settings.COMPACT_JSON else (", ", ": "),
    )
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _non_finite_sections(body):
    """The top-level sections of ``body`` that JSON cannot hold."""
    sections = []
    for key, value in body.items():
        try:
            _json_text(value)
        except ValueError:
            sections.append(str(key))
    return sections


def rendered_org_payload(body, max_bytes=ORG_PAYLOAD_MAX_BYTES):
    """``body`` rendered as UTF-8 JSON, or ``OrgPayloadUnbuildable``.

    Refused, by reason: text that is not valid UTF-8 or a number the
    gateway cannot decode (``_unsendable_error``), a number that is not
    finite, and, with ``max_bytes``, a rendering longer than that.
    """
    if (error := _unsendable_error(body)) is not None:
        raise error
    try:
        text = _json_text(body)
    except ValueError:
        raise OrgPayloadUnbuildable("non_finite", _non_finite_sections(body)) from None
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        # Found by the walk above in any value it can reach; kept typed here.
        raise OrgPayloadUnbuildable("unencodable") from None
    if max_bytes is not None and len(data) > max_bytes:
        raise OrgPayloadUnbuildable("too_large")
    return data


def unbuilt_reason(exc):
    """The reason class logged for an org whose config could not be sent."""
    if isinstance(exc, OrgPayloadUnbuildable):
        return exc.reason
    if isinstance(exc, (ValidationError, ProviderConfigRefused)):
        return "contract_error"
    return "build_error"


def log_org_config_unbuilt(org_id, reason, *, version=None, **error_fields):
    """Report a stale config with optional diagnostics from ``error_log_fields``."""
    if version is not None:
        error_fields["version"] = version
    logger.warning(
        "org_config_unbuilt", org_id=str(org_id), reason=reason, **error_fields
    )


class OrgConfigRejected(ValueError):
    """The gateway contract does not accept an org config."""


class SecretInConfig(OrgConfigRejected):
    """A config to be saved holds a push-only secret: managed upstream keys,
    or the identity section's IdP client secret or delegated grants."""

    code = "secret_in_config"

    def __init__(self, paths):
        self.paths = tuple(paths)
        super().__init__(
            f"{', '.join(self.paths)} cannot be saved in an org config. Push-only "
            "secrets (per-org managed upstream keys, the IdP client secret and "
            "delegated grants) are added at push time and never stored."
        )


class MCPCredentialPlacementRefused(OrgConfigRejected):
    """A push would carry an MCP credential secret the gateway cannot place as
    it states (see mcp_credential_placement), so the write that
    pushes it is refused (400, ``param`` naming the field) and rolled back:
    the secret is never sent elsewhere or in part. The message never holds the
    value."""

    code = "mcp_credential_placement_unsupported"

    def __init__(self, param, reason):
        self.param = param
        super().__init__(f"{param}: {reason}")


def validate_org_config(config, *, stored_routing=None):
    """
    Raise OrgConfigRejected if the gateway cannot accept `config`.

    Call it before a config version becomes active. The gateway pulls every
    active config through the same contract, so a version the contract rejects
    stops that org's sync until someone repairs the row. The built payload is
    also rendered as the bulk sync renders it: one that holds a number that
    is not finite (text such as "NaN" included, which the contract reads as a
    number), or is over ``ORG_PAYLOAD_MAX_BYTES``, is refused, since the
    gateway would keep the previous config for the org instead.
    """
    secret_paths = push_only_secret_paths(
        managed_models=config.managed_models,
        routing=config.routing,
        identity=config.identity,
    )
    if secret_paths:
        raise SecretInConfig(secret_paths)
    from agentcc.services.cap_policy import (
        CapPolicyRejected,
        validate_cap_input_numbers,
        validate_cap_policy,
    )

    try:
        validate_model_fallback_bounds(config.routing, stored_routing)
    except ValueError as exc:
        raise OrgConfigRejected(str(exc)) from exc
    try:
        validate_cap_input_numbers(config.budgets, config.routing)
        payload = _build_payload(
            str(config.organization_id), config, with_upstream_keys=False
        )
        validate_cap_policy(payload)
        from agentcc.services.retention import (
            longest_budget_period,
            retention_floor_days,
            retention_policy,
        )

        policy = retention_policy(config.privacy)
        if policy.is_set:
            longest_period = longest_budget_period(config.budgets)
            if longest_period is not None:
                floor = retention_floor_days(config.budgets)
                for field_name, days in (
                    ("request_log_days", policy.request_log_days),
                    ("attempt_days", policy.attempt_days),
                ):
                    if days is None:
                        continue
                    if floor is None:
                        raise OrgConfigRejected(
                            f"privacy.retention.{field_name} must stay unset "
                            f"when a budget uses period {longest_period}"
                        )
                    if days < floor:
                        raise OrgConfigRejected(
                            f"privacy.retention.{field_name} must be at least "
                            f"{floor} days (longest budget period: {longest_period})"
                        )
    except CapPolicyRejected as e:
        raise OrgConfigRejected(f"The gateway cannot accept this config. {e}") from e
    except ValidationError as e:
        fields = "; ".join(
            f"{'.'.join(_shown_path(str(part)) for part in error['loc'])}: "
            f"{error['msg']}"
            for error in e.errors()
        )
        # Not chained: the contract's error repeats the value it refused, and
        # a caller's traceback log would carry it.
        raise OrgConfigRejected(
            f"The gateway cannot accept this config. {fields}"
        ) from None
    except (TypeError, ValueError, OverflowError, RecursionError) as e:
        # Any other error's text can repeat a value from the config.
        logger.warning(
            "org_config_build_refused",
            org_id=str(config.organization_id),
            **error_log_fields(e),
        )
        raise OrgConfigRejected(
            f"The gateway cannot accept this config ({type(e).__name__})."
        ) from None
    try:
        rendered_org_payload(payload)
    except OrgPayloadUnbuildable as e:
        raise OrgConfigRejected(_not_sendable_message(e)) from None


def _log_push_refused(org_id, refused):
    """Name each skipped provider by label and reason code; never a value."""
    logger.warning(
        "config_push_refused",
        org_id=str(org_id),
        providers=[label for label, _ in refused.skipped],
        reasons=sorted({reason for _, reason in refused.skipped}),
    )


def push_org_config(org_id, config):
    """
    Push an org config to the gateway.

    Args:
        org_id: Organization UUID string
        config: AgentccOrgConfig instance
        replica_only: report whether the one replica the push reaches took
            it, for a caller that then uses that replica only (the
            playground). By default a push counts as synced only when the
            bulk sync also serves the org to every other replica.

    Returns:
        True on success, False on failure.

    Raises:
        MCPCredentialPlacementRefused: the config would push an MCP secret the
            gateway cannot apply as it states. That is no failed
            push: the write that pushes it is refused and rolled back.
    """
    try:
        client = get_gateway_client()
        payload = _build_payload(
            org_id,
            config,
            pushed_at=timezone.now(),
            refuse_unapplied_placements=True,
            refuse_skipped_providers=True,
        )
        client.set_org_config(org_id, payload)
        logger.info("config_push_success", org_id=org_id, version=config.version)
        # The org or its rollout candidate opts in: either can route a call
        # to managed models, which needs the account (402, not 503).
        if _managed_models_enabled(config):
            transaction.on_commit(lambda: _ensure_managed_account(org_id))
        return True
    except MCPCredentialPlacementRefused:
        raise
    except ProviderPushRefused as e:
        _log_push_refused(org_id, e)
        return False
    except GatewayClientError as e:
        logger.warning("config_push_failed", org_id=org_id, **error_log_fields(e))
        return False
    except Exception as e:
        # The payload holds the providers' keys, and a contract validation
        # error's text repeats the value it refused.
        logger.warning("config_push_error", org_id=org_id, **error_log_fields(e))
        return False


def push_active_org_config(org_id):
    """Push the org's active AgentccOrgConfig (or a minimal default carrying
    current retention/privacy settings) to the gateway."""
    active = AgentccOrgConfig.no_workspace_objects.filter(
        organization_id=org_id, is_active=True, deleted=False
    ).first()
    if active is None:
        active = AgentccOrgConfig(organization_id=org_id, version=0)
    return push_org_config(str(org_id), active)


def _ensure_managed_account(org_id):
    """
    Make sure the gateway holds a managed credit account for an org that just
    opted in, so its first managed call is 402 "add credits", not 503
    managed_billing_unavailable.

    Uses the managed credit ledger when it is installed. Best effort: a
    failure is logged and nothing retries it yet. The settlement drain that
    would read the gateway's mc:needs_push is not built, so until the next
    config push with managed models on, or the next credit write, pushes the
    account, the org's managed calls get 503.
    """
    try:
        from ee.usage.services.managed_credits import ensure_account_pushed
    except ImportError:
        return
    try:
        from accounts.models.organization import Organization

        org = Organization.objects.filter(id=org_id).first()
        if org is None:
            logger.warning("managed_account_org_missing", org_id=str(org_id))
            return
        ensure_account_pushed(org)
    except Exception:
        logger.exception("managed_account_ensure_failed", org_id=str(org_id))


def measure_org_payload(org_id):
    """``(rendered size, None)`` for the org's payload, or ``(None, reason)``.

    Built from the org's active config (an unsaved default when it has
    none) and its provider rows as the database holds them now, inside the
    caller's transaction, and rendered as the bulk sync renders it. Writes
    nothing, sends nothing and never raises: a failure is its reason class.
    """
    try:
        # Its own savepoint: a database error here rolls back to it, and the
        # caller's transaction stays usable.
        with transaction.atomic():
            config = AgentccOrgConfig.no_workspace_objects.filter(
                organization_id=org_id, is_active=True, deleted=False
            ).first()
            if config is None:
                config = AgentccOrgConfig(organization_id=org_id)
            body = _build_payload(str(org_id), config)
        return len(rendered_org_payload(body, max_bytes=None)), None
    except Exception as e:  # noqa: BLE001 - documented never to raise
        reason = unbuilt_reason(e)
        logger.info(
            "org_payload_measure_failed",
            org_id=str(org_id),
            reason=reason,
            **error_log_fields(e),
        )
        return None, reason


ORG_PAYLOAD_GROWTH_ERROR = (
    "This change would make the organization's gateway config larger than "
    f"the {ORG_PAYLOAD_MAX_BYTES >> 20} MiB one organization may use, so it "
    "is not saved. Remove models or other settings first."
)


def provider_change_error(before, after, *, key_only=False):
    """``ORG_PAYLOAD_GROWTH_ERROR`` for a provider write, or ``None``."""
    size, _ = after
    if size is None or size <= ORG_PAYLOAD_MAX_BYTES:
        return None
    old_size, _ = before
    if old_size is not None and size <= old_size:
        return None
    if key_only and old_size is not None and old_size > ORG_PAYLOAD_MAX_BYTES:
        return None
    return ORG_PAYLOAD_GROWTH_ERROR


def provider_write_error(org_id, before, cred=None, *, key_only=False):
    """Why a provider write cannot be kept, as a message or field errors, or ``None``."""
    if cred is not None and not key_only and (reason := provider_row_error(cred)):
        return reason
    after = measure_org_payload(org_id)
    return provider_change_error(before, after, key_only=key_only)


def delete_org_config(org_id):
    """Remove an org config from the gateway.

    Returns:
        True on success, False on failure.
    """
    try:
        client = get_gateway_client()
        client.delete_org_config(org_id)
        logger.info("config_delete_success", org_id=org_id)
        return True
    except GatewayClientError as e:
        logger.warning("config_delete_failed", org_id=org_id, **error_log_fields(e))
        return False
    except Exception as e:
        logger.warning("config_delete_error", org_id=org_id, **error_log_fields(e))
        return False


def push_all_org_configs():
    """Push all active org configs to the gateway. Used for recovery/sync."""
    client = get_gateway_client()
    configs = AgentccOrgConfig.no_workspace_objects.filter(
        is_active=True, deleted=False
    ).select_related("organization")

    success = 0
    failed = 0
    for cfg in configs:
        org_id = str(cfg.organization_id)
        try:
            payload = _build_payload(
                org_id,
                cfg,
                pushed_at=timezone.now(),
                refuse_skipped_providers=True,
            )
            client.set_org_config(org_id, payload)
            success += 1
        except ProviderPushRefused as e:
            _log_push_refused(org_id, e)
            failed += 1
        except GatewayClientError as e:
            logger.warning("config_push_failed", org_id=org_id, **error_log_fields(e))
            failed += 1
        except Exception as e:
            logger.warning("config_push_error", org_id=org_id, **error_log_fields(e))
            failed += 1

    logger.info("config_push_all_complete", success=success, failed=failed)


_LAST_BULK_UNBUILT_KEY = "agentcc:org_config_bulk:last_unbuilt"
_LAST_BULK_UNBUILT_TTL = 3600


def remember_last_bulk_unbuilt(org_ids) -> bool:
    """Record omitted org ids and return whether the cache write completed."""
    from django.core.cache import cache

    try:
        written = cache.set(
            _LAST_BULK_UNBUILT_KEY, sorted(org_ids), _LAST_BULK_UNBUILT_TTL
        )
    except Exception:
        return False
    return written is not False


def org_left_out_of_last_bulk(org_id):
    """Whether the last bulk sync left ``org_id`` out. False when unknown."""
    from django.core.cache import cache

    try:
        return str(org_id) in (cache.get(_LAST_BULK_UNBUILT_KEY) or ())
    except Exception as e:
        logger.warning("org_config_bulk_record_failed", **error_log_fields(e))
        return False


def kept_extra_config_secrets(extra_config, decrypted):
    """What a save that keeps the destination and sends no key keeps of the
    secrets an older save left in a row's ``extra_config``."""
    from agentcc.services.credential_manager import (
        SECRET_FIELD_SPELLINGS,
        secret_keys_in,
    )

    if not isinstance(extra_config, dict):
        return {}, {}
    migrated = extra_config_secret_fallback(extra_config, decrypted)
    kept = {
        key: value
        for key, value in extra_config.items()
        if key not in SECRET_FIELD_SPELLINGS and secret_keys_in({key: value})
    }
    return migrated, kept
