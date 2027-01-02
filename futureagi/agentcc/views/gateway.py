import copy
import datetime
import os
import re
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import httpx
import structlog
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ViewSet

from accounts.permissions import RefusesMcpKey, RefusesSupportSession
from accounts.stream_access import (
    IncrementalStreamingHttpResponse,
    stream_while_member,
)
from agentcc.guardrail_config_validation import (
    GuardrailSecretNotKept,
    canonical_check_name,
    check_collision_error,
    guardrail_check_config_error,
    guardrails_empty_pattern_error,
    guardrails_remediation_error,
    redact_action_error,
    redact_check_error,
    restore_guardrail_config_secrets,
)
from agentcc.guardrail_settings import (
    canonical_setting_keys,
    normalize_guardrail_settings,
    normalize_saved_guardrail_settings,
    without_client_policy_refs,
)
from agentcc.mcp_features import capabilities as mcp_capabilities
from agentcc.mcp_features import tool_calls_enabled
from agentcc.mcp_release_gates import route_unavailable
from agentcc.mcp_settings import (
    MCPCredentialNotKept,
    MCPTextRefused,
    masked_mcp_settings,
    mcp_server_with_saved_credentials,
    mcp_server_with_unsent_credentials,
    mcp_with_saved_credentials,
)
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.models.request_log import AgentccRequestLog
from agentcc.models.request_metric_bucket import AgentccRequestMetricBucket
from agentcc.org_config_defaults import (
    cache_default_ttl_error,
    cache_semantic_threshold_error,
    default_cost_tracking_config,
    normalize_cost_tracking_config,
)
from agentcc.permissions import (
    GatewaySettingsWritePermissionMixin,
    IsOrganizationViewerOrAbove,
    IsOrgGatewayAdmin,
    check_managed_switch_access,
    check_managed_tools_access,
    check_rollout_access,
    is_gateway_admin,
    require_credit_admin,
)
from agentcc.request_log_scope import reads_organization_request_logs
from agentcc.serializers.contracts import (
    AgentccEmptyRequestSerializer,
    AgentccErrorResponseSerializer,
    AgentccListResultResponseSerializer,
    GatewayAlertChannelTestRequestSerializer,
    GatewayAlertChannelTestResponseSerializer,
    GatewayAlertChannelUpdateRequestSerializer,
    GatewayBatchCancelResponseSerializer,
    GatewayBatchDetailResponseSerializer,
    GatewayBatchRequestSerializer,
    GatewayBatchSubmitRequestSerializer,
    GatewayBatchSubmitResponseSerializer,
    GatewayBudgetRemoveRequestSerializer,
    GatewayBudgetSetRequestSerializer,
    GatewayConfigPatchRequestSerializer,
    GatewayConfigResponseSerializer,
    GatewayDetailResponseSerializer,
    GatewayHealthErrorResponseSerializer,
    GatewayHealthResponseSerializer,
    GatewayListResponseSerializer,
    GatewayMCPGuardrailsUpdateRequestSerializer,
    GatewayMCPPromptGetRequestSerializer,
    GatewayMCPPromptGetResponseSerializer,
    GatewayMCPResourceReadRequestSerializer,
    GatewayMCPResourceReadResponseSerializer,
    GatewayMCPServedToolsQuerySerializer,
    GatewayMCPServedToolsResponseSerializer,
    GatewayMCPServerRemoveRequestSerializer,
    GatewayMCPServerUpdateRequestSerializer,
    GatewayMCPServerUpdateResponseSerializer,
    GatewayMCPStatusResponseSerializer,
    GatewayMCPToolTestRequestSerializer,
    GatewayMCPToolTestResponseSerializer,
    GatewayMutationResponseSerializer,
    GatewayNamedConfigRequestSerializer,
    GatewayNameRequestSerializer,
    GatewayPlaygroundTestRequestSerializer,
    GatewayPlaygroundTestResponseSerializer,
    GatewayProvidersResponseSerializer,
    GatewayProviderUpdateRequestSerializer,
    GatewayToggleGuardrailRequestSerializer,
)
from agentcc.serializers.org_config import (
    InvalidKeyPolicy,
    MissingEvalId,
    MissingGuardrailCredentials,
    allow_server_removal,
    changed_mcp_server_error,
    connector_server_removal,
    futureagi_checks,
    ip_acl_error,
    mcp_server_id_error,
    mcp_with_virtual_server_ids,
    prepare_guardrail_eval_ids,
    prepare_inline_policy_eval_ids,
    privacy_patterns_error,
    validate_guardrail_credentials,
    validate_inline_key_policies,
)
from agentcc.serializers.provider_credential import (
    AWS_ACCESS_KEY_ID_NAMES,
    AWS_KEY_NAMES,
    AWS_SECRET_ACCESS_KEY_NAMES,
    AWS_SESSION_TOKEN_NAMES,
    REENTER_KEY_FOR_DESTINATION,
    ProviderBaseURLField,
    allows_keyless_system_one,
    api_key_text_error,
    aws_key_id_error,
    aws_key_pair_error,
    changes_destination,
    cohere_compatibility_format_error,
    credential_name_error,
    credential_type_error,
    extra_config_type_error,
    holds_aws_key_pair,
    holds_saved_credentials,
    masked_value_error,
    not_finite_error,
    nul_character_error,
    out_of_range_error,
    passes_unknown_options,
    saved_credentials,
    sends_new_aws_key_id,
    stated_api_path_prefix,
    unencodable_text_error,
    validated_service_account_json,
)
from agentcc.services import connector_catalog, mcp_admin
from agentcc.services.alert_channels import (
    edit_alert_channel,
    send_stored_channel_test,
    without_removed_channels,
)
from agentcc.services.approval_store import (
    NO_STORE_CODE,
    NO_STORE_MESSAGE,
    approval_store,
    refused_switch_on,
)
from agentcc.services.budget_periods import effective_budget_periods
from agentcc.services.budget_validation import (
    budget_hard_limit_error,
    budget_keys_note,
    budget_keys_validation_error,
    budget_limits_error,
)
from agentcc.services.cap_ledger_status import require_cap_ledger_for_activation
from agentcc.services.config_licence import require_licence_to_turn_on
from agentcc.services.config_push import (
    _RULE_TO_REGISTRY,
    GATEWAY_SYNC_WARNING,
    SecretInConfig,
    error_log_fields,
    kept_extra_config_secrets,
    lock_org_payload,
    measure_org_payload,
    org_config_delivery,
    provider_left_out_reason,
    provider_write_error,
    push_all_org_configs_activity,
    push_only_secret_paths,
    push_org_config,
    refuse_new_routing_secrets,
    resolve_org_log_storage_mode,
    validate_org_config,
)
from agentcc.services.config_sync_receipts import collect_sync_warnings
from agentcc.services.config_values import reject_changed_bad_values
from agentcc.services.connector_virtual_bundles import virtual_servers_enabled
from agentcc.services.credential_manager import (
    CREDENTIAL_FIELD_SPELLINGS,
    SECRET_CREDENTIAL_FIELDS,
    STORED_CREDENTIAL_FIELDS,
    secret_keys_in,
)
from agentcc.services.delegated_availability import (
    console_batch_submission_available,
    unavailable_response,
)
from agentcc.services.failed_attempts import failures_saved_by_another_provider
from agentcc.services.gateway_admin import mcp as gateway_mcp_admin
from agentcc.services.gateway_client import (
    AGENTCC_GATEWAY_URL,
    GatewayClientError,
    GatewaySilentError,
    get_gateway_client,
)
from agentcc.services.gateway_runtime import (
    extract_gateway_surface_capabilities,
    hosted_profile_from_env,
    probe_gateway_runtime_capabilities,
)
from agentcc.services.guardrail_mistakes import guardrail_notes, new_check_error
from agentcc.services.guardrail_sync import (
    ActiveVersionConflictError,
    lock_active_org_config,
    lock_ui_guardrails_policy,
    mirror_quick_editor_checks,
    org_config_versions,
    policy_owner_for_check,
    strip_guardrails_internal_keys,
    submitted_guardrail_secret_keys,
)
from agentcc.services.log_mode_offer import refuse_mode_not_offered
from agentcc.services.managed_connector_catalog import (
    mcp_managed_server_entry_error,
    mcp_managed_servers_write_error,
)
from agentcc.services.managed_models_default import (
    enforce_managed_models_enabled,
    ensure_first_org_config,
    hosted_managed_models_deployment,
    initial_managed_models,
)
from agentcc.services.managed_tool_usage import tool_policy_switch_error
from agentcc.services.mcp_console_save import prepared_mcp
from agentcc.services.mcp_credentials import (
    MCPCredentialError,
    console_server_entry,
    revoke_server_credentials,
    sent_servers,
    vault_sent_tokens,
    vault_write,
    without_kept_secret,
)
from agentcc.services.mcp_default_server import is_connector
from agentcc.services.mcp_plan_limit import enforce_mcp_server_limit
from agentcc.services.mcp_server_health import server_status
from agentcc.services.mcp_tool_stats import with_tool_stats
from agentcc.services.org_budget import ORG_BUDGET_LEVELS, settle_org_budget
from agentcc.services.org_config_secrets import (
    MASKED_SECTIONS,
    contains_plaintext_guardrail_secret,
    mask_org_config_secrets,
    refuse_ciphertext,
    refuse_control_characters,
    restore_mcp_secrets,
    restore_mcp_server_secrets,
    restore_org_config_secrets,
)
from agentcc.services.org_config_service import get_or_create_org_config
from agentcc.services.org_config_writer import (
    is_gateway_synced,
    lock_org,
    write_config_version_with,
)
from agentcc.services.outbound_settings import (
    Lookups,
    alert_rule_windows_error,
    alerting_settings_error,
    guardrail_secret_reference_error,
    guardrail_settings_error,
)
from agentcc.services.playground_stream import relay_chat_stream, sse
from agentcc.services.provider_key_hint import (
    added_by_role,
    carry_key_hint,
    make_key_hint,
    public_key_hint,
    strip_key_hint,
    with_key_hint,
)
from agentcc.services.provider_label import MANAGED
from agentcc.services.request_tag_budgets import (
    older_gateway_note,
    save_tag_budgets,
    waiting_tag_budgets,
)
from agentcc.services.retention import (
    log_retention_state,
    save_entered_retention,
    without_cleared_days,
)
from agentcc.services.routing_key_rules import (
    UnsupportedRoutingKey,
    check_routing_keys,
    routing_key_warnings,
    with_rejection_param,
)
from agentcc.services.settings_errors import (
    GATEWAY_FAILED,
    GATEWAY_SILENT,
    READ_FAILED,
    SAVE_FAILED,
    SettingsRefused,
    failure_response,
    log_failure,
)
from agentcc.services.url_safety import ensure_provider_base_url_allowed
from model_hub.services.gateway_provider_keys import (
    DISCOVERY_EXTRA_CONFIG_KEYS,
    clear_discovery_result,
)
from tfc.constants.roles import OrganizationRoles
from tfc.ee_gating import EEFeature
from tfc.permissions.rbac import _is_workspace_bound_key
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import (
    _reads_every_workspace,
    reads_no_workspace_rows,
    workspace_q,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# The forms of batch IDs the gateway accepts (batch.issuedBatchID and the
# delegated batch routes): "batch-" and 12 or 32 lowercase hex digits.
_BATCH_ID_FORM = re.compile(r"batch-(?:[0-9a-f]{12}|[0-9a-f]{32})")

# Never submit tenant work under the control plane's shared gateway credential
# alone. The organization comes from the request context, not a caller header.
BATCH_ORG_REQUIRED = "An organization is required for batch requests"

# Cancelling takes the role that may submit a batch: an organization Owner or
# Admin (is_gateway_admin). Reading a batch stays open to the organization.
BATCH_CANCEL_ADMIN = "Only an organization Owner or Admin can cancel a batch."

BATCH_NOT_CONFIRMED = (
    "The gateway could not confirm the batch was accepted. "
    "If a batch ID is shown, look it up before submitting again; "
    "another submission may run the same work twice."
)


_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING
_CONFIG_CHANGED_MESSAGE = (
    "These settings changed after you opened them, so your change was not saved. "
    "Check the latest values, then make your change again."
)
SAVE_FAILED_MESSAGE = "The config could not be saved. Check the values and retry."

# What update-provider answers when the request keeps part of the saved
# credentials (no key sent, or only part of the AWS keys) and they cannot be
# decrypted, so nothing can be kept or merged.
SAVED_CREDENTIALS_UNREADABLE = (
    "The saved credentials cannot be read, so nothing of them can be kept. "
    "Send the full key (for AWS, the access key ID and secret access key) "
    "to replace them."
)

# What update-config answers when a guardrails patch leaves fail_open or
# pipeline_mode ambiguous or of the wrong kind.
GUARDRAIL_SETTINGS_REFUSED = (
    "guardrails: fail_open must be true or false and pipeline_mode parallel "
    "or sequential, each sent under one spelling."
)


class _ServerNotFound(SettingsRefused):
    """remove-mcp-server names a server the active config does not hold."""


class _ServerIdTaken(SettingsRefused):
    """update-mcp-server is to add a server under an ID that is in use."""


def _mcp_servers(config) -> dict[str, Any]:
    mcp = config.mcp if config is not None else None
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    return servers if isinstance(servers, dict) else {}


def _has_vault_credential(server: object) -> bool:
    credential = server.get("credential") if isinstance(server, dict) else None
    return isinstance(credential, dict) and bool(credential.get("credential_id"))


# Each AWS credential's names in the encrypted credentials, contract name
# first.
_AWS_KEY_SPELLINGS = (
    AWS_ACCESS_KEY_ID_NAMES,
    AWS_SECRET_ACCESS_KEY_NAMES,
    AWS_SESSION_TOKEN_NAMES,
    ("aws_region", "region"),
)


def _fold_credential_spellings(provider_config):
    """``provider_config`` with each credential under its own field name.

    A key sent as apiKey, awsSecretAccessKey or another spelling the gateway
    contract reads would otherwise land in plain-text extra_config. The field
    name wins when both are sent, as it does in the contract.
    """
    config = dict(provider_config)
    for spelling, field in CREDENTIAL_FIELD_SPELLINGS.items():
        if spelling != field and spelling in config:
            value = config.pop(spelling)
            config.setdefault(field, value)
    return config


# Vertex AI multi-region locations, served from aiplatform.{eu|us}.rep.googleapis.com
# rather than a {region}-aiplatform.googleapis.com host.
_VERTEX_MULTI_REGION_LOCATIONS = frozenset({"eu", "us"})


def _prepare_vertex_provider_config(provider_config):
    """Build a Vertex endpoint from validated GCP fields, never from a supplied URL."""
    config = dict(provider_config)
    raw_key = config.get("service_account_json")
    if raw_key is not None:
        config["service_account_json"] = validated_service_account_json(raw_key)

    project = str(config.pop("gcp_project", "") or "").strip()
    location = str(config.pop("gcp_location", "") or "").strip()
    if not re.fullmatch(r"[a-z][a-z0-9-]{4,62}", project):
        raise ValueError("Enter a valid Google Cloud project ID.")
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,62}", location):
        raise ValueError("Enter a valid Vertex AI location.")
    if location == "global":
        host = "aiplatform.googleapis.com"
    elif location in _VERTEX_MULTI_REGION_LOCATIONS:
        host = f"aiplatform.{location}.rep.googleapis.com"
    else:
        host = f"{location}-aiplatform.googleapis.com"
    config["base_url"] = (
        f"https://{host}/v1beta1/projects/{project}/locations/{location}"
    )
    config["api_format"] = "gemini"
    config.pop("api_key", None)
    return config


# Public-facing URL shown to users in the dashboard (e.g. https://gateway.futureagi.com).
# Falls back to AGENTCC_GATEWAY_URL if not set.
AGENTCC_GATEWAY_PUBLIC_URL = (
    os.environ.get("AGENTCC_GATEWAY_PUBLIC_URL", "") or AGENTCC_GATEWAY_URL
)

GATEWAY_BAD_REQUEST_RESPONSES = {
    400: AgentccErrorResponseSerializer,
}
GATEWAY_NOT_FOUND_RESPONSES = {
    404: AgentccErrorResponseSerializer,
}
# The gateway's not-found codes for a served-tools filter value the
# organization does not have.
MCP_SERVED_TOOLS_UNKNOWN_FILTER = {
    "virtual_server_not_found": "The virtual server was not found.",
    "key_not_found": "The API key was not found.",
    "server_not_found": "The MCP server was not found.",
}
GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES = {
    **GATEWAY_BAD_REQUEST_RESPONSES,
    **GATEWAY_NOT_FOUND_RESPONSES,
}

_BUDGET_LEVEL_KEY_ALIASES = {
    "orgLimit": "org_limit",
    "hardLimit": "hard_limit",
    "perKey": "per_key",
    "perUser": "per_user",
    "perModel": "per_model",
}


def _normalize_budget_level_key(level):
    if not isinstance(level, str):
        return level
    return _BUDGET_LEVEL_KEY_ALIASES.get(level, level)


def _set_budget_level_config(budgets, level, budget_config):
    """
    Return budgets with one level set and enforcement switched on.

    The gateway enforces an org's budgets only while budgets.enabled is true,
    so setting a limit also turns enforcement on: the first limit an org sets
    applies from then on, even when its budgets started out disabled. Which
    organization-wide budget is in force: org_budget.settle_org_budget.
    """
    if not isinstance(budgets, dict):
        budgets = {}
    else:
        budgets = {**budgets}

    normalized_level = _normalize_budget_level_key(level)
    if normalized_level != level:
        budgets.pop(level, None)
    budgets[normalized_level] = budget_config
    budgets["enabled"] = True
    return budgets


def _remove_budget_level_config(budgets, level):
    if not isinstance(budgets, dict):
        return budgets

    updated = {**budgets}
    normalized_level = _normalize_budget_level_key(level)
    updated.pop(level, None)
    updated.pop(normalized_level, None)
    return updated


def _validate_guardrail_edit(
    updater: Callable[[AgentccOrgConfig], None],
    *,
    on_validated: Callable[[object, AgentccOrgConfig], None] | None = None,
) -> Callable[[AgentccOrgConfig], None]:
    def checked(cfg: AgentccOrgConfig) -> None:
        # The updater runs under the active version's lock and edits in place.
        previous = copy.deepcopy(cfg.guardrails)
        updater(cfg)
        prepare_guardrail_eval_ids(
            futureagi_checks(previous), futureagi_checks(cfg.guardrails)
        )
        prepare_inline_policy_eval_ids(previous, cfg.guardrails)
        validate_guardrail_credentials(
            previous,
            cfg.guardrails,
            organization_id=cfg.organization_id,
        )
        if on_validated is not None:
            on_validated(previous, cfg)

    return checked


