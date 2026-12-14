import structlog
from django.db.models import QuerySet
from django.http import Http404
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.permissions import (
    CanManageGatewayAPIKeys,
    GatewaySettingsWritePermissionMixin,
    is_gateway_admin,
)
from agentcc.serializers.api_key import (
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeySerializer,
    AgentccAPIKeyUpdateSerializer,
)
from agentcc.services import auth_bridge
from agentcc.services.api_key_scope import scope_api_keys_for_request
from agentcc.services.gateway_client import GatewayClientError
from model_hub.utils.workspace_scope import request_workspace_filter
from tfc.permissions.rbac import IsNotViewer
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    for_request_organization,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class AgentccAPIKeyViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    permission_classes = [IsAuthenticated, CanManageGatewayAPIKeys]
    serializer_class = AgentccAPIKeySerializer
    queryset = AgentccAPIKey.no_workspace_objects.all()
    viewer_denied_action = "manage gateway API keys"
    _gm = GeneralMethods()

    def get_permissions(self):
        # Every change needs the organization role
        # GatewaySettingsWritePermissionMixin asks for.
        permissions = list(super().get_permissions())
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
            "revoke",
            "sync",
        ):
            permissions.append(IsNotViewer())
        if self.action in (
            "create",
            "update",
            "partial_update",
            "destroy",
            "revoke",
        ):
            # A session support started for the user may not mint, change,
            # revoke or delete a gateway key. Sync takes no input: it may
            # retire, move, create or load keys, only to match stored state.
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        """The organization's API keys visible to this request's workspace.

        A key with no workspace (and no workspace-scoped project) is
        organization-level and readable from any workspace in the organization.
        A key tagged with a workspace, or linked to a workspace-scoped project,
        is readable only from that workspace. A request with no workspace
        follows the base viewset's no-workspace rule
        (``_no_workspace_read_allowed``): an organization Admin or Owner reads
        every key of the organization, and anyone else reads none.
        """
        request = getattr(self, "request", None)
        qs: QuerySet[AgentccAPIKey] = AgentccAPIKey.no_workspace_objects.filter(
            deleted=False
        )
        qs = for_request_organization(qs, request)
        qs = scope_api_keys_for_request(
            qs,
            request,
            no_workspace_read_allowed=self._no_workspace_read_allowed,
        )
        return qs.select_related("project", "user")

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccAPIKeySerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("api_key_list_error", error=str(e))
            return self._gm.bad_request(str(e))

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(AgentccAPIKeySerializer(instance).data)
        except Http404:
            return self._gm.not_found("API key not found")
        except Exception as e:
            logger.exception("api_key_retrieve_error", error=str(e))
            return self._gm.not_found("API key not found")

    def _format_errors(self, errors):
        """Flatten serializer errors dict to a human-readable string."""
        messages = []
        for field, errs in errors.items():
            field_errors = errs if isinstance(errs, list) else [errs]
            messages.append(f"{field}: {', '.join(str(e) for e in field_errors)}")
        return "; ".join(messages)

    def create(self, request, *args, **kwargs):
        try:
            serializer = AgentccAPIKeyCreateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(self._format_errors(serializer.errors))

            data = serializer.validated_data
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")

            project = None
            if data.get("project_id"):
                project = AgentccProject.no_workspace_objects.filter(
                    request_workspace_filter(request),
                    deleted=False,
                    organization=org,
                ).get(
                    id=data["project_id"],
                )

            api_key, raw_key = auth_bridge.provision_key(
                name=data["name"],
                owner=data.get("owner", ""),
                user=request.user,
                project=project,
                models=data.get("allowed_models"),
                providers=data.get("allowed_providers"),
                allowed_ips=data.get("allowed_ips"),
                metadata=data.get("metadata"),
                metadata_enforcement=data["metadata_enforcement"],
                organization=org,
                workspace=getattr(request, "workspace", None),
            )

            from accounts.models.audit_log import AuditAction, AuditScope
            from tfc.utils.audit import log_audit

            log_audit(
                organization=org,
                action=AuditAction.GATEWAY_KEY_CREATED,
                scope=AuditScope.ORGANIZATION,
                target_id=api_key.id,
                changes={"name": api_key.name},
                metadata={
                    "key_prefix": api_key.key_prefix,
                    "gateway_key_id": api_key.gateway_key_id,
                },
                actor=request.user,
            )

            result = AgentccAPIKeySerializer(api_key).data
            result["key"] = raw_key  # Only returned on creation.
            return self._gm.create_response(result)

        except AgentccProject.DoesNotExist:
            return self._gm.not_found("Project not found")
        except GatewayClientError as e:
            logger.exception("api_key_create_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_create_error", error=str(e))
            return self._gm.bad_request(str(e))

    def update(self, request, *args, **kwargs):
        return self.partial_update(request, *args, **kwargs)

    _ADMIN_ONLY_LIMIT_FIELDS = frozenset(
        {
            "allowed_models",
            "allowed_providers",
            "budget_limit",
            "budget_duration",
            "rate_limit_rpm",
            "rate_limit_tpm",
            "metadata_enforcement",
            "expires_at",
            "project_id",
        }
    )

    def _forbid_non_admin_key_change(self, request, api_key, *, updated_fields=None):
        """Return a 403 Response if a non-admin tries to modify/revoke a key
        they do not own or alter key limits/ACLs; otherwise None."""
        if is_gateway_admin(request):
            return None
        user_id = getattr(getattr(request, "user", None), "id", None)
        if api_key.user_id is not None and api_key.user_id != user_id:
            return self._gm.forbidden_response(
                "Only an organization Owner or Admin can modify or revoke another user's gateway API key."
            )
        if updated_fields and (set(updated_fields) & self._ADMIN_ONLY_LIMIT_FIELDS):
            return self._gm.forbidden_response(
                "Only an organization Owner or Admin can modify gateway API key limits or model access."
            )
        return None

    def partial_update(self, request, *args, **kwargs):
        try:
            api_key = self.get_object()
            if api_key.status == AgentccAPIKey.REVOKED:
                return self._gm.bad_request("Cannot update a revoked key")

            serializer = AgentccAPIKeyUpdateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(self._format_errors(serializer.errors))

            denied = self._forbid_non_admin_key_change(
                request, api_key, updated_fields=serializer.validated_data.keys()
            )
            if denied is not None:
                return denied

            api_key = auth_bridge.update_key(api_key, **serializer.validated_data)
            org = getattr(request, "organization", None) or api_key.organization
            if org is not None:
                from accounts.models.audit_log import AuditAction, AuditScope
                from tfc.utils.audit import log_audit

                log_audit(
                    organization=org,
                    action=AuditAction.GATEWAY_KEY_UPDATED,
                    scope=AuditScope.ORGANIZATION,
                    target_id=api_key.id,
                    changes={
                        "updated_fields": sorted(serializer.validated_data.keys())
                    },
                    metadata={
                        "key_prefix": api_key.key_prefix,
                        "gateway_key_id": api_key.gateway_key_id,
                    },
                    actor=request.user,
                )
            return self._gm.success_response(AgentccAPIKeySerializer(api_key).data)

        except Http404:
            return self._gm.not_found("API key not found")
        except GatewayClientError as e:
            logger.exception("api_key_update_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_update_error", error=str(e))
            return self._gm.bad_request(str(e))

    def destroy(self, request, *args, **kwargs):
        # The gateway revokes the key first; if it cannot, the key is kept.
        try:
            api_key = self.get_object()
            denied = self._forbid_non_admin_key_change(request, api_key)
            if denied is not None:
                return denied
            auth_bridge.retire_key(api_key)
        except Http404:
            return self._gm.not_found("API key not found")
        except GatewayClientError as e:
            logger.exception("api_key_destroy_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        try:
            api_key = self.get_object()
            denied = self._forbid_non_admin_key_change(request, api_key)
            if denied is not None:
                return denied
            api_key, gateway_failed = auth_bridge.revoke_key(api_key)
            org = getattr(request, "organization", None) or api_key.organization
            if org is not None:
                from accounts.models.audit_log import AuditAction, AuditScope
                from tfc.utils.audit import log_audit

                log_audit(
                    organization=org,
                    action=AuditAction.GATEWAY_KEY_REVOKED,
                    scope=AuditScope.ORGANIZATION,
                    target_id=api_key.id,
                    changes={"status": api_key.status},
                    metadata={
                        "key_prefix": api_key.key_prefix,
                        "gateway_key_id": api_key.gateway_key_id,
                        "gateway_failed": gateway_failed,
                    },
                    actor=request.user,
                )
            data = AgentccAPIKeySerializer(api_key).data
            if gateway_failed:
                data["warning"] = (
                    "Key revoked locally but the gateway could not be reached. "
                    "The gateway will be updated on next sync."
                )
            return self._gm.success_response(data)
        except Http404:
            return self._gm.not_found("API key not found")
        except Exception as e:
            logger.exception("api_key_revoke_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=False, methods=["post"])
    def sync(self, request):
        try:
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            count = auth_bridge.sync_keys(org=org)
            return self._gm.success_response({"synced": count})
        except GatewayClientError as e:
            logger.exception("api_key_sync_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_sync_error", error=str(e))
            return self._gm.bad_request(str(e))
