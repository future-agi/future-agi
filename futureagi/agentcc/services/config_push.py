"""
Config Push Service — pushes per-org configs from Django to the Go gateway.
Called when org configs are created, activated, or deleted.
"""

import copy
import functools
import hashlib
import json
import math
import sys
import threading
import time
import types
import uuid
from collections.abc import Iterable, Mapping
from contextlib import nullcontext, suppress
from datetime import timedelta
from typing import Any, NamedTuple, Union, get_args, get_origin

import httpx
import structlog
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db import Error as DjangoDatabaseError
from pydantic import BaseModel, ValidationError
from rest_framework.renderers import JSONRenderer
from rest_framework.settings import api_settings
from rest_framework.utils import encoders

from agentcc.contracts.gateway_admin import (
    AlertChannelConfig as GatewayAlertChannelConfig,
)
from agentcc.contracts.gateway_admin import AlertRuleConfig as GatewayAlertRuleConfig
from agentcc.contracts.gateway_admin import GatewayAdminContractModel
from agentcc.contracts.gateway_admin import (
    GuardrailCheck as GatewayGuardrailCheck,
)
from agentcc.contracts.gateway_admin import (
    GuardrailConfig as GatewayGuardrailConfig,
)
from agentcc.contracts.gateway_admin import IdentityConfig as GatewayIdentityConfig
from agentcc.contracts.gateway_admin import (
    IdentityIdPConfig as GatewayIdentityIdPConfig,
)
from agentcc.contracts.gateway_admin import (
    KeyGuardrailPolicy as GatewayKeyGuardrailPolicy,
)
from agentcc.contracts.gateway_admin import (
    ManagedModelsConfig as GatewayManagedModelsConfig,
)
from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
from agentcc.contracts.gateway_admin import PrivacyConfig as GatewayPrivacyConfig
from agentcc.contracts.gateway_admin import ProviderConfig as GatewayProviderConfig
from agentcc.contracts.gateway_admin import RolloutConfig as GatewayRolloutConfig
from agentcc.contracts.gateway_admin import RoutingConfig as GatewayRoutingConfig
from agentcc.guardrail_collision_merge import merge_colliding_entries
from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_ALIASES,
    BUILTIN_CONFIG_NAMES,
    colliding_check_names,
    guardrail_check_config_error,
)
from agentcc.guardrail_settings import (
    DESTINATION_FINGERPRINT_KEY,
    ambiguous_check_names,
    destination_fingerprint_matches,
    normalize_saved_guardrail_settings,
    same_destination,
)
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import normalize_cache_config
from agentcc.services.credential_manager import (
    CREDENTIAL_FIELD_SPELLINGS,
    LEGACY_CREDENTIAL_NAMES,
    NON_SECRET_CREDENTIAL_SETTINGS,
    SECRET_FIELD_SPELLINGS,
    STORED_CREDENTIAL_FIELDS,
    secret_keys_in,
)
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.mcp_default_server import with_connector_policies
from agentcc.services.org_budget import marked_org_budget
from agentcc.services.provider_key_hint import KEY_HINT_FIELDS
from agentcc.services.request_tag_budgets import (
    refuses_request_tags,
    remember_older_gateway,
    with_request_tags,
    without_request_tags,
)
from agentcc.services.routing_policy_merge import apply_routing_policies
from tfc.temporal.drop_in import temporal_activity
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# What a save that is kept but does not reach every running gateway reports:
# the push failed, the organization's config could not be built or sent, or
# the bulk sync leaves the organization out (over its size limit, or over
# the response budget). Where only the push failed, running gateways keep
# the last config they loaded for the organization, provider keys included,
# until a sync sends them the new one. Where the config cannot be built or
# sent, the bulk sync names the organization unbuilt: running gateways that
# hold a config for it keep its other settings but drop its providers, so its
# requests get a retryable error. A push that reaches one replica serves the
# organization there only until that replica's next sync. Nothing here promises that a
# later sync fixes it: one does only once the organization's config can be
# built and sent again.
GATEWAY_SYNC_WARNING = (
    "Saved, but not every running gateway was updated. Until this "
    "organization's config reaches them, running gateways either keep the "
    "previous config, previous provider keys included, or, if they cannot "
    "load the saved config, stop using this organization's providers and "
    "answer its requests with a retryable error. If this keeps happening, "
    "the saved config may be one the gateway cannot load: make it smaller "
    "or correct it, then save again."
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

# What the configs in one bulk response may take together: the read limit
# less 1 MiB for the envelope, the org ids that key the configs and the
# unbuilt_org_ids list. An org the budget has no room for is named unbuilt.
BULK_RESULT_MAX_BYTES = GATEWAY_BULK_READ_LIMIT - (1 << 20)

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


def _registry_name(name: str) -> str:
    return _RULE_TO_REGISTRY.get(name, name)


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
    "tool-permissions": "tool_permission",
    "mcp-security": "mcp_security",
}

_PROVIDER_CREDENTIAL_ALIASES = LEGACY_CREDENTIAL_NAMES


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


_PROVIDER_INPUT_FIELDS = frozenset(_contract_input_fields(GatewayProviderConfig))
# The provider settings the contract reads (base_url, weight, api_path_prefix,
# ...), under every spelling: its input names less the credential ones.
_PROVIDER_SETTING_FIELDS = _PROVIDER_INPUT_FIELDS - frozenset(
    CREDENTIAL_FIELD_SPELLINGS
)
_ALERT_RULE_INPUT_FIELDS = frozenset(_contract_input_fields(GatewayAlertRuleConfig))
_ALERT_CHANNEL_INPUT_FIELDS = frozenset(
    _contract_input_fields(GatewayAlertChannelConfig)
)
_GUARDRAIL_CHECK_INPUT_FIELDS = frozenset(_contract_input_fields(GatewayGuardrailCheck))
_GUARDRAIL_CONFIG_INPUT_FIELDS = frozenset(
    _contract_input_fields(GatewayGuardrailConfig)
)

# Keys the Monitoring UI stores on alert rules/channels to drive its own
# rendering (severity chip, Active/Disabled status). The gateway has no
# equivalent, so they are projected out here — and not logged, because they are
# expected rather than a misconfiguration.
_UI_ONLY_ALERTING_KEYS = frozenset({"enabled", "severity", "severity_filter"})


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
    if isinstance(exc, GuardrailCheckCollision):
        # Check names are config identifiers, not values; bound what is logged.
        fields["colliding_checks"] = [
            [_shown_path(first), _shown_path(later)] for first, later in exc.pairs[:5]
        ]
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


def _inject_guardrail_credentials(checks, org_id, *, policies=None):
    """
    Decrypt and inject real credentials into guardrail checks, replacing
    "__encrypted__" sentinel values with actual secrets from the policy's
    encrypted_check_configs blob.

    Only the org's own policies are decrypted. A reference to another org's
    policy is treated like a deleted one, so its credentials never leave it.
    """
    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
    from integrations.services.credentials import CredentialManager

    ENCRYPTED_SENTINEL = "__encrypted__"

    # Collect unique policy IDs from merged checks metadata
    policy_ids = set()
    for check in checks if isinstance(checks, list) else checks.values():
        pid = check.get("_policy") if isinstance(check, dict) else None
        if pid:
            policy_ids.add(pid)

    if not policy_ids:
        # No linked policy: a placeholder has nothing to stand for.
        _drop_sentinels(checks, ENCRYPTED_SENTINEL)
        return

    # Bulk-load policies and decrypt their credential blobs
    if policies is None:
        policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
            id__in=policy_ids, organization_id=org_id, deleted=False
        ).only("id", "encrypted_check_configs", "checks")
    else:
        policies = (
            policy
            for policy in policies
            if str(policy.id) in policy_ids
            and str(policy.organization_id) == str(org_id)
            and not policy.deleted
        )
    decrypted_map = {}  # {policy_id: {check_name: {key: value}}}
    stored_map = {}  # {policy_id: {check_name: stored check config}}
    for policy in policies:
        # A name saved more than once is ambiguous and is never filled.
        repeated = ambiguous_check_names(policy.checks)
        stored_map[str(policy.id)] = {
            check.get("name"): check
            for check in (policy.checks or [])
            if isinstance(check, dict)
            and check.get("name")
            and check.get("name") not in repeated
        }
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

    def _strip_sentinels(mapping):
        stack = [mapping]
        while stack:
            current = stack.pop()
            for key, value in list(current.items()):
                if isinstance(value, dict):
                    stack.append(value)
                elif value == ENCRYPTED_SENTINEL:
                    del current[key]

    def _lookup_secret(secret_bucket, path):
        if not isinstance(secret_bucket, dict):
            return False, None
        if path in secret_bucket:
            return True, secret_bucket[path]
        current = secret_bucket
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return False, None
            current = current[part]
        return True, current

    def _restore_mapping(mapping, secret_bucket, destination_matches):
        dropped_any = False
        stack = [(mapping, "")]
        while stack:
            current, prefix = stack.pop()
            for key, value in list(current.items()):
                path = f"{prefix}.{key}" if prefix else key
                if isinstance(value, dict):
                    stack.append((value, path))
                elif value == ENCRYPTED_SENTINEL:
                    found, secret_val = _lookup_secret(secret_bucket, path)
                    if (
                        destination_matches
                        and path != DESTINATION_FINGERPRINT_KEY
                        and found
                    ):
                        current[key] = secret_val
                    else:
                        del current[key]
                        dropped_any = dropped_any or any(
                            k != DESTINATION_FINGERPRINT_KEY for k in secret_bucket
                        )
        return dropped_any

    # Inject real credentials into each check's config
    if isinstance(checks, list):
        items = [(check.get("name"), check) for check in checks]
    else:
        items = [(name, check) for name, check in checks.items()]
    for check_name, check in items:
        if not isinstance(check, dict):
            continue
        pid = check.get("_policy")
        cfg = check.get("config")
        if not pid or not check_name:
            if isinstance(cfg, dict):
                _strip_sentinels(cfg)
            for key, value in list(check.items()):
                if value == ENCRYPTED_SENTINEL:
                    del check[key]
            continue
        policy_secrets = decrypted_map.get(pid, {})
        check_secrets = policy_secrets.get(check_name, {})
        # A stored credential goes only to the destination it was saved for:
        # the check's destination fields must equal the policy's own stored
        # config for this check, or the sentinel is dropped unfilled.
        stored_check = stored_map.get(pid, {}).get(check_name)
        stored_cfg = (
            stored_check.get("config") if isinstance(stored_check, dict) else None
        )
        # The check's own destination fields count as well as its config's.
        destination_matches = (
            isinstance(stored_check, dict)
            and same_destination(check, stored_check)
            and (
                (not isinstance(cfg, dict) and not isinstance(stored_cfg, dict))
                or same_destination(
                    cfg if isinstance(cfg, dict) else {},
                    stored_cfg if isinstance(stored_cfg, dict) else {},
                )
            )
            and destination_fingerprint_matches(cfg, check_secrets)
        )
        dropped = False
        if isinstance(cfg, dict):
            dropped = _restore_mapping(cfg, check_secrets, destination_matches)
        # A credential one level up (``client_id`` beside ``config``).
        for key, value in list(check.items()):
            if value == ENCRYPTED_SENTINEL:
                if (
                    destination_matches
                    and key != DESTINATION_FINGERPRINT_KEY
                    and key in check_secrets
                ):
                    check[key] = check_secrets[key]
                else:
                    del check[key]
                    dropped = dropped or any(
                        k != DESTINATION_FINGERPRINT_KEY for k in check_secrets
                    )
        if dropped and not destination_matches:
            logger.warning(
                "guardrail_credential_destination_mismatch",
                policy_id=pid,
                check=check_name,
            )


def _drop_sentinels(checks, sentinel):
    entries = checks if isinstance(checks, list) else list((checks or {}).values())
    for check in entries:
        if not isinstance(check, dict):
            continue
        cfg = check.get("config")
        if isinstance(cfg, dict):
            for key, value in list(cfg.items()):
                if value == sentinel:
                    del cfg[key]
        for key, value in list(check.items()):
            if value == sentinel:
                del check[key]


class GuardrailCheckCollision(ValueError):
    """An org guardrails config names one check twice.

    ``pairs`` holds ``(first, later)`` names that resolve to the same gateway
    check. It is raised only when ``refuse_collisions`` is set, which is how a
    save, an activation or a policy sync (through ``validate_org_config``)
    refuses the config. Stored data that is pushed or served is built instead,
    with the colliding entries merged into one.
    """

    def __init__(self, pairs):
        self.pairs = tuple(pairs)
        super().__init__("org guardrails name one check twice")


def _refuse_colliding_checks(names, refuse):
    if refuse:
        pairs = colliding_check_names(names)
        if pairs:
            raise GuardrailCheckCollision(pairs)


# Check collision merging delegates to agentcc.guardrail_collision_merge.


def _collapse_colliding_checks(
    grouped, default_action, default_threshold, spellings=None
):
    """One wire entry per check; a check named more than once is merged field
    by field according to each field's stricter direction in the gateway. When
    any field without a defined stricter value or any identity field differs,
    the strongest-action entry's whole config is kept unchanged."""
    merged: dict[str, Any] = {}
    for name, entries in grouped.items():
        if len(entries) == 1:
            merged[name] = entries[0]
            continue
        merged_entry, unmerged_fields = merge_colliding_entries(
            name, entries, default_action, default_threshold
        )
        log_kwargs: dict[str, Any] = {
            "check": name,
            "spellings": sorted({str(s) for s in (spellings or {}).get(name, [])}),
            "entries": len(entries),
        }
        if unmerged_fields:
            log_kwargs["unmerged_fields"] = unmerged_fields
        logger.warning(
            "agentcc_org_guardrail_check_entries_merged",
            **log_kwargs,
        )
        merged[name] = merged_entry
    return merged


