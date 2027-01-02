from contextlib import contextmanager

import structlog
from django.db import transaction
from django.db.models import Max
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models.routing_policy import AgentccRoutingPolicy
from agentcc.permissions import (
    GatewaySettingsWritePermissionMixin,
    check_rollout_access,
    require_credit_admin,
)
from agentcc.serializers.routing_policy import AgentccRoutingPolicySerializer
from agentcc.services.config_push import (
    GATEWAY_SYNC_WARNING,
    ROUTING_POLICY_NO_CONFIG_WARNING,
    ROUTING_POLICY_NOT_SENT_WARNING,
    OrgConfigRejected,
    error_log_fields,
    lock_org_payload,
    managed_rollouts,
)
from agentcc.services.guardrail_sync import (
    ActiveVersionConflictError,
    lock_active_org_config,
    org_config_versions,
    push_active_org_config,
)
from agentcc.services.routing_key_rules import (
    routing_policy_key_warnings,
    with_rejection_param,
)
from agentcc.services.routing_policy_merge import (
    RoutingPolicyRejected,
    apply_routing_policies,
    merge_routing_policies,
)
from tfc.utils.base_viewset import BaseModelViewSetMixinWithUserOrg
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_GATEWAY_SYNC_WARNING = GATEWAY_SYNC_WARNING

# Why a sync sent nothing: the organization has no active config.
_NO_ACTIVE_CONFIG = object()
# Why a sync sent nothing: the active config kept changing while waiting for
# its row lock.
_ACTIVE_VERSION_CONFLICT = object()
_ACTIVE_VERSION_CONFLICT_WARNING = (
    "Policy saved, but not sent to the gateway: the active gateway config "
    "changed concurrently. Please retry syncing."
)


class AgentccRoutingPolicyViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """Routing policy management with version history. Org-scoped."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccRoutingPolicySerializer
    queryset = AgentccRoutingPolicy.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read routing policies, not change or sync them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            # Model order, not precedence (see merge_routing_policies).
            # Optionally filter to active only
            active_only = request.query_params.get("active_only")
            if active_only == "true":
                queryset = queryset.filter(is_active=True)
            serializer = AgentccRoutingPolicySerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("routing_policy_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccRoutingPolicySerializer(instance).data
            )
        except Exception as e:
            logger.exception("routing_policy_retrieve_error", error=str(e))
            return self._gm.not_found("Routing policy not found")

    @contextmanager
    def _policy_write(self, request, org, config, *, replaces=None):
        """Check the policy and any rollout it displaces under the payload lock."""
        with transaction.atomic():
            lock_org_payload(org.id)
            active = AgentccRoutingPolicy.no_workspace_objects.using(
                transaction.get_connection().alias
            ).filter(organization=org, is_active=True, deleted=False)
            changed = [config]
            if replaces is not None:
                changed.extend(
                    active.filter(name=replaces).values_list("config", flat=True)
                )
            if any(managed_rollouts(item) for item in changed):
                require_credit_admin(request, self)
            elif any(isinstance(item, dict) and "rollout" in item for item in changed):
                # A plain rollout can hide or reveal a managed one in another
                # policy or in the saved routing. Use the gateway's precedence.
                saved = (
                    org_config_versions(org)
                    .filter(is_active=True)
                    .values_list("routing", flat=True)
                    .first()
                )

                before = apply_routing_policies(saved, active.all())
                yield
                after = apply_routing_policies(saved, active.all())
                check_rollout_access(request, self, before, after)
                return
            yield

    def create(self, request, *args, **kwargs):
        """Create a new routing policy. Auto-increments version for same name."""
        try:
            serializer = AgentccRoutingPolicySerializer(data=request.data)
            if not serializer.is_valid():
                response = self._gm.bad_request(serializer.errors)
                if serializer.unsupported_key is not None:
                    return with_rejection_param(response, serializer.unsupported_key)
                return response

            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            name = serializer.validated_data["name"]

            with self._policy_write(
                request, org, serializer.validated_data.get("config", {}), replaces=name
            ):
                max_version = (
                    AgentccRoutingPolicy.no_workspace_objects.filter(
                        organization=org, name=name, deleted=False
                    ).aggregate(Max("version"))["version__max"]
                    or 0
                )
                next_version = max_version + 1

                # Deactivate previous versions of this policy
                AgentccRoutingPolicy.no_workspace_objects.filter(
                    organization=org, name=name, is_active=True, deleted=False
                ).update(is_active=False)

                policy = serializer.save(
                    organization=org,
                    version=next_version,
                    created_by=request.user,
                )

            # Sync to gateway
            synced = self._sync_routing_to_gateway(org, request.user)

            data = AgentccRoutingPolicySerializer(policy).data
            data.update(self._sync_fields(synced))
            # Keys the policy sets that the gateway stores but does not run yet.
            if warnings := routing_policy_key_warnings(policy.config):
                data["warnings"] = warnings
            return self._gm.success_response(data)
        except PermissionDenied:
            raise
        except Exception as e:
            logger.exception("routing_policy_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    def update(self, request, *args, **kwargs):
        """Updates are disabled — create a new version instead."""
        return self._gm.bad_request(
            "Routing policies are versioned. Create a new version instead."
        )

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            with self._policy_write(request, instance.organization, instance.config):
                instance.delete()
            synced = self._sync_routing_to_gateway(instance.organization, request.user)
            data = {"deleted": True, **self._sync_fields(synced)}
            return self._gm.success_response(data)
        except PermissionDenied:
            raise
        except Exception as e:
            logger.exception("routing_policy_delete_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=True, methods=["post"])
    def activate(self, request, pk=None):
        """Activate a specific version (rollback)."""
        try:
            instance = self.get_object()
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            # Refused, naming the policy and field, before any version changes.
            merge_routing_policies([instance])

            with self._policy_write(
                request, org, instance.config, replaces=instance.name
            ):
                AgentccRoutingPolicy.no_workspace_objects.filter(
                    organization=org, name=instance.name, is_active=True, deleted=False
                ).update(is_active=False)
                instance.is_active = True
                instance.save(update_fields=["is_active", "updated_at"])

            synced = self._sync_routing_to_gateway(org, request.user)

            data = AgentccRoutingPolicySerializer(instance).data
            data.update(self._sync_fields(synced))
            return self._gm.success_response(data)
        except RoutingPolicyRejected as e:
            return self._gm.bad_request(str(e))
        except PermissionDenied:
            raise
        except Exception as e:
            logger.exception("routing_policy_activate_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["post"])
    def sync(self, request):
        """Manual sync all active routing policies to gateway."""
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            # Strict: a rejected policy or config is a 400 naming it.
            synced = self._sync_routing_to_gateway(org, request.user, reject=True)
            data = {"synced": True, **self._sync_fields(synced)}
            return self._gm.success_response(data)
        except (OrgConfigRejected, RoutingPolicyRejected) as e:
            return self._gm.bad_request(str(e))
        except ActiveVersionConflictError:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "The active config version changed during the sync. Please retry.",
            )
        except Exception as e:
            logger.exception("routing_policy_sync_error", error=str(e))
            return self._gm.bad_request(str(e))

    def _sync_fields(self, synced):
        """The gateway_synced and gateway_warning fields for a sync result.

        ``synced`` is what ``_sync_routing_to_gateway`` returned. The warning
        says what happened: nothing was sent because the org has no active
        config, or because the active config kept changing during lock
        acquisition, or because an active policy or the config they make is not
        one the gateway accepts (with the reason), or the push did not reach
        every running gateway.
        """
        if synced:
            return {"gateway_synced": True}
        # Set by the sync on this request's view instance; absent when the
        # sync never ran to that point.
        not_sent = getattr(self, "_not_sent", None)
        if not_sent is _NO_ACTIVE_CONFIG:
            warning = ROUTING_POLICY_NO_CONFIG_WARNING
        elif not_sent is _ACTIVE_VERSION_CONFLICT:
            warning = _ACTIVE_VERSION_CONFLICT_WARNING
        elif isinstance(not_sent, (OrgConfigRejected, RoutingPolicyRejected)):
            warning = ROUTING_POLICY_NOT_SENT_WARNING.format(reason=str(not_sent))
        else:
            warning = _GATEWAY_SYNC_WARNING
        return {"gateway_synced": False, "gateway_warning": warning}

    def _sync_routing_to_gateway(self, org, user, reject=False):
        """Push the org config with the active routing policies laid over it.

        It is a new version, which ``user`` saved.

        Returns True on successful gateway push, False on failure or skip.
        Why nothing was sent, when nothing was, is kept on the view for
        ``_sync_fields``. With reject, a contract rejection or active-version
        conflict raises instead.
        """
        from agentcc.models import AgentccOrgConfig
        from agentcc.services.config_push import (
            push_org_config,
            validate_org_config,
        )

        self._not_sent = None
        try:
            active_policies = AgentccRoutingPolicy.no_workspace_objects.filter(
                organization=org, is_active=True, deleted=False
            ).order_by("name")

            # An explicit sync refuses a policy the gateway cannot apply,
            # naming it, before any version is written; any other push
            # skips that policy (merge_routing_policies, non-strict).
            if reject:
                merge_routing_policies(active_policies)

            with transaction.atomic():
                lock_org_payload(org.id)
                versions = org_config_versions(org)
                config = lock_active_org_config(org)

                if not config:
                    self._not_sent = _NO_ACTIVE_CONFIG
                    return False

                max_version = versions.aggregate(Max("version"))["version__max"] or 0

                versions.filter(is_active=True).update(is_active=False)

                new_config = AgentccOrgConfig.no_workspace_objects.create(
                    organization=org,
                    version=max_version + 1,
                    guardrails=config.guardrails,
                    routing=config.routing,
                    cache=config.cache,
                    rate_limiting=config.rate_limiting,
                    budgets=config.budgets,
                    cost_tracking=config.cost_tracking,
                    ip_acl=config.ip_acl,
                    alerting=config.alerting,
                    privacy=config.privacy,
                    tool_policy=config.tool_policy,
                    mcp=config.mcp,
                    a2a=config.a2a,
                    audit=config.audit,
                    model_database=config.model_database,
                    model_map=config.model_map,
                    managed_models=config.managed_models,
                    tools=config.tools,
                    identity=config.identity,
                    is_active=True,
                    created_by=user,
                    change_description="Routing policy sync",
                )
                # Fail closed: a version the gateway contract rejects must not
                # become active. Raising here rolls the whole save back.
                validate_org_config(new_config)

            try:
                synced, pushed = push_active_org_config(org, push_org_config)
            except ActiveVersionConflictError:
                return False
            return bool(synced and pushed == new_config.version)
        except ActiveVersionConflictError:
            self._not_sent = _ACTIVE_VERSION_CONFLICT
            logger.warning(
                "routing_sync_conflict",
                org_id=str(org.id),
                reason="active version changed during the write",
            )
            if reject:
                raise
            return False
        except (OrgConfigRejected, RoutingPolicyRejected) as e:
            # No version was written or it was rolled back, so nothing was
            # sent and the previous one stays active. The message names the
            # policy or fields, which the response repeats.
            self._not_sent = e
            logger.warning(
                "routing_sync_rejected", org_id=str(org.id), **error_log_fields(e)
            )
            if reject:
                raise
            return False
        except Exception as e:
            logger.warning(
                "routing_sync_push_failed",
                org_id=str(org.id),
                **error_log_fields(e),
            )
            return False
