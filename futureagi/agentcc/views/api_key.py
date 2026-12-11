import structlog
from django.db.models import Q
from django.http import Http404
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models import AgentccAPIKey, AgentccProject
from agentcc.serializers.api_key import (
    AgentccAPIKeyCreateSerializer,
    AgentccAPIKeySerializer,
    AgentccAPIKeyUpdateSerializer,
)
from agentcc.services import auth_bridge
from agentcc.services.gateway_client import GatewayClientError
from model_hub.utils.workspace_scope import request_workspace_filter
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    for_request_organization,
    withholds_workspace_rows,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class AgentccAPIKeyViewSet(BaseModelViewSetMixinWithUserOrg, ModelViewSet):
    permission_classes = [IsAuthenticated]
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
        if withholds_workspace_rows(request):
            return qs.none()

        workspace = getattr(request, "workspace", None)
        if workspace is not None:
            workspace_scope = Q(workspace__isnull=True) | Q(workspace_id=workspace.id)
            project_scope = (
                Q(project__isnull=True)
                | Q(project__workspace__isnull=True)
                | Q(project__workspace_id=workspace.id)
            )
            if getattr(workspace, "is_default", False):
                workspace_scope |= Q(
                    workspace__is_default=True,
                    workspace__organization_id=workspace.organization_id,
                )
                project_scope |= Q(
                    project__workspace__is_default=True,
                    project__workspace__organization_id=workspace.organization_id,
                )
            qs = qs.filter(workspace_scope, project_scope)
        elif not self._no_workspace_read_allowed(request):
            return qs.none()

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
                return self._gm.bad_request("Cannot update a revoked key")

            serializer = AgentccAPIKeyUpdateSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(self._format_errors(serializer.errors))

            api_key = auth_bridge.update_key(api_key, **serializer.validated_data)
            return self._gm.success_response(AgentccAPIKeySerializer(api_key).data)

        except Http404:
            return self._gm.not_found("API key not found")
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