def _list_rule_config(rule: dict[str, Any]) -> dict[str, Any]:
    raw_cfg = rule.get("config")
    if raw_cfg is None:
        return {}
    if not isinstance(raw_cfg, dict):
        raise OrgConfigRejected(
            "The gateway cannot accept this config. "
            "Guardrail check config must be a JSON object."
        )
    return dict(raw_cfg)


def _transform_guardrails(
    guardrails_data, org_id=None, *, policies=None, refuse_collisions=False
):
    """
    Transform Django org-config guardrails (rules array) into gateway tenant
    format (checks object map with registry names).

    When the section that is pushed names one check twice (by catalog name and
    alias, or the same name twice) it raises GuardrailCheckCollision if
    ``refuse_collisions`` is set (a save). Otherwise (stored data being pushed
    or served) the colliding entries become one entry copied from one of them:
    enabled over disabled, then block over redact over warn over log, then
    the lowest confidence threshold, then the last stored. The rest of the
    config is built as usual.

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
    raw_checks = guardrails_data.get("checks")
    rules = guardrails_data.get("rules")

    # Checks as list (from guardrail_sync — merged policies).
    # When org-wide rules also exist in guardrails["rules"], combine them so
    # global policy checks never drop standalone org-wide rules.
    if isinstance(raw_checks, list) and raw_checks:
        combined_list = list(raw_checks)
        if isinstance(rules, list) and rules:
            policy_canonical = {
                _RULE_TO_REGISTRY.get(r.get("name", ""), r.get("name", ""))
                for r in raw_checks
                if isinstance(r, dict)
            }
            for rule in rules:
                if not isinstance(rule, dict):
                    continue
                reg = _RULE_TO_REGISTRY.get(rule.get("name", ""), rule.get("name", ""))
                if reg not in policy_canonical:
                    combined_list.append(rule)
        _refuse_colliding_checks(
            (rule.get("name") for rule in combined_list if isinstance(rule, dict)),
            refuse_collisions,
        )
        # Inject decrypted guardrail credentials (replaces __encrypted__ sentinels)
        _inject_guardrail_credentials(combined_list, org_id, policies=policies)

        list_groups: dict[str, list[dict[str, Any]]] = {}
        list_spellings: dict[str, list[str]] = {}
        for rule in combined_list:
            rule_name = rule.get("name", "")
            registry_name = _RULE_TO_REGISTRY.get(rule_name, rule_name)
            list_spellings.setdefault(registry_name, []).append(rule_name)
            cfg = _list_rule_config(rule)
            if rule_name in _RULE_PROVIDER_DEFAULTS and "provider" not in cfg:
                cfg["provider"] = _RULE_PROVIDER_DEFAULTS[rule_name]
            _normalize_eval_ids(cfg)
            list_groups.setdefault(registry_name, []).append(
                {
                    "enabled": rule.get("enabled", True),
                    "action": rule.get("action", "block"),
                    "confidence_threshold": rule.get("threshold", 0.8),
                    "config": cfg,
                }
            )
        checks = _collapse_colliding_checks(list_groups, "block", 0.8, list_spellings)
        if org_id:
            _inject_fi_credentials(checks, org_id)
        result = {
            "checks": checks,
            "fail_open": guardrails_data.get(
                "failOpen", guardrails_data.get("fail_open", False)
            ),
            "pipeline_mode": guardrails_data.get("pipeline_mode", "parallel"),
        }
        if guardrails_data.get("timeout_ms"):
            result["timeout_ms"] = guardrails_data["timeout_ms"]
        return result

    # Checks as dict (from frontend saves via OrgConfig)
    if isinstance(raw_checks, dict) and raw_checks:
        _refuse_colliding_checks(raw_checks, refuse_collisions)
        # Inject decrypted guardrail credentials (replaces __encrypted__ sentinels)
        _inject_guardrail_credentials(raw_checks, org_id, policies=policies)

        mapped_groups: dict[str, list[Any]] = {}
        mapped_spellings: dict[str, list[str]] = {}
        for name, cfg in raw_checks.items():
            registry_name = _registry_name(name)
            mapped_spellings.setdefault(registry_name, []).append(name)
            # Forward only contract-accepted fields (Settings > Org Config may
            # also store editor keys such as _originalName, mode, threshold,
            # stage/phase, or top-level provider alongside config).
            clean_cfg = cfg
            top_provider = None
            if isinstance(cfg, dict):
                clean_cfg = {
                    k: v for k, v in cfg.items() if k in _GUARDRAIL_CHECK_INPUT_FIELDS
                }
                if (
                    "threshold" in cfg
                    and "confidence_threshold" not in clean_cfg
                    and "confidenceThreshold" not in clean_cfg
                ):
                    clean_cfg["confidence_threshold"] = cfg["threshold"]
                top_provider = cfg.get("provider")
            inner = clean_cfg.get("config") if isinstance(clean_cfg, dict) else None
            if isinstance(clean_cfg, dict):
                if isinstance(top_provider, str) and top_provider.strip():
                    inner = dict(inner) if isinstance(inner, dict) else {}
                    clean_cfg["config"] = inner
                    inner.setdefault("provider", top_provider.strip())
                if name in _RULE_PROVIDER_DEFAULTS:
                    if not isinstance(inner, dict):
                        inner = {}
                        clean_cfg["config"] = inner
                    inner.setdefault("provider", _RULE_PROVIDER_DEFAULTS[name])
            _normalize_eval_ids(inner)
            mapped_groups.setdefault(registry_name, []).append(clean_cfg)
        # A map entry saved with no action runs as log on the gateway. A missing
        # threshold is omitted on the wire (a static gateway rule keeps its own
        # cutoff), so pass default_threshold=None to prefer an explicit cutoff.
        mapped = _collapse_colliding_checks(
            mapped_groups, "log", None, mapped_spellings
        )
        if org_id:
            _inject_fi_credentials(mapped, org_id)
        return {
            **{
                k: v
                for k, v in guardrails_data.items()
                if k in _GUARDRAIL_CONFIG_INPUT_FIELDS
            },
            "checks": mapped,
        }

    # A populated rules array takes precedence over an empty checks placeholder.
    # Even an empty rules array must be projected to the gateway's checks map.
    if not isinstance(rules, list):
        if raw_checks == []:
            guardrails_data["checks"] = {}
        if not raw_checks:
            # The policy sync used to store {"enabled": false, "checks": []}
            # when no org-wide policy was left. The gateway contract has no
            # guardrails.enabled, and with no checks it means nothing.
            guardrails_data.pop("enabled", None)
        return guardrails_data

    _refuse_colliding_checks(
        (rule.get("name") for rule in rules if isinstance(rule, dict)),
        refuse_collisions,
    )
    # Inject decrypted guardrail credentials before transformation
    _inject_guardrail_credentials(rules, org_id, policies=policies)

    grouped: dict[str, list[dict[str, Any]]] = {}
    rule_spellings: dict[str, list[str]] = {}
    for rule in rules:
        rule_name = rule.get("name", "")
        registry_name = _RULE_TO_REGISTRY.get(rule_name, rule_name)
        rule_spellings.setdefault(registry_name, []).append(rule_name)
        cfg = _list_rule_config(rule)
        if rule_name in _RULE_PROVIDER_DEFAULTS and "provider" not in cfg:
            cfg["provider"] = _RULE_PROVIDER_DEFAULTS[rule_name]
        _normalize_eval_ids(cfg)
        grouped.setdefault(registry_name, []).append(
            {
                "enabled": rule.get("enabled", True),
                "action": rule.get("action", "block"),
                "confidence_threshold": rule.get("threshold", 0.8),
                "config": cfg,
            }
        )
    checks = _collapse_colliding_checks(grouped, "block", 0.8, rule_spellings)

    # Auto-inject org's FI platform credentials for futureagi-eval
    if org_id:
        _inject_fi_credentials(checks, org_id)

    result = {
        "checks": checks,
        "fail_open": guardrails_data.get(
            "failOpen", guardrails_data.get("fail_open", False)
        ),
        "pipeline_mode": guardrails_data.get("pipeline_mode", "parallel"),
    }
    if guardrails_data.get("timeout_ms"):
        result["timeout_ms"] = guardrails_data["timeout_ms"]
    return result


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _normalize_url(url):
    """Strip trailing slash and lowercase scheme+host for comparison."""
    if not url or not isinstance(url, str):
        return ""
    return url.strip().rstrip("/").lower()


def _urls_match_local(url_a, url_b) -> bool:
    """Return True when two URLs match, treating loopback host aliases as equal.

    Self-hosted stacks frequently run Django with BASE_URL=http://localhost:8000
    and the Go gateway with FI_BASE_URL=http://127.0.0.1:8000. Treating
    localhost / 127.0.0.1 / ::1 with matching scheme, port, and path as the
    same local platform origin prevents false mismatches (OME-1802).
    """
    norm_a = _normalize_url(url_a)
    norm_b = _normalize_url(url_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    try:
        from urllib.parse import urlsplit

        pa = urlsplit(norm_a)
        pb = urlsplit(norm_b)
        if pa.scheme != pb.scheme or pa.path.rstrip("/") != pb.path.rstrip("/"):
            return False
        default_port = 443 if pa.scheme == "https" else 80
        port_a = pa.port or default_port
        port_b = pb.port or default_port
        if port_a != port_b:
            return False
        host_a = (pa.hostname or "").lower()
        host_b = (pb.hostname or "").lower()
        return host_a in _LOOPBACK_HOSTS and host_b in _LOOPBACK_HOSTS
    except ValueError:
        return False


def _platform_eval_base_url() -> str:
    """Return the operator-preferred eval base URL for local Future AGI checks."""
    import os

    env_base = (os.environ.get("FI_BASE_URL") or "").strip()
    if env_base:
        return env_base
    return str(getattr(django_settings, "BASE_URL", "") or "").strip()


_FI_EVAL_PROVIDERS = (None, "", "futureagi")


def _inject_fi_credentials(checks, org_id):
    """
    Inject the org's FI platform credentials into futureagi-eval config.

    Only a Future AGI check receives them: the config's provider must be
    absent, empty, or exactly "futureagi" (the value the rule-provider default
    gives this rule, and the only one the gateway builds the Future AGI check
    for). A check stored under this name with any other provider is left
    exactly as it is: no base_url or call_type default and no keys, since the
    gateway hands that config to the other provider.

    Behavior for a Future AGI check:
    - base_url missing → fill with django_settings.BASE_URL, force-inject the
      org's OrgApiKey for api_key/secret_key. This is the common case: the
      guardrail is calling its own platform, and the user shouldn't have to
      know their own platform's API key.
    - base_url present and matches this platform's BASE_URL → same as above,
      force-inject (heals user-typed wrong keys for the local platform).
    - base_url points elsewhere → respect whatever api_key/secret_key the
      user provided. Settings saves allow https://api.futureagi.com there,
      as on a self-hosted install that calls Future AGI's API, or another
      https path or port on BASE_URL's host (services/outbound_settings.py);
      local keys would 401 against Future AGI's API, so auto-injecting would
      break that case. Older saved versions may name another host.
    """
    fi_check = checks.get("futureagi-eval")
    if fi_check is None:
        return

    if not fi_check.get("enabled", False):
        return

    cfg = fi_check.get("config") or {}

    provider = cfg.get("provider")
    if provider not in _FI_EVAL_PROVIDERS:
        shown = provider[:64] if isinstance(provider, str) else type(provider).__name__
        logger.info(
            "fi_credentials_skipped_other_provider",
            org_id=str(org_id),
            provider=shown,
        )
        return

    cfg.setdefault("call_type", "protect")
    platform_base = _platform_eval_base_url()
    if not str(cfg.get("base_url") or "").strip() and platform_base:
        cfg["base_url"] = platform_base
    fi_check["config"] = cfg

    targets_local_platform = _urls_match_local(
        cfg.get("base_url"), django_settings.BASE_URL
    ) or _urls_match_local(cfg.get("base_url"), platform_base)
    if targets_local_platform and platform_base:
        # Align loopback aliases (e.g. localhost vs 127.0.0.1) to the operator's
        # FI_BASE_URL so gateway service-auth origin checks always match.
        cfg["base_url"] = platform_base
    if not targets_local_platform:
        logger.info(
            "fi_credentials_skipped_cross_env",
            org_id=str(org_id),
            base_url=cfg.get("base_url"),
        )
        return

    try:
        from accounts.models.user import OrgApiKey

        org_key = OrgApiKey.no_workspace_objects.filter(
            organization_id=org_id,
            type="system",
            enabled=True,
            deleted=False,
        ).first()
        if org_key and org_key.secret_key:
            cfg["api_key"] = org_key.api_key
            cfg["secret_key"] = org_key.secret_key
            logger.info(
                "fi_credentials_injected",
                org_id=str(org_id),
            )
        elif org_key:
            logger.warning(
                "fi_credentials_unreadable",
                org_id=str(org_id),
            )
        else:
            logger.warning(
                "fi_credentials_not_found",
                org_id=str(org_id),
            )
    except (ImportError, DatabaseError) as e:
        # The model import and the key lookup are all that can fail here.
        logger.warning(
            "fi_credentials_inject_failed",
            org_id=str(org_id),
            **error_log_fields(e),
        )


def _normalize_provider_credentials(provider_name, decrypted):
    """``(credentials, unsupported)`` for the row's encrypted credentials.

    ``credentials`` holds the credential fields under the contract's canonical
    snake_case names, normalizing legacy AWS aliases and camelCase contract
    spellings (``CREDENTIAL_FIELD_SPELLINGS``) with canonical names taking
    precedence when both are present. A row saved before names were checked can
    hold provider settings there (base_url, models, timeout, api_path_prefix,
    ...) or a non-secret setting such as the Google project and location: each
    is left out, with a log line that names the provider and the field names,
    never their values, and the push takes it from the row's own column or
    extra_config instead, so the provider is still sent and its own settings,
    its path prefix rules included, apply. ``unsupported`` lists, sorted, every
    other name holding a value that the gateway has no credential field for
    (such as api_secret). Such a name may hold the row's only key, so the push
    leaves the row out (``_assemble_providers``); ``provider_row_error``
    rejects it on new or credential-updating writes while allowing metadata-only
    updates on legacy rows when ``allow_legacy_unsupported=True``. Nothing is
    raised here.
    """
    normalized = {}
    aliased: dict[str, Any] = {}
    ignored = []
    unsupported = []
    for key, value in decrypted.items():
        if key in STORED_CREDENTIAL_FIELDS:
            if value not in (None, ""):
                canonical = _PROVIDER_CREDENTIAL_ALIASES.get(key, key)
                if key == canonical:
                    normalized[canonical] = value
                else:
                    aliased.setdefault(canonical, value)
        elif key in CREDENTIAL_FIELD_SPELLINGS:
            if value not in (None, ""):
                aliased.setdefault(CREDENTIAL_FIELD_SPELLINGS[key], value)
        elif (
            key in _PROVIDER_SETTING_FIELDS
            or key in NON_SECRET_CREDENTIAL_SETTINGS
            or value in (None, "")
        ):
            ignored.append(str(key))
        else:
            unsupported.append(str(key))
    for canonical, value in aliased.items():
        normalized.setdefault(canonical, value)

    if ignored:
        logger.warning(
            "provider_credential_fields_ignored",
            provider=provider_name,
            fields=sorted(ignored),
        )
    return normalized, sorted(unsupported)


# The provider model listing Model Hub stores in extra_config
# (model_hub.services.gateway_provider_keys.DISCOVERY_EXTRA_CONFIG_KEYS).
_MODEL_DISCOVERY_EXTRA_CONFIG_KEYS = frozenset(
    {"discovered_models", "models_catalog_authoritative"}
)


def _normalize_provider_extra_config(provider_name, extra_config):
    if not isinstance(extra_config, dict):
        return {}

    normalized = {}
    ignored = []
    for key, value in extra_config.items():
        if key in SECRET_FIELD_SPELLINGS:
            # Only ever a fallback for the encrypted credentials; see
            # _extra_config_secret_fallback.
            continue
        if key in _MODEL_DISCOVERY_EXTRA_CONFIG_KEYS or key in KEY_HINT_FIELDS:
            # Model Hub's stored model listing or server key hint, never a gateway setting.
            continue
        if key in _PROVIDER_INPUT_FIELDS:
            normalized[key] = value
        elif value not in (None, "", [], {}):
            ignored.append(key)

    if ignored:
        logger.warning(
            "provider_extra_config_ignored",
            provider=provider_name,
            keys=sorted(ignored),
        )
    return normalized


def _extra_config_secret_fallback(provider_name, extra_config, credentials):
    """Secrets a row kept in plain-text extra_config, for fields it lacks.

    Rows saved before secrets were refused there may hold their only key in
    extra_config, under any spelling the contract reads. Each such field is
    used only when ``credentials`` (the encrypted ones, normalized) has none,
    taking the first spelling present in the contract's order. Such a row
    still counts as holding a key, so it cannot be moved without a new one.
    """
    fallback = _extra_config_secrets_for(extra_config, credentials)
    if fallback:
        logger.warning(
            "provider_extra_config_secret_fallback",
            provider=provider_name,
            fields=sorted(fallback),
        )
    return fallback


def _extra_config_secrets_for(extra_config, held):
    """For each contract secret field not in ``held``, extra_config's value."""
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
    """The secrets a config push takes from a row's extra_config, by field.

    ``decrypted`` is the row's decrypted credentials as stored. A field counts
    as held, as in the push, when any of its names holds a value other than
    ``None`` or ``""``. Names outside the credential fields are ignored here,
    as the push never sends them.
    """
    held = {
        _PROVIDER_CREDENTIAL_ALIASES.get(key, CREDENTIAL_FIELD_SPELLINGS.get(key, key))
        for key, value in (decrypted or {}).items()
        if (key in STORED_CREDENTIAL_FIELDS or key in CREDENTIAL_FIELD_SPELLINGS)
        and value not in (None, "")
    }
    return _extra_config_secrets_for(extra_config, held)


