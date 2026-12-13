import structlog
from django.http import Http404
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.permissions import CanManageGatewayAPIKeys
from agentcc.serializers.api_key import (
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeySerializer,
    AgentccAPIKeyUpdateSerializer,
)
from agentcc.services import auth_bridge
from agentcc.services.api_key_scope import scope_api_keys_for_request
from agentcc.services.auth_bridge import APIKeyRevoked
from agentcc.services.gateway_client import GatewayClientError
from model_hub.utils.workspace_scope import request_workspace_filter
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    for_request_organization,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# What an update or a revoke reports when it is saved but the gateway has yet
# to confirm it: the notice sweeper (auth_bridge.sweep_gateway_key_notices)
# sends it again until the gateway does.
UPDATE_GATEWAY_PENDING_WARNING = (
    "Saved. The gateway has not confirmed this change yet; it is re-sent until "
    "the gateway confirms it."
)
REVOKE_GATEWAY_PENDING_WARNING = (
    "Revoked. The gateway has not confirmed this change yet; it is re-sent "
    "until the gateway confirms it."
)

REVOKED_KEY_UPDATE_MESSAGE = "Cannot update a revoked key"


class AgentccAPIKeyViewSet(BaseModelViewSetMixinWithUserOrg, ModelViewSet):
    permission_classes = [IsAuthenticated, CanManageGatewayAPIKeys]
    serializer_class = AgentccAPIKeySerializer
    queryset = AgentccAPIKey.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        permission_classes = list(self.permission_classes)
        if self.action == "create":
            # A session support started for the user may not mint a gateway key.
            permission_classes.append(RefusesSupportSession)
        return [permission() for permission in permission_classes]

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
        qs = AgentccAPIKey.no_workspace_objects.filter(deleted=False)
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
                metadata=data.get("metadata"),
                organization=org,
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

    def partial_update(self, request, *args, **kwargs):
        try:
            api_key = self.get_object()
            if api_key.status == AgentccAPIKey.REVOKED:
                return self._gm.bad_request(REVOKED_KEY_UPDATE_MESSAGE)

            serializer = AgentccAPIKeyUpdateSerializer(
                data=request.data,
                context={"api_key": api_key},
            )
            if not serializer.is_valid():
                return self._gm.bad_request(self._format_errors(serializer.errors))

            api_key, gateway_pending = auth_bridge.update_key(
                api_key, **serializer.validated_data
            )
            data = AgentccAPIKeySerializer(api_key).data
            if gateway_pending:
                data["warning"] = UPDATE_GATEWAY_PENDING_WARNING
            return self._gm.success_response(data)

        except Http404:
            return self._gm.not_found("API key not found")
        except APIKeyRevoked:
            # Revoked or deleted after the check above, before the update
            # could be saved.
            return self._gm.bad_request(REVOKED_KEY_UPDATE_MESSAGE)
        except GatewayClientError as e:
            logger.exception("api_key_update_gateway_error", error=str(e))
            return self._gm.bad_request(f"Gateway error: {e}")
        except Exception as e:
            logger.exception("api_key_update_error", error=str(e))
            return self._gm.bad_request(str(e))

    @action(detail=True, methods=["post"])
    def revoke(self, request, pk=None):
        try:
            api_key = self.get_object()
            api_key, gateway_failed = auth_bridge.revoke_key(api_key)
            data = AgentccAPIKeySerializer(api_key).data
            if gateway_failed:
                data["warning"] = REVOKE_GATEWAY_PENDING_WARNING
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
