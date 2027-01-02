import copy
from types import SimpleNamespace
from typing import Any

import structlog
from django.db import DatabaseError, transaction
from django.db.models import Max
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.guardrail_config_validation import (
    GuardrailSecretNotKept,
    guardrails_remediation_error,
    restore_guardrail_config_secrets,
)
from agentcc.guardrail_settings import without_client_policy_refs
from agentcc.mcp_settings import (
    MCPCredentialNotKept,
    MCPTextRefused,
    masked_mcp_pair,
    mcp_with_saved_credentials,
)
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.org_config_defaults import default_cost_tracking_config
from agentcc.permissions import (
    GatewaySettingsWritePermissionMixin,
    IsOrgGatewayAdmin,
    check_managed_switch_access,
    check_managed_tools_access,
    check_rollout_access,
    is_gateway_admin,
    require_credit_admin,
)
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.guardrail_policy import (
    _ORG_CONFIG_EDITOR_CONTEXT,
    AgentccGuardrailPolicySerializer,
)
from agentcc.serializers.org_config import (
    AgentccOrgConfigActiveResponseSerializer,
    AgentccOrgConfigSerializer,
    AgentccOrgConfigWriteSerializer,
    InvalidKeyPolicy,
    MissingEvalId,
    MissingGuardrailCredentials,
    OrgConfigListQuerySerializer,
    OrgConfigListResponseSerializer,
    OrgConfigVersionSerializer,
    changed_mcp_server_error,
    futureagi_checks,
    mcp_server_id_error,
    prepare_guardrail_eval_ids,
    prepare_inline_policy_eval_ids,
    validate_guardrail_credentials,
    validate_inline_key_policies,
)
from agentcc.services.approval_store import (
    NO_STORE_CODE,
    NO_STORE_MESSAGE,
    refused_switch_on,
)
from agentcc.services.budget_validation import budget_keys_note
from agentcc.services.cap_ledger_status import (
    caps_enabled,
    require_cap_ledger_for_activation,
)
from agentcc.services.config_licence import require_licence_to_turn_on
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    error_log_fields,
    lock_org_payload,
    validate_org_config,
)
from agentcc.services.config_sync_receipts import collect_sync_warnings
from agentcc.services.config_values import reject_changed_bad_values
from agentcc.services.guardrail_sync import (
    UI_GUARDRAILS_POLICY_NAME,
    ActiveVersionConflictError,
    SecretRotation,
    encrypt_rule_secrets_into_ui_policy,
    has_encrypted_guardrail_sentinel,
    has_plaintext_guardrail_secret,
    lock_active_org_config,
    lookup_preserved_owner,
    org_config_versions,
    preserve_checks_list_policy_refs,
    preserved_policy_owners,
    push_active_org_config,
    seed_preserved_secrets_for_rotation,
    strip_internal_check_keys,
)
from agentcc.services.log_mode_offer import (
    refuse_mode_not_offered,
    turns_on_mode_not_offered,
)
from agentcc.services.managed_connector_catalog import (
    mcp_managed_servers_write_error,
)
from agentcc.services.managed_models_default import initial_managed_models
from agentcc.services.managed_tool_usage import tool_policy_switch_error
from agentcc.services.mcp_console_save import prepared_mcp
from agentcc.services.mcp_credentials import (
    MCPCredentialError,
    sent_servers,
    vault_sent_tokens,
)
from agentcc.services.mcp_plan_limit import enforce_mcp_server_limit
from agentcc.services.org_budget import settle_org_budget
from agentcc.services.org_config_history import record_activation, with_history
from agentcc.services.org_config_secrets import (
    MASKED_SECTIONS,
    credentials_changed,
    mask_mcp_diff_pair,
    mask_org_config_secrets,
    refuse_ciphertext,
    refuse_control_characters,
    restore_mcp_secrets,
    restore_org_config_secrets,
)
from agentcc.services.org_config_writer import (
    is_gateway_synced,
    lock_org,
    restored_with_caps_off,
    restored_with_raw_logs,
)
from agentcc.services.outbound_settings import (
    Lookups,
    alerting_settings_error,
    guardrail_settings_error,
)
from agentcc.services.request_tag_budgets import (
    older_gateway_note,
    save_tag_budgets,
)
from agentcc.services.retention import save_entered_retention, without_cleared_days
from agentcc.services.routing_key_rules import (
    UnsupportedRoutingKey,
    check_routing_keys,
    routing_key_warnings,
    with_rejection_param,
)
from agentcc.services.settings_errors import (
    READ_FAILED,
    SAVE_FAILED,
    WORDED_ERRORS,
    SettingsRefused,
    failure_response,
    log_failure,
)
from tfc.ee_gating import EEFeature, FeatureUnavailable
from tfc.permissions.rbac import _is_workspace_bound_key
from tfc.utils.api_contracts import ExplicitQueryAutoSchema, validated_request
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING
_SAVE_FAILED_MESSAGE = "The config could not be saved. Check the values and retry."