def kept_extra_config_secrets(extra_config, decrypted):
    """What a save that keeps the destination and sends no key keeps of the
    secrets an older save left in a row's ``extra_config``.

    Returns ``(migrated, kept)``. ``migrated`` is each secret the push takes
    from there, by credential field, for a field ``decrypted`` (the row's
    decrypted credentials) lacks: it moves into the encrypted credentials and
    pushes as before. ``kept`` is every other top-level entry holding a
    secret-named value, which the push never sends: it stays as it was. The
    secret spellings the push reads are in neither, so they leave
    extra_config.
    """
    if not isinstance(extra_config, dict):
        return {}, {}
    migrated = extra_config_secret_fallback(extra_config, decrypted)
    kept = {
        key: value
        for key, value in extra_config.items()
        if key not in SECRET_FIELD_SPELLINGS and secret_keys_in({key: value})
    }
    return migrated, kept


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


def _provider_entry(provider_name, raw):
    """``raw`` as the contract dumps it, or ``ProviderConfigRefused``.

    A number that is not finite (a weight saved as "NaN" or 1e999 before such
    values were refused) cannot be rendered as JSON, and would fail the
    gateway's bulk sync. It is left out, so the gateway's default applies.

    A setting without a value is left out too. That matters for one that is new in the
    contract: a gateway of the release before refuses the push of an organization that
    names a setting it does not know, and keeps what it had until it next fetches the
    settings itself. So a new setting may be sent for those who use it, never for all.
    """
    try:
        entry = GatewayProviderConfig.model_validate(raw).model_dump(
            by_alias=True, exclude_none=True
        )
    except ValidationError as e:
        fields = {str(error["loc"][0]) for error in e.errors() if error["loc"]}
        raise ProviderConfigRefused(provider_name, fields) from None
    # A row saved before such values were refused (text that is not valid
    # UTF-8, a number the gateway cannot decode) is left out on its own, so
    # it cannot stop the push of the organization's other providers.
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