def _guardrail_rule_slot(
    guardrails: dict[str, Any], name: str, changes: dict[str, Any]
) -> tuple[str, list[dict[str, Any]], int]:
    checks = guardrails.get("checks")
    raw_rules = guardrails.get("rules")
    rules: list[dict[str, Any]] = raw_rules if isinstance(raw_rules, list) else []
    canonical = canonical_check_name(name)
    if isinstance(checks, list) and checks:
        # Push runs only this list while it is non-empty and ignores rules[],
        # so every provider's edit goes here when listed. Like push, which keys
        # rows by canonical registry name, the last matching row wins.
        for i in reversed(range(len(checks))):
            entry = checks[i]
            row_name = entry.get("name") if isinstance(entry, dict) else None
            if (
                isinstance(row_name, str)
                and canonical_check_name(row_name) == canonical
            ):
                return "checks", checks, i
        # When policy checks live in `checks` alongside standalone `rules`,
        # an existing rule in `rules` (not in `checks`) is updated in place in
        # `rules` rather than copied into `checks`.
        for r_idx in reversed(range(len(rules))):
            old_rule = rules[r_idx]
            if (
                isinstance(old_rule, dict)
                and isinstance(old_rule.get("name"), str)
                and canonical_check_name(old_rule["name"]) == canonical
            ):
                return "rules", rules, r_idx
        return "checks", checks, len(checks)
    # Use the last matching rule in `rules` so editor, update-guardrail, and
    # config push agree on the same entry when legacy duplicates exist.
    for r_idx in reversed(range(len(rules))):
        row = rules[r_idx]
        if (
            isinstance(row, dict)
            and isinstance(row.get("name"), str)
            and canonical_check_name(row["name"]) == canonical
        ):
            return "rules", rules, r_idx
    return "rules", rules, len(rules)


def _dedupe_guardrail_rows(
    rows: list[dict[str, Any]], canonical: str, keep_index: int
) -> list[dict[str, Any]]:
    """Keep a single stored entry per canonical catalog name after an edit."""
    return [
        row
        for idx, row in enumerate(rows)
        if idx == keep_index
        or not (
            isinstance(row, dict)
            and isinstance(row.get("name"), str)
            and canonical_check_name(row["name"]) == canonical
        )
    ]


def _guardrail_checks_map(guardrails):
    """
    Return the checks{} map when guardrails use the Settings editor's shape.

    The gateway contract has no rules[] next to a non-empty checks{} map (see
    config_push._transform_guardrails), so edits must go into the map.
    """
    checks = guardrails.get("checks")
    if isinstance(checks, dict) and checks:
        return checks
    return None


class _GuardrailRuleNotFound(Exception):
    """Raised when a guardrail rule removal targets a check that is not stored."""


def _remove_guardrail_rule(org, cfg: AgentccOrgConfig, guardrail_name: str) -> None:
    """Remove ``guardrail_name`` (and any alias) from every stored guardrail shape.

    Handles all three stored representations:
    - ``guardrails["rules"]`` (list, written by Add check / POST update-guardrail)
    - ``guardrails["checks"]`` (dict map, written by the Settings editor)
    - ``guardrails["checks"]`` (list, written by global policy sync — also
      removes matching checks from active SCOPE_GLOBAL policies so the next
      sync cannot restore the deleted rule)

    Raises ``_GuardrailRuleNotFound`` when the rule is absent from all shapes so
    callers never falsely report ``"removed"`` without actually changing config.
    """
    from agentcc.models.guardrail_policy import AgentccGuardrailPolicy

    guardrails = dict(cfg.guardrails) if isinstance(cfg.guardrails, dict) else {}
    canonical = canonical_check_name(guardrail_name)
    removed = False

    def _entry_matches(entry: Any) -> bool:
        return (
            isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and canonical_check_name(entry["name"]) == canonical
        )

    # 1. Remove from guardrails["rules"] list (Add check / update-guardrail).
    rules = guardrails.get("rules")
    if isinstance(rules, list):
        remaining_rules = [entry for entry in rules if not _entry_matches(entry)]
        if len(remaining_rules) != len(rules):
            guardrails["rules"] = remaining_rules
            removed = True

    # 2. Remove from guardrails["checks"] dict map.
    checks = guardrails.get("checks")
    if isinstance(checks, dict):
        next_checks = {
            key: value
            for key, value in checks.items()
            if canonical_check_name(key) != canonical
        }
        if len(next_checks) != len(checks):
            guardrails["checks"] = next_checks
            removed = True

    # 3. Remove from guardrails["checks"] list and backing SCOPE_GLOBAL policies.
    elif isinstance(checks, list):
        remaining_checks = [entry for entry in checks if not _entry_matches(entry)]
        if len(remaining_checks) != len(checks):
            policies = (
                AgentccGuardrailPolicy.no_workspace_objects.select_for_update().filter(
                    organization=org,
                    deleted=False,
                    is_active=True,
                    scope=AgentccGuardrailPolicy.SCOPE_GLOBAL,
                )
            )
            for policy in policies:
                policy_checks = policy.checks or []
                kept = [c for c in policy_checks if not _entry_matches(c)]
                if len(kept) != len(policy_checks):
                    policy.checks = kept
                    policy.save(update_fields=["checks", "updated_at"])
            guardrails["checks"] = remaining_checks
            if not remaining_checks and not guardrails.get("rules"):
                guardrails.pop("enabled", None)
            removed = True

    if not removed:
        raise _GuardrailRuleNotFound(f"Guardrail rule '{guardrail_name}' not found")

    cfg.guardrails = guardrails


def _guardrail_check_key(checks, name):
    """
    The checks{} key that `name` refers to. A rule name and its registry name
    (pii-detector / pii-detection) are the same check at the gateway, so an
    existing entry under either is reused instead of adding a duplicate.
    """
    aliases = [name, _RULE_TO_REGISTRY.get(name, name)]
    aliases += [
        rule for rule, registry in _RULE_TO_REGISTRY.items() if registry == name
    ]
    return next((alias for alias in aliases if alias in checks), name)


def _invalid_threshold_field(guardrail_config):
    """The threshold field of an update-guardrail payload outside 0..1, if any.

    A guardrail's confidence threshold is a score from 0 to 1. A value such as
    50 (meant as 50%) would never trigger, and the policy API refuses it.
    """
    for field in ("threshold", "confidence_threshold"):
        if field not in guardrail_config or guardrail_config[field] is None:
            continue
        value = guardrail_config[field]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 1
        ):
            return field
    return None


def _guardrail_check_fields(guardrail_config):
    """Map a rules-style guardrail config onto the fields a checks{} entry has."""
    fields = {
        key: guardrail_config[key]
        for key in ("enabled", "action", "confidence_threshold", "config")
        if key in guardrail_config
    }
    if "threshold" in guardrail_config:
        fields["confidence_threshold"] = guardrail_config["threshold"]
    return fields


def _refuse_policy_owned_guardrail(
    org: Any,
    guardrails: object,
    guardrail_name: str,
    *,
    target_field: str | None = None,
) -> None:
    """Raise SettingsRefused if ``guardrail_name`` is owned by a named policy."""
    owner = policy_owner_for_check(
        org, guardrails, guardrail_name, target_field=target_field
    )
    if owner is None:
        return
    _, policy_name = owner
    if policy_name:
        raise SettingsRefused(
            f"Guardrail '{guardrail_name}' is owned by policy '{policy_name}'. "
            "Edit the owning policy instead."
        )
    raise SettingsRefused(
        f"Guardrail '{guardrail_name}' is owned by a policy. "
        "Edit the owning policy instead."
    )


def _require_supported_remediation(entry, name):
    """Raise SettingsRefused if an enabled builtin check's remediation is unsupported.

    The same rule, and message, as the org-config serializer; a disabled
    check, a missing remediation and a custom check are left as they are.
    """
    if not isinstance(entry, dict):
        return
    if reason := guardrails_remediation_error({"rules": [{**entry, "name": name}]}):
        raise SettingsRefused(reason)


def _refuse_new_check_error(section, org):
    """Raise SettingsRefused if the check, as it is saved, could never match a request
    for a rule or a pattern that is new."""
    if reason := new_check_error(section, org, "config"):
        raise SettingsRefused(reason)


def _guardrail_notes_of(config):
    """What a save answers about saved checks with a mistake; nothing without one."""
    notes = guardrail_notes(config.guardrails, org_id=config.organization_id)
    return {"guardrail_notes": notes} if notes else {}


def _require_runnable_check(entry, path, name, lookups=None):
    """Raise SettingsRefused if a check left enabled has settings writes refuse.

    A stored check can predate the outbound address checks, so a change that
    keeps or turns it on checks the merged entry, not only the payload.
    Turning a check off is always allowed. ``name`` is the name the check is
    stored under. ``lookups`` is shared with the save's other checks.
    """
    if not isinstance(entry, dict) or entry.get("enabled") is False:
        return
    if reason := redact_check_error(name, entry, path):
        raise SettingsRefused(reason)
    if reason := guardrail_settings_error(
        entry, path=path, check_name=name, lookups=lookups
    ):
        raise SettingsRefused(reason)


# User-facing health-check failure text. The raw GatewayClientError carries the
# internal gateway URL and upstream response bodies; those go to the logs only.
HEALTH_CHECK_UNREACHABLE = "The gateway could not be reached."
HEALTH_CHECK_TIMED_OUT = "The gateway did not respond before the health-check timeout."
HEALTH_CHECK_UNEXPECTED = (
    "The health check could not be completed because of a server error."
)


def _test_failure(error):
    """What the person reads when a test request got no answer."""
    return GATEWAY_SILENT if isinstance(error, GatewaySilentError) else GATEWAY_FAILED


def _health_check_failure_message(error):
    cause = error.__cause__
    if isinstance(cause, httpx.TimeoutException):
        return HEALTH_CHECK_TIMED_OUT
    if isinstance(cause, httpx.TransportError):
        return HEALTH_CHECK_UNREACHABLE
    if error.status_code:
        return f"The gateway returned HTTP {error.status_code}."
    return HEALTH_CHECK_UNREACHABLE


def _build_virtual_gateway(status="healthy", health=None):
    """Build the virtual gateway dict returned by list/retrieve."""
    data = {
        "id": "default",
        "name": "Agent Command Center Gateway",
        "base_url": AGENTCC_GATEWAY_PUBLIC_URL.rstrip("/") + "/v1",
        "status": status,
    }
    if health:
        # Don't let the gateway's raw status (e.g. "ok") overwrite ours
        health.pop("status", None)
        data.update(health)
    # Set after the health payload so the gateway's answer cannot change it.
    data["delegated_batch_available"] = console_batch_submission_available()
    return data


def _normalize_circuit_state(value):
    """Canonicalise a gateway circuit-breaker state for comparisons.

    The Go gateway reports ``"half-open"`` (hyphen); older payloads and other
    callers may use ``"half_open"``, ``"HALF-OPEN"`` or ``"half open"``. All
    of those map to ``"half_open"``. Only used for comparisons; the response
    keeps the gateway's own (lower-cased) value.
    """
    if not isinstance(value, str):
        return ""
    return "_".join(value.strip().lower().replace("-", " ").replace("_", " ").split())


def _providers_in_scope(request, providers):
    """``providers`` narrowed to the ones ``request`` may look up by name.

    With a workspace: the organization-level providers and that workspace's.
    With none: every provider of the organization when the shared rule for
    reads without a workspace allows it (an organization Admin or Owner),
    else none. A provider out of scope is answered as not found.
    """
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        return providers.filter(
            Q(workspace__isnull=True) | Q(workspace_id=workspace.id)
        )
    if _reads_every_workspace(request):
        return providers
    return providers.none()


def _request_logs_in_scope(request, org, since):
    """24h request logs ``request`` may read, for the numbers of a provider."""
    queryset = AgentccRequestLog.no_workspace_objects.filter(
        organization=org,
        deleted=False,
        started_at__gte=since,
    )
    return _rows_in_scope(request, org, queryset)


def _rows_in_scope(request, org, queryset):
    """``queryset``, rows of ``org`` with a workspace or none, as ``request`` reads them.

    The gateway stores the logs and the counters with no workspace. An Owner or Admin
    reads such rows whichever workspace is selected, as on the Logs page
    (``reads_organization_request_logs``), and with them those of that workspace.
    Anyone else reads the selected workspace; the default one has the others too.
    """
    if reads_no_workspace_rows(request):
        return queryset.none()
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        if getattr(workspace, "organization_id", None) not in (None, org.id):
            return queryset.none()
        rows = workspace_q(workspace, "workspace", queryset.model)
        if reads_organization_request_logs(request):
            rows |= Q(workspace__isnull=True)
        return queryset.filter(rows)
    return queryset


def _metric_buckets_in_scope(request, org, since):
    """24h unstored-request metric buckets ``request`` may read."""
    queryset = AgentccRequestMetricBucket.no_workspace_objects.filter(
        organization=org,
        deleted=False,
        bucket_start__gte=since,
    )
    return _rows_in_scope(request, org, queryset)


def _provider_bucket_stats_rows(request, org, since, recent) -> list[dict[str, Any]]:
    """Aggregate 24h unstored metric buckets into provider summary rows."""
    # A bucket holds one minute; the one that recent falls in counts whole.
    in_recent = Q(bucket_start__gte=recent.replace(second=0, microsecond=0))
    # Alias names must not shadow AgentccRequestMetricBucket fields.
    rows = (
        _metric_buckets_in_scope(request, org, since)
        .values("provider", "workspace_id")
        .annotate(
            bucket_request_count=Sum("request_count"),
            bucket_latency_sum=Sum("latency_ms_sum"),
            bucket_error_count=Sum("error_count"),
            bucket_recent_calls=Sum("request_count", filter=in_recent),
            bucket_recent_failures=Sum("error_count", filter=in_recent),
        )
    )
    return [
        {
            "provider": row["provider"],
            "workspace_id": row["workspace_id"],
            "request_count": row["bucket_request_count"] or 0,
            "latency_sum": row["bucket_latency_sum"] or 0,
            "latency_count": row["bucket_request_count"] or 0,
            "error_count": row["bucket_error_count"] or 0,
            "recent_calls": row["bucket_recent_calls"] or 0,
            "recent_failures": row["bucket_recent_failures"] or 0,
        }
        for row in rows
    ]


def _default_workspace_ids_for_org(org) -> set[Any]:
    from accounts.models.workspace import Workspace

    rows = Workspace.no_workspace_objects.filter(organization=org, is_default=True)
    return set(rows.values_list("id", flat=True))


# A provider's status from the organization's own requests of the last 24 hours,
# as the console's Providers page and the release notes state it.
_STATUS_MIN_REQUESTS = 5
_STATUS_DEGRADED_ERROR_RATE = 10
_STATUS_UNHEALTHY_ERROR_RATE = 50
# The statuses the gateway answers a guardrail block with, the older one last.
_GUARDRAIL_BLOCK_STATUS_CODES = (403, 446)
# The error_category of a request that the organization's own limits refused.
_OWN_LIMIT_ERROR_CATEGORIES = ("budget", "rate_limit")
# "Recent failures (5 min)" on the same page.
_RECENT_CALLS_WINDOW = datetime.timedelta(minutes=5)
# The error_code of a request that the gateway answered 503 before it called a
# provider: it could not read a budget, could not run a guardrail check, or had
# no free place among the calls to that provider.
_REFUSED_BEFORE_THE_CALL_CODES = (
    "budget_state_unavailable",
    "guardrail_unavailable",
    "provider_busy",
)


def _status_from_requests(stats: dict[str, Any]) -> str:
    """The status ``_summarize_provider_stats``' numbers give a provider.

    Fewer than five requests are too few to tell and leave it healthy; the
    console shows those as "Too few requests".
    """
    if stats.get("request_count", 0) < _STATUS_MIN_REQUESTS:
        return "healthy"
    if stats["error_rate"] >= _STATUS_UNHEALTHY_ERROR_RATE:
        return "unhealthy"
    if stats["error_rate"] >= _STATUS_DEGRADED_ERROR_RATE:
        return "degraded"
    return "healthy"


def _summarize_provider_stats(
    buckets: list[dict[str, Any]],
    cred_workspace_id: Any,
    default_workspace_ids: set[Any],
) -> dict[str, Any]:
    """Aggregate 24h request-log buckets belonging to one provider row.

    A workspace-owned provider counts its own workspace's requests and those stored
    with no workspace, as the gateway stores them all: a provider's name is unique in
    its organization, so a request that names it was its own. An organization-level
    provider counts every in-scope request the caller may read.
    """
    req_count = 0
    latency_sum = 0
    latency_count = 0
    error_count = 0
    recent_calls = 0
    recent_failures = 0
    cred_is_default = (
        cred_workspace_id is not None and cred_workspace_id in default_workspace_ids
    )
    for row in buckets:
        row_ws_id = row["workspace_id"]
        if cred_workspace_id is not None:
            matches_cred_ws = row_ws_id in (None, cred_workspace_id) or (
                cred_is_default and row_ws_id in default_workspace_ids
            )
            if not matches_cred_ws:
                continue
        req_count += row["request_count"] or 0
        latency_sum += row["latency_sum"] or 0
        latency_count += row["latency_count"] or 0
        error_count += row["error_count"] or 0
        recent_calls += row["recent_calls"] or 0
        recent_failures += row["recent_failures"] or 0
    if req_count <= 0:
        return {}
    # None of the requests reached the provider: there is no latency to show.
    avg_latency_ms = round(latency_sum / latency_count, 2) if latency_count else None
    error_rate = round(error_count / req_count * 100, 2)
    return {
        "request_count": req_count,
        "avg_latency_ms": avg_latency_ms,
        "error_rate": error_rate,
        "recent_calls": recent_calls,
        "recent_failures": recent_failures,
    }


def _refuse_changed_sections(versions, active, expected_version, sections):
    """Refuse a patch made from a version whose patched sections have changed.

    The versions are compared for equality, since a rollback activates a lower
    number. A change to a section the patch leaves out is no conflict.
    """
    if active is not None and active.version == expected_version:
        return
    read = versions.filter(version=expected_version).first()

    def _section(config, name):
        value = getattr(config, name, None) or {}
        # Each save normalizes this section, which is not a user's change.
        return (
            normalize_cost_tracking_config(value) if name == "cost_tracking" else value
        )

    if read is None or any(
        _section(read, name) != _section(active, name) for name in sections
    ):
        raise ActiveVersionConflictError