# A save's refusals that name fields and never a stored value: those every
# settings save words, and the guardrail policy's validation errors.
_SAVE_WORDED_ERRORS = (*WORDED_ERRORS, DRFValidationError)


def _has_active_data_masking(privacy: object) -> bool:
    """True when the privacy payload enables data masking / PII redaction.

    Empty or explicitly disabled privacy payloads (``{}`` or ``{"enabled": False}``
    with no masking/patterns) do not trigger the Enterprise Data Masking gate so
    basic Community OSS gateway config saves continue working smoothly.
    """
    if not isinstance(privacy, dict) or not privacy:
        return False
    if privacy.get("enabled") is True:
        return True
    masking = privacy.get("masking")
    if isinstance(masking, dict) and masking.get("enabled") is True:
        return True
    patterns = privacy.get("redact_patterns") or privacy.get("redactPatterns")
    if isinstance(patterns, list) and len(patterns) > 0:
        return True
    mode = privacy.get("mode")
    if isinstance(mode, str) and mode.lower() not in ("", "none"):
        return True
    return False


def _has_active_audit_export(audit: object) -> bool:
    """True when the audit payload enables audit logging or configures export sinks."""
    if not isinstance(audit, dict) or not audit:
        return False
    if audit.get("enabled") is True:
        return True
    sinks = audit.get("sinks")
    if isinstance(sinks, list) and len(sinks) > 0:
        return True
    return False


def _has_enabled_protect_guardrail(guardrails: object) -> bool:
    """True when guardrails enable a Future AGI Protect check."""
    if not isinstance(guardrails, dict):
        return False
    checks = guardrails.get("checks")
    if isinstance(checks, dict):
        for name, cfg in checks.items():
            if not isinstance(cfg, dict):
                continue
            if cfg.get("enabled", True) is False:
                continue
            provider = str(cfg.get("provider") or "").lower()
            if name in ("futureagi-eval", "protect") or provider in (
                "futureagi",
                "protect",
            ):
                return True
    elif isinstance(checks, list):
        for cfg in checks:
            if not isinstance(cfg, dict) or cfg.get("enabled", True) is False:
                continue
            name = str(cfg.get("name") or "").lower()
            provider = str(cfg.get("provider") or "").lower()
            if name in ("futureagi-eval", "protect") or provider in (
                "futureagi",
                "protect",
            ):
                return True
    rules = guardrails.get("rules")
    if isinstance(rules, list):
        for rule in rules:
            if not isinstance(rule, dict) or rule.get("enabled", True) is False:
                continue
            name = str(rule.get("name") or "").lower()
            provider = str(rule.get("provider") or "").lower()
            if name in ("futureagi-eval", "protect") or provider in (
                "futureagi",
                "protect",
            ):
                return True
    return False


class AgentccOrgConfigViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """Per-org gateway configuration management. Configs are versioned and immutable."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccOrgConfigSerializer
    queryset = AgentccOrgConfig.no_workspace_objects.all()
    # One version sequence and one active config per organization; ``active``
    # already serves it to every member of the organization.
    allow_org_wide_without_workspace = True
    _gm = GeneralMethods()

    # ``metadata`` answers OPTIONS.
    _READ_ONLY_ACTIONS = frozenset({"list", "retrieve", "active", "diff", "metadata"})

    def get_permissions(self):
        # Every change needs the organization role
        # GatewaySettingsWritePermissionMixin asks for, checked first, and an
        # organization Owner or Admin. Support sessions may not perform writes.
        permissions = list(super().get_permissions())
        if self.action not in self._READ_ONLY_ACTIONS:
            permissions.append(IsOrgGatewayAdmin())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        return super().get_queryset().order_by("-version")

    def _failed(self, event, error, message=SAVE_FAILED, worded=WORDED_ERRORS):
        """The 400 answer to an action that raised ``error``.

        A refusal worded from the request's own fields keeps its message. Any
        other error's text can repeat a stored value, so it gets ``message``
        and only its class is logged.
        """
        return failure_response(self._gm, logger, event, error, message, worded)

    @validated_request(
        query_serializer=OrgConfigListQuerySerializer,
        responses={
            200: OrgConfigListResponseSerializer,
            400: AgentccErrorResponseSerializer,
        },
        auto_schema=ExplicitQueryAutoSchema,
    )
    def list(self, request, *args, **kwargs):
        """List the organization's config versions, newest first.

        With ``limit`` the versions come in pages. While older versions remain,
        ``next_before_version`` is the ``before_version`` of the next page.
        """
        try:
            query = request.validated_query_data
            limit = query.get("limit")
            versions = self.get_queryset().select_related("organization", "created_by")
            if "before_version" in query:
                versions = versions.filter(version__lt=query["before_version"])
            # One more than the page, to know whether older versions remain.
            rows = list(versions[: limit + 1] if limit else versions)
            org_wide = not _is_workspace_bound_key(request)
            page = with_history(
                rows[:limit], with_names=is_gateway_admin(request) and org_wide
            )
            serializer = OrgConfigVersionSerializer(page, many=True)
            response = self._gm.success_response(serializer.data)
            if limit and len(rows) > limit:
                response.data["next_before_version"] = rows[limit - 1].version
            return response
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_list_error", e, READ_FAILED)

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(AgentccOrgConfigSerializer(instance).data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            log_failure(logger, "org_config_retrieve_error", e)
            return self._gm.not_found("Org config not found")

    def create(self, request, *args, **kwargs):
        """Create a new config version. Auto-increments version and activates it."""
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            # Every outbound address check of this save shares one deadline
            # and the lookup slots of this organization and the user who
            # saves, and each host is looked up once.
            lookups = Lookups(org, request.user)
            write_serializer = AgentccOrgConfigWriteSerializer(
                data=request.data,
                context={
                    "lookups": lookups,
                    "organization": org,
                    "stored_budgets": org_config_versions(org)
                    .filter(is_active=True)
                    .values_list("budgets", flat=True)
                    .first(),
                },
            )
            if not write_serializer.is_valid():
                return self._gm.bad_request(write_serializer.errors)

            data = write_serializer.validated_data
            if refused_switch_on(org, data.get("mcp")):
                return self._gm.custom_error_response(
                    status.HTTP_409_CONFLICT, NO_STORE_MESSAGE, code=NO_STORE_CODE
                )

            # All that a self-hosted install without a licence is refused.
            sent_on = {
                EEFeature.DATA_MASKING: _has_active_data_masking(data.get("privacy")),
                EEFeature.PROTECT: _has_enabled_protect_guardrail(
                    data.get("guardrails")
                ),
                EEFeature.AUDIT_LOGS: _has_active_audit_export(data.get("audit")),
            }

            # Checked as sent, before stored credentials are put back in.
            for section in MASKED_SECTIONS:
                refuse_control_characters(section, data.get(section))
                refuse_ciphertext(section, data.get(section))

            # Route guardrail credentials through AgentccGuardrailPolicy for encryption.
            # Keep only the policy links the active config already holds.
            active = (
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                )
                .values_list("guardrails", flat=True)
                .first()
            )
            guardrails = without_client_policy_refs(data.get("guardrails", {}), active)
            if guardrails:
                data["guardrails"] = guardrails
            raw_checks = guardrails.get("checks")
            raw_rules = guardrails.get("rules")
            checks_map = raw_checks if isinstance(raw_checks, dict) else {}
            checks_list_input = (
                raw_checks if isinstance(raw_checks, list) and raw_checks else None
            )
            list_has_secrets = bool(
                checks_list_input
                and any(
                    has_plaintext_guardrail_secret(item) for item in checks_list_input
                )
            )
            # Rules saved beside a checks list keep their credentials in the
            # UI policy, as rules saved on their own do.
            rules_beside_list_have_secrets = bool(
                checks_list_input
                and isinstance(raw_rules, list)
                and any(has_plaintext_guardrail_secret(rule) for rule in raw_rules)
            )

            with collect_sync_warnings() as warnings, transaction.atomic():
                if sent_servers(data.get("mcp")):
                    # The credential vault's lock, before the console saves' own.
                    lock_org(org.pk)
                lock_org_payload(org.id)
                policy = None
                if (
                    checks_map
                    or (
                        not checks_list_input
                        and isinstance(raw_rules, list)
                        and raw_rules
                    )
                    or list_has_secrets
                    or rules_beside_list_have_secrets
                ):
                    # Keep the same lock order as policy saves: policy, then config.
                    policy, _ = (
                        AgentccGuardrailPolicy.no_workspace_objects.select_for_update().get_or_create(
                            organization=org,
                            name=UI_GUARDRAILS_POLICY_NAME,
                            deleted=False,
                            defaults={
                                "checks": [],
                                "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                                "is_active": True,
                            },
                        )
                    )
                versions = org_config_versions(org)
                active = lock_active_org_config(org)
                # A new version replaces routing, even when it is omitted.
                check_rollout_access(
                    request,
                    self,
                    active.routing if active else {},
                    data.get("routing", {}),
                )
                if reason := tool_policy_switch_error(
                    data.get("tool_policy"), active.tool_policy if active else None
                ):
                    raise SettingsRefused(reason)
                proposed = SimpleNamespace(
                    tools=active.tools if active else {},
                    tool_policy=data.get("tool_policy", {}),
                )
                check_managed_switch_access(request, self, active, proposed)
                previous = active.guardrails if active else {}
                # A read shows each guardrail secret as the placeholder; one
                # sent back keeps the active version's value. The section the
                # policy below saves restores from the policy's encrypted blob.
                routed = (
                    "checks" if checks_map else "rules" if policy is not None else None
                )
                if unresolved := restore_guardrail_config_secrets(
                    guardrails, previous, routed_section=routed
                ):
                    raise GuardrailSecretNotKept(unresolved)
                # A read shows each saved MCP server credential as the
                # placeholder; one sent back keeps the active version's value.
                # URL credentials and header values are put back first: the
                # token and key rule compares the URL as saved.
                saved_mcp = active.mcp if active else None
                mcp = mcp_with_saved_credentials(
                    restore_mcp_secrets(data.get("mcp", {}), saved_mcp), saved_mcp
                )
                # This replaces the section. Omitting it drops any vendor policy.
                check_managed_tools_access(request, self, saved_mcp, mcp)
                if reason := mcp_server_id_error(mcp, stored_mcp=saved_mcp):
                    raise SettingsRefused(reason)
                if reason := mcp_managed_servers_write_error(
                    data.get("mcp", {}),
                    stored_mcp=saved_mcp,
                    allow_unchanged_saved=True,
                ):
                    raise SettingsRefused(reason)
                mcp = vault_sent_tokens(
                    org,
                    mcp,
                    saved_mcp,
                    sent=data.get("mcp"),
                    shown=data.get("mcp"),
                    actor=request.user,
                )
                mcp = prepared_mcp(mcp, saved_mcp)
                if reason := changed_mcp_server_error(mcp, saved_mcp):
                    raise SettingsRefused(reason)
                # Likewise for the A2A, cache, alerting and audit sections: a
                # placeholder sent back keeps the active version's value. One
                # with nothing stored, or whose address changes, raises, and
                # nothing is saved.
                for section in MASKED_SECTIONS:
                    stored = getattr(active, section, None) if active else None
                    data[section] = restore_org_config_secrets(
                        section, data.get(section, {}), stored
                    )
                prepare_guardrail_eval_ids(
                    futureagi_checks(previous),
                    futureagi_checks(guardrails, attaching_policy=policy is not None),
                )
                prepare_inline_policy_eval_ids(previous, guardrails)
                validate_guardrail_credentials(
                    previous,
                    guardrails,
                    organization_id=org.id,
                    attaching_policy=policy is not None,
                )

                if policy is not None and (checks_map or not checks_list_input):
                    policy_id = str(policy.id)
                    external_owners = preserved_policy_owners(
                        org, previous, exclude_policy_id=policy_id
                    )
                    ui_checks_list: list[Any] = []
                    rotations: list[SecretRotation] = []

                    if checks_map:
                        # The checks map key is the name the gateway and validation use.
                        preserved_map: dict[str, dict[str, Any]] = {}
                        for name, cd in checks_map.items():
                            clean_cd = (
                                strip_internal_check_keys(copy.deepcopy(cd))
                                if isinstance(cd, dict)
                                else copy.deepcopy(cd)
                            )
                            owner = (
                                lookup_preserved_owner(external_owners, name)
                                if isinstance(name, str) and name
                                else None
                            )
                            if (
                                owner is not None
                                and isinstance(clean_cd, dict)
                                and not has_plaintext_guardrail_secret(clean_cd)
                            ):
                                preserved_entry = dict(clean_cd)
                                if (
                                    "threshold" in preserved_entry
                                    and "confidence_threshold" not in preserved_entry
                                ):
                                    preserved_entry["confidence_threshold"] = (
                                        preserved_entry.pop("threshold")
                                    )
                                preserved_map[name] = {
                                    **preserved_entry,
                                    **owner.metadata,
                                }
                                continue
                            if (
                                owner is not None
                                and isinstance(clean_cd, dict)
                                and has_encrypted_guardrail_sentinel(clean_cd)
                            ):
                                rotations.append((name, clean_cd, owner))
                            ui_checks_list.append(
                                {**clean_cd, "name": name}
                                if isinstance(clean_cd, dict)
                                else clean_cd
                            )

                        seed_preserved_secrets_for_rotation(policy, rotations)
                        policy_serializer = AgentccGuardrailPolicySerializer(
                            policy,
                            data={"checks": ui_checks_list},
                            partial=True,
                            context={
                                "org_config_editor": _ORG_CONFIG_EDITOR_CONTEXT,
                                "lookups": lookups,
                            },
                        )
                        policy_serializer.is_valid(raise_exception=True)
                        policy_serializer.save()

                        ui_by_name: dict[str, dict[str, Any]] = {}
                        for check in policy.checks:
                            check_copy = dict(check)
                            name = check_copy.pop("name", None)
                            if name:
                                ui_by_name[name] = {**check_copy, "_policy": policy_id}
                        sanitized: dict[str, Any] = {}
                        for name in checks_map:
                            if name in preserved_map:
                                sanitized[name] = preserved_map[name]
                            elif name in ui_by_name:
                                sanitized[name] = ui_by_name[name]
                        data["guardrails"] = {**guardrails, "checks": sanitized}
                    elif isinstance(raw_rules, list) and raw_rules:
                        # rules list — keep external refs, encrypt UI checks
                        preserved_rules: dict[int, dict[str, Any]] = {}
                        for idx, rule in enumerate(raw_rules):
                            clean_rule = (
                                strip_internal_check_keys(copy.deepcopy(rule))
                                if isinstance(rule, dict)
                                else copy.deepcopy(rule)
                            )
                            rule_name = (
                                clean_rule.get("name")
                                if isinstance(clean_rule, dict)
                                else None
                            )
                            owner = (
                                lookup_preserved_owner(external_owners, rule_name)
                                if isinstance(rule_name, str) and rule_name
                                else None
                            )
                            if (
                                owner is not None
                                and isinstance(clean_rule, dict)
                                and not has_plaintext_guardrail_secret(clean_rule)
                            ):
                                preserved_rules[idx] = {**clean_rule, **owner.metadata}
                                continue
                            if (
                                owner is not None
                                and isinstance(clean_rule, dict)
                                and isinstance(rule_name, str)
                                and has_encrypted_guardrail_sentinel(clean_rule)
                            ):
                                rotations.append((rule_name, clean_rule, owner))
                            ui_checks_list.append(clean_rule)

                        seed_preserved_secrets_for_rotation(policy, rotations)
                        policy_serializer = AgentccGuardrailPolicySerializer(
                            policy,
                            data={"checks": ui_checks_list},
                            partial=True,
                            context={
                                "org_config_editor": _ORG_CONFIG_EDITOR_CONTEXT,
                                "lookups": lookups,
                            },
                        )
                        policy_serializer.is_valid(raise_exception=True)
                        policy_serializer.save()

                        ui_iter = iter(policy.checks)
                        sanitized_rules: list[Any] = []
                        for idx in range(len(raw_rules)):
                            if idx in preserved_rules:
                                sanitized_rules.append(preserved_rules[idx])
                            else:
                                sanitized_rules.append(
                                    {**next(ui_iter), "_policy": policy_id}
                                )
                        data["guardrails"] = {**guardrails, "rules": sanitized_rules}
                elif checks_list_input is not None:
                    data["guardrails"] = {
                        **guardrails,
                        "checks": preserve_checks_list_policy_refs(
                            org,
                            checks_list_input,
                            previous,
                            ui_policy=policy,
                        ),
                    }
                    if rules_beside_list_have_secrets and policy is not None:
                        data["guardrails"]["rules"] = (
                            encrypt_rule_secrets_into_ui_policy(raw_rules, policy)
                        )

                # Compute next version number
                max_version = versions.aggregate(Max("version"))["version__max"] or 0
                next_version = max_version + 1

                # The new version, saved once every check below has passed: the
                # plan limit counts the servers of the saved active version, and
                # would count this one's twice.
                config = AgentccOrgConfig(
                    organization=org,
                    version=next_version,
                    guardrails=data.get("guardrails", {}),
                    routing=data.get("routing", {}),
                    cache=data.get("cache", {}),
                    rate_limiting=data.get("rate_limiting", {}),
                    budgets=settle_org_budget(
                        save_tag_budgets(
                            org,
                            data.get("budgets", {}),
                            active.budgets if active else None,
                        ),
                        active.budgets if active else None,
                    ),
                    cost_tracking=data.get(
                        "cost_tracking", default_cost_tracking_config()
                    ),
                    ip_acl=data.get("ip_acl", {}),
                    alerting=data.get("alerting", {}),
                    privacy=without_cleared_days(
                        data.get("privacy"), data.get("privacy", {})
                    ),
                    tool_policy=data.get("tool_policy", {}),
                    mcp=mcp,
                    a2a=data.get("a2a", {}),
                    audit=data.get("audit", {}),
                    model_database=data.get("model_database", {}),
                    model_map=data.get("model_map", {}),
                    # Not taken from the request: a new version keeps the
                    # active one's, credentials included, as every other
                    # config write does.
                    managed_models=(
                        active.managed_models if active else initial_managed_models(org)
                    ),
                    tools=active.tools if active else {},
                    identity=active.identity if active else {},
                    is_active=True,
                    created_by=request.user,
                    change_description=data.get("change_description", ""),
                )
                # Fail closed: a version the gateway contract rejects must not
                # become active. Raising here rolls the whole save back.
                validate_org_config(config)
                reject_changed_bad_values(config, active)
                routing_warnings = check_routing_keys(active, config)
                require_licence_to_turn_on(
                    active,
                    config,
                    self_hosted=[feature for feature, on in sent_on.items() if on],
                )
                enforce_mcp_server_limit(active, config, org=org)
                refuse_mode_not_offered(active, config)
                require_cap_ledger_for_activation(active, config)
                # Only one version of an org can be active.
                versions.filter(is_active=True).update(is_active=False)
                config.save()
                # A program, or a page that was open during the update, posts the
                # whole version to change something else, so the same number as
                # before is no save of the days.
                save_entered_retention(
                    org,
                    data.get("privacy"),
                    config.privacy,
                    request.user,
                    before=active.privacy if active else None,
                )

            try:
                synced, pushed = push_active_org_config(
                    org, self._push_config_to_gateway
                )
            except ActiveVersionConflictError:
                # The save is committed. A newer version replaced it before
                # delivery, and that version's own save delivers it.
                synced = False
            else:
                # A newer version delivered in this save's place is reported as
                # not synced; that version's own save reports its delivery.
                synced = synced and pushed == config.version
            synced = synced and is_gateway_synced(warnings)

            data = AgentccOrgConfigSerializer(config).data
            data["gateway_synced"] = synced
            data.update(older_gateway_note(org.id))
            data.update(budget_keys_note(org, config.budgets))
            if routing_warnings:
                data["warnings"] = routing_warnings
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except (FeatureUnavailable, PermissionDenied):
            raise
        except UnsupportedRoutingKey as exc:
            response = self._gm.bad_request({"routing": [exc]})
            return with_rejection_param(response, exc)
        except (MissingEvalId, MissingGuardrailCredentials) as e:
            return self._gm.bad_request(e.detail)
        except (
            MCPCredentialError,
            MCPCredentialNotKept,
            MCPTextRefused,
            GuardrailSecretNotKept,
        ) as e:
            return self._gm.bad_request(str(e))
        except ActiveVersionConflictError:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "The active config version changed during the save. Please retry.",
            )
        except DatabaseError as e:
            # The database error text quotes the saved JSON around the value
            # it refused, so neither the response nor the log repeats it.
            logger.error("org_config_create_error", **error_log_fields(e))
            return self._gm.bad_request(_SAVE_FAILED_MESSAGE)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed(
                "org_config_create_error", e, worded=_SAVE_WORDED_ERRORS
            )

    def update(self, request, *args, **kwargs):
        """Disabled — configs are immutable versions. Create a new one instead."""
        return self._gm.bad_request(
            "Org configs are immutable. Create a new version instead."
        )

    def destroy(self, request, *args, **kwargs):
        """Soft-delete a config version. Cannot delete the active version."""
        try:
            instance = self.get_object()
            if instance.is_active:
                return self._gm.bad_request(
                    "Cannot delete the active config version. Activate another version first."
                )
            instance.deleted = True
            instance.deleted_at = timezone.now()
            instance.save(update_fields=["deleted", "deleted_at", "updated_at"])
            return self._gm.success_response({"deleted": True})
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_delete_error", e)

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        """Roll back to a specific config version by activating it."""
        try:
            instance = self.get_object()
            if instance.is_active:
                return self._gm.success_response(self._activated_data(instance))

            org = instance.organization
            # A version saved before outbound addresses were checked must not
            # go live again with them. Its entries turned off do not run, and
            # every turn-on checks them again, a secret key stored in plain
            # form included.
            lookups = Lookups(org, request.user)
            reason = guardrail_settings_error(
                instance.guardrails or {}, lookups=lookups, submitted=False
            )
            reason = reason or alerting_settings_error(
                instance.alerting or {}, lookups=lookups
            )
            # Nor with a remediation the gateway does not support, which would
            # detect matches without redacting them.
            reason = reason or guardrails_remediation_error(instance.guardrails or {})
            if reason:
                return self._gm.bad_request(reason)
            # The key-policy rules a save applies: an older version can hold an
            # inline key policy the key-policy API refuses, or one that names
            # a key the gateway will not match.
            try:
                validate_inline_key_policies(
                    instance.guardrails or {}, organization=org, lookups=lookups
                )
            except InvalidKeyPolicy as exc:
                return self._gm.bad_request(exc.detail)

            with transaction.atomic():
                lock_org_payload(org.id)
                # Fail closed: an older version can hold keys the gateway
                # contract no longer accepts, or exceed the org size limit
                # alongside concurrent writes.
                validate_org_config(instance)
                active = lock_active_org_config(org)
                if active is not None and active.pk == instance.pk:
                    # Another request put it back since it was read above.
                    return self._gm.success_response(self._activated_data(active))
                # A rollback can change managed models without a request body.
                if not AgentccOrgConfigWriteSerializer._same_json_value(
                    active.managed_models if active else {}, instance.managed_models
                ):
                    require_credit_admin(request, self)
                else:
                    check_rollout_access(
                        request,
                        self,
                        active.routing if active else {},
                        instance.routing,
                    )
                check_managed_tools_access(
                    request, self, active.mcp if active else None, instance.mcp
                )
                check_managed_switch_access(request, self, active, instance)
                require_licence_to_turn_on(active, instance)
                enforce_mcp_server_limit(active, instance, org=org)
                if caps_enabled(instance) and not caps_enabled(active):
                    # Daily caps can't be turned on in this release. The version
                    # is restored all the same, as a copy with daily caps off.
                    instance = restored_with_caps_off(instance, request.user)
                if turns_on_mode_not_offered(active, instance):
                    # Restored all the same, with the mode that stores the same.
                    instance = restored_with_raw_logs(instance, request.user)
                # Compare with what runs now. The version is pushed as stored,
                # so a selection that only works once rewritten is refused.
                previous = active.guardrails if active else {}
                selected = instance.guardrails or {}
                prepare_guardrail_eval_ids(
                    futureagi_checks(previous),
                    futureagi_checks(selected),
                    rewrite=False,
                )
                prepare_inline_policy_eval_ids(previous, selected, rewrite=False)
                validate_guardrail_credentials(
                    previous,
                    selected,
                    organization_id=org.id,
                )

                # Deactivate current active config
                org_config_versions(org).filter(is_active=True).update(is_active=False)

                # Activate the selected version
                instance.is_active = True
                if instance._state.adding:
                    instance.save()
                else:
                    instance.save(update_fields=["is_active", "updated_at"])
                # Days that the restored version does not have are forgotten.
                save_entered_retention(org, None, instance.privacy, request.user)
                record_activation(org, request.user, before=active, after=instance)

            # Push to gateway
            synced = self._push_config_to_gateway(org.id, instance)

            data = self._activated_data(instance)
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except PermissionDenied:
            raise
        except Http404:
            return self._gm.not_found("Org config not found")
        except (MissingEvalId, MissingGuardrailCredentials) as e:
            return self._gm.bad_request(e.detail)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_activate_error", e)

    @validated_request(responses={200: AgentccOrgConfigActiveResponseSerializer})
    @action(detail=False, methods=["get"])
    def active(self, request):
        """Get the currently active config for the requesting user's org."""
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            config = AgentccOrgConfig.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).first()
            if not config:
                return self._gm.success_response(None)
            return self._gm.success_response(AgentccOrgConfigSerializer(config).data)
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_active_error", e, READ_FAILED)

    @action(detail=True, methods=["get"])
    def diff(self, request, pk=None):
        """Compare this config version with another. Pass ?compare_to=<uuid>."""
        try:
            instance = self.get_object()
            compare_to_id = request.query_params.get("compare_to")
            if not compare_to_id:
                return self._gm.bad_request("compare_to query param is required")

            other = AgentccOrgConfig.no_workspace_objects.filter(
                id=compare_to_id,
                organization=instance.organization,
                deleted=False,
            ).first()
            if not other:
                return self._gm.not_found("Comparison config not found")

            from agentcc.guardrail_config_validation import (
                mask_guardrail_config_secrets,
            )

            diff = {
                "from_version": other.version,
                "to_version": instance.version,
                "guardrails": _json_diff(
                    mask_guardrail_config_secrets(other.guardrails),
                    mask_guardrail_config_secrets(instance.guardrails),
                ),
                "routing": _json_diff(other.routing, instance.routing),
                "rate_limiting": _json_diff(
                    other.rate_limiting or {}, instance.rate_limiting or {}
                ),
                "budgets": _json_diff(other.budgets or {}, instance.budgets or {}),
                "cost_tracking": _json_diff(
                    other.cost_tracking or {}, instance.cost_tracking or {}
                ),
                "ip_acl": _json_diff(other.ip_acl or {}, instance.ip_acl or {}),
                "privacy": _json_diff(other.privacy or {}, instance.privacy or {}),
                "tool_policy": _json_diff(
                    other.tool_policy or {}, instance.tool_policy or {}
                ),
                "mcp": _mcp_diff(other.mcp, instance.mcp),
                "model_database": _json_diff(
                    other.model_database or {}, instance.model_database or {}
                ),
                "model_map": _json_diff(
                    other.model_map or {}, instance.model_map or {}
                ),
            }
            for section in MASKED_SECTIONS:
                diff[section] = _masked_diff(
                    section, getattr(other, section), getattr(instance, section)
                )
            return self._gm.success_response(diff)
        except Http404:
            return self._gm.not_found("Org config not found")
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_diff_error", e, READ_FAILED)

    def _activated_data(self, config):
        """What ``activate`` answers with: the active version, and the routing
        keys it holds that the gateway does not run. Activating a stored version
        writes no new value, so those are never refused."""
        data = AgentccOrgConfigSerializer(config).data
        if notes := routing_key_warnings(config):
            data["warnings"] = notes
        return data

    def _push_config_to_gateway(self, org_id, config):
        """Push to gateway. Returns True on success, False on failure."""
        try:
            from agentcc.services.config_push import push_org_config

            return push_org_config(str(org_id), config)
        except Exception as e:
            log_failure(logger, "org_config_push_failed", e, org_id=str(org_id))
            return False


def _mcp_diff(old, new):
    """Diff of the MCP section as a read shows it.

    masked_mcp_pair masks each server's auth.token and auth.key, and
    mask_mcp_diff_pair the credentials in its URL and its header values.
    Either shows a value that changed where both reads match as "changed".
    """
    old, new = old or {}, new or {}
    return _json_diff(*mask_mcp_diff_pair(old, new, *masked_mcp_pair(old, new)))


def _masked_diff(section, old, new):
    """Diff of a credential-holding section as a read shows it.

    No stored credential is in it. A credential that changed where both
    versions read the same is marked with ``credentials_changed``.
    """
    old, new = old or {}, new or {}
    diff = _json_diff(
        mask_org_config_secrets(section, old), mask_org_config_secrets(section, new)
    )
    if credentials_changed(section, old, new):
        diff["credentials_changed"] = True
    return diff


def _json_diff(old, new):
    """Simple diff between two JSON-serializable dicts."""
    added = {k: v for k, v in new.items() if k not in old}
    removed = {k: v for k, v in old.items() if k not in new}
    changed = {}
    for k in set(old) & set(new):
        if old[k] != new[k]:
            changed[k] = {"old": old[k], "new": new[k]}
    return {"added": added, "removed": removed, "changed": changed}
