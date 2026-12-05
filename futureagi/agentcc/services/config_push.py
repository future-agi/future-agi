"""
Config Push Service — pushes per-org configs from Django to the Go gateway.
Called when org configs are created, activated, or deleted.
"""

import copy
import functools
import math
import uuid
from typing import Any

import httpx
import structlog
from django.conf import settings as django_settings
from pydantic import ValidationError
from rest_framework.renderers import JSONRenderer

from agentcc.contracts.gateway_admin import (
    AlertChannelConfig as GatewayAlertChannelConfig,
)
from agentcc.contracts.gateway_admin import AlertRuleConfig as GatewayAlertRuleConfig
from agentcc.contracts.gateway_admin import GuardrailConfig as GatewayGuardrailConfig
from agentcc.contracts.gateway_admin import (
    KeyGuardrailPolicy as GatewayKeyGuardrailPolicy,
)
from agentcc.contracts.gateway_admin import OrgConfig as GatewayOrgConfig
from agentcc.contracts.gateway_admin import ProviderConfig as GatewayProviderConfig
from agentcc.guardrail_config_validation import (
    BUILTIN_CONFIG_ALIASES,
    BUILTIN_CONFIG_NAMES,
)
from agentcc.guardrail_settings import normalize_saved_guardrail_settings
from agentcc.models import AgentccOrgConfig
from agentcc.org_config_defaults import normalize_cache_config
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from tfc.temporal.drop_in import temporal_activity
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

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

_PROVIDER_CREDENTIAL_ALIASES = {
    "access_key": "aws_access_key_id",
    "secret_key": "aws_secret_access_key",
    "region": "aws_region",
}


def _contract_input_names(contract_model):
    names = set(contract_model.model_fields)
    for field in contract_model.model_fields.values():
        if field.alias:
            names.add(field.alias)
        validation_alias = field.validation_alias
        if validation_alias is None:
            continue
        choices = getattr(validation_alias, "choices", (validation_alias,))
        names.update(choice for choice in choices if isinstance(choice, str))
    return frozenset(names)


_PROVIDER_INPUT_FIELDS = _contract_input_names(GatewayProviderConfig)
_ALERT_RULE_INPUT_FIELDS = _contract_input_names(GatewayAlertRuleConfig)
_ALERT_CHANNEL_INPUT_FIELDS = _contract_input_names(GatewayAlertChannelConfig)

# Keys the Monitoring UI stores on alert rules/channels to drive its own
# rendering (severity chip, Active/Disabled status). The gateway has no
# equivalent, so they are projected out here — and not logged, because they are
# expected rather than a misconfiguration.
_UI_ONLY_ALERTING_KEYS = frozenset({"enabled", "severity", "severity_filter"})


class UnsupportedProviderCredentialFields(ValueError):
    def __init__(self, provider_name, fields):
        self.provider_name = provider_name
        self.fields = tuple(sorted(fields))
        super().__init__(
            "Unsupported gateway credential fields for provider "
            f"{provider_name}: {', '.join(self.fields)}"
        )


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
    if not isinstance(raw, list | tuple):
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
        return

    # Bulk-load policies and decrypt their credential blobs
    if policies is None:
        policies = AgentccGuardrailPolicy.no_workspace_objects.filter(
            id__in=policy_ids, organization_id=org_id, deleted=False
        ).only("id", "encrypted_check_configs")
    else:
        policies = (
            policy
            for policy in policies
            if str(policy.id) in policy_ids
            and str(policy.organization_id) == str(org_id)
            and not policy.deleted
        )
    decrypted_map = {}  # {policy_id: {check_name: {key: value}}}
    for policy in policies:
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
        if not pid or not check_name or not isinstance(cfg, dict):
            continue
        policy_secrets = decrypted_map.get(pid, {})
        check_secrets = policy_secrets.get(check_name, {})
        for key, value in list(cfg.items()):
            if value == ENCRYPTED_SENTINEL:
                if key in check_secrets:
                    cfg[key] = check_secrets[key]
                else:
                    # No decrypted value available — remove sentinel
                    del cfg[key]


def _guardrail_config(check):
    """Only objects can be inspected by the credential extraction boundary."""
    config = check.get("config", {})
    if not isinstance(config, dict):
        raise OrgConfigRejected(
            "The gateway cannot accept this config. "
            "Guardrail check config must be a JSON object."
        )
    return config