def _provider_raw(cred, decrypted):
    """``(raw, unsupported)``: the provider config the push assembles for
    ``cred``, before the contract reads it, and the credential names it has
    no field for (``_normalize_provider_credentials``). ``decrypted`` is the
    row's decrypted credentials."""
    saved, unsupported = _normalize_provider_credentials(cred.provider_name, decrypted)
    raw = {
        **_normalize_provider_extra_config(cred.provider_name, cred.extra_config),
        **_extra_config_secret_fallback(cred.provider_name, cred.extra_config, saved),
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

PROVIDER_UNSUPPORTED_CREDENTIAL_ERROR = (
    "The gateway cannot accept this provider, so it would be left out of "
    "every config sent to the gateway: unsupported credential field(s): "
    "{fields}."
)


def provider_row_error(cred, *, allow_legacy_unsupported: bool = False):
    """A validation error for a row the push would leave out, or None.

    The row is assembled and checked as the push does it. Only an active,
    undeleted row is checked, so a row saved before these checks can still be
    turned off or removed. One whose credentials cannot be decrypted is not
    checked here: the push skips it, and a new key replaces it. Unsupported
    credential field names are rejected by default so saves cannot land in an
    unsynced ``pushed=False`` state; metadata-only updates on pre-existing
    legacy rows pass ``allow_legacy_unsupported=True`` so non-credential
    settings can still be edited.
    """
    from integrations.services.credentials import CredentialManager

    if not cred.is_active or cred.deleted:
        return None
    provider_name = getattr(cred, "provider_name", None)
    if isinstance(provider_name, str):
        found_name = _undecodable_paths({"provider_name": provider_name})
        if found_name["unencodable"]:
            return PROVIDER_LEFT_OUT_ERROR.format(fields="provider_name")
    try:
        # Typed as stored: the blob is JSON, which need not be an object.
        decrypted: object = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
    except (TypeError, ValueError):
        # What decrypt raises for a missing or wrong key, a token it cannot
        # read, or text that is not JSON (ValueError covers InvalidToken as
        # decrypt raises it, binascii and JSON decode errors).
        return None
    if not isinstance(decrypted, dict):
        return None
    raw, unsupported = _provider_raw(cred, decrypted)
    if unsupported and not allow_legacy_unsupported:
        shown = ", ".join(_shown_path(field) for field in unsupported)
        return PROVIDER_UNSUPPORTED_CREDENTIAL_ERROR.format(fields=shown)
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


class ProviderLeftOut(ValueError):
    def __init__(self, event, reason, **log_fields):
        self.event = event
        self.log_fields = log_fields
        super().__init__(reason)


def _pushed_provider_entry(cred):
    from integrations.services.credentials import CredentialManager

    try:
        decrypted: object = CredentialManager.decrypt(bytes(cred.encrypted_credentials))
    except Exception:
        decrypted = None
    if not isinstance(decrypted, dict):
        raise ProviderLeftOut(
            "provider_credential_decrypt_failed",
            "the stored credential cannot be read",
        )

    raw, unsupported = _provider_raw(cred, decrypted)
    if unsupported:
        raise ProviderLeftOut(
            "provider_credential_fields_unsupported",
            f"unsupported credential field: {', '.join(unsupported)}",
            fields=unsupported,
        )
    try:
        return _provider_entry(cred.provider_name, raw)
    except ProviderConfigRefused as e:
        raise ProviderLeftOut(
            "provider_config_refused",
            "the gateway cannot accept the value of: "
            f"{', '.join(e.fields) or 'its config'}",
            fields=list(e.fields),
        ) from None


def provider_left_out_reason(cred):
    try:
        _pushed_provider_entry(cred)
    except ProviderLeftOut as e:
        return f"not pushed: {e}"
    return None


def _assemble_providers(org_id):
    """Build providers dict from AgentccProviderCredential rows for an org."""
    from agentcc.models.provider_credential import AgentccProviderCredential

    credentials = AgentccProviderCredential.no_workspace_objects.filter(
        organization_id=org_id,
        is_active=True,
        deleted=False,
    )
    providers = {}
    for cred in credentials:
        try:
            providers[cred.provider_name] = _pushed_provider_entry(cred)
        except ProviderLeftOut as e:
            logger.warning(
                e.event,
                org_id=str(org_id),
                provider=cred.provider_name,
                **e.log_fields,
            )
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


def _project_alerting_entries(entries, allowed_fields, kind):
    """
    Drop disabled entries and any key the gateway's alerting contract forbids.

    The gateway evaluates every rule it is given — it has no per-rule enable
    switch — so a rule stored with `enabled: false` is omitted rather than
    forwarded with the flag stripped.
    """
    projected = []
    unknown = set()
    for entry in entries:
        if entry.get("enabled") is False:
            continue
        projected.append({k: v for k, v in entry.items() if k in allowed_fields})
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


def _transform_budget_levels(levels):
    if not isinstance(levels, dict):
        return levels

    return {
        name: (
            _normalize_budget_action(entry, "hard")
            if isinstance(entry, dict)
            else entry
        )
        for name, entry in levels.items()
    }


_THROTTLE_RPM_KEYS = ("throttle_rpm", "throttleRpm", "throttleRPM")
_WARN_THRESHOLD_KEYS = ("warn_threshold", "warnThreshold")
_BUDGET_LEVEL_GROUPS = ("teams", "users", "keys", "tags")
# The largest rate sent: past it the gateway could not read the config at all.
_MAX_THROTTLE_RPM = 2**31 - 1
# The gateway's own default (tenant DefaultBudgetWarnThreshold).
_DEFAULT_WARN_THRESHOLD = 0.8


def _is_fraction(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 < value <= 1
    )


def _throttle_rpm(entry):
    """The entry's throttle rate, or None when it has none the gateway takes.

    An unusable stored rate is left out, never sent: the contract would refuse
    the whole config, and with it every organization in a bulk sync.
    """
    for key in _THROTTLE_RPM_KEYS:
        value = entry.get(key)
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
            return min(value, _MAX_THROTTLE_RPM)
    return None


def _budget_alert_fraction(entry):
    """Set Budget's alert threshold, a percentage, as the gateway's fraction."""
    percent = entry.get("alert_threshold", entry.get("alertThreshold"))
    if not isinstance(percent, (int, float)) or isinstance(percent, bool):
        return None
    return percent / 100 if 0 < percent <= 100 else None


def _apply_org_budget_action(result, entry):
    """Set the organization budget's action from ``entry``, with the throttle
    rate that belongs to it. False when the entry names no action."""
    action = _extract_budget_action(entry)
    if not action:
        return False
    result["action"] = action
    result["hard_limit"] = action == "block"
    rpm = _throttle_rpm(entry) if action == "throttle" else None
    if rpm is not None:
        for key in _THROTTLE_RPM_KEYS:
            result.pop(key, None)
        result["throttle_rpm"] = rpm
    return True


def _marked_org_period(budgets, level, entry):
    """The period that the marked budget counts over: its own, else the one that
    counted before it was saved. As for a Hard limit that stands alone, the
    organization's ``org_period`` comes before a Hard limit's own."""
    organization, hard, other = (
        value.get("period") if isinstance(value, dict) else None
        for value in (
            budgets.get("organization") or budgets.get("org"),
            budgets.get("hard_limit") if level != "hard_limit" else None,
            budgets.get("org_limit") if level != "org_limit" else None,
        )
    )
    flat = budgets.get("org_period") or budgets.get("orgPeriod")
    own = entry.get("period")
    if level == "hard_limit" and own:
        return flat or own
    return own or other or flat or hard or organization


def _carried_org_action(budgets):
    """The action, with its throttle rate, that an ``org_limit`` without one had
    from the budgets beside it. Without it a Hard limit would stop to block."""
    organization = budgets.get("organization") or budgets.get("org")
    beside = [
        entry
        for entry in (organization, budgets.get("hard_limit"))
        if isinstance(entry, dict)
    ]
    for entry in beside:
        if action := _extract_budget_action(entry):
            rpm = _throttle_rpm(entry) if action == "throttle" else None
            return {"action": action, **({"throttle_rpm": rpm} if rpm else {})}
    if _extract_budget_action(budgets):
        return {}
    # Only flags are left, the Hard limit's first; without one it blocks. A flat
    # hard_limit stays in the section and counts by itself.
    hard = budgets.get("hard_limit")
    if isinstance(hard, dict):
        return {"action": "block" if hard.get("hard", True) else "warn"}
    if beside and "hard" in organization and hard is None:
        return {"action": "block" if organization["hard"] else "warn"}
    return {}


def _with_only_org_budget(budgets, level, entry):
    """``budgets`` with ``entry`` as the one organization budget."""
    if period := _marked_org_period(budgets, level, entry):
        entry = {**entry, "period": period}
    if (
        level == "org_limit"
        and not _extract_budget_action(entry)
        and "hard" not in entry
    ):
        entry = {**entry, **_carried_org_action(budgets)}
    result = {
        key: value
        for key, value in budgets.items()
        if key not in ("organization", "org", "orgLimit")
    }
    if isinstance(result.get("hard_limit"), dict):
        del result["hard_limit"]
    if (
        level == "hard_limit"
        and not _extract_budget_action(entry)
        and "hard" not in entry
    ):
        entry = {**entry, "action": "block"}
    result["org_limit"] = entry
    return result


def _apply_org_budget_alert(result, fraction):
    """Warn at ``fraction`` of the organization budget, and nowhere else.

    The gateway's one warn_threshold is also the default of every team, user,
    key and tag budget, so those without their own keep the one they had.
    """
    default = _DEFAULT_WARN_THRESHOLD
    for key in _WARN_THRESHOLD_KEYS:
        stored = result.pop(key, None)
        if default == _DEFAULT_WARN_THRESHOLD and _is_fraction(stored):
            default = stored
    result["warn_threshold"] = fraction
    if fraction == default:
        return
    for group in _BUDGET_LEVEL_GROUPS:
        levels = result.get(group)
        if not isinstance(levels, dict):
            continue
        result[group] = {
            name: (
                {**entry, "alert_thresholds": [default]}
                if isinstance(entry, dict)
                and not (entry.get("alert_thresholds") or entry.get("alertThresholds"))
                else entry
            )
            for name, entry in levels.items()
        }


def _transform_budgets(budgets):
    """Normalize control-plane budget action modes into gateway hard flags."""
    if not budgets or not isinstance(budgets, dict):
        return budgets

    result = {**budgets}
    if marked := marked_org_budget(result):
        result = _with_only_org_budget(result, *marked)
    alert_fraction = None

    flat_org_budget = result.get("org_limit")
    if isinstance(flat_org_budget, dict):
        alert_fraction = _budget_alert_fraction(flat_org_budget)
        if flat_org_budget.get("limit") is not None:
            result["org_limit"] = flat_org_budget["limit"]
        if flat_org_budget.get("period"):
            result["org_period"] = flat_org_budget["period"]

        if (
            not _apply_org_budget_action(result, flat_org_budget)
            and "hard" in flat_org_budget
            and "hard_limit" not in result
        ):
            result["hard_limit"] = bool(flat_org_budget["hard"])

    flat_hard_budget = result.get("hard_limit")
    if isinstance(flat_hard_budget, dict):
        if "org_limit" not in result and flat_hard_budget.get("limit") is not None:
            result["org_limit"] = flat_hard_budget["limit"]
            alert_fraction = _budget_alert_fraction(flat_hard_budget)
        if "org_period" not in result and flat_hard_budget.get("period"):
            result["org_period"] = flat_hard_budget["period"]

        if (
            not _apply_org_budget_action(result, flat_hard_budget)
            and "hard" in flat_hard_budget
        ):
            result["hard_limit"] = bool(flat_hard_budget["hard"])

    for org_key in ("organization", "org"):
        org_budget = result.get(org_key)
        if not isinstance(org_budget, dict):
            continue

        if "org_limit" not in result and org_budget.get("limit") is not None:
            result["org_limit"] = org_budget["limit"]
        if "org_period" not in result and org_budget.get("period"):
            result["org_period"] = org_budget["period"]

        if (
            not _apply_org_budget_action(result, org_budget)
            and "hard" in org_budget
            and "hard_limit" not in result
        ):
            result["hard_limit"] = bool(org_budget["hard"])
        break

    top_level = _normalize_budget_action(result, "hard_limit")
    if isinstance(top_level, dict):
        result = top_level
    if alert_fraction is not None:
        _apply_org_budget_alert(result, alert_fraction)

    for level_key in _BUDGET_LEVEL_GROUPS:
        result[level_key] = _transform_budget_levels(result.get(level_key))

    return result


def _load_guardrail_policies(org_id):
    """One policy lookup shared by org credentials and key-scoped checks."""
    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

    try:
        org_id = str(uuid.UUID(str(org_id)))
    except ValueError:
        return []
    return list(
        AgentccGuardrailPolicy.no_workspace_objects.filter(
            organization_id=org_id, deleted=False
        )
    )


def _load_routing_policies(org_id):
    """Active routing policies, laid over the saved routing when pushing."""
    from agentcc.models.routing_policy import AgentccRoutingPolicy

    try:
        org_id = str(uuid.UUID(str(org_id)))
    except ValueError:
        return []
    return list(
        AgentccRoutingPolicy.no_workspace_objects.filter(
            organization_id=org_id, is_active=True, deleted=False
        )
    )


def _build_key_policies(org_id, policies):
    """Build live key-scoped policies; disabled checks remain disabled in the payload."""
    from agentcc.models import AgentccAPIKey

    policies = sorted(
        (p for p in policies if p.is_active and p.scope == "key" and p.runs_on_gateway),
        key=lambda p: (p.priority, p.name),
    )
    if not policies:
        return []
    # Only the two columns used: every save reads all active keys of the org.
    keys = {
        str(key_id): gateway_key_id
        for key_id, gateway_key_id in AgentccAPIKey.no_workspace_objects.filter(
            organization_id=org_id, deleted=False, status=AgentccAPIKey.ACTIVE
        ).values_list("id", "gateway_key_id")
        if gateway_key_id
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
        # Malformed legacy checks must remain selected and unavailable, not
        # disappear and silently remove protection. Conversion handles bad
        # checks individually; the fallback protects the outer policy envelope.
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


def _failed_key_check():
    # Only used when an envelope has no usable check identity. The fixed code,
    # not any raw config/error text, crosses the selected-only wire boundary.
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
    """Check JSON shape and Go's interface{} float64 range without coercion.

    Shared, acyclic containers are allowed; only ancestors count as cycles.
    Depth alone is not invalid: the full outbound serializers decide whether
    a value can be transported, after iterative copying and credential injection.
    """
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
    """Own an already shape-checked JSON object without recursive deepcopy.

    Memoization preserves shared acyclic containers, but never aliases saved
    data or decrypted credential containers into the outgoing projection.
    """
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
    """Own JSON config and preserve intent; full-payload transport is checked later."""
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
    """No arbitrary winner/config merge: represent the identity as unavailable.

    Only enabled entries contribute intent. Block wins over Warn over Log, while
    an entirely disabled group remains disabled. Policy mode/fail_open continue
    to govern the marker at the existing gateway unavailable-check boundary.
    """
    enabled = [check for check in checks if check["enabled"]]
    actions = {check["action"] for check in enabled}
    marker = _failed_key_check()
    marker["enabled"] = bool(enabled)
    marker["action"] = (
        "block" if "block" in actions else "warn" if "warn" in actions else "log"
    )
    return marker


def _build_key_policy(org_id, policy, gateway_ids):
    # Copy each JSON config iteratively, then inject credentials into owned
    # projections. One cyclic or deep check must not prevent copying siblings.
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
    _inject_guardrail_credentials(named, org_id, policies=[policy])
    grouped: dict[str, list[dict[str, Any]]] = {}
    for projected in named:
        name = projected.pop("name")
        projected.pop("_policy")
        registry_name = _RULE_TO_REGISTRY.get(name, name)
        cfg = projected["config"]
        # Decrypted credential values also cross the same JSON boundary.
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
    # An unnameable check cannot overwrite a valid sibling (including a custom
    # check whose name happens to resemble our placeholder).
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
        # Pydantic error strings can include raw parameters or credentials.
        raise ValueError("invalid selected policy envelope") from None
    return entry


@functools.lru_cache(maxsize=1)
def _preflight_client():
    """One shared client, used only for build_request: it never sends, so its
    connection pool is never touched and sharing it across threads is safe.
    Reusing it avoids loading the SSL context for every serialized payload."""
    return httpx.Client()


def _serialize_org_payload(org_id, payload):
    """Exercise the actual outbound encoders without sending or retaining bytes.

    GatewayClient validates/dumps again before HTTPX encodes JSON. Startup sync
    instead renders the org-id map inside GeneralMethods' response envelope.
    Checking cfg alone misses both the model traversal and those outer levels.
    model_dump_json is deliberately not used: neither outbound path uses it.
    """
    body = GatewayOrgConfig.model_validate(payload).model_dump(
        by_alias=True, exclude_none=True
    )
    client_body = GatewayOrgConfig.model_validate(body).model_dump(
        by_alias=True, exclude_none=True
    )
    # Use the client's request construction, not a shallower Request-only probe.
    # The request is built and discarded; it is never sent.
    _preflight_client().build_request(
        "PUT", "http://gateway.invalid/", json=client_body
    )
    bulk = GeneralMethods().success_response({str(org_id): body}).data
    bulk["unbuilt_org_ids"] = []
    JSONRenderer().render(bulk)
    return body


def _transport_key_configs(org_id, payload, key_policies):
    """Isolate only selected configs that fail in their full outbound context.

    The normal path probes each outbound encoder once. On failure, establish that
    payload works without selected configs, then restore each owned config at
    its original position. Unrelated org/envelope errors still propagate; they
    must not turn every valid selected sibling into an unavailable check.
    """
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


_VALID_LOG_STORAGE_MODES = frozenset({"off", "raw_050", "observe_100"})
_ENTITLEMENT_LOG_STORAGE_FEATURES = (
    "gateway_log_storage_mode",
    "gateway_logs_storage_mode",
    "gateway_log_storage_enabled",
)


def _normalize_config_log_storage_mode(raw_mode: Any) -> str:
    normalized = str(raw_mode).strip().lower()
    if normalized == "zdr":
        return "off"
    if normalized in _VALID_LOG_STORAGE_MODES:
        return normalized
    return "off"


def resolve_org_log_storage_mode(org_id, privacy=None) -> str:
    """Resolve the org's gateway_log_storage_mode for config push / ZDR checks.

    Checks ``OrganizationRetentionPolicy`` (when installed), then
    ``PlanEntitlement`` per-org overrides, then ``privacy['gateway_log_storage_mode']``
    (reading the active ``AgentccOrgConfig.privacy`` when ``privacy`` is None),
    then the ingestion default (``log_ingestion._default_log_storage_mode``).
    Fails closed to ``"off"`` on unknown values or lookup error.
    """
    try:
        retention_policy_cls: Any = None
        try:
            from ee.usage.models.retention_policy import OrganizationRetentionPolicy

            retention_policy_cls = OrganizationRetentionPolicy
        except ImportError:
            retention_policy_cls = None

        if retention_policy_cls is not None:
            mode = (
                retention_policy_cls.objects.filter(
                    organization_id=org_id,
                    data_type="gateway_logs",
                    deleted=False,
                )
                .values_list("gateway_log_storage_mode", flat=True)
                .first()
            )
            if mode is not None:
                return _normalize_config_log_storage_mode(mode)

        entitlement_model: Any = None
        try:
            from ee.usage.models.usage import PlanEntitlement

            entitlement_model = PlanEntitlement
        except ImportError:
            pass

        if entitlement_model is not None:
            ent = (
                entitlement_model.objects.filter(
                    organization_id=org_id,
                    feature="gateway_log_storage_mode",
                    deleted=False,
                )
                .only("value_int", "value_bool")
                .first()
            )
            if ent is None:
                ent = (
                    entitlement_model.objects.filter(
                        organization_id=org_id,
                        feature__in=_ENTITLEMENT_LOG_STORAGE_FEATURES,
                        deleted=False,
                    )
                    .only("value_int", "value_bool")
                    .first()
                )
            if ent is not None:
                if ent.value_bool is False or ent.value_int == 0:
                    return "off"
                if ent.value_int == 2:
                    return "observe_100"
                if ent.value_int == 1 or (
                    ent.value_int is None and ent.value_bool is True
                ):
                    return "raw_050"
                return "off"

        effective_privacy = privacy
        if effective_privacy is None:
            effective_privacy = (
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization_id=org_id,
                    is_active=True,
                    deleted=False,
                )
                .values_list("privacy", flat=True)
                .first()
            )
        if isinstance(effective_privacy, dict):
            raw_mode = effective_privacy.get(
                "gateway_log_storage_mode"
            ) or effective_privacy.get("gatewayLogStorageMode")
            if raw_mode is not None:
                return _normalize_config_log_storage_mode(raw_mode)

        # No explicit choice: the same default ingestion applies ("off" on Cloud,
        # unless the organization is from before stored logs had a price).
        from agentcc.services.log_ingestion import _default_log_storage_mode

        return _default_log_storage_mode(org_id)
    except Exception:  # noqa: BLE001 - fail closed to off so ZDR is never bypassed
        logger.exception(
            "gateway_log_storage_mode_config_push_lookup_failed",
            org_id=str(org_id),
        )
        return "off"


def _privacy_payload(org_id, privacy):
    """Return org privacy config, augmenting gateway_log_storage_mode when
    supported by the gateway contract."""
    has_mode_field = "gateway_log_storage_mode" in GatewayPrivacyConfig.model_fields
    if not has_mode_field:
        if not isinstance(privacy, dict):
            return privacy
        if (
            "gateway_log_storage_mode" not in privacy
            and "gatewayLogStorageMode" not in privacy
        ):
            return privacy
        cleaned = {
            k: v
            for k, v in privacy.items()
            if k not in ("gateway_log_storage_mode", "gatewayLogStorageMode")
        }
        return cleaned or None
    result = dict(privacy) if isinstance(privacy, dict) else {}
    result["gateway_log_storage_mode"] = resolve_org_log_storage_mode(org_id, privacy)
    return result


def _load_metadata_properties(org_id):
    from agentcc.models.custom_property import AgentccCustomPropertySchema

    try:
        org_id = str(uuid.UUID(str(org_id)))
    except ValueError:
        return []
    return list(
        AgentccCustomPropertySchema.no_workspace_objects.filter(
            organization_id=org_id, deleted=False, project__isnull=True
        ).values("name", "property_type", "required", "allowed_values")
    )


def _has_mcp_credential_references(mcp: dict[str, Any]) -> bool:
    servers = mcp.get("servers")
    if isinstance(servers, dict) and any(
        isinstance(server, dict) and isinstance(server.get("credential"), dict)
        for server in servers.values()
    ):
        return True
    for key in ("managed_tools", "managedTools"):
        section = mcp.get(key)
        if isinstance(section, dict):
            creds = section.get("credentials")
            if isinstance(creds, dict) and any(
                isinstance(entry, dict) for entry in creds.values()
            ):
                return True
    return False


def _assemble_mcp_credentials(org_id) -> dict[str, dict[str, Any]]:
    try:
        uuid.UUID(str(org_id))
    except (ValueError, TypeError):
        return {}
    from agentcc.services import mcp_credentials

    return mcp_credentials.assemble_for_push(org_id)


def _takes_secret(reference: dict[str, Any]) -> bool:
    """An active reference that names its grant revision. The gateway matches
    a removal by the revision, so a secret is never sent without it."""
    return reference.get("state") == "active" and bool(reference.get("revision"))


def _mcp_payload(org_id, mcp):
    """Return org MCP config for push with vault secrets and group members resolved.

    Stored org configs never hold plaintext secrets (any stray ``secret`` field
    is stripped first) and keep canonical ``group:<workspace_id>`` principals in
    ``virtual_servers[*].access``. Active shared static credentials from
    ``mcp_credentials.assemble_for_push`` and active workspace-group member user
    IDs are attached only on a copy of ``mcp``, leaving ``config.mcp`` untouched.
    Each shared credential also carries its vault state, expiry and grant
    revision (``_takes_secret``). A failed lookup raises: nothing is sent.
    The virtual server served at /mcp also gets its connectors' own policies.
    """
    if not isinstance(mcp, dict):
        return mcp
    mcp = with_connector_policies(mcp)
    has_creds = _has_mcp_credential_references(mcp)
    from agentcc.services.connector_virtual_bundles import (
        expand_virtual_server_group_access,
        has_virtual_server_group_principals,
    )

    has_groups = has_virtual_server_group_principals(mcp)
    if not has_creds and not has_groups:
        return mcp
    result = copy.deepcopy(mcp)
    if has_creds:
        from agentcc.services import mcp_credentials

        result = mcp_credentials.with_current_lifetimes(org_id, mcp)
        servers = result.get("servers")
        if isinstance(servers, dict):
            for server in servers.values():
                if isinstance(server, dict) and isinstance(
                    server.get("credential"), dict
                ):
                    server["credential"].pop("secret", None)
        managed_creds_maps: list[dict[str, Any]] = []
        for key in ("managed_tools", "managedTools"):
            section = result.get(key)
            if isinstance(section, dict) and isinstance(
                section.get("credentials"), dict
            ):
                creds = section["credentials"]
                for entry in creds.values():
                    if isinstance(entry, dict):
                        entry.pop("secret", None)
                managed_creds_maps.append(creds)

        secrets = _assemble_mcp_credentials(org_id)
        for server_id, secret in secrets.items():
            if mcp_credentials.is_managed(server_id):
                for creds in managed_creds_maps:
                    entry = creds.get(server_id)
                    if isinstance(entry, dict) and _takes_secret(entry):
                        entry["secret"] = secret
                        break
            elif isinstance(servers, dict):
                server = servers.get(server_id)
                cred = server.get("credential") if isinstance(server, dict) else None
                if isinstance(cred, dict) and _takes_secret(cred):
                    cred["secret"] = secret
    if has_groups:
        result = expand_virtual_server_group_access(org_id, result)
    return result


def _build_payload(org_id, config, *, refuse_collisions=False, with_upstream_keys=True):
    """Build the config payload for the gateway, assembling providers from credentials.

    A save passes ``refuse_collisions`` so a guardrails section naming one check
    twice is refused; stored data is built with the colliding entries merged.

    A save also passes ``with_upstream_keys=False``, so save-time validation
    never decrypts the org's managed upstream keys: they are added, and each
    entry validated, only when a payload is pushed or served to the gateway.
    """
    properties = _load_metadata_properties(org_id)
    policies = _load_guardrail_policies(org_id)
    guardrails = _transform_guardrails(
        config.guardrails,
        org_id=org_id,
        policies=policies,
        refuse_collisions=refuse_collisions,
    )
    key_policies = _build_key_policies(org_id, policies)
    if key_policies:
        guardrails = {**(guardrails or {"checks": {}}), "key_policies": key_policies}
    payload = {
        "metadata_schema": {"properties": properties},
        "providers": _assemble_providers(org_id),
        "guardrails": guardrails,
        # config.routing stays as saved; active policies apply only here.
        "routing": _pushed_rollout_managed_models(
            org_id,
            apply_routing_policies(config.routing, _load_routing_policies(org_id)),
            floor_estimate=with_upstream_keys,
        ),
        "cache": normalize_cache_config(config.cache),
        "rate_limiting": config.rate_limiting,
        "budgets": with_request_tags(config, _transform_budgets(config.budgets)),
        "cost_tracking": config.cost_tracking,
        "ip_acl": config.ip_acl,
        "alerting": _normalize_alerting(config.alerting),
        "privacy": _privacy_payload(org_id, config.privacy),
        "tool_policy": _tool_policy_payload(config.tool_policy),
        "mcp": _mcp_payload(org_id, config.mcp),
        "a2a": config.a2a,
        "audit": config.audit,
        "model_database": config.model_database,
        "model_map": config.model_map,
    }
    tools_payload = _tools_payload(config)
    if tools_payload is not None:
        payload["tools"] = tools_payload
    managed_models = _managed_models_payload(
        org_id, config, with_upstream_keys=with_upstream_keys
    )
    if managed_models is not None:
        payload["managed_models"] = managed_models
    version = getattr(config, "version", None)
    if isinstance(version, int) and not isinstance(version, bool) and version > 0:
        from django.utils import timezone

        updated_at = getattr(config, "updated_at", None)
        pushed_at = (
            updated_at.isoformat()
            if updated_at is not None and hasattr(updated_at, "isoformat")
            else timezone.now().isoformat()
        )
        meta: dict[str, Any] = {
            "version": version,
            "pushed_at": pushed_at,
        }
        config_id = getattr(config, "id", None)
        if config_id:
            meta["config_id"] = str(config_id)
        payload["meta"] = meta
    if key_policies:
        dumped = _transport_key_configs(org_id, payload, key_policies)
    else:
        dumped = GatewayOrgConfig.model_validate(payload).model_dump(
            by_alias=True,
            exclude_none=True,
        )
    # A stored version can hold its cache, a2a, audit and alerting secrets as
    # ciphertext, which the gateway cannot read. Decrypt them in the dump, a
    # copy: ``payload`` still shares its sections with ``config``, which a
    # caller may save after this. Imported here: that module imports this one.
    from agentcc.services.org_config_secrets import (
        INLINE_SECTIONS,
        decrypt_payload_secrets,
    )

    return decrypt_payload_secrets(dumped, org_id=org_id, sections=INLINE_SECTIONS)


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


# The errors that say a config cannot be built: the contract's
# ValidationError and the payload errors are among them. A database, network
# or timeout error is not one: it is not a property of the config, so it never
# marks an organization unbuilt.
UNBUILDABLE_ERRORS = (TypeError, ValueError, OverflowError, RecursionError)


def unbuilt_reason(exc):
    """The reason class logged for an org whose config could not be sent."""
    if isinstance(exc, OrgPayloadUnbuildable):
        return exc.reason
    if isinstance(exc, GuardrailCheckCollision):
        return "guardrail_check_collision"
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


def lock_org_payload(org_id: object) -> None:
    """Serialize gateway-payload measure-and-write transactions per organization.

    Acquire inside ``transaction.atomic()`` before measuring, mutating, or
    validating providers, org configs, or policies that contribute to the
    organization's gateway payload. The PostgreSQL advisory lock is held until
    the enclosing transaction commits or rolls back.
    """
    conn = transaction.get_connection()
    if conn.vendor != "postgresql":
        return
    key = getattr(org_id, "pk", None)
    if key is None:
        key = getattr(org_id, "id", org_id)
    lock_id = int.from_bytes(
        hashlib.sha256(f"agentcc-org-payload:{key}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def _duplicate_virtual_server_id_error(mcp) -> str | None:
    """Return an error string if two virtual MCP servers in ``mcp`` share an id."""
    if not isinstance(mcp, dict):
        return None
    vservers = mcp.get("virtual_servers")
    if vservers is None:
        vservers = mcp.get("virtualServers")
    if not isinstance(vservers, dict):
        return None
    seen: dict[str, str] = {}
    for slug in sorted(vservers, key=str):
        entry = vservers[slug]
        if not isinstance(entry, dict):
            continue
        vs_id = entry.get("id")
        if not isinstance(vs_id, str) or not vs_id:
            continue
        prior = seen.get(vs_id)
        if prior is not None:
            return (
                f"mcp.virtual_servers.{slug}.id duplicates "
                f"mcp.virtual_servers.{prior}.id"
            )
        seen[vs_id] = str(slug)
    return None


def validate_org_config(config, *, stored_routing=None):
    """
    Raise OrgConfigRejected if the gateway cannot accept `config`.

    A guardrails section naming one check twice is refused here, naming both
    spellings. Already stored data that does so is not refused when pushed or
    served: its colliding entries are merged into one strongest entry.

    Call it before a config version becomes active. The gateway pulls every
    active config through the same contract, so a version the contract rejects
    stops that org's sync until someone repairs the row. The built payload is
    also rendered as the bulk sync renders it: one that holds a number that
    is not finite (text such as "NaN" included, which the contract reads as a
    number), or is over ``ORG_PAYLOAD_MAX_BYTES``, is refused, since the
    bulk sync would leave it out and running gateways would drop the org's
    providers instead.
    """
    if reason := guardrail_check_config_error(config.guardrails):
        raise OrgConfigRejected(f"The gateway cannot accept this config: {reason}")
    if reason := _duplicate_virtual_server_id_error(getattr(config, "mcp", None)):
        raise OrgConfigRejected(f"The gateway cannot accept this config: {reason}")
    from agentcc.services.model_fallback_bounds import validate_routing_fallbacks

    try:
        validate_routing_fallbacks(config.routing, stored=stored_routing)
    except ValueError as e:
        raise OrgConfigRejected(f"The gateway cannot accept this config: {e}") from None
    try:
        body = _build_payload(
            str(config.organization_id),
            config,
            refuse_collisions=True,
            with_upstream_keys=False,
        )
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
    except GuardrailCheckCollision as e:
        # Only check names, which the save needs to say so it can be fixed.
        named = "; ".join(f"'{first}' and '{later}'" for first, later in e.pairs)
        raise OrgConfigRejected(
            "The gateway cannot accept this config: guardrails name one check "
            f"twice ({named}). Keep only one of each."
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
        rendered = rendered_org_payload(body)
    except OrgPayloadUnbuildable as e:
        raise OrgConfigRejected(_not_sendable_message(e)) from None
    entry_size = bulk_entry_size(config.organization_id, len(rendered))
    if budget_err := bulk_budget_error(config.organization_id, entry_size):
        raise OrgConfigRejected(budget_err)


_RETRYABLE_GATEWAY_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_PUSH_RETRY_MAX_ATTEMPTS = 3
_PUSH_RETRY_BACKOFF_SECONDS = (0.15, 0.3)

_ORG_SYNC_PENDING_KEY_PREFIX = "agentcc:org_config_sync_pending:"
_ORG_SYNC_PENDING_TTL = 60 * 15
_ORG_SYNC_RETRY_COOLDOWN_PREFIX = "agentcc:org_config_sync_retry_queued:"
_ORG_SYNC_RETRY_COOLDOWN_SECONDS = 15
_ORG_SYNC_DISPATCH_BACKOFF_KEY = "agentcc:org_config_sync_dispatch_backoff"
_ORG_SYNC_DISPATCH_BACKOFF_SECONDS = 30
_ORG_SYNC_RECONCILE_LOCK_PREFIX = "agentcc:org_config_sync_reconcile_lock:"
_ORG_SYNC_RECONCILE_LOCK_SECONDS = 60
_ORG_SYNC_RECONCILE_TIMEOUT_SECONDS = 2.0
_SYNC_RETRY_START_DELAY_SECONDS = 5
_SYNC_RETRY_DISPATCH_TIMEOUT_SECONDS = 1.5

_sync_token_lock = threading.Lock()
_sync_token_state = [0]


def current_sync_token() -> int:
    """Return a strictly increasing nanosecond timestamp token for sync ordering."""
    now = time.time_ns()
    with _sync_token_lock:
        if now <= _sync_token_state[0]:
            now = _sync_token_state[0] + 1
        _sync_token_state[0] = now
        return now


class TransientConfigPushError(RuntimeError):
    """Retryable gateway sync failure carrying identifiers and status only.

    Never carries provider credentials, config payloads, or raw exception text.
    """

    def __init__(
        self,
        org_id: object,
        *,
        status_code: int | None = None,
        error_type: str = "GatewayClientError",
    ):
        self.org_id = str(org_id)
        self.status_code = status_code
        self.error_type = error_type
        suffix = f" (status={status_code})" if isinstance(status_code, int) else ""
        super().__init__(
            f"Transient gateway config push failure for org {self.org_id}: "
            f"{error_type}{suffix}"
        )


def _is_retryable_gateway_error(exc: GatewayClientError) -> bool:
    """Whether a failed gateway push may succeed on an idempotent retry."""
    return exc.status_code is None or exc.status_code in _RETRYABLE_GATEWAY_STATUS_CODES


def _is_marker_newer(stored: object, before_token: int | None) -> bool:
    return (
        before_token is not None
        and isinstance(stored, int)
        and not isinstance(stored, bool)
        and stored > before_token
    )


def mark_org_config_sync_pending(org_id: object) -> int:
    """Record that ``org_id`` needs an idempotent config sync once reachable."""
    token = current_sync_token()
    try:
        cache.set(
            f"{_ORG_SYNC_PENDING_KEY_PREFIX}{org_id}", token, _ORG_SYNC_PENDING_TTL
        )
    except Exception:  # noqa: BLE001 - best-effort cache marker
        return token
    return token


def clear_org_config_sync_pending(
    org_id: object, *, before_token: int | None = None
) -> None:
    """Clear pending sync and retry-cooldown markers for ``org_id``.

    When ``before_token`` is supplied, a pending marker written *after*
    ``before_token`` is preserved so an older push or bulk-sync snapshot never
    wipes a newer failed write.
    """
    org_id_str = str(org_id)
    pending_key = f"{_ORG_SYNC_PENDING_KEY_PREFIX}{org_id_str}"
    if before_token is not None:
        try:
            stored = cache.get(pending_key)
        except Exception:  # noqa: BLE001 - best-effort cache check
            return
        if _is_marker_newer(stored, before_token):
            return
    for key in (
        pending_key,
        f"{_ORG_SYNC_RETRY_COOLDOWN_PREFIX}{org_id_str}",
    ):
        try:
            cache.delete(key)
        except Exception:  # noqa: BLE001 - best-effort cache marker
            return


def _clear_org_config_sync_pending_many(
    org_ids: Iterable[object], *, before_token: int | None = None
) -> None:
    org_id_strs = [str(org_id) for org_id in org_ids]
    if not org_id_strs:
        return
    if before_token is not None:
        pending_keys = [
            f"{_ORG_SYNC_PENDING_KEY_PREFIX}{org_id}" for org_id in org_id_strs
        ]
        stored_by_key: dict[str, object] = {}
        try:
            fetched = cache.get_many(pending_keys)
            if isinstance(fetched, Mapping):
                stored_by_key = dict(fetched)
        except Exception:  # noqa: BLE001 - fallback for minimal cache doubles
            for key in pending_keys:
                try:
                    stored_by_key[key] = cache.get(key)
                except Exception:  # noqa: BLE001
                    return
        org_id_strs = [
            org_id
            for org_id in org_id_strs
            if not _is_marker_newer(
                stored_by_key.get(f"{_ORG_SYNC_PENDING_KEY_PREFIX}{org_id}"),
                before_token,
            )
        ]
        if not org_id_strs:
            return
    keys = [
        key
        for org_id in org_id_strs
        for key in (
            f"{_ORG_SYNC_PENDING_KEY_PREFIX}{org_id}",
            f"{_ORG_SYNC_RETRY_COOLDOWN_PREFIX}{org_id}",
        )
    ]
    try:
        cache.delete_many(keys)
    except Exception:  # noqa: BLE001 - fallback for minimal cache doubles
        for key in keys:
            try:
                cache.delete(key)
            except Exception:  # noqa: BLE001
                return


def is_org_config_sync_pending(org_id: object) -> bool:
    """Whether ``org_id`` has a pending gateway sync from a transient failure."""
    try:
        return bool(cache.get(f"{_ORG_SYNC_PENDING_KEY_PREFIX}{org_id}"))
    except Exception:  # noqa: BLE001 - best-effort cache lookup
        return False


def enqueue_org_config_sync_retry(org_id: object) -> bool:
    """Mark ``org_id`` pending and enqueue a deduplicated background re-sync.

    Passes only ``org_id`` (never credentials or config payloads) to Temporal,
    deduplicated by both a short cache cooldown and deterministic workflow ID.
    Gracefully degrades on self-hosted installs where Temporal is unavailable:
    the pending marker still lets subsequent reads and bulk sync self-heal.
    """
    org_id_str = str(org_id)
    mark_org_config_sync_pending(org_id_str)
    try:
        if cache.get(_ORG_SYNC_DISPATCH_BACKOFF_KEY):
            return False
        if not cache.add(
            f"{_ORG_SYNC_RETRY_COOLDOWN_PREFIX}{org_id_str}",
            True,
            _ORG_SYNC_RETRY_COOLDOWN_SECONDS,
        ):
            return False
    except Exception as e:  # noqa: BLE001 - cache backend errors vary by backend
        logger.debug(
            "org_config_sync_retry_cache_error",
            org_id=org_id_str,
            **error_log_fields(e),
        )

    dispatch_kwargs: dict[str, Any] = {
        "args": (org_id_str,),
        "task_id": f"agentcc-org-config-sync-{org_id_str}",
        "start_delay": timedelta(seconds=_SYNC_RETRY_START_DELAY_SECONDS),
        "dispatch_timeout_seconds": _SYNC_RETRY_DISPATCH_TIMEOUT_SECONDS,
    }
    with suppress(ImportError):
        from temporalio.common import WorkflowIDConflictPolicy

        dispatch_kwargs["id_conflict_policy"] = WorkflowIDConflictPolicy.USE_EXISTING

    try:
        push_active_org_config_activity.apply_async(**dispatch_kwargs)
        logger.info("org_config_sync_retry_enqueued", org_id=org_id_str)
        return True
    except Exception as e:  # noqa: BLE001 - Temporal may be absent on self-hosted
        with suppress(ImportError):
            from tfc.temporal.drop_in.runner import is_workflow_already_started

            if is_workflow_already_started(e):
                return True
        try:
            cache.set(
                _ORG_SYNC_DISPATCH_BACKOFF_KEY,
                True,
                _ORG_SYNC_DISPATCH_BACKOFF_SECONDS,
            )
        except Exception as cache_err:  # noqa: BLE001 - best-effort backoff cache
            logger.debug(
                "org_config_sync_dispatch_backoff_cache_error",
                org_id=org_id_str,
                **error_log_fields(cache_err),
            )
        logger.warning(
            "org_config_sync_retry_dispatch_failed",
            org_id=org_id_str,
            **error_log_fields(e),
        )
        return False


def _set_org_config(
    client,
    org_id,
    config,
    payload,
    *,
    timeout: float | None = None,
):
    """Push payload once and return whether the gateway applied it,
    not kept a newer config of the org."""
    plain = without_request_tags(payload)
    older = False

    def _send(body):
        if timeout is not None:
            return client.set_org_config(org_id, body, timeout=timeout)
        return client.set_org_config(org_id, body)

    try:
        answer = _send(payload)
    except GatewayClientError as e:
        if plain is None or not refuses_request_tags(e):
            raise
        # A gateway of the release before refuses the whole config for a name that it
        # does not know. Its tag budgets hold what they held before, and model limits
        # without a limit above them hold nothing there.
        answer, older = _send(plain), True
        logger.info("gateway_does_not_count_request_tags", org_id=org_id)
    if plain is not None:
        remember_older_gateway(org_id, older)
    # A gateway from before this field leaves it out: it counts as applied.
    if isinstance(answer, dict) and answer.get("applied") is False:
        logger.warning("config_push_not_applied", org_id=org_id, version=config.version)
        return False
    return True


def _schedule_retry_outside_tx(org_id: object, *, in_transaction: bool) -> None:
    """Enqueue an async retry immediately or after the enclosing DB tx commits."""
    org_id_str = str(org_id)
    if in_transaction:
        transaction.on_commit(
            functools.partial(enqueue_org_config_sync_retry, org_id_str)
        )
    else:
        enqueue_org_config_sync_retry(org_id_str)


def _push_org_config_impl(
    org_id,
    config,
    *,
    replica_only: bool = False,
    max_attempts: int = _PUSH_RETRY_MAX_ATTEMPTS,
    schedule_retry: bool = True,
    raise_on_transient: bool = False,
    timeout: float | None = None,
) -> bool:
    in_transaction = transaction.get_connection().in_atomic_block
    transient_failure: tuple[int | None, str] | None = None
    try:
        client = get_gateway_client()
        push_token = current_sync_token()
        # A caller that pushes in its save's transaction gets a savepoint: a
        # database error here is answered with False, and the save stays usable.
        with transaction.atomic() if in_transaction else nullcontext():
            built = _built_for_push(org_id, config)
        if built is None:
            return False
        payload, size = built
        applied = _set_org_config(client, org_id, config, payload, timeout=timeout)
        if applied:
            clear_org_config_sync_pending(org_id, before_token=push_token)
            logger.info("config_push_success", org_id=org_id, version=config.version)
        # The push reached one replica. Every other one loads the org from
        # the bulk sync, which leaves out an org over the per-org limit or
        # the shared response budget. Report not synced when the last bulk
        # sync left this org out, or when its entry no longer fits next to
        # the orgs that sync served. An org the last sync has not seen yet
        # (a new org, or a save within one sync interval of its first
        # config) gets this config at the next sync, so it counts as synced
        # when it fits. With no snapshot (cache miss, expiry or error)
        # nothing says the org is left out.
        if replica_only:
            return True
        if not applied:
            return False
        if size > ORG_PAYLOAD_MAX_BYTES:
            log_org_config_unbuilt(org_id, "too_large")
            return False
        record = _read_last_bulk_record()
        if record is None:
            return True
        if str(org_id) in record.unbuilt:
            return False
        return _fits_last_bulk_budget(record, org_id, bulk_entry_size(org_id, size))
    except GatewayClientError as e:
        logger.warning("config_push_failed", org_id=org_id, **error_log_fields(e))
        if _is_retryable_gateway_error(e):
            transient_failure = (e.status_code, type(e).__name__)
    except Exception as e:
        # The payload holds the providers' keys, and a contract validation
        # error's text repeats the value it refused.
        logger.warning("config_push_error", org_id=org_id, **error_log_fields(e))
        return False

    if transient_failure is None:
        return False

    # Exited the except block cleanly (sys.exc_info() is clear), so follow-up
    # retries and Temporal dispatch can never chain GatewayClientError details.
    err_status, err_type = transient_failure
    attempts = max(1, int(max_attempts))
    if not in_transaction and attempts > 1:
        for attempt in range(1, attempts):
            retry_log: dict[str, Any] = {
                "org_id": str(org_id),
                "attempt": attempt,
                "max_attempts": attempts,
                "error_type": err_type,
            }
            if isinstance(err_status, int):
                retry_log["status_code"] = err_status
            logger.warning("config_push_retry", **retry_log)
            delay = _PUSH_RETRY_BACKOFF_SECONDS[
                min(attempt - 1, len(_PUSH_RETRY_BACKOFF_SECONDS) - 1)
            ]
            if delay > 0:
                time.sleep(delay)
            try:
                # Re-read the latest active config and providers under the org
                # lock so a retry never overwrites a newer rotation/removal.
                return bool(
                    push_active_org_config(
                        org_id,
                        max_attempts=1,
                        replica_only=replica_only,
                        raise_on_transient=True,
                        timeout=timeout,
                    )
                )
            except TransientConfigPushError as retry_err:
                err_status = retry_err.status_code
                err_type = retry_err.error_type

    if schedule_retry:
        _schedule_retry_outside_tx(org_id, in_transaction=in_transaction)
    if raise_on_transient:
        raise TransientConfigPushError(
            org_id,
            status_code=err_status,
            error_type=err_type,
        )
    return False


def push_org_config(org_id, config, *, replica_only=False):
    """
    Push an org config to the gateway.

    Args:
        org_id: Organization UUID string
        config: AgentccOrgConfig instance
        replica_only: report whether the one replica the push reaches took
            it or already holds a newer config of the org, for a caller that
            then uses that replica only (the playground). By default a push
            counts as synced unless the replica kept a newer config of the
            org, or the bulk sync leaves the org out of what it sends every
            other replica.

    Returns:
        True on success, False on failure.
    """
    return _push_org_config_impl(org_id, config, replica_only=replica_only)


def _built_for_push(org_id, config):
    """``(payload, rendered size)`` to push for ``config``, or ``None``.

    One the contract refuses or the gateway cannot decode is logged as
    unbuilt: nothing is pushed, and the bulk sync, which cannot build it
    either, has running gateways drop the org's providers. Size does not
    stop the push: the per-org endpoint has no size limit, and sending keeps
    the replica it reaches current until that replica's next sync. The
    caller reports an org over the limit as not synced, since the bulk sync
    leaves it out and running gateways drop its providers.
    """
    try:
        payload = _build_payload(org_id, config)
        size = len(rendered_org_payload(payload, max_bytes=None))
    except UNBUILDABLE_ERRORS as e:
        log_org_config_unbuilt(org_id, unbuilt_reason(e))
        logger.warning("config_push_error", org_id=org_id, **error_log_fields(e))
        return None
    return payload, size


# Snapshot of the last bulk sync: the org ids served in the response, the org
# ids left out, and the rendered entry sizes seen for built orgs. A later
# write reports not synced when this record names the org left out or the
# org's entry would not fit next to the orgs it served. A miss, expiry or
# cache error reads as unknown: it names no org left out.
_LAST_BULK_SYNC_KEY = "agentcc:org_config_bulk:last_sync"
_LAST_BULK_SYNC_TTL = 60 * 60


class _LastBulkRecord(NamedTuple):
    served: frozenset[str]
    unbuilt: frozenset[str]
    org_sizes: dict[str, int]


def bulk_entry_size(org_id: object, rendered_bytes: int) -> int:
    """Bytes one org's entry adds to the bulk response map."""
    return rendered_bytes + len(str(org_id)) + 4


def _read_last_bulk_record(*, log_errors: bool = True) -> _LastBulkRecord | None:
    """Read and validate the last bulk sync snapshot, or None when unknown."""
    try:
        raw = cache.get(_LAST_BULK_SYNC_KEY)
    except Exception as e:  # noqa: BLE001 - cache backend errors vary by backend
        if log_errors:
            logger.warning("org_config_bulk_record_failed", **error_log_fields(e))
        return None
    if not isinstance(raw, dict):
        return None
    raw_served = raw.get("served")
    raw_unbuilt = raw.get("unbuilt")
    raw_sizes = raw.get("org_sizes", {})
    if (
        not isinstance(raw_served, list)
        or not isinstance(raw_unbuilt, list)
        or not isinstance(raw_sizes, dict)
    ):
        return None
    served = [item for item in raw_served if isinstance(item, str)]
    unbuilt = [item for item in raw_unbuilt if isinstance(item, str)]
    if len(served) != len(raw_served) or len(unbuilt) != len(raw_unbuilt):
        return None
    org_sizes: dict[str, int] = {}
    for key, value in raw_sizes.items():
        if not isinstance(key, str):
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        org_sizes[key] = value
    return _LastBulkRecord(
        served=frozenset(served),
        unbuilt=frozenset(unbuilt),
        org_sizes=org_sizes,
    )


def _org_in_record(record: _LastBulkRecord, org_id: object) -> bool:
    key = str(org_id)
    return key not in record.unbuilt and key in record.served


def _other_served_bytes(record: _LastBulkRecord, org_id: object) -> int:
    key = str(org_id)
    return sum(
        size
        for other_id, size in record.org_sizes.items()
        if other_id != key and other_id in record.served
    )


def _fits_last_bulk_budget(
    record: _LastBulkRecord, org_id: object, entry_size: int
) -> bool:
    return _other_served_bytes(record, org_id) + entry_size <= BULK_RESULT_MAX_BYTES


def remember_last_bulk_sync(
    served_org_ids: Iterable[object],
    unbuilt_org_ids: Iterable[object] = (),
    *,
    org_sizes: Mapping[Any, int] | None = None,
    snapshot_token: int | None = None,
) -> bool:
    """Record the last bulk sync snapshot and return whether the write succeeded."""
    record = {
        "served": sorted({str(org_id) for org_id in served_org_ids}),
        "unbuilt": sorted({str(org_id) for org_id in unbuilt_org_ids}),
        "org_sizes": {
            str(org_id): int(size) for org_id, size in (org_sizes or {}).items()
        },
    }
    try:
        written = cache.set(  # type: ignore[func-returns-value]
            _LAST_BULK_SYNC_KEY, record, _LAST_BULK_SYNC_TTL
        )
    except Exception:  # noqa: BLE001 - cache backend errors vary by backend
        return False
    # LocMemCache returns None on success; django-redis returns a boolean.
    if written is not False:
        cutoff = snapshot_token if snapshot_token is not None else current_sync_token()
        _clear_org_config_sync_pending_many(record["served"], before_token=cutoff)
    return written is not False


def clear_last_bulk_sync() -> None:
    """Clear the cached last bulk sync snapshot."""
    try:
        cache.delete(_LAST_BULK_SYNC_KEY)
    except Exception:  # noqa: BLE001 - cache backend errors vary by backend
        return


def remember_last_bulk_unbuilt(org_ids: Iterable[object]) -> bool:
    """Record omitted org ids and return whether the cache write completed."""
    return remember_last_bulk_sync((), org_ids)


def org_in_last_bulk(org_id: object) -> bool | None:
    """Whether the last bulk sync served ``org_id``, or ``None`` when unknown."""
    record = _read_last_bulk_record()
    if record is None:
        return None
    return _org_in_record(record, org_id)


def org_left_out_of_last_bulk(org_id: object) -> bool:
    """Whether the last bulk sync left ``org_id`` out. False when unknown."""
    record = _read_last_bulk_record()
    if record is None:
        return False
    return str(org_id) in record.unbuilt


CONFIG_LEFT_OUT_OF_SYNC = (
    "The gateway's last sync left out this organization's active config, so "
    "the gateway is not running it."
)


def org_config_delivery(org_id: uuid.UUID | str) -> dict:
    """Whether the gateway skipped the org's active config, and why.

    The gateway pulls every org's config through the bulk sync, which leaves
    out an org whose config it cannot build and only logs it
    (``org_config_bulk_org_skipped``). The Gateway overview reads this to
    show that to the org.

    ``skipped`` comes from the last bulk sync's record only: True when that
    sync left the org out, False when it served the org or no record is
    known. ``validate_org_config`` is stricter than the sync (it refuses a
    check named twice, which the sync merges and serves), so it never decides
    ``skipped``; it runs only for a skipped org, to word ``error``. Never
    raises.
    """
    if not org_left_out_of_last_bulk(org_id):
        return {"skipped": False, "error": None}
    return {"skipped": True, "error": _skipped_config_reason(org_id)}


def _skipped_config_reason(org_id: uuid.UUID | str) -> str:
    """Why the bulk sync left out ``org_id``'s active config, for the banner.

    The validation message, worded from field paths only, or a fixed sentence
    when validation finds nothing or cannot run.
    """
    try:
        # Its own savepoint, so a database error here leaves the caller's
        # transaction usable.
        with transaction.atomic():
            config = AgentccOrgConfig.no_workspace_objects.filter(
                organization_id=org_id, is_active=True, deleted=False
            ).first()
            if config is not None:
                validate_org_config(config)
    except OrgConfigRejected as e:
        return str(e)
    except Exception as e:  # noqa: BLE001 - documented never to raise
        logger.warning(
            "org_config_delivery_check_failed",
            org_id=str(org_id),
            **error_log_fields(e),
        )
    return CONFIG_LEFT_OUT_OF_SYNC


def last_bulk_served_sizes(
    *, log_errors: bool = True
) -> tuple[frozenset[str], dict[str, int]]:
    """Return ``(served_org_ids, org_sizes)`` from the last bulk sync."""
    record = _read_last_bulk_record(log_errors=log_errors)
    if record is None:
        return frozenset(), {}
    return record.served, record.org_sizes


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

BULK_BUDGET_GROWTH_ERROR = (
    "This change would take all active organizations' gateway configs over "
    f"the {BULK_RESULT_MAX_BYTES >> 20} MiB shared sync limit, so it is "
    "not saved. Remove models or other settings first."
)


def bulk_budget_error(
    org_id: object,
    entry_size: int,
    *,
    old_entry_size: int | None = None,
    key_only: bool = False,
) -> str | None:
    """``BULK_BUDGET_GROWTH_ERROR`` when ``entry_size`` exceeds shared sync budget.

    Evaluates ``entry_size`` against the rendered sizes of the other orgs
    served in the last bulk sync. Allows any write that fits within
    ``BULK_RESULT_MAX_BYTES``, any write that does not grow the org's
    rendered entry, and a ``key_only`` rotation for an org already over the
    shared budget. Returns ``None`` when no bulk sync snapshot is cached.
    """
    record = _read_last_bulk_record()
    if record is None:
        return None
    other_bytes = _other_served_bytes(record, org_id)
    if other_bytes + entry_size <= BULK_RESULT_MAX_BYTES:
        return None
    previous = old_entry_size
    if previous is None:
        previous = record.org_sizes.get(str(org_id))
    if previous is not None and entry_size <= previous:
        return None
    if (
        key_only
        and previous is not None
        and other_bytes + previous > BULK_RESULT_MAX_BYTES
    ):
        return None
    return BULK_BUDGET_GROWTH_ERROR


def provider_change_error(before, after, *, key_only=False):
    """``ORG_PAYLOAD_GROWTH_ERROR`` for a provider write, or ``None``.

    ``before`` and ``after`` are ``measure_org_payload`` results around the
    write. It is refused when it leaves the payload over the per-org limit
    and made it larger. One that shrinks it, or keeps its size, is allowed,
    so an org already over the limit can still remove a key or a provider.
    ``key_only`` marks a write that only replaces a key (rotate): for an org
    already over the limit it is allowed whatever the new key's length, so a
    key can always be replaced; the push then reports it not synced. One the
    payload cannot be built after is not refused here: the row checks refuse
    what a row could add, and the push reports it not synced.
    """
    size, _ = after
    if size is None or size <= ORG_PAYLOAD_MAX_BYTES:
        return None
    old_size, _ = before
    if old_size is not None and size <= old_size:
        return None
    if key_only and old_size is not None and old_size > ORG_PAYLOAD_MAX_BYTES:
        return None
    return ORG_PAYLOAD_GROWTH_ERROR


def provider_write_error(
    org_id,
    before,
    cred=None,
    *,
    key_only=False,
    allow_legacy_unsupported: bool = False,
):
    """Why a provider write cannot be kept, as a message or field errors, or ``None``.

    Call it inside the write's transaction, after the row is saved, with
    ``before`` measured (``measure_org_payload``) before it was. ``cred`` is
    the row written, if one is kept: the push would leave it out when the
    gateway cannot read one of its values (``provider_row_error``; a
    credential name the gateway has no field for is not refused here). The
    organization's payload is then measured as the gateway would receive it,
    and a write that takes it over the per-org limit is refused
    (``provider_change_error``). The caller rolls the write back on a
    message. A key-only write (rotate) skips the row check: the new key is
    checked on its own before it is saved, and any other value the push
    leaves out was there before, so replacing the key stays possible.
    """
    if (
        cred is not None
        and not key_only
        and (
            reason := provider_row_error(
                cred, allow_legacy_unsupported=allow_legacy_unsupported
            )
        )
    ):
        return reason
    after = measure_org_payload(org_id)
    if reason := provider_change_error(before, after, key_only=key_only):
        return reason
    size, _ = after
    if size is None:
        return None
    old_size, _ = before
    old_entry_size: int | None = None
    if old_size is not None:
        old_entry_size = bulk_entry_size(org_id, old_size)
    return bulk_budget_error(
        org_id,
        bulk_entry_size(org_id, size),
        old_entry_size=old_entry_size,
        key_only=key_only,
    )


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


def _try_lock_org_config_writer(org_id_str: str) -> bool:
    """Non-blocking try-lock matching ``lock_org_config_writer`` for GET catch-up."""
    conn = transaction.get_connection()
    if conn.vendor != "postgresql":
        return True
    lock_id = int.from_bytes(
        hashlib.sha256(f"agentcc-org-config:{org_id_str}".encode()).digest()[:8],
        "big",
        signed=True,
    )
    with conn.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_id])
        row = cursor.fetchone()
    return bool(row and row[0])


def push_active_org_config(
    org_id,
    *,
    max_attempts: int = _PUSH_RETRY_MAX_ATTEMPTS,
    replica_only: bool = False,
    raise_on_transient: bool = False,
    non_blocking_lock: bool = False,
    timeout: float | None = None,
):
    """Push the org's active AgentccOrgConfig (or a minimal default carrying
    current retention/privacy settings) to the gateway under the org writer
    lock so concurrent retries never overwrite newer active versions."""
    from agentcc.services.guardrail_sync import lock_org_config_writer

    org_id_str = str(getattr(org_id, "pk", None) or getattr(org_id, "id", org_id))
    with transaction.atomic():
        if non_blocking_lock:
            if not _try_lock_org_config_writer(org_id_str):
                return False
            try:
                active = (
                    AgentccOrgConfig.no_workspace_objects.filter(
                        organization_id=org_id_str, is_active=True, deleted=False
                    )
                    .select_for_update(nowait=True)
                    .first()
                )
            except DatabaseError:
                return False
        else:
            lock_org_config_writer(org_id_str)
            active = (
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization_id=org_id_str, is_active=True, deleted=False
                )
                .select_for_update()
                .first()
            )
        if active is None:
            active = AgentccOrgConfig(organization_id=org_id_str, version=0)
        if (
            max_attempts == _PUSH_RETRY_MAX_ATTEMPTS
            and not replica_only
            and not raise_on_transient
            and not non_blocking_lock
            and timeout is None
        ):
            return push_org_config(org_id_str, active)
        return _push_org_config_impl(
            org_id_str,
            active,
            replica_only=replica_only,
            max_attempts=1,
            schedule_retry=False,
            raise_on_transient=raise_on_transient,
            timeout=timeout,
        )


def reconcile_pending_org_config_sync(org_id: object) -> bool:
    """Best-effort idempotent catch-up sync when a prior transient push failed.

    No-op (one cache lookup) in steady state when nothing is pending. Gives
    self-hosted installs without Temporal automatic healing once the gateway
    recovers, using a non-blocking try-lock, short gateway timeout, single
    attempt, and 60s per-org throttle so GET requests never stall.
    """
    org_id_str = str(getattr(org_id, "pk", None) or getattr(org_id, "id", org_id))
    if not is_org_config_sync_pending(org_id_str):
        return False
    try:
        if not cache.add(
            f"{_ORG_SYNC_RECONCILE_LOCK_PREFIX}{org_id_str}",
            True,
            _ORG_SYNC_RECONCILE_LOCK_SECONDS,
        ):
            return False
    except Exception as e:  # noqa: BLE001 - cache backend errors vary by backend
        logger.debug(
            "org_config_sync_reconcile_lock_cache_error",
            org_id=org_id_str,
            **error_log_fields(e),
        )
    try:
        synced = push_active_org_config(
            org_id_str,
            max_attempts=1,
            non_blocking_lock=True,
            timeout=_ORG_SYNC_RECONCILE_TIMEOUT_SECONDS,
        )
        if synced:
            logger.info("org_config_sync_reconciled", org_id=org_id_str)
        return bool(synced)
    except Exception as e:  # noqa: BLE001 - read path must stay resilient
        logger.warning(
            "org_config_sync_reconcile_failed",
            org_id=org_id_str,
            **error_log_fields(e),
        )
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
            push_token = current_sync_token()
            built = _built_for_push(org_id, cfg)
            if built is None:
                failed += 1
                continue
            if _set_org_config(client, org_id, cfg, built[0]):
                clear_org_config_sync_pending(org_id, before_token=push_token)
                success += 1
            else:
                failed += 1
        except GatewayClientError as e:
            logger.warning("config_push_failed", org_id=org_id, **error_log_fields(e))
            failed += 1
        except Exception as e:
            logger.warning("config_push_error", org_id=org_id, **error_log_fields(e))
            failed += 1

    logger.info("config_push_all_complete", success=success, failed=failed)


@temporal_activity(max_retries=0, time_limit=900, queue="default")
def push_all_org_configs_activity():
    """Re-sync every active org config to the gateway off the request path.

    The gateway health check dispatches this on a cold sync cache instead of
    pushing every organization's config while the user's request waits.
    """
    push_all_org_configs()


@temporal_activity(max_retries=5, retry_delay=5, time_limit=60, queue="default")
def push_active_org_config_activity(org_id: str):
    """Re-sync one org's active config to the gateway off the request path.

    Raises ``TransientConfigPushError`` (carrying only ``org_id`` and error
    status/type, never secrets) on retryable gateway errors so Temporal backs
    off and retries until the gateway recovers.
    """
    push_active_org_config(org_id, max_attempts=1, raise_on_transient=True)


# --- Gateway V2 additive helpers ---


class UnsupportedProviderCredentialFields(ValueError):
    def __init__(self, provider_name, fields):
        self.provider_name = provider_name
        self.fields = tuple(sorted(fields))
        super().__init__(
            "Unsupported gateway credential fields for provider "
            f"{provider_name}: {', '.join(self.fields)}"
        )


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


_ROLLOUT_INPUTS = field_input_names(GatewayRoutingConfig, "rollout")

_ROLLOUT_MANAGED_INPUTS = field_input_names(GatewayRolloutConfig, "managed_models")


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


def _section_present(section, names):
    return sorted(names & section.keys()) if isinstance(section, dict) else []


def managed_rollouts(routing):
    """The rollouts in ``routing`` whose candidate carries managed model settings."""
    return {
        key: routing[key]
        for key in _section_present(routing, _ROLLOUT_INPUTS)
        if _section_present(routing[key], _ROLLOUT_MANAGED_INPUTS)
    }


def _managed_models_enabled(config):
    """True when managed models are always on (hosted) or opted in by config/rollout."""
    from agentcc.services.managed_models_default import hosted_managed_models_deployment

    if hosted_managed_models_deployment():
        return True
    managed_models = getattr(config, "managed_models", None)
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
    """Why one upstream key entry breaks the managed upstream key push
    contract, or None. The reason names fields, never their values."""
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
    """The entries that match the push contract. Each invalid one is dropped
    and logged by provider id and reason, so a malformed key can neither
    reach a log nor fail the org's whole config in the bulk sync."""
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


# Errors that say nothing about the org's keys: they propagate, so a push
# fails and the bulk sync answers 503 (the gateway keeps its last config)
# instead of sending the org's config without its keys.
_UPSTREAM_KEYS_TRANSIENT = (DjangoDatabaseError, TimeoutError, ConnectionError)


def _assemble_managed_upstream_keys(org_id):
    """
    Per-org managed upstream keys for the push payload, from the managed
    upstream key vault, keyed by managed provider id.

    Any other failure is logged and pushes no keys rather than failing the
    push: the gateway then fails closed in per_org mode (503
    managed_upstream_key_missing), and a raising service must not stop every
    opted-in org's config from syncing. The failure is logged by its type
    only, because the message could carry a key.
    """
    # Imported here: managed_upstream_keys imports this module.
    from agentcc.services import managed_upstream_keys

    try:
        upstream_keys = managed_upstream_keys.assemble_for_push(org_id) or {}
    except _UPSTREAM_KEYS_TRANSIENT:
        raise
    except Exception as e:  # noqa: BLE001 - logged by type only, never the text
        logger.warning(
            "managed_upstream_keys_assemble_failed",
            org_id=str(org_id),
            error_type=type(e).__name__,
        )
        return {}
    return _valid_upstream_keys(org_id, upstream_keys)


# The contract's minimum for managed_models.default_max_tokens_estimate.
MANAGED_ESTIMATE_FLOOR = 1024
_ESTIMATE_INPUTS = field_input_names(
    GatewayManagedModelsConfig, "default_max_tokens_estimate"
)


def _floored_estimate(managed_models):
    """managed_models as pushed: a default_max_tokens_estimate stored below
    the contract's floor at MANAGED_ESTIMATE_FLOOR, so the contract still
    accepts the org's config. A new dict when one changes."""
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


def _pushed_rollout_managed_models(org_id, routing, *, floor_estimate):
    """``routing`` as pushed, with its rollout candidate's managed_models
    overlay cleaned as the org's own section is.

    An upstream key stored in the overlay is never sent: the gateway would use
    it for the candidate instead of the org's vault key. ``floor_estimate``
    (a push, never a save-time validation, which refuses the value) raises a
    stored estimate to the contract's floor. New dicts on the changed path
    only, so the stored routing is never changed.
    """
    if not isinstance(routing, dict):
        return routing
    pushed = routing
    for rollout_key in _section_present(routing, _ROLLOUT_INPUTS):
        rollout = routing[rollout_key]
        for managed_key in _section_present(rollout, _ROLLOUT_MANAGED_INPUTS):
            overlay = rollout[managed_key]
            if not isinstance(overlay, dict):
                continue
            stored_keys = _section_present(overlay, _UPSTREAM_KEYS_INPUTS)
            cleaned = overlay
            if stored_keys:
                cleaned = {k: v for k, v in overlay.items() if k not in stored_keys}
                logger.warning(
                    "managed_upstream_keys_in_config_ignored",
                    org_id=str(org_id),
                    fields=[
                        f"routing.{rollout_key}.{managed_key}.{k}" for k in stored_keys
                    ],
                )
            if floor_estimate:
                cleaned = _floored_estimate(cleaned)
                from agentcc.services.managed_models_default import (
                    hosted_managed_models_deployment,
                )

                if (
                    hosted_managed_models_deployment()
                    and cleaned.get("enabled") is not True
                ):
                    cleaned = {**cleaned, "enabled": True}
            if cleaned is not overlay:
                pushed = {
                    **pushed,
                    rollout_key: {**pushed[rollout_key], managed_key: cleaned},
                }
    return pushed


def _tool_policy_payload(tool_policy):
    """Return ``tool_policy`` without legacy ``managed`` key forbidden by contract."""
    if not isinstance(tool_policy, dict) or "managed" not in tool_policy:
        return tool_policy
    return {k: v for k, v in tool_policy.items() if k != "managed"}


def stored_managed_tools(config):
    """The stored managed-tools switch, or None when none is stored.

    It is ``tools.managed``. A version saved before the switch moved there
    holds it as ``tool_policy.managed``, read only when the first is absent.
    """
    for name in ("tools", "tool_policy"):
        section = getattr(config, name, None)
        managed = section.get("managed") if isinstance(section, dict) else None
        if isinstance(managed, dict):
            return managed
    return None


def _tools_payload(config):
    """The ``tools`` section a push sends, or None: the managed-tools switch
    only. The other stored tools sections are not sent, and they can hold
    credentials."""
    managed = stored_managed_tools(config)
    return None if managed is None else {"managed": copy.deepcopy(managed)}


def _managed_models_payload(org_id, config, *, with_upstream_keys=True):
    """The managed_models section a push of ``config`` sends, or None.

    Upstream keys are push-only: one stored in the section is never sent,
    and the org's active keys from the vault are added only when
    ``with_upstream_keys`` (a push or the bulk sync, never a save-time
    validation) and the org or its rollout candidate opts in. The stored
    section is never changed.

    On a push, a stored section the contract refuses is left out and logged
    by field location, so the org's other config still syncs (as it did
    before this section was pushed); a save-time validation keeps it, so the
    save is refused and names the field.
    """
    stored = getattr(config, "managed_models", None)
    if stored is None:
        stored = {}
    if not isinstance(stored, dict):
        return None
    stored_keys = _section_present(stored, _UPSTREAM_KEYS_INPUTS)
    section = {k: v for k, v in stored.items() if k not in stored_keys}
    if stored_keys:
        logger.warning(
            "managed_upstream_keys_in_config_ignored",
            org_id=str(org_id),
            fields=[f"managed_models.{key}" for key in stored_keys],
        )
    section = _floored_estimate(section)
    from agentcc.services.managed_models_default import hosted_managed_models_deployment

    if hosted_managed_models_deployment():
        # Hosted/cloud deployments keep managed models always enabled without
        # requiring a DB migration for legacy {} or {"enabled": false} rows.
        section = {**section, "enabled": True}
    if not with_upstream_keys:
        return section or None
    try:
        GatewayManagedModelsConfig.model_validate(section)
    except ValidationError as e:
        logger.warning(
            "managed_models_section_dropped",
            org_id=str(org_id),
            fields=sorted(
                {".".join(str(part) for part in err["loc"]) for err in e.errors()}
            ),
        )
        if hosted_managed_models_deployment():
            section = {"enabled": True}
        else:
            return None
    # The section can be empty here and still need keys: a rollout candidate
    # that opts in reads the org's own upstream keys.
    if not _managed_models_enabled(config):
        return section or None
    upstream_keys = _assemble_managed_upstream_keys(org_id)
    if not upstream_keys:
        return section or None
    # A new dict: the keys must never reach the model instance that is saved.
    return {**section, "upstream_keys": upstream_keys}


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


def refuse_new_routing_secrets(routing, stored_routing):
    """Refuse a save that changes routing to one holding an upstream key in
    its rollout candidate. One already stored does not block a save that
    leaves routing alone: no push sends it."""
    if routing == stored_routing:
        return
    if paths := push_only_secret_paths(routing=routing):
        raise SecretInConfig(paths)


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


_UPSTREAM_KEYS_INPUTS = field_input_names(GatewayManagedModelsConfig, "upstream_keys")

_IDENTITY_GRANTS_INPUTS = field_input_names(GatewayIdentityConfig, "delegated_grants")

_IDENTITY_IDP_INPUTS = field_input_names(GatewayIdentityConfig, "idp")

_IDP_SECRET_INPUTS = field_input_names(GatewayIdentityIdPConfig, "client_secret")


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


def push_seat_bundle_key_metadata(org_id, user_id=None) -> int:
    """Record a seat bundle metadata change for observability (no-op push).

    ``agentcc-gateway`` strictly rejects ``bundle_*`` and ``billing_mode`` on
    both ``POST /-/keys`` (400 ``reserved_metadata``) and ``PUT /-/keys/{id}``
    (409 ``reserved_metadata``), while ``POST /-/keys/sync`` is additive-only
    (leaving existing keys untouched). Authoritative per-seat bundle metadata
    therefore flows exclusively via the gateway's periodic control-plane bulk
    pull (``GET /agentcc/api-keys/bulk/`` -> ``gateway_key_payload``, bounded
    to <= 60s via ``BoundKeySyncInterval``), while urgent revocations are
    pushed immediately via ``POST /-/bundle/revoke``.

    This hook intentionally performs zero ``PUT /-/keys/{id}`` calls so seat
    transitions never trigger 409 storms or outbox pileups.
    """
    from django.apps import apps

    if not org_id or not apps.ready or not apps.is_installed("ee.cloud.control_plane"):
        return 0

    logger.info(
        "seat_bundle_key_metadata_deferred_to_bulk_pull",
        org_id=str(org_id),
        user_id=str(user_id or ""),
        max_propagation_seconds=60,
    )
    return 0
