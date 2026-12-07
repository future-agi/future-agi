import copy

import structlog
from django.db import transaction
from django.db.models import Max
from django.http import Http404
from django.utils import timezone
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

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
)
from agentcc.services.config_push import GATEWAY_SYNC_WARNING, validate_org_config
from agentcc.services.org_config_secrets import (
    MASKED_SECTIONS,
    credentials_changed,
    mask_org_config_secrets,
    refuse_control_characters,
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

            with transaction.atomic():
                # Lock active config to prevent concurrent version creation
                current = (
                    AgentccOrgConfig.no_workspace_objects.select_for_update()
                    .filter(organization=org, is_active=True, deleted=False)
                    .first()
                )
                # A credential a read showed as the sentinel and this save
                # sends back keeps the value stored in the version it replaces.
                # One with nothing stored, or whose address changes, raises,
                # and nothing is saved.
                for section in MASKED_SECTIONS:
                    stored = getattr(current, section, None) if current else None
                    data[section] = restore_org_config_secrets(
                        section, data.get(section, {}), stored
                    )

                # Route guardrail credentials through AgentccGuardrailPolicy
                # for encryption
                guardrails = data.get("guardrails", {})
                raw_checks = guardrails.get("checks")
                raw_rules = guardrails.get("rules")

                # Determine the checks list: the frontend may send a dict or a
                # rules array
                checks_list = None
                source_format = None
                if raw_checks and isinstance(raw_checks, dict):
                    source_format = "checks_dict"
                    checks_list = [
                        {"name": name, **copy.deepcopy(cd)}
                        for name, cd in raw_checks.items()
                    ]
                elif raw_rules and isinstance(raw_rules, list):
                    source_format = "rules_list"
                    checks_list = copy.deepcopy(raw_rules)

                if checks_list:
                    # Upsert a UI guardrails policy for this org
                    policy, _ = (
                        AgentccGuardrailPolicy.no_workspace_objects.get_or_create(
                            organization=org,
                            name="__ui_guardrails__",
                            deleted=False,
                            defaults={
                                "checks": [],
                                "scope": AgentccGuardrailPolicy.SCOPE_GLOBAL,
                                "is_active": True,
                            },
                        )
                    )
                    policy_serializer = AgentccGuardrailPolicySerializer(
                        policy,
                        data={"checks": checks_list},
                        partial=True,
                        context={
                            "org_config_editor": _ORG_CONFIG_EDITOR_CONTEXT,
                            "lookups": lookups,
                        },
                    )
                    policy_serializer.is_valid(raise_exception=True)
                    policy_serializer.save()
                    policy_id = str(policy.id)

                    if source_format == "checks_dict":
                        sanitized = {}
                        for check in policy.checks:
                            check_copy = dict(check)
                            name = check_copy.pop("name", None)
                            if name:
                                sanitized[name] = {**check_copy, "_policy": policy_id}
                        data["guardrails"] = {**guardrails, "checks": sanitized}
                    else:
                        # rules list — inject _policy metadata into each rule
                        sanitized_rules = []
                        for check in policy.checks:
                            sanitized_rules.append({**check, "_policy": policy_id})
                        data["guardrails"] = {**guardrails, "rules": sanitized_rules}

                # Compute next version number
                max_version = (
                    AgentccOrgConfig.no_workspace_objects.filter(
                        organization=org, deleted=False
                    ).aggregate(Max("version"))["version__max"]
                    or 0
                )
                next_version = max_version + 1

                # Deactivate any currently active config for this org
                AgentccOrgConfig.no_workspace_objects.filter(
                    organization=org, is_active=True, deleted=False
                ).update(is_active=False)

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
                    mcp=data.get("mcp", {}),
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

            # Push to gateway
            synced = self._push_config_to_gateway(org.id, config)

            data = AgentccOrgConfigSerializer(config).data
            data["gateway_synced"] = synced
            if not synced:
                data["gateway_warning"] = _GATEWAY_SYNC_WARNING
            return self._gm.success_response(data)
        except FeatureUnavailable:
            raise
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