def validate_guardrail_representations(guardrails):
    """Validate retained input, including collections not selected for projection."""
    allowed = _contract_input_names(GatewayGuardrailConfig) | {
        "rules",
        "enabled",
        "_meta",
    }
    if (
        not isinstance(guardrails, dict)
        or set(guardrails) - allowed
        or ("_meta" in guardrails and not isinstance(guardrails["_meta"], str))
    ):
        raise OrgConfigRejected(
            "The gateway cannot accept this config. Unsupported guardrail fields."
        )
    for field in ("checks", "rules"):
        if field not in guardrails:
            continue
        collection = guardrails[field]
        if collection is None:
            # A null collection has no retained checks; a null check config is
            # different and is always rejected by _guardrail_config below.
            continue
        if field == "checks" and isinstance(collection, dict):
            items = collection.items()
        elif isinstance(collection, list):
            items = (
                (check.get("name") if isinstance(check, dict) else None, check)
                for check in collection
            )
        else:
            raise OrgConfigRejected(
                "The gateway cannot accept this config. Invalid guardrail collection."
            )
        for name, check in items:
            if (
                field == "checks"
                and isinstance(collection, dict)
                and not isinstance(check, dict)
            ):
                # This nonempty map is always selected, and the projection keeps
                # malformed values visible for the gateway contract to reject.
                continue
            if not isinstance(check, dict) or not isinstance(name, str) or not name:
                raise OrgConfigRejected(
                    "The gateway cannot accept this config. Guardrail checks must be named objects."
                )
            _guardrail_config(check)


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

    validate_guardrail_representations(guardrails_data)
    guardrails_data = normalize_saved_guardrail_settings(copy.deepcopy(guardrails_data))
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
            cfg = _guardrail_config(rule)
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

    # Empty checks can coexist with active legacy rules (toggle-guardrail).
    if isinstance(raw_checks, dict) and (raw_checks or not rules):
        # Inject decrypted guardrail credentials (replaces __encrypted__ sentinels)
        _inject_guardrail_credentials(raw_checks, org_id, policies=policies)

        checks = {}
        for name, check_data in raw_checks.items():
            registry_name = _RULE_TO_REGISTRY.get(name, name)
            if not isinstance(check_data, dict):
                # Keep malformed checks visible to contract validation.
                checks[registry_name] = check_data
                continue
            cfg = _guardrail_config(check_data)
            provider = (
                check_data.get("provider")
                or _RULE_PROVIDER_DEFAULTS.get(name)
                or _RULE_PROVIDER_DEFAULTS.get(registry_name)
            )
            if provider and "provider" not in cfg:
                cfg["provider"] = provider
            _normalize_eval_ids(cfg)
            # Dict checks already use the gateway contract: missing options must
            # retain Go zero values rather than acquiring legacy-list defaults.
            projected = {"config": cfg}
            for field in ("enabled", "action"):
                if field in check_data:
                    projected[field] = check_data[field]
            for field in ("confidence_threshold", "confidenceThreshold", "threshold"):
                if field in check_data:
                    projected["confidence_threshold"] = check_data[field]
                    break
            checks[registry_name] = projected
        if org_id and isinstance(checks.get("futureagi-eval"), dict):
            _inject_fi_credentials(checks, org_id)
        result = {
            "checks": checks,
            "fail_open": guardrails_data.get(
                "fail_open", guardrails_data.get("failOpen", False)
            ),
            "pipeline_mode": guardrails_data.get(
                "pipeline_mode", guardrails_data.get("pipelineMode", "parallel")
            ),
        }
        timeout_ms = guardrails_data.get("timeout_ms", guardrails_data.get("timeoutMs"))
        if timeout_ms is not None:
            result["timeout_ms"] = timeout_ms
        return result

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

    # Inject decrypted guardrail credentials before transformation
    _inject_guardrail_credentials(rules, org_id, policies=policies)

    checks = {}
    for rule in rules:
        rule_name = rule.get("name", "")
        registry_name = _RULE_TO_REGISTRY.get(rule_name, rule_name)
        cfg = _guardrail_config(rule)
        if rule_name in _RULE_PROVIDER_DEFAULTS and "provider" not in cfg:
            cfg["provider"] = _RULE_PROVIDER_DEFAULTS[rule_name]
        _normalize_eval_ids(cfg)
        checks[registry_name] = {
            "enabled": rule.get("enabled", True),
            "action": rule.get("action", "block"),
            "confidence_threshold": rule.get("threshold", 0.8),
            "config": cfg,
        }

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