def _without_nulls(section):
    """A patch section without its nulls, which delete what is stored."""
    if not isinstance(section, dict):
        return section
    return {k: _without_nulls(v) for k, v in section.items() if v is not None}


class AgentccGatewayViewSet(GatewaySettingsWritePermissionMixin, ViewSet):
    """
    Stateless proxy to the Go gateway (configured via env vars).
    No DB model — returns a virtual singleton gateway with live health.
    """

    # Keep action contracts explicit: each endpoint owns its success serializer,
    # while shared error serializers live at module level. If this file grows
    # further, split by gateway surface instead of hiding contracts in factories.
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()
    # The only request other than a read that a session support started may
    # send: it asks the gateway whether it is up, and changes nothing.
    _SUPPORT_ALLOWED_ACTIONS = frozenset({"health_check"})

    # The gateway's own configuration, and the calls that run as the
    # organization's admin on the gateway: these writes also need an
    # organization Owner or Admin. The health probe, the playground and batches
    # stay with the role GatewaySettingsWritePermissionMixin asks for.
    _ADMIN_WRITE_ACTIONS = frozenset(
        {
            "reload",
            "update_config",
            "update_provider",
            "remove_provider",
            "toggle_guardrail",
            "update_guardrail",
            "remove_guardrail",
            "set_budget",
            "remove_budget",
            "update_alert_channel",
            "test_alert_channel",
            "update_mcp_server",
            "remove_mcp_server",
            "update_mcp_guardrails",
            "test_mcp_tool",
            "read_mcp_resource",
            "get_mcp_prompt",
        }
    )

    def get_permissions(self):
        # Every change needs the organization role
        # GatewaySettingsWritePermissionMixin asks for, checked first; the
        # admin actions also need an organization Owner or Admin.
        permissions = list(super().get_permissions())
        if self.action in self._ADMIN_WRITE_ACTIONS:
            permissions.append(IsOrgGatewayAdmin())
        if (
            getattr(getattr(self, "request", None), "method", "") not in SAFE_METHODS
            and self.action not in self._SUPPORT_ALLOWED_ACTIONS
        ):
            # These change the gateway's configuration, call out with the
            # organization's credentials or mint a gateway key, so a session
            # support started for the user may not run them.
            permissions.append(RefusesSupportSession())
        if self.action == "test_playground_stream":
            permissions.append(RefusesMcpKey())
        return permissions

    def _current_org(self, request):
        return getattr(request, "organization", None)

    def _current_org_id(self, request):
        organization = self._current_org(request)
        return str(organization.id) if organization else ""

    def _is_org_admin_or_owner(self, request) -> bool:
        """Return True when the caller is an org Owner/Admin without a workspace-bound key."""
        organization = self._current_org(request)
        if not organization or _is_workspace_bound_key(request):
            return False
        role = request.user.get_organization_role(organization)
        return role in (OrganizationRoles.OWNER.value, OrganizationRoles.ADMIN.value)

    def _batch_visible(self, request, batch_id):
        """Whether the caller submitted the batch or is an org Owner/Admin.

        A batch with no recorded submitter is reachable by Owner/Admin only.
        A request with no organization reaches none: the role lookup would fall
        back to the caller's primary organization.
        A workspace-bound API key reaches only the batches it submitted.
        """
        organization = self._current_org(request)
        if not organization:
            return False
        submitter = cache.get(f"agentcc_batch_user:{batch_id}")
        if submitter is not None and submitter == str(request.user.id):
            return True
        # A batch names no workspace, so the role would reach past the key's own.
        if _is_workspace_bound_key(request):
            return False
        role = request.user.get_organization_role(organization)
        return role in (OrganizationRoles.OWNER.value, OrganizationRoles.ADMIN.value)

    def _failed(self, event, error, message=SAVE_FAILED):
        """The 400 answer to an action that raised ``error``.

        A refusal worded from the request's own fields keeps its message. Any
        other error's text can repeat a stored value, so it gets ``message``
        and only its class is logged.
        """
        return failure_response(self._gm, logger, event, error, message)

    # ------------------------------------------------------------------
    # list / retrieve — virtual gateway with live health
    # ------------------------------------------------------------------

    @swagger_auto_schema(
        responses={
            200: GatewayListResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    def list(self, request, *args, **kwargs):
        try:
            status = "healthy"
            health = {}
            try:
                client = get_gateway_client()
                health = client.health_check()
            except GatewayClientError:
                status = "unreachable"

            data = _build_virtual_gateway(status=status, health=health)
            data["last_health_check"] = timezone.now().isoformat()

            org = self._current_org(request)
            if org:
                self._enrich_with_org_provider_counts(request, data, org)
                # Whether the gateway skipped this org's active config, for
                # the Overview's banner.
                data["config_delivery"] = org_config_delivery(org.id)
            return self._gm.success_response([data])
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("gateway_list_error", e, READ_FAILED)

    @swagger_auto_schema(
        responses={
            200: GatewayDetailResponseSerializer,
            **GATEWAY_NOT_FOUND_RESPONSES,
        }
    )
    def retrieve(self, request, *args, **kwargs):
        """Accept any pk and ignore it — there is only one gateway."""
        try:
            status = "healthy"
            health = {}
            try:
                client = get_gateway_client()
                health = client.health_check()
            except GatewayClientError:
                status = "unreachable"

            data = _build_virtual_gateway(status=status, health=health)
            data["last_health_check"] = timezone.now().isoformat()

            org = self._current_org(request)
            if org:
                self._enrich_with_org_provider_counts(request, data, org)
                # Whether the gateway skipped this org's active config, for
                # the Overview's banner.
                data["config_delivery"] = org_config_delivery(org.id)
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            log_failure(logger, "gateway_retrieve_error", e)
            return self._gm.not_found("Gateway not found")

    def _enrich_with_org_provider_counts(self, request, data, org):
        # Counts the providers the request may see, as health_check lists them.
        providers = _providers_in_scope(
            request,
            AgentccProviderCredential.no_workspace_objects.filter(
                organization=org,
                is_active=True,
                deleted=False,
            ),
        )
        provider_count = providers.count()
        model_count = sum(len(p.models_list or []) for p in providers)
        if isinstance(data, list):
            for item in data:
                item["provider_count"] = provider_count
                item["model_count"] = model_count
        else:
            data["provider_count"] = provider_count
            data["model_count"] = model_count
        return data

    # ------------------------------------------------------------------
    # health_check
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={
            200: GatewayHealthResponseSerializer,
            400: GatewayHealthErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def health_check(self, request, pk=None):
        try:
            client = get_gateway_client()
            org = self._current_org(request)

            try:
                health = client.health_check()
                # This is the live probe's completion time, not persisted history.
                last_health_check = timezone.now().isoformat()

                # The providers the request may see, as the config read lists
                # them: organization-level and the request workspace's own.
                db_providers = _providers_in_scope(
                    request,
                    AgentccProviderCredential.no_workspace_objects.filter(
                        organization=org, is_active=True, deleted=False
                    ),
                )
                provider_health = {
                    "providers": [
                        {
                            "name": p.provider_name,
                            "display_name": p.display_name or p.provider_name,
                            "models": p.models_list or [],
                            "status": "configured",
                        }
                        for p in db_providers
                    ]
                }

                providers = provider_health.get("providers", [])
                p_count = len(providers)
                m_count = sum(
                    len(p.get("models", [])) for p in providers if isinstance(p, dict)
                )

                # Auto-sync org configs to gateway on first successful health check
                # (e.g. after gateway container restart). Throttled to once per 5 min.
                # The re-sync pushes every active org config and can outlast the
                # client's request timeout, so it runs off the request path and the
                # response reports only this probe. cache.add claims the slot so
                # concurrent checks dispatch it at most once per window.
                cache_key = "agentcc:gateway_config_synced"
                # Claim and release are best-effort too: cache failures must not
                # replace a successful probe with a health-check error.
                try:
                    if not cache.get(cache_key) and cache.add(cache_key, True, 300):
                        try:
                            push_all_org_configs_activity.apply_async(
                                dispatch_timeout_seconds=5
                            )
                        except Exception:
                            cache.delete(cache_key)
                            raise
                        logger.info(
                            "gateway_auto_sync_dispatched", reason="first_health_check"
                        )
                except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
                    log_failure(logger, "gateway_auto_sync_dispatch_failed", e)

                data = {
                    "status": "healthy",
                    "last_health_check": last_health_check,
                    "health": health,
                    "providers": provider_health,
                    "provider_count": p_count,
                    "model_count": m_count,
                }
                return self._gm.success_response(data)
            except GatewayClientError as e:
                last_health_check = timezone.now().isoformat()
                log_failure(
                    logger, "gateway_health_check_failed", e, status_code=e.status_code
                )
                return self._gm.bad_request(
                    {
                        "status": "unreachable",
                        "last_health_check": last_health_check,
                        "error": _health_check_failure_message(e),
                    }
                )
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            log_failure(logger, "health_check_error", e)
            return self._gm.bad_request(HEALTH_CHECK_UNEXPECTED)

    # ------------------------------------------------------------------
    # config / reload / update-config
    # ------------------------------------------------------------------

    @swagger_auto_schema(
        responses={
            200: GatewayConfigResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"])
    def config(self, request, pk=None):
        try:
            org = self._current_org(request)

            org_config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            org_data: dict[str, Any] = {"cost_tracking": default_cost_tracking_config()}
            if org_config:
                from agentcc.serializers.org_config import AgentccOrgConfigSerializer

                org_data = AgentccOrgConfigSerializer(org_config).data

            # The providers update-provider and remove-provider find by name.
            is_admin_or_owner = added_by_role(request.user, org) is not None
            providers = list(
                _providers_in_scope(
                    request,
                    AgentccProviderCredential.no_workspace_objects.filter(
                        organization=org,
                        deleted=False,
                        is_active=True,
                    ),
                ).only(
                    "id",
                    "provider_name",
                    "display_name",
                    "base_url",
                    "api_format",
                    "models_list",
                    "extra_config",
                    "encrypted_credentials",
                    "is_active",
                    "default_timeout_seconds",
                    "max_concurrent",
                    "conn_pool_size",
                    "last_rotated_at",
                    "created_at",
                )
            )
            providers_map = {}
            for cred in providers:
                # Read under every spelling the gateway and the move check
                # read, so the dialog sends back the prefix that is saved.
                prefix = stated_api_path_prefix(cred.extra_config)
                has_api_key = holds_saved_credentials(cred)
                entry = {
                    "id": str(cred.id),
                    "name": cred.provider_name,
                    "display_name": cred.display_name or cred.provider_name,
                    "base_url": cred.base_url,
                    "api_format": cred.api_format,
                    "api_path_prefix": "/v1" if prefix is None else prefix,
                    "models": cred.models_list or [],
                    "is_active": cred.is_active,
                    "default_timeout": cred.default_timeout_seconds,
                    "max_concurrent": cred.max_concurrent,
                    "conn_pool_size": cred.conn_pool_size,
                    "has_api_key": has_api_key,
                }
                if passes_unknown_options(cred.extra_config):
                    entry["pass_unknown_options"] = True
                if is_admin_or_owner and has_api_key:
                    entry["key_hint"] = public_key_hint(cred)
                providers_map[cred.provider_name] = entry

            gateway_status = "unreachable"
            gateway_cache_enabled = None
            gateway_org_sections_enforced = None
            gateway_org_sections_not_enforced = None
            gateway_operator_guardrails: list[dict[str, Any]] = []
            gateway_guardrail_pipeline: dict[str, Any] | None = None
            gateway_node_logging: dict[str, Any] | None = None
            gateway_node_batch: dict[str, Any] | None = None
            gateway_max_request_ms: int | None = None
            gateway_default_request_ms: int | None = None
            gateway_surface_caps: dict[str, Any] = (
                {"deployment_profile": "hosted"} if hosted_profile_from_env() else {}
            )
            try:
                client = get_gateway_client()
                health = client.health_check()
                gateway_status = "healthy"
                probe_sources = []
                try:
                    gw_cfg = client.get_config()
                    if isinstance(gw_cfg, dict):
                        probe_sources.append(gw_cfg)
                        gateway_surface_caps.update(
                            extract_gateway_surface_capabilities(gw_cfg)
                        )
                        if isinstance(gw_cfg.get("logging"), dict):
                            gateway_node_logging = dict(gw_cfg["logging"])
                        raw_batch = gw_cfg.get("batch")
                        if isinstance(raw_batch, dict):
                            sanitized_batch: dict[str, Any] = {}
                            if isinstance(raw_batch.get("storage"), str):
                                sanitized_batch["storage"] = raw_batch["storage"]
                            for int_key in (
                                "default_max_concurrency",
                                "max_body_bytes",
                                "result_retention_s",
                            ):
                                val = raw_batch.get(int_key)
                                if isinstance(val, int) and not isinstance(val, bool):
                                    sanitized_batch[int_key] = val
                            if sanitized_batch:
                                gateway_node_batch = sanitized_batch
                        raw_server = gw_cfg.get("server")
                        if isinstance(raw_server, dict):
                            # The longest any request may run: it stands above
                            # an organization's model timeouts.
                            longest = raw_server.get("max_request_timeout_ms")
                            if type(longest) is int and longest > 0:
                                gateway_max_request_ms = longest
                            default_timeout = raw_server.get(
                                "default_request_timeout_ms"
                            )
                            if type(default_timeout) is int and default_timeout > 0:
                                gateway_default_request_ms = default_timeout
                except GatewayClientError:
                    pass
                if isinstance(health, dict):
                    probe_sources.append(health)
                for src in probe_sources:
                    gp_info = src.get("guardrail_pipeline")
                    if (
                        gateway_guardrail_pipeline is None
                        and isinstance(gp_info, dict)
                        and isinstance(gp_info.get("enabled"), bool)
                    ):
                        gateway_guardrail_pipeline = {"enabled": gp_info["enabled"]}
                        if isinstance(gp_info.get("fail_open"), bool):
                            gateway_guardrail_pipeline["fail_open"] = gp_info[
                                "fail_open"
                            ]
                        if isinstance(gp_info.get("mode"), str):
                            gateway_guardrail_pipeline["mode"] = gp_info["mode"]
                    if (
                        not gateway_operator_guardrails
                        and isinstance(gp_info, dict)
                        and isinstance(gp_info.get("operator_checks"), list)
                    ):
                        gateway_operator_guardrails = [
                            c for c in gp_info["operator_checks"] if isinstance(c, dict)
                        ]
                    enforced = src.get("org_sections_enforced")
                    if gateway_org_sections_enforced is None and isinstance(
                        enforced, list
                    ):
                        gateway_org_sections_enforced = list(enforced)
                    not_enforced = src.get("org_sections_not_enforced")
                    if gateway_org_sections_not_enforced is None and isinstance(
                        not_enforced, dict
                    ):
                        gateway_org_sections_not_enforced = dict(not_enforced)
                    if isinstance(not_enforced, dict) and "cache" in not_enforced:
                        gateway_cache_enabled = False
                        break
                    if isinstance(enforced, list):
                        gateway_cache_enabled = "cache" in enforced
                        break
                    if isinstance(src.get("cache_enabled"), bool):
                        gateway_cache_enabled = src["cache_enabled"]
                        break
                    if isinstance(src.get("cache"), dict) and isinstance(
                        src["cache"].get("enabled"), bool
                    ):
                        gateway_cache_enabled = src["cache"]["enabled"]
                        break
            except GatewayClientError:
                pass

            storage_mode = (
                resolve_org_log_storage_mode(
                    org.id,
                    privacy=org_config.privacy if org_config is not None else None,
                )
                if org is not None
                else "off"
            )
            logging_info: dict[str, Any] = (
                dict(gateway_node_logging) if gateway_node_logging is not None else {}
            )
            node_request_logging = logging_info.get("request_logging")
            logging_info["storage_mode"] = storage_mode
            logging_info["request_logging"] = (
                storage_mode != "off" and node_request_logging is not False
            )

            result = {**org_data}
            result["providers"] = providers_map
            result["gateway_log_storage_mode"] = storage_mode
            result["logging"] = logging_info
            if org is not None:
                result["log_retention"] = log_retention_state(
                    org, org_config.privacy if org_config is not None else None
                )
                result["waiting_tag_budgets"] = waiting_tag_budgets(
                    org.id, org_config.budgets if org_config is not None else None
                )
            if gateway_node_batch is not None:
                result["batch"] = gateway_node_batch
            gateway_info: dict[str, Any] = {"status": gateway_status}
            if gateway_max_request_ms is not None:
                gateway_info["max_request_timeout_ms"] = gateway_max_request_ms
            if gateway_default_request_ms is not None:
                gateway_info["default_request_timeout_ms"] = gateway_default_request_ms
            if gateway_cache_enabled is not None:
                gateway_info["cache_enabled"] = gateway_cache_enabled
            if gateway_org_sections_enforced is not None:
                gateway_info["org_sections_enforced"] = gateway_org_sections_enforced
                result["org_sections_enforced"] = gateway_org_sections_enforced
            if gateway_org_sections_not_enforced is not None:
                gateway_info["org_sections_not_enforced"] = (
                    gateway_org_sections_not_enforced
                )
                result["org_sections_not_enforced"] = gateway_org_sections_not_enforced
            if gateway_operator_guardrails:
                gateway_info["operator_guardrails"] = gateway_operator_guardrails
            if gateway_guardrail_pipeline is not None:
                result["guardrail_pipeline"] = gateway_guardrail_pipeline
            gateway_info.update(gateway_surface_caps)
            result["gateway"] = gateway_info
            return self._gm.success_response(result)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("config_error", e, READ_FAILED)

    @validated_request(
        request_serializer=AgentccEmptyRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def reload(self, request, pk=None):
        """Re-push this org's config to the gateway."""
        try:
            org = self._current_org(request)
            synced = self._push_current_config(org)
            data = {"status": "ok", "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("reload_error", e)

    @validated_request(
        request_serializer=GatewayConfigPatchRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
            409: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-config")
    def update_config(self, request, pk=None):
        """Patch one or more JSON fields on the org's active config and push."""
        raw_patch = request.validated_data
        if not raw_patch or not isinstance(raw_patch, dict):
            return self._gm.bad_request("Config patch must be a JSON object")
        config_patch = dict(raw_patch)
        if "managed_models" in config_patch:
            require_credit_admin(request, self)

        try:
            org = self._current_org(request)
            raw_change_desc = config_patch.pop("change_description", "")
            change_description = (
                raw_change_desc.strip() if isinstance(raw_change_desc, str) else ""
            )
            expected_version = config_patch.pop("expected_version", None)
            if not config_patch:
                return self._gm.bad_request(
                    "Config patch must include at least one section"
                )

            allowed_fields = {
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
                "managed_models",
            }
            invalid = set(config_patch.keys()) - allowed_fields
            if invalid:
                return self._gm.bad_request(
                    f"Unknown config fields: {', '.join(sorted(invalid))}"
                )
            if secret_paths := push_only_secret_paths(
                managed_models=_without_nulls(config_patch.get("managed_models")),
                routing=_without_nulls(config_patch.get("routing")),
            ):
                raise SecretInConfig(secret_paths)
            # Checked as sent, before stored credentials are put back in.
            for field in MASKED_SECTIONS:
                if field in config_patch:
                    refuse_control_characters(field, config_patch[field])
                    refuse_ciphertext(field, config_patch[field])
            if refused_switch_on(org, config_patch.get("mcp")):
                return self._gm.custom_error_response(
                    409, NO_STORE_MESSAGE, code=NO_STORE_CODE
                )

            def _deep_merge(base, patch):
                """Recursively merge patch into base. None values = delete."""
                result = {**base}
                for k, v in patch.items():
                    if v is None:
                        result.pop(k, None)
                    elif isinstance(result.get(k), dict) and isinstance(v, dict):
                        result[k] = _deep_merge(result[k], v)
                    else:
                        result[k] = v
                return result

            guardrails_patch = config_patch.get("guardrails")
            edited_guardrail_names: set[str] = set()
            deleted_guardrail_names: set[str] = set()
            submitted_guardrail_secrets: dict[str, set[str]] = {}
            if isinstance(guardrails_patch, dict):
                submitted_guardrail_secrets = submitted_guardrail_secret_keys(
                    guardrails_patch
                )
                patch_checks = guardrails_patch.get("checks")
                if isinstance(patch_checks, dict):
                    for check_name, check_val in patch_checks.items():
                        if not isinstance(check_name, str) or not check_name:
                            continue
                        if check_val is None:
                            deleted_guardrail_names.add(check_name)
                        else:
                            edited_guardrail_names.add(check_name)
                elif isinstance(patch_checks, list):
                    for item in patch_checks:
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("name"), str)
                            and item["name"]
                        ):
                            edited_guardrail_names.add(item["name"])
                patch_rules = guardrails_patch.get("rules")
                if isinstance(patch_rules, list):
                    for item in patch_rules:
                        if (
                            isinstance(item, dict)
                            and isinstance(item.get("name"), str)
                            and item["name"]
                        ):
                            edited_guardrail_names.add(item["name"])
            mirror_guardrails = bool(edited_guardrail_names or deleted_guardrail_names)

            def _mirror_config(previous: object, cfg: AgentccOrgConfig) -> None:
                mirror_quick_editor_checks(
                    org,
                    previous,
                    cfg.guardrails,
                    edited_names=edited_guardrail_names,
                    deleted_names=deleted_guardrail_names,
                    submitted_secrets=submitted_guardrail_secrets,
                )

            mcp_servers = sent_servers(config_patch.get("mcp"))

            def _updater(cfg: AgentccOrgConfig) -> None:
                # One deadline for every lookup this update makes, and the
                # lookup slots of this organization and the user who saves.
                lookups = Lookups(org, request.user)
                for field, value in config_patch.items():
                    existing = getattr(cfg, field, None)
                    if field == "guardrails" and isinstance(value, dict):
                        value = strip_guardrails_internal_keys(value)
                    if field == "guardrails":
                        # Keep only the policy links the saved config holds.
                        value = without_client_policy_refs(value, existing)
                    if field == "guardrails" and isinstance(existing, dict):
                        existing = normalize_saved_guardrail_settings(existing)
                        value = canonical_setting_keys(value)
                    if field == "guardrails":
                        # A secret key the request submits is refused as
                        # "${NAME}" in any entry, turned off or not.
                        reason = guardrail_secret_reference_error(value)
                        if reason:
                            raise SettingsRefused(reason)
                    submitted = shown = value
                    # The merged section holds everything the request sends,
                    # and is checked whole, as a stored value: an entry it
                    # leaves turned off is not checked, so nothing stored in
                    # one blocks turning a check off or another change.
                    if isinstance(existing, dict) and isinstance(value, dict):
                        # A saved MCP server credential merges in as the
                        # placeholder a read shows, so it is kept by the same
                        # rule as one sent back.
                        base = existing
                        if field == "mcp":
                            # Server URL credentials and header values too.
                            base = mask_org_config_secrets(
                                field, masked_mcp_settings(existing)
                            )
                        elif field in MASKED_SECTIONS:
                            # Likewise a stored A2A, cache, alerting or audit
                            # credential the patch leaves out.
                            base = mask_org_config_secrets(field, existing)
                        value = shown = _deep_merge(base, value)
                    if field == "routing":
                        # A partial patch can also remove a managed candidate.
                        check_rollout_access(request, self, existing, value)
                    if field == "mcp":
                        # URLs and headers first: the token and key rule
                        # compares the URL as saved.
                        value = mcp_with_saved_credentials(
                            restore_mcp_secrets(value, existing), existing
                        )
                        # Compare after restoring any masked credentials.
                        check_managed_tools_access(request, self, existing, value)
                    elif field in MASKED_SECTIONS:
                        # A placeholder, sent back or merged in, keeps its
                        # stored value only while the entry's address and auth
                        # settings stay as stored. One with nothing stored, or
                        # in an entry that moves, raises, and nothing is saved.
                        value = restore_org_config_secrets(field, value, existing)
                    if field == "guardrails" and isinstance(value, dict):
                        # A patched value is a new write: refuse ambiguous settings.
                        try:
                            value = normalize_guardrail_settings(value)
                        except ValueError:
                            raise SettingsRefused(GUARDRAIL_SETTINGS_REFUSED) from None
                        # A read shows each guardrail secret as the placeholder;
                        # one sent back keeps the stored value.
                        if unresolved := restore_guardrail_config_secrets(
                            value, existing
                        ):
                            raise SettingsRefused(
                                str(GuardrailSecretNotKept(unresolved))
                            )
                    if field == "guardrails":
                        # The merged section, so a patch that removes one of
                        # two spellings (a null value) repairs a stored config.
                        reason = check_collision_error(value)
                        if not reason:
                            reason = guardrail_check_config_error(value)
                        if reason:
                            raise SettingsRefused(reason)
                        reason = redact_action_error(value)
                        if not reason:
                            reason = guardrails_remediation_error(value)
                        if not reason:
                            reason = guardrails_empty_pattern_error(submitted)
                        if not reason:
                            # The merged checks: what a part leaves out counts.
                            reason = new_check_error(value, org)
                        if reason:
                            raise SettingsRefused(reason)
                        reason = guardrail_settings_error(
                            value, lookups=lookups, submitted=False
                        )
                    elif field == "alerting":
                        # A channel this save deletes leaves its rules too.
                        value = without_removed_channels(existing, value)
                        reason = alerting_settings_error(value, lookups=lookups)
                        reason = reason or alert_rule_windows_error(value)
                    elif field == "budgets":
                        # The limits this request sends: a bad one already
                        # stored does not block another change.
                        reason = (
                            budget_limits_error(submitted)
                            or budget_hard_limit_error(submitted, existing)
                            or budget_keys_validation_error(org, value, existing)
                        )
                    elif field == "cache":
                        # Also as sent, for the same reason.
                        reason = cache_default_ttl_error(
                            submitted
                        ) or cache_semantic_threshold_error(submitted)
                    elif field == "privacy":
                        reason = privacy_patterns_error(value, stored=existing)
                    elif field == "ip_acl":
                        reason = ip_acl_error(value, stored=existing)
                    elif field == "tool_policy":
                        reason = tool_policy_switch_error(value, existing)
                        if not reason:
                            proposed = SimpleNamespace(
                                tools=cfg.tools, tool_policy=value
                            )
                            check_managed_switch_access(request, self, cfg, proposed)
                    elif field == "mcp":
                        reason = (
                            mcp_server_id_error(value, stored_mcp=existing)
                            or mcp_managed_servers_write_error(
                                submitted,
                                stored_mcp=existing,
                                allow_unchanged_saved=True,
                            )
                            or mcp_managed_servers_write_error(
                                value,
                                stored_mcp=existing,
                                allow_unchanged_saved=True,
                            )
                        )
                    else:
                        reason = None
                    if reason:
                        raise SettingsRefused(reason)
                    if field == "mcp":
                        try:
                            value = mcp_with_virtual_server_ids(value, existing)
                        except DRFValidationError as e:
                            # Worded from the virtual server's name and the rule.
                            detail = e.detail
                            raise SettingsRefused(
                                str(detail[0] if isinstance(detail, list) else detail)
                            ) from None
                        value = vault_sent_tokens(
                            org,
                            value,
                            existing,
                            sent=submitted,
                            shown=shown,
                            actor=request.user,
                        )
                        if reason := changed_mcp_server_error(value, existing):
                            raise SettingsRefused(reason)
                        # As remove-mcp-server does.
                        for server_id in sent_servers(existing):
                            if mcp_servers.get(server_id, "") is None:
                                revoke_server_credentials(org, server_id)
                    if field == "guardrails":
                        # The key policies the request sends, checked as the
                        # key-policy API checks them. After the merged
                        # section's checks, as on the org-config save, so on
                        # both routes a section reason comes first.
                        validate_inline_key_policies(
                            submitted, organization=org, lookups=lookups
                        )
                    if field == "managed_models" and hosted_managed_models_deployment():
                        value = enforce_managed_models_enabled(value)
                    setattr(cfg, field, value)
                if "privacy" in config_patch:
                    cfg.privacy = without_cleared_days(
                        config_patch["privacy"], cfg.privacy
                    )

            def _saved(cfg: AgentccOrgConfig) -> None:
                if "privacy" in config_patch:
                    save_entered_retention(
                        org, config_patch["privacy"], cfg.privacy, request.user
                    )

            updater = _validate_guardrail_edit(
                _updater,
                on_validated=_mirror_config if mirror_guardrails else None,
            )
            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=change_description or "Config update",
                lock_ui_guardrails=mirror_guardrails,
                create_ui_guardrails=bool(edited_guardrail_names),
                expected_version=expected_version,
                expected_sections=tuple(config_patch),
                sent_budgets=config_patch.get("budgets"),
                lock_credentials=bool(mcp_servers),
                on_saved=_saved,
            )
            data = {"version": new_config.version, "gateway_synced": synced}
            data |= older_gateway_note(org.id)
            if "guardrails" in config_patch:
                data |= _guardrail_notes_of(new_config)
            if "budgets" in config_patch:
                data |= budget_keys_note(org, new_config.budgets)
            if notes := routing_key_warnings(new_config):
                data["warnings"] = notes
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except PermissionDenied:
            raise
        except UnsupportedRoutingKey as exc:
            response = self._gm.bad_request({"routing": [exc]})
            return with_rejection_param(response, exc)
        except (MissingEvalId, MissingGuardrailCredentials, InvalidKeyPolicy) as e:
            return self._gm.bad_request(e.detail)
        except (MCPCredentialError, MCPCredentialNotKept, MCPTextRefused) as e:
            # Worded from field paths only, never a value.
            return self._gm.bad_request(str(e))
        except ActiveVersionConflictError:
            return self._gm.custom_error_response(409, _CONFIG_CHANGED_MESSAGE)
        except DatabaseError as e:
            # Its text quotes the saved JSON around the value it refused.
            logger.error("update_config_error", **error_log_fields(e))
            return self._gm.bad_request(SAVE_FAILED_MESSAGE)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("update_config_error", e)

    # ------------------------------------------------------------------
    # update-provider / remove-provider
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayProviderUpdateRequestSerializer,
        serializer_context=lambda request: {
            "active_providers": _providers_in_scope(
                request,
                AgentccProviderCredential.no_workspace_objects.filter(
                    organization=getattr(request, "organization", None), deleted=False
                ),
            ).only("default_timeout_seconds", "max_concurrent", "conn_pool_size")
        },
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-provider")
    def update_provider(self, request, pk=None):
        """Add or update a provider credential for the org, then push config."""
        try:
            org = self._current_org(request)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            provider_name = request.validated_data.get("name")
            provider_config = request.validated_data.get("config")
            if not provider_name or not provider_config:
                return self._gm.bad_request("name and config are required")
            provider_config = _fold_credential_spellings(provider_config)
            # The gateway reads its config as UTF-8 JSON, so text that is not
            # valid UTF-8 (a lone surrogate) in a key or setting could never
            # be sent. Checked first: the messages below name paths.
            if reason := unencodable_text_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            # JSON has no inf or nan, and a push holding one fails the
            # gateway's bulk sync, so none is saved (text such as "NaN"
            # included, which the contract reads as a number).
            if reason := not_finite_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            # Nor a number the gateway cannot decode.
            if reason := out_of_range_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            # The database refuses a NUL character in a JSON value, and its
            # error quotes the stored text around it.
            if reason := nul_character_error(provider_config, "config"):
                return self._gm.bad_request(reason)
            lookup = {
                "organization": org,
                "provider_name": provider_name,
                "deleted": False,
            }
            org_rows = AgentccProviderCredential.no_workspace_objects.filter(**lookup)
            providers = _providers_in_scope(request, org_rows)
            # A provider saved for a workspace this request is not in is
            # answered as not found, and nothing changes. The name is unique
            # in the organization, so no second provider is made for it.
            if not providers.exists() and org_rows.exists():
                return self._gm.not_found(f"Provider '{provider_name}' not found")
            existing = providers.only(
                "base_url",
                "default_timeout_seconds",
                "max_concurrent",
                "conn_pool_size",
            ).first()
            limit_errors = GatewayProviderUpdateRequestSerializer.limit_errors
            if errors := limit_errors(provider_config, existing):
                return self._gm.bad_request(errors)
            if provider_name == "vertex":
                try:
                    provider_config = _prepare_vertex_provider_config(provider_config)
                except ValueError as e:
                    # Its own fixed messages, which repeat no part of the key.
                    return self._gm.bad_request(str(e))
            elif "service_account_json" in provider_config:
                return self._gm.bad_request(
                    "Google service-account credentials can only be used with Vertex AI."
                )
            try:
                provider_config["base_url"] = ProviderBaseURLField(
                    max_length=500, allow_blank=True
                ).run_validation(provider_config.get("base_url", ""))
            except DRFValidationError as e:
                # The field's own fixed messages ("Enter a valid URL.").
                return self._gm.bad_request(" ".join(str(m) for m in e.detail))
            saved_base_url = existing.base_url if existing else None
            try:
                ensure_provider_base_url_allowed(
                    provider_config.get("base_url", ""), saved_base_url=saved_base_url
                )
            except ValueError as e:
                return self._gm.bad_request(str(e))
            if format_reason := cohere_compatibility_format_error(
                provider_config.get("api_format"),
                provider_config.get("base_url", ""),
            ):
                return self._gm.bad_request(format_reason)

            from integrations.services.credentials import CredentialManager

            api_key = provider_config.pop("api_key", None)
            if api_key is not None and not isinstance(api_key, str):
                return self._gm.bad_request("API key must be a string")
            credential_fields = (
                "api_secret",
                "access_key",
                "secret_key",
                "region",
                "aws_access_key_id",
                "aws_secret_access_key",
                "aws_region",
                "aws_session_token",
                "service_account_json",
            )
            new_cred_values = {
                k: provider_config.pop(k)
                for k in list(provider_config)
                if k in credential_fields
            }
            if api_key is not None:
                new_cred_values["api_key"] = api_key
            # The push sends each credential to the gateway as stored, and a
            # value of another type fails the whole organization's push.
            if reason := credential_type_error(new_cred_values):
                return self._gm.bad_request(reason)
            # A masked value from a read is not a key, in any field. It is
            # matched as sent: an older mask can end in a space or line break
            # that trimming takes away.
            if reason := masked_value_error(new_cred_values):
                return self._gm.bad_request(reason)
            # The names create, PATCH and rotate allow. api_secret is taken
            # out of config above, so it is never stored in plain text, but
            # no gateway provider reads it, and the push would ignore it.
            if reason := credential_name_error(new_cred_values):
                return self._gm.bad_request(reason)
            # A new access key id never pairs with the saved secret.
            if reason := aws_key_id_error(new_cred_values):
                return self._gm.bad_request(reason)
            new_cred_values = {
                k: v.strip() if isinstance(v, str) else v
                for k, v in new_cred_values.items()
            }
            if reason := api_key_text_error(new_cred_values):
                return self._gm.bad_request(reason)
            # Whether the provider is turned on, only when the request says
            # so: a save that leaves it out keeps the saved state, so an edit
            # cannot turn a provider that was turned off back on with its
            # saved key. A new provider is turned on.
            activation = [
                provider_config.pop(name)
                for name in ("is_active", "enabled")
                if name in provider_config
            ]
            if any(not isinstance(value, bool) for value in activation):
                return self._gm.bad_request("is_active must be true or false.")
            if len(set(activation)) > 1:
                return self._gm.bad_request("is_active and enabled must agree.")
            sent_active = activation[0] if activation else None
            # Unless correcting a rejected weight, the editor sends keep_weight
            # so the save uses the current row, not a possibly stale read.
            keep_weight = provider_config.pop("keep_weight", False)
            if not isinstance(keep_weight, bool):
                return self._gm.bad_request("keep_weight must be true or false.")
            if keep_weight and "weight" in provider_config:
                return self._gm.bad_request("Send a weight or keep_weight, not both.")
            # The editor has no pool size input, so it sends keep_conn_pool_size
            # and the save uses the current row, not a possibly stale read.
            keep_conn_pool_size = provider_config.pop("keep_conn_pool_size", False)
            if not isinstance(keep_conn_pool_size, bool):
                return self._gm.bad_request(
                    "keep_conn_pool_size must be true or false."
                )
            if keep_conn_pool_size and "conn_pool_size" in provider_config:
                return self._gm.bad_request(
                    "Send a conn_pool_size or keep_conn_pool_size, not both."
                )
            # An add says create_only: it creates the provider or nothing, so
            # it never replaces a saved one and its key, a turned-off one that
            # no provider list shows included.
            create_only = provider_config.pop("create_only", False)
            if not isinstance(create_only, bool):
                return self._gm.bad_request("create_only must be true or false.")

            defaults = {
                "base_url": provider_config.get("base_url", ""),
                "api_format": provider_config.get("api_format", "openai"),
                "models_list": provider_config.get("models", []),
                "default_timeout_seconds": provider_config.get(
                    "default_timeout_seconds",
                    provider_config.get("default_timeout", 60),
                ),
                "max_concurrent": provider_config.get("max_concurrent", 100),
                "conn_pool_size": provider_config.get("conn_pool_size", 100),
                "extra_config": {
                    k: v
                    for k, v in provider_config.items()
                    if k
                    not in (
                        "api_key",
                        "api_secret",
                        "access_key",
                        "secret_key",
                        "region",
                        "aws_access_key_id",
                        "aws_secret_access_key",
                        "aws_region",
                        "aws_session_token",
                        "service_account_json",
                        "base_url",
                        "api_format",
                        "models",
                        "display_name",
                        "default_timeout",
                        "default_timeout_seconds",
                        "max_concurrent",
                        "conn_pool_size",
                    )
                },
                "display_name": provider_config.get("display_name", "")
                or provider_name,
            }
            # What is left is stored, and read back, in plain text.
            # The model-discovery and key-hint keys are written by the server only.
            defaults["extra_config"] = strip_key_hint(
                clear_discovery_result(defaults["extra_config"])
            )
            if secret_keys := secret_keys_in(defaults["extra_config"]):
                return self._gm.bad_request(
                    "config cannot hold a key or other secret outside the "
                    f"credential fields ({', '.join(secret_keys)})."
                )
            if reason := extra_config_type_error(defaults["extra_config"]):
                return self._gm.bad_request(reason)
            models_list = defaults["models_list"]
            if models_list is not None and (
                not isinstance(models_list, list)
                or not all(isinstance(model, str) for model in models_list)
            ):
                return self._gm.bad_request("models must be a list of model names.")
            with transaction.atomic():
                lock_org_payload(org.id)
                try:
                    cred = providers.select_for_update().get()
                except AgentccProviderCredential.DoesNotExist:
                    cred = None
                if create_only:
                    existing_match = cred
                    if existing_match is None:
                        ci_org_rows = (
                            AgentccProviderCredential.no_workspace_objects.filter(
                                organization=org,
                                provider_name__iexact=provider_name,
                                deleted=False,
                            )
                        )
                        ci_in_scope = _providers_in_scope(request, ci_org_rows)
                        existing_match = ci_in_scope.select_for_update().first()
                        if existing_match is None and ci_org_rows.exists():
                            return self._gm.not_found(
                                f"Provider '{provider_name}' not found"
                            )
                    if existing_match is not None:
                        if not existing_match.is_active:
                            return self._gm.bad_request(
                                "A provider with this name already exists but is "
                                "turned off. Re-enable or remove it before adding "
                                "it again."
                            )
                        return self._gm.bad_request(
                            "A provider with this name already exists. "
                            "Edit that provider instead."
                        )
                # Recheck against the row we will actually update, not the earlier read.
                if errors := limit_errors(provider_config, cred):
                    return self._gm.bad_request(errors)
                # The URL check above passed against the URL saved then.
                locked_base_url = cred.base_url if cred else None
                if locked_base_url != saved_base_url:
                    try:
                        ensure_provider_base_url_allowed(
                            defaults["base_url"], saved_base_url=locked_base_url
                        )
                    except ValueError as e:
                        return self._gm.bad_request(str(e))
                # keep_weight: the weight this locked row stores, as stored,
                # so one set or removed since the dialog opened stays as that
                # writer left it. One the push cannot read is kept too: the
                # row check below then refuses the save, so an unrelated edit
                # cannot put a provider the push leaves out back into routing.
                if keep_weight and cred is not None:
                    stored = cred.extra_config
                    if isinstance(stored, dict) and "weight" in stored:
                        defaults["extra_config"]["weight"] = stored["weight"]
                # keep_conn_pool_size: likewise the pool size this locked row
                # stores, so one saved since the dialog opened stays.
                if keep_conn_pool_size and cred is not None:
                    defaults["conn_pool_size"] = cred.conn_pool_size

                # A saved key only goes where it was saved for. Moving the
                # provider to another base URL, API path prefix or API format
                # takes the credentials sent with the move, and nothing saved
                # carries over: an explicit empty key clears it (keyless rules
                # below). The config replaces extra_config whole, prefix too.
                moves = cred is not None and changes_destination(
                    cred,
                    {
                        "base_url": defaults["base_url"],
                        "api_format": defaults["api_format"],
                        "extra_config": defaults["extra_config"],
                    },
                )
                sends_secret = any(
                    field in new_cred_values for field in SECRET_CREDENTIAL_FIELDS
                )
                if moves and not sends_secret and holds_saved_credentials(cred):
                    return self._gm.bad_request(REENTER_KEY_FOR_DESTINATION)
                if sent_active is not None:
                    defaults["is_active"] = sent_active
                else:
                    defaults["is_active"] = cred.is_active if cred is not None else True
                # Likewise a display name the request leaves out stays as
                # saved; the provider ID stands in only for a new provider.
                if cred is not None and "display_name" not in provider_config:
                    defaults["display_name"] = cred.display_name

                # What the request sends is set over what is saved, or
                # replaces it:
                # - No key (a region, say): merged over the saved credentials.
                # - Only an AWS secret or session token, the dialog's "leave
                #   blank to keep current": merged over the saved AWS keys,
                #   so the saved access key id (and secret) stay.
                # - A new AWS access key id, which comes with its secret (see
                #   above): the saved keys and session token are replaced,
                #   since a token belongs to the pair it was issued for; the
                #   saved region and other settings stay.
                # - Any other key (an api_key, a service-account JSON): the
                #   saved credentials are replaced whole, as PATCH and rotate
                #   replace them, so an old AWS pair or a stored setting such
                #   as api_path_prefix does not stay live beside it.
                # A move keeps nothing saved. An explicit empty key must still
                # pass the same rules as a new provider.
                aws_only = all(
                    field in AWS_KEY_NAMES
                    for field in new_cred_values
                    if field in SECRET_CREDENTIAL_FIELDS
                )
                merges = not sends_secret or (
                    aws_only and not sends_new_aws_key_id(new_cred_values)
                )
                # The saved credentials are read only where something of
                # them is kept. A full replacement needs none of them, so a
                # row whose saved credentials cannot be decrypted can still
                # be given a new key; a merge over them cannot be made.
                saved = {}
                if cred is not None and not moves and (merges or aws_only):
                    saved = saved_credentials(cred)
                    if saved is None and merges:
                        return self._gm.bad_request(SAVED_CREDENTIALS_UNREADABLE)
                    if saved is None:
                        # A new AWS pair keeps the saved region and other
                        # settings; none can be read, so none is kept.
                        saved = {}
                if merges:
                    credentials = dict(saved)
                elif aws_only:
                    credentials = {
                        key: value
                        for key, value in saved.items()
                        if key in STORED_CREDENTIAL_FIELDS
                        and key not in SECRET_CREDENTIAL_FIELDS
                    }
                else:
                    credentials = {}
                for names in _AWS_KEY_SPELLINGS:
                    # One spelling of a key per row: the one sent replaces a
                    # saved older one, so the push cannot pick the stale one.
                    if any(name in new_cred_values for name in names):
                        for name in names:
                            credentials.pop(name, None)
                credentials.update(new_cred_values)
                # A save that keeps the destination and merges keeps what an
                # older save left under a secret name in extra_config; the
                # body cannot carry it back, since no read shows it. A key
                # the push takes from there moves into the encrypted
                # credentials, for a field they lack, and pushes as before.
                # Any other secret-named entry, which the push never sends,
                # stays in extra_config as it was. Every other entry the body
                # leaves out is dropped, as update-provider always did.
                migrated = {}
                if not moves and merges and cred is not None:
                    migrated, kept = kept_extra_config_secrets(
                        cred.extra_config, credentials
                    )
                    credentials.update(migrated)
                    defaults["extra_config"] = {**kept, **defaults["extra_config"]}
                if not moves and cred is not None:
                    # A save that keeps the destination keeps the stored
                    # model listing; a move drops it.
                    stored = (
                        cred.extra_config if isinstance(cred.extra_config, dict) else {}
                    )
                    defaults["extra_config"] = {
                        **defaults["extra_config"],
                        **{
                            k: v
                            for k, v in stored.items()
                            if k in DISCOVERY_EXTRA_CONFIG_KEYS
                        },
                    }
                if "api_key" in new_cred_values:
                    hint = (
                        make_key_hint(new_cred_values["api_key"], request.user, org)
                        if new_cred_values["api_key"]
                        else None
                    )
                    defaults["extra_config"] = with_key_hint(
                        defaults["extra_config"], hint
                    )
                elif cred is not None and not moves and merges:
                    defaults["extra_config"] = carry_key_hint(
                        defaults["extra_config"], cred.extra_config
                    )
                else:
                    defaults["extra_config"] = with_key_hint(
                        defaults["extra_config"], None
                    )
                has_credentials = isinstance(credentials.get("api_key"), str) and bool(
                    credentials["api_key"].strip()
                )
                if (
                    provider_name in ("bedrock", "vertex")
                    or defaults["api_format"] == "bedrock"
                ):
                    # Something the gateway signs with: an api_key, the AWS
                    # pair, or a service-account JSON. A region, or one AWS
                    # key alone, is not.
                    sa_json = credentials.get("service_account_json")
                    has_credentials = (
                        has_credentials
                        or holds_aws_key_pair(credentials)
                        or (isinstance(sa_json, str) and bool(sa_json.strip()))
                    )
                if not has_credentials and not allows_keyless_system_one(
                    provider_name, defaults["api_format"], defaults["base_url"]
                ):
                    return self._gm.bad_request(
                        "API key or provider credentials are required"
                    )
                # An AWS key this save sends must leave the row holding the
                # pair, as create, PATCH and rotate require, so a secret or a
                # session token is never stored beside an api_key without the
                # key id it signs with.
                if any(name in new_cred_values for name in AWS_KEY_NAMES) and (
                    reason := aws_key_pair_error(credentials)
                ):
                    return self._gm.bad_request(reason)

                before = measure_org_payload(org.id)
                if cred is not None:
                    for k, v in defaults.items():
                        setattr(cred, k, v)
                    if new_cred_values or migrated:
                        cred.encrypted_credentials = CredentialManager.encrypt(
                            credentials
                        )
                    cred.save()
                else:
                    # Encrypt even an empty dict: config push decrypts every
                    # provider row, including a keyless Generic endpoint.
                    defaults["encrypted_credentials"] = CredentialManager.encrypt(
                        credentials
                    )
                    cred = AgentccProviderCredential.no_workspace_objects.create(
                        **lookup, **defaults
                    )
                # Measured as the gateway would receive it: a row it would
                # leave out, or one that takes the organization over its
                # size limit, is not kept.
                if reason := provider_write_error(org.id, before, cred):
                    transaction.set_rollback(True)
                    return self._gm.bad_request(reason)

            synced = self._push_current_config(org)

            data = {
                "provider": provider_name,
                "action": "updated",
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - any error text can carry a key
            # Any other error's text can repeat a credential it was handed (a
            # contract validation error repeats its input), so neither the log
            # nor the response carries it.
            logger.warning("update_provider_error", **error_log_fields(e))
            return self._gm.bad_request(
                f"The provider could not be saved ({type(e).__name__})."
            )

    @validated_request(
        request_serializer=GatewayNameRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="remove-provider")
    def remove_provider(self, request, pk=None):
        """Soft-delete a provider credential and push config."""
        try:
            org = self._current_org(request)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            provider_name = request.validated_data.get("name")
            if not provider_name:
                return self._gm.bad_request("name is required")

            # A provider saved for a workspace this request is not in is
            # answered as not found, and stays as it is.
            providers = _providers_in_scope(
                request,
                AgentccProviderCredential.no_workspace_objects.filter(
                    organization=org,
                    provider_name=provider_name,
                    deleted=False,
                ),
            )
            with transaction.atomic():
                lock_org_payload(org.id)
                deleted_count = providers.update(
                    deleted=True, deleted_at=timezone.now()
                )

            if not deleted_count:
                return self._gm.not_found(f"Provider '{provider_name}' not found")

            synced = self._push_current_config(org)

            data = {
                "provider": provider_name,
                "action": "removed",
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("remove_provider_error", e)

    # ------------------------------------------------------------------
    # guardrails
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayToggleGuardrailRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="toggle-guardrail")
    def toggle_guardrail(self, request, pk=None):
        try:
            org = self._current_org(request)
            guardrail_name = request.validated_data.get("name")
            enabled = request.validated_data.get("enabled")
            if not guardrail_name or enabled is None:
                return self._gm.bad_request("name and enabled are required")

            target_field: str | None = None

            def _toggle_updater(cfg: AgentccOrgConfig) -> None:
                nonlocal target_field
                # The deadline starts once the row lock is held.
                lookups = Lookups(org, request.user)
                guardrails = cfg.guardrails or {}
                _refuse_policy_owned_guardrail(org, guardrails, guardrail_name)
                checks = _guardrail_checks_map(guardrails)
                if checks is not None:
                    # Same upsert defaults as a new rule below
                    key = _guardrail_check_key(checks, guardrail_name)
                    check = checks.setdefault(
                        key,
                        {"action": "block", "confidence_threshold": 0.8, "config": {}},
                    )
                    check["enabled"] = enabled
                    _require_runnable_check(
                        check, f"guardrails.checks.{key}", key, lookups
                    )
                    _require_supported_remediation(check, key)
                    cfg.guardrails = guardrails
                    target_field = "checks"
                    return

                field, rules, index = _guardrail_rule_slot(
                    guardrails, guardrail_name, {}
                )
                if index < len(rules):
                    rule = rules[index]
                    rule["enabled"] = enabled
                    _require_runnable_check(
                        rule, f"guardrails.{field}[{index}]", guardrail_name, lookups
                    )
                    _require_supported_remediation(rule, guardrail_name)
                else:
                    rules.append(
                        {
                            "name": guardrail_name,
                            "enabled": enabled,
                            "action": "block",
                            "threshold": 0.8,
                            "stage": "pre",
                            "mode": "sync",
                            "config": {},
                        }
                    )

                guardrails[field] = rules
                guardrails.setdefault("checks", {})
                cfg.guardrails = guardrails
                target_field = field

            def _mirror_toggle(previous: object, cfg: AgentccOrgConfig) -> None:
                mirror_quick_editor_checks(
                    org,
                    previous,
                    cfg.guardrails,
                    edited_names={guardrail_name},
                    target_field=target_field,
                )

            new_config, synced = self._update_org_config(
                org,
                _validate_guardrail_edit(_toggle_updater, on_validated=_mirror_toggle),
                user=request.user,
                desc=f"Toggle guardrail {guardrail_name} {'on' if enabled else 'off'}",
                lock_ui_guardrails=True,
                create_ui_guardrails=True,
            )
            data = {
                "guardrail": guardrail_name,
                "enabled": enabled,
                "version": new_config.version,
                "gateway_synced": synced,
                **_guardrail_notes_of(new_config),
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (MissingEvalId, MissingGuardrailCredentials) as e:
            return self._gm.bad_request(e.detail)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("toggle_guardrail_error", e)

    @staticmethod
    def _visible_protect_template_q(organization_id: Any, workspace: Any) -> Q:
        """Visibility filter for system protect templates.

        Global built-ins (no organization and no workspace) are visible to every
        caller. Tenant-scoped system templates are visible only when the
        caller's active workspace belongs to the caller's organization, either
        in that workspace or as an organization-level row with no workspace.
        """
        visible = Q(organization__isnull=True, workspace__isnull=True)
        workspace_id = getattr(workspace, "id", None)
        workspace_org_id = getattr(workspace, "organization_id", None)
        if (
            organization_id
            and workspace_id
            and workspace_org_id
            and str(workspace_org_id) == str(organization_id)
        ):
            visible |= Q(organization_id=organization_id) & (
                Q(workspace_id=workspace_id) | Q(workspace__isnull=True)
            )
        return visible

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=False, methods=["get"], url_path="protect-templates")
    def protect_templates(self, request):
        """Return eval templates compatible with the FI protect guardrail."""
        try:
            from model_hub.models.evals_metric import EvalTemplate

            # Protect-compatible eval templates.
            protect_metrics = [
                "toxicity",
                "bias_detection",
                "prompt_injection",
                "data_privacy_compliance",
                "protect_flash",
            ]

            org = self._current_org(request)
            workspace = getattr(request, "workspace", None)
            templates = EvalTemplate.no_workspace_objects.filter(
                self._visible_protect_template_q(getattr(org, "id", None), workspace),
                owner="system",
                deleted=False,
                name__in=protect_metrics,
            ).values("eval_id", "name", "description")

            result = [
                {
                    "eval_id": t["eval_id"],
                    "name": t["name"],
                    "description": t["description"] or "",
                }
                for t in templates
            ]

            return self._gm.success_response(result)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("protect_templates_error", e, READ_FAILED)

    @validated_request(
        request_serializer=GatewayNamedConfigRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-guardrail")
    def update_guardrail(self, request, pk=None):
        try:
            org = self._current_org(request)
            guardrail_name = request.validated_data.get("name")
            guardrail_config = request.validated_data.get("config")
            if not guardrail_name or not guardrail_config:
                return self._gm.bad_request("name and config are required")
            invalid = _invalid_threshold_field(guardrail_config)
            if invalid:
                return self._gm.bad_request(f"{invalid} must be a number from 0 to 1")
            inner_config = guardrail_config.get("config")
            if inner_config is not None and not isinstance(inner_config, dict):
                return self._gm.bad_request("config.config must be a JSON object.")
            # Each host is looked up once across the payload and the merged
            # entry.
            lookups = Lookups(org, request.user)
            reason = guardrail_settings_error(
                guardrail_config,
                path="config",
                check_name=guardrail_name,
                lookups=lookups,
            )
            section = {"checks": {guardrail_name: guardrail_config}}
            reason = reason or guardrails_empty_pattern_error(section, "config")
            if reason:
                return self._gm.bad_request(reason)
            if contains_plaintext_guardrail_secret(guardrail_config):
                return self._gm.bad_request(
                    "Plaintext guardrail credentials cannot be saved via "
                    "update-guardrail; save through org-configs or "
                    "guardrail-policies so credentials are encrypted."
                )

            submitted_secrets: dict[str, set[str]] = {}
            target_field: str | None = None

            def _update_updater(cfg: AgentccOrgConfig) -> None:
                nonlocal target_field
                # The merged entry's deadline starts once the row lock is
                # held, so a wait for the lock does not use it up. Hosts the
                # payload named keep their answers.
                merged_lookups = Lookups(org, request.user)
                merged_lookups.reasons.update(lookups.reasons)
                guardrails = cfg.guardrails or {}
                _refuse_policy_owned_guardrail(org, guardrails, guardrail_name)
                checks = _guardrail_checks_map(guardrails)
                if checks is not None:
                    # Merge, so _policy and fields the payload leaves out stay.
                    # A new check is enabled unless the payload says otherwise,
                    # as a new rule is (rules default enabled when pushed).
                    key = _guardrail_check_key(checks, guardrail_name)
                    checks[key] = {
                        **checks.get(key, {"enabled": True}),
                        **_guardrail_check_fields(guardrail_config),
                    }
                    _require_runnable_check(
                        checks[key], f"guardrails.checks.{key}", key, merged_lookups
                    )
                    _require_supported_remediation(checks[key], key)
                    _refuse_new_check_error({"checks": {key: checks[key]}}, org)
                    cfg.guardrails = guardrails
                    target_field = "checks"
                    return

                field, rules, index = _guardrail_rule_slot(
                    guardrails, guardrail_name, guardrail_config
                )
                updated = {**guardrail_config, "name": guardrail_name}
                if field == "checks":
                    # Retain omitted fields and policy-owned metadata.
                    existing = rules[index] if index < len(rules) else {}
                    updated = {
                        **existing,
                        **{k: v for k, v in updated.items() if not k.startswith("_")},
                    }
                    _require_runnable_check(
                        updated,
                        f"guardrails.checks[{index}]",
                        guardrail_name,
                        merged_lookups,
                    )
                else:
                    # Keep only the policy link the saved rules already hold.
                    updated = without_client_policy_refs(
                        {"rules": [updated]},
                        guardrails,
                    )["rules"][0]
                    if reason := redact_check_error(
                        guardrail_name, updated, f"guardrails.{field}[{index}]"
                    ):
                        raise SettingsRefused(reason)
                _require_supported_remediation(updated, guardrail_name)
                _refuse_new_check_error({"rules": [updated]}, org)
                if index < len(rules):
                    rules[index] = updated
                else:
                    rules.append(updated)
                guardrails[field] = rules
                cfg.guardrails = guardrails
                target_field = field

            def _mirror_update(previous: object, cfg: AgentccOrgConfig) -> None:
                mirror_quick_editor_checks(
                    org,
                    previous,
                    cfg.guardrails,
                    edited_names={guardrail_name},
                    submitted_secrets=submitted_secrets,
                    target_field=target_field,
                )

            new_config, synced = self._update_org_config(
                org,
                _validate_guardrail_edit(_update_updater, on_validated=_mirror_update),
                user=request.user,
                desc=f"Update guardrail {guardrail_name}",
                lock_ui_guardrails=True,
                create_ui_guardrails=True,
            )
            data = {
                "guardrail": guardrail_name,
                "action": "updated",
                "version": new_config.version,
                "gateway_synced": synced,
                **_guardrail_notes_of(new_config),
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (MissingEvalId, MissingGuardrailCredentials) as e:
            return self._gm.bad_request(e.detail)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("update_guardrail_error", e)

    @update_guardrail.mapping.delete
    @validated_request(
        request_serializer=GatewayNameRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def remove_guardrail(self, request, pk=None):
        """Remove an org-wide guardrail rule from all stored shapes and push."""
        try:
            org = self._current_org(request)
            guardrail_name = (request.validated_data.get("name") or "").strip()
            if not guardrail_name:
                return self._gm.bad_request("name is required")

            def updater(cfg: AgentccOrgConfig) -> None:
                _remove_guardrail_rule(org, cfg, guardrail_name)

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Remove guardrail {guardrail_name}",
            )
            data = {
                "guardrail": guardrail_name,
                "action": "removed",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except _GuardrailRuleNotFound as e:
            return self._gm.not_found(str(e))
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("remove_guardrail_error", e)

    # ------------------------------------------------------------------
    # test-playground
    # ------------------------------------------------------------------

    @staticmethod
    def _is_guardrail_block(status_code: int, body: object) -> bool:
        """Return whether a gateway chat response is a guardrail block.

        HTTP 446 is the legacy block status. HTTP 403 is also used for model,
        key, and permission errors, so a 403 counts as blocked only when the
        error envelope reports ``error.type == "guardrail_error"``.
        """
        if status_code == 446:
            return True
        if status_code != 403 or not isinstance(body, dict):
            return False
        error = body.get("error")
        if not isinstance(error, dict):
            return False
        error_type = error.get("type")
        return isinstance(error_type, str) and error_type == "guardrail_error"

    def _revoke_playground_key(self, client, playground_key_id):
        if not playground_key_id:
            return
        try:
            client.revoke_key(playground_key_id)
        except GatewayClientError as e:
            log_failure(
                logger,
                "playground_key_revoke_failed",
                e,
                key_id=playground_key_id,
            )

    def _prepare_playground_call(self, request):
        """Validate playground inputs, sync org config, and mint a temporary key."""
        prompt = request.validated_data["prompt"]
        if not prompt.strip():
            return None, self._gm.bad_request("prompt is required")

        model = request.validated_data.get("model", "")
        system_prompt = request.validated_data.get("system_prompt", "")
        temperature = request.validated_data.get("temperature")
        max_tokens = request.validated_data.get("max_tokens")
        top_p = request.validated_data.get("top_p")
        reasoning_effort = request.validated_data.get("reasoning_effort")
        tools = request.validated_data.get("tools")
        tool_choice = request.validated_data.get("tool_choice")
        client = get_gateway_client()

        org_id = self._current_org_id(request)
        if not org_id:
            return None, self._gm.bad_request(
                "An active organization is required for playground testing"
            )
        # The playground may be a new org's first use of the gateway, before it
        # has a key of its own.
        org = self._current_org(request)
        if org is not None:
            ensure_first_org_config(org, user=request.user)
        if not self._ensure_org_config_pushed(client, org_id):
            return None, self._gm.bad_request(
                "Could not sync the active organization config to the gateway"
            )

        playground_key_id, api_key = self._create_playground_api_key(
            client, org_id, user_id=request.user.pk
        )
        if not api_key:
            self._revoke_playground_key(client, playground_key_id)
            return None, self._gm.bad_request(
                "Could not obtain an API key for playground testing"
            )

        try:
            if not model:
                model = self._pick_default_model(request, org_id=org_id)
                if not model:
                    self._revoke_playground_key(client, playground_key_id)
                    return None, self._gm.bad_request(
                        "No model specified and no providers configured. "
                        "Please specify a model or configure a provider first."
                    )

            return (
                {
                    "client": client,
                    "organization": self._current_org(request) or org_id,
                    "playground_key_id": playground_key_id,
                    "api_key": api_key,
                    "prompt": prompt,
                    "model": model,
                    "system_prompt": system_prompt,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "top_p": top_p,
                    "reasoning_effort": reasoning_effort,
                    "tools": tools,
                    "tool_choice": tool_choice,
                },
                None,
            )
        except BaseException:
            self._revoke_playground_key(client, playground_key_id)
            raise

    @validated_request(
        request_serializer=GatewayPlaygroundTestRequestSerializer,
        responses={
            200: GatewayPlaygroundTestResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test-playground")
    def test_playground(self, request, pk=None):
        """Send a real chat completion through the gateway to test guardrails."""
        client = None
        playground_key_id = None
        try:
            prep, err = self._prepare_playground_call(request)
            if err is not None:
                return err
            client = prep["client"]
            playground_key_id = prep["playground_key_id"]
            model = prep["model"]

            status_code, body, headers = client.send_chat_completion(
                prompt=prep["prompt"],
                model=model,
                api_key=prep["api_key"],
                system_prompt=prep["system_prompt"] or None,
                cache_control="no-store",
                tools=prep["tools"],
                tool_choice=prep["tool_choice"],
                temperature=prep["temperature"],
                max_tokens=prep["max_tokens"],
                top_p=prep["top_p"],
                reasoning_effort=prep["reasoning_effort"],
            )

            # Extract guardrail info from response
            guardrail_info = {}
            triggered = False
            for key, val in headers.items():
                lk = key.lower()
                if "guardrail" in lk or "x-agentcc" in lk:
                    guardrail_info[key] = val
                if lk == "x-agentcc-guardrail-triggered":
                    triggered = str(val).lower() == "true"
            blocked = self._is_guardrail_block(status_code, body)

            return self._gm.success_response(
                {
                    "status_code": status_code,
                    "body": body,
                    "guardrail_headers": guardrail_info,
                    "model": model,
                    "blocked": blocked,
                    # A warn or log hit goes through and is marked by the
                    # guardrail-triggered header; 246 is the legacy warn code.
                    "warned": status_code == 246
                    or (triggered and not blocked and status_code < 400),
                }
            )
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("test_playground_error", e, _test_failure(e))
        finally:
            if client is not None:
                self._revoke_playground_key(client, playground_key_id)

    @validated_request(
        request_serializer=GatewayPlaygroundTestRequestSerializer,
        responses={
            200: openapi.Response(
                description="Server-Sent Events stream of playground chat completion chunks.",
                schema=openapi.Schema(type=openapi.TYPE_STRING),
            ),
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        produces=["text/event-stream"],
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test-playground-stream")
    def test_playground_stream(self, request, pk=None):
        """Stream a real chat completion through the gateway as Server-Sent Events."""
        try:
            prep, err = self._prepare_playground_call(request)
            if err is not None:
                return err
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("test_playground_stream_error", e, GATEWAY_FAILED)

        client = prep["client"]
        playground_key_id = prep["playground_key_id"]
        model = prep["model"]
        organization = prep["organization"]
        revoked = False

        def _revoke_once():
            nonlocal revoked
            if not revoked:
                revoked = True
                self._revoke_playground_key(client, playground_key_id)

        def _event_stream():
            try:
                with client.stream_chat_completion(
                    prompt=prep["prompt"],
                    model=model,
                    api_key=prep["api_key"],
                    system_prompt=prep["system_prompt"] or None,
                    cache_control="no-store",
                    tools=prep["tools"],
                    tool_choice=prep["tool_choice"],
                    temperature=prep["temperature"],
                    max_tokens=prep["max_tokens"],
                    top_p=prep["top_p"],
                    reasoning_effort=prep["reasoning_effort"],
                ) as upstream_response:
                    yield from relay_chat_stream(upstream_response, model)
            except Exception as e:  # noqa: BLE001 - SSE boundary: fixed message, logged by class
                log_failure(logger, "test_playground_stream_error", e)
                yield sse("error", {"message": _test_failure(e)})
            finally:
                _revoke_once()

        def _guarded_stream():
            guarded = stream_while_member(_event_stream(), request, organization)
            try:
                yield from guarded
            finally:
                close = getattr(guarded, "close", None)
                if close is not None:
                    close()
                _revoke_once()

        class _ClosableStream:
            def __init__(self, inner):
                self._inner = inner

            def __iter__(self):
                return self

            def __next__(self):
                return next(self._inner)

            def close(self):
                try:
                    close = getattr(self._inner, "close", None)
                    if close is not None:
                        close()
                finally:
                    _revoke_once()

        response = IncrementalStreamingHttpResponse(
            _ClosableStream(_guarded_stream()),
            content_type="text/event-stream",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response

    def _ensure_org_config_pushed(self, client, org_id):
        """Push the org's active config to the gateway (idempotent)."""
        try:
            config = AgentccOrgConfig.no_workspace_objects.filter(
                organization_id=org_id, is_active=True, deleted=False
            ).first()
            if not config:
                return True

            # The playground calls the replica the push reaches, so whether
            # the bulk sync serves the org to the others does not matter here.
            if not push_org_config(org_id, config, replica_only=True):
                logger.warning("playground_config_push_failed", org_id=org_id)
                return False

            client.get_org_config(org_id)
            return True
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            log_failure(logger, "playground_config_push_failed", e, org_id=org_id)
            return False

    def _create_playground_api_key(self, client, org_id, user_id=None):
        playground_key_name = f"__playground_{org_id[:8]}_{uuid.uuid4().hex[:8]}__"
        metadata = {
            "org_id": str(org_id),
            "purpose": "playground-testing",
            "allow_policy_override": "true",
        }
        # The gateway binds a key to a person at create (user_id): the
        # authenticated user running the playground, passed in by the view.
        if not user_id:
            user = getattr(getattr(self, "request", None), "user", None)
            user_id = getattr(user, "id", None)
        if user_id:
            metadata["user_id"] = str(user_id)
        try:
            result = client.create_key(
                name=playground_key_name,
                owner="playground",
                metadata=metadata,
            )
            return result.get("id", ""), result.get("key", "")
        except GatewayClientError as e:
            log_failure(logger, "playground_key_create_failed", e, org_id=org_id)
            return None, None

    def _pick_default_model(self, request, org_id=None):
        if not org_id:
            return None
        try:
            providers = _providers_in_scope(
                request,
                AgentccProviderCredential.no_workspace_objects.filter(
                    organization_id=org_id,
                    is_active=True,
                    deleted=False,
                ),
            ).order_by("created_at", "id")
            for models_list in providers.values_list("models_list", flat=True):
                if not isinstance(models_list, list):
                    continue
                for entry in models_list:
                    if isinstance(entry, str) and entry:
                        return entry
                    if isinstance(entry, dict):
                        name = entry.get("name", "")
                        if isinstance(name, str) and name:
                            return name
        except DatabaseError as e:
            log_failure(logger, "playground_default_model_lookup_failed", e)
        return None

    # ------------------------------------------------------------------
    # budgets
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayBudgetSetRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="set-budget")
    def set_budget(self, request, pk=None):
        try:
            org = self._current_org(request)
            level = request.validated_data.get("level")
            budget_config = request.validated_data.get("config")
            if not level or not budget_config:
                return self._gm.bad_request("level and config are required")

            def updater(cfg):
                updated_budgets = _set_budget_level_config(
                    cfg.budgets,
                    level,
                    budget_config,
                )
                reason = budget_limits_error(
                    _set_budget_level_config({}, level, budget_config)
                ) or budget_keys_validation_error(org, updated_budgets, cfg.budgets)
                if reason:
                    raise SettingsRefused(reason)
                cfg.budgets = updated_budgets

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Set budget {level}",
                set_budget_level=_normalize_budget_level_key(level),
            )
            data = {
                "budget": level,
                "action": "set",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if _normalize_budget_level_key(level) in ORG_BUDGET_LEVELS:
                periods = effective_budget_periods(new_config.budgets)
                data["period"] = periods[("org", "")]
            data |= budget_keys_note(org, new_config.budgets)
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("set_budget_error", e)

    @validated_request(
        request_serializer=GatewayBudgetRemoveRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="remove-budget")
    def remove_budget(self, request, pk=None):
        try:
            org = self._current_org(request)
            level = request.validated_data.get("level")
            if not level:
                return self._gm.bad_request("level is required")

            def updater(cfg):
                cfg.budgets = _remove_budget_level_config(cfg.budgets, level)

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Remove budget {level}",
            )
            data = {
                "budget": level,
                "action": "removed",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("remove_budget_error", e)

    # ------------------------------------------------------------------
    # alert channels (Gateway > Monitoring > Channels)
    # ------------------------------------------------------------------

    @validated_request(
        request_serializer=GatewayAlertChannelUpdateRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-alert-channel")
    def update_alert_channel(self, request, pk=None):
        """Edit one alert channel in place and push.

        Renaming it renames it in every rule that notifies it. A URL or header
        value sent back as a read shows it keeps the stored one while the
        channel's type and URL stay as stored.
        """
        try:
            org = self._current_org(request)
            name = request.validated_data["name"]
            channel = dict(request.validated_data["channel"])
            refuse_control_characters("alerting", {"channels": [channel]})
            refuse_ciphertext("alerting", {"channels": [channel]})

            def updater(cfg):
                value = edit_alert_channel(cfg.alerting, name, channel)
                reason = alerting_settings_error(
                    value, lookups=Lookups(org, request.user)
                )
                if reason:
                    raise SettingsRefused(reason)
                cfg.alerting = value

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc=f"Edit alert channel {name}",
            )
            data = {"version": new_config.version, "gateway_synced": synced}
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except DatabaseError as e:
            logger.error("update_alert_channel_error", **error_log_fields(e))
            return self._gm.bad_request(SAVE_FAILED_MESSAGE)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("update_alert_channel_error", e)

    @validated_request(
        request_serializer=GatewayAlertChannelTestRequestSerializer,
        responses={
            200: GatewayAlertChannelTestResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test-alert-channel")
    def test_alert_channel(self, request, pk=None):
        """Send a sample alert through one saved channel, from the gateway.

        The gateway sends it as it sends a real alert (same egress guard,
        headers and timeout), and the answer says whether the destination
        accepted it, its HTTP status, and otherwise why not.
        """
        try:
            org = self._current_org(request)
            result = send_stored_channel_test(
                org, request.validated_data["name"], get_gateway_client()
            )
            return self._gm.success_response(result)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("test_alert_channel_error", e, GATEWAY_FAILED)

    # --- Batch API proxy ---

    @validated_request(
        request_serializer=GatewayBatchSubmitRequestSerializer,
        responses={
            200: GatewayBatchSubmitResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
            409: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="submit-batch")
    def submit_batch(self, request, pk=None):
        # After request validation, refused before the view's other checks and
        # any gateway call when this console cannot submit a batch
        # (console_batch_submission_available).
        if not console_batch_submission_available():
            return unavailable_response(batch=True)
        try:
            client = get_gateway_client()
            requests_list = request.validated_data.get("requests", [])
            max_concurrency = request.validated_data.get("max_concurrency", 5)
            if not requests_list:
                return self._gm.bad_request("requests array is required")
            org_id = self._current_org_id(request)
            if not org_id:
                return self._gm.forbidden_response(BATCH_ORG_REQUIRED)
            result = client.submit_batch(requests_list, max_concurrency, owner=org_id)
            batch_id = result.get("batch_id") or result.get("id")
            unknown = result.get("status") == "outcome_unknown"
            if batch_id:
                try:
                    cache.set(f"agentcc_batch:{batch_id}", org_id, timeout=86400)
                    cache.set(
                        f"agentcc_batch_user:{batch_id}",
                        str(request.user.id),
                        timeout=86400,
                    )
                except Exception as e:  # noqa: BLE001 - cache errors vary by backend
                    # The gateway has the batch either way: answer with what it
                    # said, never the cache's error text or a prompt to resubmit.
                    logger.warning(
                        "submit_batch_cache_set_failed", error_type=type(e).__name__
                    )
            if unknown:
                message = BATCH_NOT_CONFIRMED
                if batch_id:
                    message += f" Batch ID: {batch_id}"
                return self._gm.bad_request(message)
            return self._gm.success_response(result)
        except GatewayClientError as e:
            if e.status_code == 503:
                return self._gm.bad_request(BATCH_NOT_CONFIRMED)
            return self._failed("submit_batch_error", e, GATEWAY_FAILED)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("submit_batch_error", e, GATEWAY_FAILED)

    def _batch_org_id(self, request, batch_id):
        """The organization a batch lookup runs as, or None for not found.

        A batch this console recorded (agentcc_batch:{id}) is read only by its
        own organization; a legacy entry of "" stands for no organization. A
        batch it did not record is looked up as the caller's organization: the
        gateway finds only a batch of exactly that organization, so another
        organization's batch reads as not found. A caller with no organization
        is not looked up, since an empty org_id finds batches of no
        organization. An ID that is not of a form the gateway accepts
        (batch- and 12 or 32 lowercase hex digits) is not found and never sent.
        """
        if not isinstance(batch_id, str) or not _BATCH_ID_FORM.fullmatch(batch_id):
            return None
        caller_org_id = self._current_org_id(request)
        recorded_org_id = cache.get(f"agentcc_batch:{batch_id}")
        if recorded_org_id is not None:
            return recorded_org_id if recorded_org_id == caller_org_id else None
        return caller_org_id or None

    @swagger_auto_schema(
        responses={
            200: GatewayBatchDetailResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"], url_path="get-batch")
    def get_batch(self, request, pk=None):
        try:
            client = get_gateway_client()
            batch_id = request.query_params.get("batch_id")
            if not batch_id:
                return self._gm.bad_request("batch_id query param is required")
            org_id = self._batch_org_id(request, batch_id)
            if org_id is None:
                return self._gm.not_found("Batch not found")
            if not self._batch_visible(request, batch_id):
                return self._gm.not_found("Batch not found")
            result = client.get_batch(batch_id, org_id=org_id)
            return self._gm.success_response(result)
        except GatewayClientError as e:
            if e.status_code == 404:
                return self._gm.not_found("Batch not found")
            return self._failed("get_batch_error", e, GATEWAY_FAILED)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("get_batch_error", e, GATEWAY_FAILED)

    @validated_request(
        request_serializer=GatewayBatchRequestSerializer,
        responses={
            200: GatewayBatchCancelResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
            403: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="cancel-batch")
    def cancel_batch(self, request, pk=None):
        # Refused before the lookup, the cache and any gateway call, so the
        # answer is the same whether or not the batch exists. A batch recorded
        # here carries no workspace (agentcc_batch:{id} holds the organization
        # alone), so the organization role decides who may cancel;
        # _batch_visible still limits a workspace-bound key to its own batches.
        if not is_gateway_admin(request):
            return self._gm.forbidden_response(BATCH_CANCEL_ADMIN)
        try:
            client = get_gateway_client()
            batch_id = request.validated_data.get("batch_id")
            if not batch_id:
                return self._gm.bad_request("batch_id is required")
            org_id = self._batch_org_id(request, batch_id)
            if org_id is None:
                return self._gm.not_found("Batch not found")
            if not self._batch_visible(request, batch_id):
                return self._gm.not_found("Batch not found")
            result = client.cancel_batch(batch_id, org_id=org_id)
            return self._gm.success_response(result)
        except GatewayClientError as e:
            if e.status_code == 404:
                return self._gm.not_found("Batch not found")
            return self._failed("cancel_batch_error", e, GATEWAY_FAILED)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("cancel_batch_error", e, GATEWAY_FAILED)

    @swagger_auto_schema(
        responses={
            200: GatewayProvidersResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"])
    def providers(self, request, pk=None):
        try:
            client = get_gateway_client()

            org = getattr(request, "organization", None)
            db_credentials = {}
            org_credential_providers: set[str] = set()
            if org:
                org_creds_qs = AgentccProviderCredential.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                )
                org_credential_providers = {
                    name.strip().lower()
                    for name in org_creds_qs.values_list("provider_name", flat=True)
                    if isinstance(name, str) and name.strip()
                }
                # The providers the request may see, as health_check lists them.
                for cred in _providers_in_scope(request, org_creds_qs):
                    db_credentials[cred.provider_name] = {
                        "id": str(cred.id),
                        "display_name": cred.display_name,
                        "base_url": cred.base_url,
                        "api_format": cred.api_format,
                        "models": cred.models_list,
                        "workspace_id": cred.workspace_id,
                        "left_out_reason": provider_left_out_reason(cred),
                    }

            gateway_health = {}
            gw_health_ok = False
            try:
                provider_health = client.provider_health()
                gw_health_ok = True
                gw_providers = provider_health.get("providers", [])
                if isinstance(gw_providers, list):
                    for p in gw_providers:
                        pid = p.get("id") or p.get("name") or p.get("provider_name")
                        if pid:
                            gateway_health[pid] = p
                elif isinstance(gw_providers, dict):
                    gateway_health = gw_providers
            except Exception as e:  # noqa: BLE001 - the request logs still give a status
                logger.warning("providers_health_read_failed", **error_log_fields(e))

            # Scoped provider stats from request logs (last 24h). These say
            # nothing about the organization's own provider: a guardrail block,
            # a refusal by a limit or budget or by the gateway for any other
            # reason, a request that the caller ended, and a request on Future
            # AGI credits.
            # The totals kept with log storage off cannot tell those apart, so
            # they are shown and give no status.
            # A log row names the provider that answered; one that failed before
            # it is in the request's attempts.
            stats_by_provider: dict[str, list[dict[str, Any]]] = {}
            logged_by_provider: dict[str, list[dict[str, Any]]] = {}
            default_workspace_ids: set[Any] = set()
            if org:
                if any(
                    creds["workspace_id"] is not None
                    for creds in db_credentials.values()
                ):
                    default_workspace_ids = _default_workspace_ids_for_org(org)
                now = timezone.now()
                since = now - datetime.timedelta(hours=24)
                recent = now - _RECENT_CALLS_WINDOW
                logs = _request_logs_in_scope(request, org, since)
                stats_qs = (
                    logs.exclude(billing_mode=MANAGED)
                    .exclude(
                        Q(
                            guardrail_triggered=True,
                            status_code__in=_GUARDRAIL_BLOCK_STATUS_CODES,
                        )
                        & ~Q(error_source="provider")
                    )
                    .exclude(error_category__in=_OWN_LIMIT_ERROR_CATEGORIES)
                    .exclude(
                        Q(error_source="gateway", status_code__range=(400, 499))
                        & ~Q(error_category="provider")
                    )
                    .exclude(
                        error_source="gateway",
                        error_code__in=_REFUSED_BEFORE_THE_CALL_CODES,
                    )
                    .exclude(error_source="client")
                    .values("provider", "workspace_id")
                    .annotate(
                        request_count=Count("id"),
                        latency_sum=Sum("latency_ms"),
                        latency_count=Count("latency_ms"),
                        error_count=Count("id", filter=Q(is_error=True)),
                        recent_calls=Count("id", filter=Q(started_at__gte=recent)),
                        recent_failures=Count(
                            "id", filter=Q(started_at__gte=recent, is_error=True)
                        ),
                    )
                )
                for row in (
                    *stats_qs,
                    *failures_saved_by_another_provider(logs, recent),
                ):
                    stats_by_provider.setdefault(row["provider"], []).append(row)
                    logged_by_provider.setdefault(row["provider"], []).append(row)
                for row in _provider_bucket_stats_rows(request, org, since, recent):
                    stats_by_provider.setdefault(row["provider"], []).append(row)

            merged = []
            for pid, creds in db_credentials.items():
                gw_data = gateway_health.get(pid, {})
                pstats = _summarize_provider_stats(
                    stats_by_provider.get(pid, []),
                    creds["workspace_id"],
                    default_workspace_ids,
                )
                request_status = _status_from_requests(
                    _summarize_provider_stats(
                        logged_by_provider.get(pid, []),
                        creds["workspace_id"],
                        default_workspace_ids,
                    )
                )
                healthy = gw_data.get("healthy", True)
                circuit_state = (gw_data.get("circuit_state") or "n/a").lower()
                circuit_kind = _normalize_circuit_state(circuit_state)
                if (
                    not healthy
                    or circuit_kind == "open"
                    or request_status == "unhealthy"
                ):
                    status = "unhealthy"
                elif circuit_kind == "half_open" or request_status == "degraded":
                    status = "degraded"
                else:
                    status = "healthy"
                left_out_reason = creds["left_out_reason"]
                push_state = {"pushed": left_out_reason is None}
                if left_out_reason:
                    push_state["status_reason"] = left_out_reason
                merged.append(
                    {
                        **push_state,
                        "id": pid,
                        "name": pid,
                        "status": status,
                        "healthy": status != "unhealthy",
                        "circuit_state": circuit_state,
                        "display_name": creds.get("display_name", ""),
                        "base_url": creds.get("base_url", ""),
                        "api_format": creds.get("api_format", ""),
                        "models": creds.get("models", []),
                        "request_count": pstats.get("request_count", 0),
                        "avg_latency": pstats.get("avg_latency_ms", 0),
                        "error_rate": pstats.get("error_rate", 0),
                        "recent_calls": pstats.get("recent_calls", 0),
                        "recent_failures": pstats.get("recent_failures", 0),
                    }
                )

            payload = {"providers": merged}
            if gw_health_ok and org is not None:
                in_scope_providers = {
                    pid.strip().lower()
                    for pid in db_credentials
                    if isinstance(pid, str) and pid.strip()
                }
                try:
                    models_resp = client.get_org_models(str(org.id))
                    if isinstance(models_resp, dict) and isinstance(
                        models_resp.get("data"), list
                    ):
                        filtered_models = []
                        for model in models_resp["data"]:
                            if not isinstance(model, dict):
                                continue
                            owner = model.get("owned_by")
                            owner_key = (
                                owner.strip().lower() if isinstance(owner, str) else ""
                            )
                            if (
                                owner_key
                                and owner_key in org_credential_providers
                                and owner_key not in in_scope_providers
                            ):
                                continue
                            filtered_models.append(model)
                        payload["gateway_models"] = filtered_models
                except Exception as e:  # noqa: BLE001 - optional pricing metadata
                    logger.warning(
                        "providers_org_models_fetch_failed",
                        org_id=str(org.id),
                        **error_log_fields(e),
                    )
            return self._gm.success_response(payload)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("providers_error", e, READ_FAILED)

    # --- MCP ---

    # The gateway's unscoped MCP registry belongs to the operator and contains
    # startup servers only. A matching server ID does not establish tenant
    # ownership, so health and counts come from its status for the caller's
    # organization, for the organization's saved servers alone.
    @swagger_auto_schema(
        responses={
            200: GatewayMCPStatusResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-status")
    def mcp_status(self, request, pk=None):
        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=self._current_org(request), is_active=True, deleted=False
        ).first()
        mcp = (cfg.mcp or {}) if cfg else {}
        servers = mcp.get("servers") or {}
        caps = probe_gateway_runtime_capabilities()
        payload: dict[str, Any] = {
            "enabled": mcp.get("enabled") is True,
            "sessions": 0,
            "tools": 0,
            "resources": 0,
            "prompts": 0,
            "servers": [{"id": sid, "status": "configured"} for sid in servers],
            # A switch the gateway itself reports off is off, whatever is set
            # here: it would refuse what the console offers.
            "features": {
                **mcp_capabilities(),
                # The same switch the virtual-bundle save checks, so the console
                # offers a saved, enforced bundle exactly when the save would be
                # accepted.
                "virtual_servers": virtual_servers_enabled(),
                **dict.fromkeys(caps.get("mcp_features_off", ()), False),
            },
        }
        # The sign-in needs the gateway too, which has switches of its own. One
        # that is too old or down does not say, and then this platform's counts.
        if caps.get("client_oauth") is False:
            payload["features"]["client_oauth"] = False
        # Approvals are part of MCP: a gateway with MCP off, down or too old to
        # say has none, so it is not asked for their store.
        if caps.get("mcp_enabled") is True:
            store = approval_store()
            if store is not None:
                payload["features"]["approval_store"] = store
        profile = caps.get("deployment_profile")
        if profile:
            payload["deployment_profile"] = profile
        if "mcp_enabled" in caps:
            payload["gateway_mcp_enabled"] = caps["mcp_enabled"]
            if caps["mcp_enabled"] is False:
                payload["enabled"] = False
                payload["reason"] = "gateway_mcp_disabled"
        elif profile == "hosted":
            # Hosted fails closed unless GET /-/config explicitly reports mcp.enabled=true.
            payload["enabled"] = False
            payload["reason"] = caps.get("reason") or "gateway_mcp_disabled"
            payload["gateway_mcp_enabled"] = False
        elif caps.get("reason"):
            payload["reason"] = caps["reason"]
        org = self._current_org(request)
        asks = payload["enabled"] and "reason" not in payload
        if org and servers and isinstance(servers, dict) and asks:
            payload |= server_status(str(org.id), servers)
            for row in payload["servers"]:
                if not isinstance(row, dict) or row.get("tool_count"):
                    continue
                server_cfg = servers.get(row.get("id"))
                if not isinstance(server_cfg, dict):
                    continue
                credential = server_cfg.get("credential")
                mode = server_cfg.get("credential_mode") or (
                    credential.get("mode") if isinstance(credential, dict) else None
                )
                if str(mode or "").strip().lower() == "per_user":
                    row.pop("tool_count", None)
        if "tools_enabled" in caps:
            payload["gateway_tools_enabled"] = caps["tools_enabled"]
        elif profile == "hosted":
            payload["gateway_tools_enabled"] = False
        if "triggers_enabled" in caps:
            payload["gateway_triggers_enabled"] = caps["triggers_enabled"]
        elif profile == "hosted":
            payload["gateway_triggers_enabled"] = False
        return self._gm.success_response(payload)

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-tools")
    def mcp_tools(self, request, pk=None):
        vs = (request.query_params.get("vs") or "").strip() or None
        return self._mcp_inventory(
            request,
            "tools",
            lambda client, org_id: client.mcp_tools(org_id=org_id, vs=vs),
            enrich=lambda org, tools: self._with_tool_stats(request, org, tools),
        )

    def _mcp_gateway_failed(self, e, org, kind):
        """The answer when the gateway did not serve the organization's ``kind``. The
        error's own text can hold the gateway's internal address, so it stays out."""
        if e.status_code == 404:
            if e.error_code == "org_not_found":
                return self._gm.custom_error_response(
                    404,
                    "The gateway serves no MCP server of this organization.",
                    code="org_not_found",
                )
            if e.error_code == "virtual_server_not_found":
                return self._gm.custom_error_response(
                    404,
                    "Virtual server not found.",
                    code="virtual_server_not_found",
                )
            return self._gm.custom_error_response(
                404,
                "Gateway MCP is disabled.",
                code="gateway_mcp_disabled",
            )
        logger.warning(
            "mcp_gateway_unavailable",
            kind=kind,
            org_id=str(org.id),
            status_code=e.status_code,
            error_code=e.error_code,
        )
        status_code = 503 if e.status_code is None or e.status_code >= 500 else 502
        return self._gm.custom_error_response(
            status_code,
            f"Gateway MCP {kind} are currently unavailable.",
            code=e.error_code,
        )

    def _with_tool_stats(self, request, org, tools):
        """Each tool with ``stats`` over the calls the tool-call log shows this
        caller (views/mcp_tool_calls.py): all of the organization's for an
        Owner or Admin, else their own. Without ``stats`` where that log is
        off."""
        if not tool_calls_enabled():
            return tools
        own_only = _is_workspace_bound_key(request) or not is_gateway_admin(request)
        return with_tool_stats(
            org, tools, user_id=str(request.user.pk) if own_only else None
        )

    def _running_mcp(self, org) -> dict[str, Any]:
        """The org's saved MCP settings while the gateway runs them, else {}."""
        if not org:
            return {}
        cfg = AgentccOrgConfig.no_workspace_objects.filter(
            organization=org, is_active=True, deleted=False
        ).first()
        mcp = cfg.mcp if cfg is not None else None
        # _mcp_servers is empty unless mcp is a dict.
        if not _mcp_servers(cfg) or mcp.get("enabled") is not True:  # type: ignore[union-attr]
            return {}
        return mcp  # type: ignore[return-value]

    def _mcp_inventory(self, request, kind, read, enrich=None):
        """What the gateway lists for the org's own servers: its ``kind``
        (tools, resources or prompts), never the operator's startup servers'.
        ``enrich(org, items)`` adds what the app knows of them."""
        org = self._current_org(request)
        servers = self._running_mcp(org).get("servers")
        if not servers:
            return self._gm.success_response([])
        try:
            payload = read(get_gateway_client(), str(org.id))
        except GatewayClientError as e:
            if e.status_code == 404 and e.error_code == "org_not_found":
                return self._gm.success_response([])
            return self._mcp_gateway_failed(e, org, kind)
        items = payload.get(kind) if isinstance(payload, dict) else payload
        listed = [
            item
            for item in (items if isinstance(items, list) else [])
            if isinstance(item, dict)
            and (item.get("server_id") or item.get("server")) in servers
        ]
        return self._gm.success_response(enrich(org, listed) if enrich else listed)

    @validated_request(
        query_serializer=GatewayMCPServedToolsQuerySerializer,
        responses={
            200: GatewayMCPServedToolsResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
            502: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="mcp-served-tools",
        permission_classes=[IsAuthenticated, IsOrganizationViewerOrAbove],
    )
    def mcp_served_tools(self, request, pk=None):
        """The tools the gateway's MCP runtime serves this organization now.

        Read-only, so every active member, Viewer and up, may read it.
        ``vs``, ``key_id`` and ``server_id`` narrow the list within the
        caller's own organization; the organization always comes from the
        session.
        """
        refusal = route_unavailable(request)
        if refusal is not None:
            return refusal
        org = self._current_org(request)
        if not org:
            return self._gm.success_response([])
        query = request.validated_query_data
        try:
            tools = gateway_mcp_admin.list_served_tools(
                str(org.id),
                vs=query.get("vs", ""),
                key_id=query.get("key_id", ""),
                server_id=query.get("server_id", ""),
            )
        except GatewayClientError as e:
            code = e.error_code or e.plain_error_code
            if e.status_code == 404 and code == "org_not_found":
                # The runtime holds no MCP configuration for the organization,
                # so it serves no tools.
                return self._gm.success_response([])
            if e.status_code == 404 and code in MCP_SERVED_TOOLS_UNKNOWN_FILTER:
                # A stale or foreign selection in the filter, not a missing
                # route: the console keeps 404 for "not served here".
                return self._gm.custom_error_response(
                    400, MCP_SERVED_TOOLS_UNKNOWN_FILTER[code], code=code
                )
            logger.warning(
                "mcp_served_tools_gateway_unavailable",
                org_id=str(org.id),
                status_code=e.status_code,
                error_code=code,
            )
            status_code = 503 if e.status_code and e.status_code >= 500 else 502
            return self._gm.custom_error_response(
                status_code,
                "The gateway's live served tools are currently unavailable.",
                code="gateway_unavailable",
            )
        return self._gm.success_response(tools)

    @validated_request(
        request_serializer=GatewayMCPServerUpdateRequestSerializer,
        responses={
            200: GatewayMCPServerUpdateResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
            409: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-mcp-server")
    def update_mcp_server(self, request, pk=None):
        """Add a server, or replace the one with this ID.

        With ``add_only`` it only adds: an ID that is in use answers 409 and
        nothing is saved.
        """
        try:
            org = self._current_org(request)
            server_id = request.validated_data.get("server_id")
            server_config = request.validated_data.get("config")
            add_only = request.validated_data.get("add_only") is True
            if not server_id or not server_config:
                return self._gm.bad_request("server_id and config are required")

            outcome = {"turned_on": False}

            def updater(cfg):
                mcp_cfg = dict(cfg.mcp or {})
                if add_only and server_id in (mcp_cfg.get("servers") or {}):
                    raise _ServerIdTaken(
                        f'A server with the ID "{server_id}" exists already. '
                        "Choose another ID, or edit that server."
                    )
                if reason := mcp_server_id_error(
                    {"servers": {server_id: server_config}}, stored_mcp=mcp_cfg
                ):
                    raise SettingsRefused(reason)
                # Saving a server that is switched off is no reason to turn MCP on.
                if (
                    mcp_cfg.get("enabled") is not True
                    and server_config.get("enabled", True) is not False
                ):
                    mcp_cfg["enabled"] = True
                    outcome["turned_on"] = True
                servers = dict(mcp_cfg.get("servers") or {})
                # A client can send back the placeholder a read shows.
                # URL credentials and header values are put back first: the
                # token and key rule compares the URL as saved.
                saved = servers.get(server_id)
                if reason := mcp_managed_server_entry_error(
                    server_id,
                    server_config,
                    saved=saved,
                    allow_unchanged_saved=False,
                ):
                    raise SettingsRefused(reason)
                entry = mcp_server_with_saved_credentials(
                    server_id,
                    restore_mcp_server_secrets(server_id, server_config, saved),
                    saved,
                )
                if _has_vault_credential(saved):
                    # Keep catalog_ref and part_values from saved; the vault
                    # keeps, rotates or revokes the key itself.
                    result = console_server_entry(
                        org,
                        server_id,
                        without_kept_secret(entry, server_config),
                        saved,
                        actor=request.user,
                    )
                    servers[server_id] = mcp_server_with_unsent_credentials(
                        server_id, result, saved
                    )
                else:
                    entry = mcp_server_with_unsent_credentials(server_id, entry, saved)
                    servers[server_id] = console_server_entry(
                        org,
                        server_id,
                        without_kept_secret(entry, server_config),
                        saved,
                        actor=request.user,
                    )
                cfg.mcp = prepared_mcp({**mcp_cfg, "servers": servers}, mcp_cfg)

            try:
                new_config, synced = self._update_mcp_servers(
                    org,
                    updater,
                    user=request.user,
                    desc=f"{'Add' if add_only else 'Update'} MCP server {server_id}",
                )
            except _ServerIdTaken as taken:
                return self._gm.custom_error_response(
                    409, str(taken), code="mcp_server_exists"
                )
            data = {
                "server": server_id,
                "action": "updated",
                "version": new_config.version,
                "config_saved": True,
                "gateway_synced": synced,
                "connection_state": "not_attempted",
                "mcp_enabled": bool((new_config.mcp or {}).get("enabled") is True),
                "mcp_turned_on": outcome["turned_on"],
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (MCPCredentialError, MCPCredentialNotKept, MCPTextRefused) as e:
            # Worded from field paths only, never a value.
            return self._gm.bad_request(str(e))
        except DatabaseError as e:
            logger.error("update_mcp_server_error", **error_log_fields(e))
            return self._gm.bad_request(SAVE_FAILED_MESSAGE)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("update_mcp_server_error", e)

    @validated_request(
        request_serializer=GatewayMCPServerRemoveRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="remove-mcp-server")
    def remove_mcp_server(self, request, pk=None):
        try:
            org = self._current_org(request)
            server_id = request.validated_data.get("server_id")
            if not server_id:
                return self._gm.bad_request("server_id is required")

            active = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            saved = _mcp_servers(active).get(server_id)
            if is_connector(saved):
                # Its key and its own virtual server go with it.
                return self._remove_connector_server(request, org, server_id, saved)

            def updater(cfg):
                mcp_cfg = cfg.mcp or {}
                servers = dict(mcp_cfg.get("servers") or {})
                if server_id not in servers:
                    raise _ServerNotFound(f"MCP server '{server_id}' not found")
                del servers[server_id]
                allow_server_removal(server_id)
                revoke_server_credentials(org, server_id)
                # prepared_mcp also drops the tool pins of the removed server, so
                # one added later under the same ID is not held to them.
                cfg.mcp = prepared_mcp({**mcp_cfg, "servers": servers}, mcp_cfg)

            try:
                new_config, synced = self._update_mcp_servers(
                    org,
                    updater,
                    user=request.user,
                    desc=f"Remove MCP server {server_id}",
                )
            except _ServerNotFound as missing:
                return self._gm.not_found(str(missing))
            data = {
                "server": server_id,
                "action": "removed",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("remove_mcp_server_error", e)

    def _remove_connector_server(self, request, org, server_id, saved):
        ref = str(saved.get("catalog_ref") or saved.get("catalogRef"))
        try:
            removed = connector_catalog.remove_connector(
                org, ref.split("/", 1)[0], actor=request.user
            )
        except connector_catalog.ConnectorCatalogError as e:
            return self._gm.bad_request(str(e))
        data = {
            "server": server_id,
            "action": "removed",
            "version": removed["version"],
            "gateway_synced": removed["gateway_synced"],
        }
        if not removed["gateway_synced"]:
            data["gateway_warning"] = removed.get(
                "gateway_warning", _GATEWAY_SYNC_WARNING
            )
        return self._gm.success_response(data)

    @validated_request(
        request_serializer=GatewayMCPGuardrailsUpdateRequestSerializer,
        responses={
            200: GatewayMutationResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
            409: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="update-mcp-guardrails")
    def update_mcp_guardrails(self, request, pk=None):
        """Save the org's MCP guardrail settings.

        Text the config cannot store is refused before anything is written:
        a NUL character, or text that is not valid UTF-8 (a lone surrogate),
        in a key or a value.
        """
        try:
            org = self._current_org(request)
            guardrail_config = request.validated_data.get("config")
            base = request.validated_data.get("base")
            if not guardrail_config:
                return self._gm.bad_request("config is required")
            # Checked before the write: the database error for such text
            # quotes the saved JSON around it.
            what = "mcp.guardrails"
            if reason := unencodable_text_error(guardrail_config, what):
                return self._gm.bad_request(reason)
            if reason := nul_character_error(guardrail_config, what):
                return self._gm.bad_request(reason)

            def updater(cfg):
                mcp_cfg = cfg.mcp or {}
                if base is not None and mcp_cfg.get("guardrails") != base:
                    raise SettingsRefused(
                        "conflict: MCP guardrails were modified by another user; reload and retry"
                    )
                mcp_cfg["guardrails"] = guardrail_config
                cfg.mcp = mcp_cfg

            new_config, synced = self._update_org_config(
                org,
                updater,
                user=request.user,
                desc="Update MCP guardrails",
            )
            data = {
                "action": "updated",
                "version": new_config.version,
                "gateway_synced": synced,
            }
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except DatabaseError as e:
            logger.error("update_mcp_guardrails_error", **error_log_fields(e))
            return self._gm.bad_request(SAVE_FAILED_MESSAGE)
        except SettingsRefused as e:
            return self._gm.custom_error_response(
                409, str(e), code="mcp_guardrails_changed"
            )
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("update_mcp_guardrails_error", e)

    @validated_request(
        request_serializer=GatewayMCPToolTestRequestSerializer,
        responses={
            200: GatewayMCPToolTestResponseSerializer,
            **GATEWAY_BAD_REQUEST_OR_NOT_FOUND_RESPONSES,
            403: AgentccErrorResponseSerializer,
            409: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="test-mcp-tool")
    def test_mcp_tool(self, request, pk=None):
        """Run one of the organization's MCP tools, once.

        A run is a real call. A 4xx or 503 answer with a ``code`` means that
        the tool did not run; a 200 means that it ran, or may have (see the
        result's ``code``).
        """
        if not self._is_org_admin_or_owner(request):
            return self._gm.forbidden_response(
                "Only organization Owners and Admins can run MCP tools."
            )
        try:
            result = mcp_admin.run_tool_test(
                self._current_org(request),
                request.user,
                request.validated_data["name"],
                request.validated_data["arguments"],
            )
        except mcp_admin.ToolRunRefused as e:
            return self._gm.custom_error_response(e.status_code, e.message, code=e.code)
        # No catch-all, unlike the reads next to this: a 400 for an unexpected
        # error would say that the tool did not run.
        return self._gm.success_response(result)

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-resources")
    def mcp_resources(self, request, pk=None):
        return self._mcp_inventory(
            request, "resources", lambda client, org_id: client.mcp_resources(org_id)
        )

    @swagger_auto_schema(
        responses={
            200: AgentccListResultResponseSerializer,
        }
    )
    @action(detail=True, methods=["get"], url_path="mcp-prompts")
    def mcp_prompts(self, request, pk=None):
        return self._mcp_inventory(
            request, "prompts", lambda client, org_id: client.mcp_prompts(org_id)
        )

    @validated_request(
        request_serializer=GatewayMCPResourceReadRequestSerializer,
        responses={
            200: GatewayMCPResourceReadResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="mcp-resources/read")
    def read_mcp_resource(self, request, pk=None):
        """Read an MCP resource through the org-scoped gateway admin endpoint."""
        if not self._is_org_admin_or_owner(request):
            return self._gm.forbidden_response(
                "Only organization Owners and Admins can read MCP resources."
            )
        org = self._current_org(request)
        if not org:
            return self._gm.bad_request("Organization context is required.")
        uri = request.validated_data["uri"].strip()
        if not uri:
            return self._gm.bad_request("Resource URI is required.")
        try:
            client = get_gateway_client()
            vs = mcp_admin.item_virtual_server(
                org, gateway_mcp_admin.list_resources, "uri", uri
            )
            result = client.mcp_read_resource(org.id, uri, vs)
            return self._gm.success_response(mcp_admin.with_access_refusal(result, vs))
        except mcp_admin.ToolRunRefused as e:
            return self._gm.success_response({"code": e.code, "error": e.message})
        except GatewayClientError as e:
            return self._mcp_gateway_failed(e, org, "resources")
        except Exception as e:  # noqa: BLE001 - action boundary
            return self._failed("read_mcp_resource_error", e)

    @validated_request(
        request_serializer=GatewayMCPPromptGetRequestSerializer,
        responses={
            200: GatewayMCPPromptGetResponseSerializer,
            **GATEWAY_BAD_REQUEST_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="mcp-prompts/get")
    def get_mcp_prompt(self, request, pk=None):
        """Render an MCP prompt through the org-scoped gateway admin endpoint."""
        if not self._is_org_admin_or_owner(request):
            return self._gm.forbidden_response(
                "Only organization Owners and Admins can render MCP prompts."
            )
        org = self._current_org(request)
        if not org:
            return self._gm.bad_request("Organization context is required.")
        name = request.validated_data["name"].strip()
        if not name:
            return self._gm.bad_request("Prompt name is required.")
        arguments = request.validated_data.get("arguments") or {}
        try:
            client = get_gateway_client()
            vs = mcp_admin.item_virtual_server(
                org, gateway_mcp_admin.list_prompts, "name", name
            )
            result = client.mcp_get_prompt(org.id, name, arguments, vs)
            return self._gm.success_response(mcp_admin.with_access_refusal(result, vs))
        except mcp_admin.ToolRunRefused as e:
            return self._gm.success_response({"code": e.code, "error": e.message})
        except GatewayClientError as e:
            return self._mcp_gateway_failed(e, org, "prompts")
        except Exception as e:  # noqa: BLE001 - action boundary
            return self._failed("get_mcp_prompt_error", e)

    # --- Per-org config helpers ---

    def _get_or_create_org_config(self, org):
        return get_or_create_org_config(org)

    def _update_org_config(
        self,
        org,
        updater_fn,
        user=None,
        desc="",
        *,
        lock_ui_guardrails=False,
        create_ui_guardrails=False,
        expected_version=None,
        expected_sections=(),
        set_budget_level=None,
        sent_budgets=None,
        lock_credentials=False,
        on_saved: Callable[[AgentccOrgConfig], None] | None = None,
        uses_vault=False,
    ):
        with collect_sync_warnings() as warnings, transaction.atomic():
            if lock_credentials or uses_vault:
                # The lock every change of a stored MCP key takes, before the
                # console saves' own.
                lock_org(org.pk)
            lock_org_payload(org.id)
            ui_policy = None
            ui_policy_created = False
            if lock_ui_guardrails:
                # Keep the same lock order as policy saves: policy, then config.
                ui_policy, ui_policy_created = lock_ui_guardrails_policy(
                    org, create=create_ui_guardrails
                )
            versions = org_config_versions(org)
            active_config = lock_active_org_config(org)
            if expected_version is not None:
                _refuse_changed_sections(
                    versions, active_config, expected_version, expected_sections
                )
            max_version = versions.aggregate(Max("version"))["version__max"] or 0
            next_version = max_version + 1
            if not active_config:
                new_config = AgentccOrgConfig(
                    organization=org,
                    version=next_version,
                    is_active=True,
                    cost_tracking=default_cost_tracking_config(),
                    managed_models=initial_managed_models(org),
                    created_by=user,
                    change_description=desc or f"Config update v{next_version}",
                )
            else:
                versions.filter(is_active=True).update(is_active=False)

                new_config = AgentccOrgConfig(
                    organization=org,
                    version=next_version,
                    # A copy: updaters edit guardrails in place, and the
                    # licence check compares with the active version.
                    guardrails=copy.deepcopy(active_config.guardrails),
                    routing=active_config.routing,
                    cache=active_config.cache,
                    rate_limiting=active_config.rate_limiting,
                    budgets=active_config.budgets,
                    cost_tracking=normalize_cost_tracking_config(
                        active_config.cost_tracking
                    ),
                    ip_acl=active_config.ip_acl,
                    alerting=active_config.alerting,
                    privacy=active_config.privacy,
                    tool_policy=active_config.tool_policy,
                    mcp=active_config.mcp,
                    a2a=active_config.a2a,
                    audit=active_config.audit,
                    model_database=active_config.model_database,
                    model_map=active_config.model_map,
                    managed_models=copy.deepcopy(active_config.managed_models),
                    tools=copy.deepcopy(active_config.tools),
                    identity=copy.deepcopy(active_config.identity),
                    is_active=True,
                    created_by=user,
                    change_description=desc or f"Config update v{next_version}",
                )
            # A copy, so an updater that edits routing in place still compares.
            stored_routing = copy.deepcopy(new_config.routing)
            stored_budgets = copy.deepcopy(new_config.budgets)
            # A copy: an updater may edit the section it shares with this version.
            previous_mcp = copy.deepcopy(active_config.mcp) if active_config else {}
            updater_fn(new_config)
            new_config.budgets = settle_org_budget(
                save_tag_budgets(org, new_config.budgets, stored_budgets),
                stored_budgets,
                set_level=set_budget_level,
                sent=sent_budgets,
            )
            new_config.mcp = prepared_mcp(new_config.mcp, previous_mcp)
            refuse_new_routing_secrets(new_config.routing, stored_routing)
            if ui_policy_created and ui_policy is not None:
                ui_policy.refresh_from_db(fields=["checks", "encrypted_check_configs"])
                if not ui_policy.checks and not ui_policy.encrypted_check_configs:
                    ui_policy.delete()
            # Fail closed: a version the gateway contract rejects must not
            # become active. Raising here rolls the whole save back.
            validate_org_config(new_config)
            reject_changed_bad_values(new_config, active_config)
            stored = SimpleNamespace(routing=stored_routing) if active_config else None
            check_routing_keys(stored, new_config)
            require_licence_to_turn_on(
                active_config, new_config, self_hosted=(EEFeature.AUDIT_LOGS,)
            )
            enforce_mcp_server_limit(active_config, new_config, org=org)
            refuse_mode_not_offered(active_config, new_config)
            require_cap_ledger_for_activation(active_config, new_config)
            new_config.save()
            if on_saved is not None:
                on_saved(new_config)

        # After the commit: the removal of a replaced token has run then.
        synced = self._push_current_config(org, new_config)
        return new_config, synced and is_gateway_synced(warnings)

    def _update_mcp_servers(self, org, updater_fn, *, user, desc):
        """Save MCP servers as the credential vault's own config write: a new
        token goes into the vault in the same transaction, and the version holds
        only its reference. Returns the version and whether the gateway has it."""
        with vault_write(), connector_server_removal():
            with transaction.atomic():
                lock_org(org.pk)
                # The other console saves take this lock, not the one above.
                lock_org_payload(org.pk)
                config, warnings = write_config_version_with(
                    org,
                    updater_fn,
                    description=desc,
                    user=user,
                    push=lambda saved: self._push_current_config(org, saved),
                    # A server save turns no daily cap on, so nothing is probed.
                    ledger_status="unknown",
                )
        # After the commit: the removal of a replaced token runs then.
        return config, is_gateway_synced(warnings)

    def _push_current_config(self, org, config=None):
        """Returns True if gateway was updated, False if push failed."""
        try:
            if config is None:
                config = self._get_or_create_org_config(org)
            return push_org_config(str(org.id), config)
        except Exception as e:
            logger.warning(
                "config_push_failed", org_id=str(org.id), **error_log_fields(e)
            )
            return False
