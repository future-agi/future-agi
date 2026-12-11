import copy
from typing import Any

import structlog
from django.db import DatabaseError, transaction
from django.db.models import Max
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from agentcc.mcp_settings import (
    MCPCredentialNotKept,
    MCPTextRefused,
    masked_mcp_pair,
    mcp_with_saved_credentials,
)
from agentcc.models import AgentccOrgConfig
from agentcc.models.guardrail_policy import AgentccGuardrailPolicy
from agentcc.org_config_defaults import default_cost_tracking_config
from agentcc.serializers.guardrail_policy import (
    _ORG_CONFIG_EDITOR_CONTEXT,
    AgentccGuardrailPolicySerializer,
)
from agentcc.serializers.org_config import (
    AgentccOrgConfigSerializer,
    AgentccOrgConfigWriteSerializer,
    MissingEvalId,
    futureagi_checks,
    prepare_guardrail_eval_ids,
    prepare_inline_policy_eval_ids,
)
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    error_log_fields,
    validate_org_config,
)
from agentcc.services.guardrail_sync import (
    UI_GUARDRAILS_POLICY_NAME,
    ActiveVersionConflictError,
    SecretRotation,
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
from agentcc.services.org_config_secrets import (
    MASKED_SECTIONS,
    credentials_changed,
    mask_mcp_diff_pair,
    mask_org_config_secrets,
    refuse_control_characters,
    restore_mcp_secrets,
    restore_org_config_secrets,
)
from agentcc.services.outbound_settings import (
    Lookups,
    alerting_settings_error,
    guardrail_settings_error,
)
from agentcc.services.settings_errors import (
    READ_FAILED,
    SAVE_FAILED,
    WORDED_ERRORS,
    failure_response,
    log_failure,
)
from tfc.ee_gating import FeatureUnavailable
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING
_SAVE_FAILED_MESSAGE = "The config could not be saved. Check the values and retry."

# A save's refusals that name fields and never a stored value: those every
# settings save words, and the guardrail policy's validation errors.
_SAVE_WORDED_ERRORS = (*WORDED_ERRORS, DRFValidationError)


class AgentccOrgConfigViewSet(BaseModelViewSetMixinWithUserOrg, ModelViewSet):
    """Per-org gateway configuration management. Configs are versioned and immutable."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccOrgConfigSerializer
    queryset = AgentccOrgConfig.no_workspace_objects.all()
    # One version sequence and one active config per organization; ``active``
    # already serves it to every member of the organization.
    allow_org_wide_without_workspace = True
    _gm = GeneralMethods()

    def get_queryset(self):
        return super().get_queryset().order_by("-version")

    def _failed(self, event, error, message=SAVE_FAILED, worded=WORDED_ERRORS):
        """The 400 answer to an action that raised ``error``.

        A refusal worded from the request's own fields keeps its message. Any
        other error's text can repeat a stored value, so it gets ``message``
        and only its class is logged.
        """
        return failure_response(self._gm, logger, event, error, message, worded)

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccOrgConfigSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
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
                data=request.data, context={"lookups": lookups}
            )
            if not write_serializer.is_valid():
                return self._gm.bad_request(write_serializer.errors)

            data = write_serializer.validated_data

            if data.get("privacy"):
                from tfc.ee_gating import EEFeature, check_ee_feature

                check_ee_feature(EEFeature.DATA_MASKING, org_id=str(org.id))

            # Checked as sent, before stored credentials are put back in.
            for section in MASKED_SECTIONS:
                refuse_control_characters(section, data.get(section))

            guardrails = data.get("guardrails", {})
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

            with transaction.atomic():
                policy = None
                if (
                    checks_map
                    or (
                        not checks_list_input
                        and isinstance(raw_rules, list)
                        and raw_rules
                    )
                    or list_has_secrets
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
                previous = active.guardrails if active else {}
                # A read shows each saved MCP server credential as the
                # placeholder; one sent back keeps the active version's value.
                # URL credentials and header values are put back first: the
                # token and key rule compares the URL as saved.
                saved_mcp = active.mcp if active else None
                mcp = mcp_with_saved_credentials(
                    restore_mcp_secrets(data.get("mcp", {}), saved_mcp), saved_mcp
                )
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
                                preserved_map[name] = {**clean_cd, **owner.metadata}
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

                # Compute next version number
                max_version = versions.aggregate(Max("version"))["version__max"] or 0
                next_version = max_version + 1

                # Deactivate any currently active config for this org
                versions.filter(is_active=True).update(is_active=False)

                # Create the new version
                config = AgentccOrgConfig.no_workspace_objects.create(
                    organization=org,
                    version=next_version,
                    guardrails=data.get("guardrails", {}),
                    routing=data.get("routing", {}),
                    cache=data.get("cache", {}),
                    rate_limiting=data.get("rate_limiting", {}),
                    budgets=data.get("budgets", {}),
                    cost_tracking=data.get(
                        "cost_tracking", default_cost_tracking_config()
                    ),
                    ip_acl=data.get("ip_acl", {}),
                    alerting=data.get("alerting", {}),
                    privacy=data.get("privacy", {}),
                    tool_policy=data.get("tool_policy", {}),
                    mcp=mcp,
                    a2a=data.get("a2a", {}),
                    audit=data.get("audit", {}),
                    model_database=data.get("model_database", {}),
                    model_map=data.get("model_map", {}),
                    is_active=True,
                    created_by=request.user,
                    change_description=data.get("change_description", ""),
                )
                # Fail closed: a version the gateway contract rejects must not
                # become active. Raising here rolls the whole save back.
                validate_org_config(config)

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

            data = AgentccOrgConfigSerializer(config).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except FeatureUnavailable:
            raise
        except MissingEvalId as e:
            return self._gm.bad_request(e.detail)
        except (MCPCredentialNotKept, MCPTextRefused) as e:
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
                return self._gm.success_response(
                    AgentccOrgConfigSerializer(instance).data
                )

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
            if reason:
                return self._gm.bad_request(reason)
            # Fail closed: an older version can hold keys the gateway contract
            # no longer accepts.
            validate_org_config(instance)

            with transaction.atomic():
                # Deactivate current active config
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                ).update(is_active=False)

                # Activate the selected version
                instance.is_active = True
                instance.save(update_fields=["is_active", "updated_at"])

            # Push to gateway
            synced = self._push_config_to_gateway(org.id, instance)

            data = AgentccOrgConfigSerializer(instance).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found("Org config not found")
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_activate_error", e)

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

            diff = {
                "from_version": other.version,
                "to_version": instance.version,
                "guardrails": _json_diff(other.guardrails, instance.guardrails),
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
        except Exception as e:  # noqa: BLE001 - the action's boundary: a fixed answer, logged by class
            return self._failed("org_config_diff_error", e, READ_FAILED)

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