def _normalize_url(url):
    """Strip trailing slash and lowercase scheme+host for comparison."""
    if not url or not isinstance(url, str):
        return ""
    return url.strip().rstrip("/").lower()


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

    cfg = _guardrail_config(fi_check)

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
    cfg.setdefault("base_url", django_settings.BASE_URL)
    fi_check["config"] = cfg

    targets_local_platform = _normalize_url(cfg.get("base_url")) == _normalize_url(
        django_settings.BASE_URL
    )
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
        if org_key:
            cfg["api_key"] = org_key.api_key
            cfg["secret_key"] = org_key.secret_key
            logger.info(
                "fi_credentials_injected",
                org_id=str(org_id),
            )
        else:
            logger.warning(
                "fi_credentials_not_found",
                org_id=str(org_id),
            )
    except Exception:
        logger.warning(
            "fi_credentials_inject_failed",
            org_id=str(org_id),
            exc_info=True,
        )


def _normalize_provider_credentials(provider_name, decrypted):
    normalized = {}
    unsupported = []
    for key, value in decrypted.items():
        if value in (None, ""):
            continue
        canonical_key = _PROVIDER_CREDENTIAL_ALIASES.get(key, key)
        if canonical_key in GatewayProviderConfig.model_fields:
            normalized[canonical_key] = value
        else:
            unsupported.append(key)

    if unsupported:
        raise UnsupportedProviderCredentialFields(provider_name, unsupported)
    return normalized


def _normalize_provider_extra_config(provider_name, extra_config):
    if not isinstance(extra_config, dict):
        return {}

    normalized = {}
    ignored = []
    for key, value in extra_config.items():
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


def _assemble_providers(org_id):
    """Build providers dict from AgentccProviderCredential rows for an org."""
    from agentcc.models.provider_credential import AgentccProviderCredential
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
                provider=cred.provider_name,
            )
            continue

        try:
            raw = {
                **_normalize_provider_extra_config(
                    cred.provider_name, cred.extra_config
                ),
                **_normalize_provider_credentials(cred.provider_name, decrypted),
                "base_url": cred.base_url,
                "api_format": cred.api_format,
                "models": cred.models_list,
                "enabled": True,
                "timeout": cred.default_timeout_seconds,
                "max_concurrent": cred.max_concurrent,
                "conn_pool_size": cred.conn_pool_size,
            }
            providers[cred.provider_name] = GatewayProviderConfig.model_validate(
                raw
            ).model_dump(by_alias=True, exclude_none=True)
        except UnsupportedProviderCredentialFields as e:
            logger.warning(
                "provider_credential_unsupported_fields",
                org_id=str(org_id),
                provider=cred.provider_name,
                fields=list(e.fields),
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


def _transform_budgets(budgets):
    """Normalize control-plane budget action modes into gateway hard flags."""
    if not budgets or not isinstance(budgets, dict):
        return budgets

    result = {**budgets}

    flat_org_budget = result.get("org_limit")
    if isinstance(flat_org_budget, dict):
        if flat_org_budget.get("limit") is not None:
            result["org_limit"] = flat_org_budget["limit"]
        if flat_org_budget.get("period"):
            result["org_period"] = flat_org_budget["period"]

        normalized_action = _extract_budget_action(flat_org_budget)
        if normalized_action:
            result["action"] = normalized_action
            result["hard_limit"] = normalized_action == "block"
        elif "hard" in flat_org_budget and "hard_limit" not in result:
            result["hard_limit"] = bool(flat_org_budget["hard"])

    flat_hard_budget = result.get("hard_limit")
    if isinstance(flat_hard_budget, dict):
        if "org_limit" not in result and flat_hard_budget.get("limit") is not None:
            result["org_limit"] = flat_hard_budget["limit"]
        if "org_period" not in result and flat_hard_budget.get("period"):
            result["org_period"] = flat_hard_budget["period"]

        normalized_action = _extract_budget_action(flat_hard_budget)
        if normalized_action:
            result["action"] = normalized_action
            result["hard_limit"] = normalized_action == "block"
        elif "hard" in flat_hard_budget:
            result["hard_limit"] = bool(flat_hard_budget["hard"])

    for org_key in ("organization", "org"):
        org_budget = result.get(org_key)
        if not isinstance(org_budget, dict):
            continue

        if "org_limit" not in result and org_budget.get("limit") is not None:
            result["org_limit"] = org_budget["limit"]
        if "org_period" not in result and org_budget.get("period"):
            result["org_period"] = org_budget["period"]

        normalized_action = _extract_budget_action(org_budget)
        if normalized_action:
            result["action"] = normalized_action
            result["hard_limit"] = normalized_action == "block"
        elif "hard" in org_budget and "hard_limit" not in result:
            result["hard_limit"] = bool(org_budget["hard"])
        break

    top_level = _normalize_budget_action(result, "hard_limit")
    if isinstance(top_level, dict):
        result = top_level

    for level_key in ("teams", "users", "keys", "tags"):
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


def _build_payload(org_id, config):
    """Build the config payload for the gateway, assembling providers from credentials."""
    policies = _load_guardrail_policies(org_id)
    guardrails = _transform_guardrails(
        config.guardrails, org_id=org_id, policies=policies
    )
    key_policies = _build_key_policies(org_id, policies)
    if key_policies:
        guardrails = {**(guardrails or {"checks": {}}), "key_policies": key_policies}
    payload = {
        "providers": _assemble_providers(org_id),
        "guardrails": guardrails,
        "routing": config.routing,
        "cache": normalize_cache_config(config.cache),
        "rate_limiting": config.rate_limiting,
        "budgets": _transform_budgets(config.budgets),
        "cost_tracking": config.cost_tracking,
        "ip_acl": config.ip_acl,
        "alerting": _normalize_alerting(config.alerting),
        "privacy": config.privacy,
        "tool_policy": config.tool_policy,
        "mcp": config.mcp,
        "a2a": config.a2a,
        "audit": config.audit,
        "model_database": config.model_database,
        "model_map": config.model_map,
    }
    if key_policies:
        return _transport_key_configs(org_id, payload, key_policies)
    return GatewayOrgConfig.model_validate(payload).model_dump(
        by_alias=True,
        exclude_none=True,
    )


class OrgConfigRejected(ValueError):
    """The gateway contract does not accept an org config."""


def validate_org_config(config):
    """
    Raise OrgConfigRejected if the gateway cannot accept `config`.

    Call it before a config version becomes active. The gateway pulls every
    active config through the same contract, so a version the contract rejects
    stops that org's sync until someone repairs the row.
    """
    try:
        _build_payload(str(config.organization_id), config)
    except ValidationError as e:
        fields = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in e.errors()
        )
        raise OrgConfigRejected(
            f"The gateway cannot accept this config. {fields}"
        ) from e


def push_org_config(org_id, config):
    """
    Push an org config to the gateway.

    Args:
        org_id: Organization UUID string
        config: AgentccOrgConfig instance

    Returns:
        True on success, False on failure.
    """
    try:
        client = get_gateway_client()
        payload = _build_payload(org_id, config)
        client.set_org_config(org_id, payload)
        logger.info("config_push_success", org_id=org_id, version=config.version)
        return True
    except GatewayClientError as e:
        logger.warning("config_push_failed", org_id=org_id, error=str(e))
        return False
    except Exception as e:
        logger.warning("config_push_error", org_id=org_id, error=str(e))
        return False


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
        logger.warning("config_delete_failed", org_id=org_id, error=str(e))
        return False
    except Exception as e:
        logger.warning("config_delete_error", org_id=org_id, error=str(e))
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
            payload = _build_payload(org_id, cfg)
            client.set_org_config(org_id, payload)
            success += 1
        except GatewayClientError as e:
            logger.warning("config_push_failed", org_id=org_id, error=str(e))
            failed += 1
        except Exception as e:
            logger.warning("config_push_error", org_id=org_id, error=str(e))
            failed += 1

    logger.info("config_push_all_complete", success=success, failed=failed)


@temporal_activity(max_retries=0, time_limit=900, queue="default")
def push_all_org_configs_activity():
    """Re-sync every active org config to the gateway off the request path.

    The gateway health check dispatches this on a cold sync cache instead of
    pushing every organization's config while the user's request waits.
    """
    push_all_org_configs()
