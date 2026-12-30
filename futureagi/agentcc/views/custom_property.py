import structlog
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agentcc.models.custom_property import AgentccCustomPropertySchema
from agentcc.permissions import GatewaySettingsWritePermissionMixin
from agentcc.serializers.custom_property import AgentccCustomPropertySchemaSerializer
from agentcc.services.metadata_validation import validate_metadata
from agentcc.services.org_config_service import get_or_create_org_config
from tfc.utils.base_viewset import (
    BaseModelViewSetMixinWithUserOrg,
    for_request_organization,
    workspace_q,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_NAME_TAKEN = {"name": ["A property with this name already exists."]}
_FAILED = "The request could not be completed. Check the values and retry."


class AgentccCustomPropertySchemaViewSet(
    GatewaySettingsWritePermissionMixin, BaseModelViewSetMixinWithUserOrg, ModelViewSet
):
    """CRUD for custom property schemas. Org-scoped."""

    permission_classes = [IsAuthenticated]
    serializer_class = AgentccCustomPropertySchemaSerializer
    queryset = AgentccCustomPropertySchema.no_workspace_objects.all()
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read the schemas, not change or run them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        # Properties created by the console have no project and belong to
        # the organization. Switching workspaces must not hide them. Keep
        # project-owned schemas restricted to their project's workspace.
        qs = for_request_organization(
            self.queryset.all().filter(deleted=False), self.request
        )
        workspace = getattr(self.request, "workspace", None)
        if workspace is not None:
            qs = qs.filter(
                Q(project__isnull=True)
                | workspace_q(workspace, "project__workspace", qs.model)
            )
        elif not self._no_workspace_read_allowed(self.request):
            return qs.none()
        project_id = self.request.query_params.get("project_id")
        if project_id:
            qs = qs.filter(project_id=project_id)
        return qs

    def list(self, request, *args, **kwargs):
        try:
            queryset = self.get_queryset()
            serializer = AgentccCustomPropertySchemaSerializer(queryset, many=True)
            return self._gm.success_response(serializer.data)
        except Exception as e:
            logger.exception("custom_property_list_error", error=str(e))
            return self._gm.bad_request(_FAILED)

    def retrieve(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            return self._gm.success_response(
                AgentccCustomPropertySchemaSerializer(instance).data
            )
        except Exception as e:
            logger.exception("custom_property_retrieve_error", error=str(e))
            return self._gm.not_found("Custom property schema not found")

    def create(self, request, *args, **kwargs):
        try:
            serializer = AgentccCustomPropertySchemaSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            org = getattr(request, "organization", None)
            if org is None:
                return self._gm.bad_request("Organization context is required")
            get_or_create_org_config(org)
            with transaction.atomic():
                schema = serializer.save(organization=org)
            return self._gm.success_response(
                AgentccCustomPropertySchemaSerializer(schema).data
            )
        except IntegrityError as e:
            # Its text names the constraint and quotes the row.
            if "unique_agentcc_custom_property_name" not in str(e):
                logger.exception("custom_property_create_error")
                return self._gm.bad_request(_FAILED)
            return self._gm.bad_request(_NAME_TAKEN)
        except Exception as e:
            logger.exception("custom_property_create_error", error=str(e))
            return self._gm.bad_request(_FAILED)

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            serializer = AgentccCustomPropertySchemaSerializer(
                instance, data=request.data, partial=kwargs.get("partial", False)
            )
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)
            with transaction.atomic():
                schema = serializer.save()
            return self._gm.success_response(
                AgentccCustomPropertySchemaSerializer(schema).data
            )
        except Http404:
            return self._gm.not_found("Custom property schema not found")
        except IntegrityError as e:
            # Its text names the constraint and quotes the row.
            if "unique_agentcc_custom_property_name" not in str(e):
                logger.exception("custom_property_update_error")
                return self._gm.bad_request(_FAILED)
            return self._gm.bad_request(_NAME_TAKEN)
        except Exception as e:
            logger.exception("custom_property_update_error", error=str(e))
            return self._gm.bad_request(_FAILED)

    def partial_update(self, request, *args, **kwargs):
        kwargs["partial"] = True
        return self.update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            instance.delete()
            return self._gm.success_response({"deleted": True})
        except Http404:
            return self._gm.not_found("Custom property schema not found")
        except Exception as e:
            logger.exception("custom_property_delete_error", error=str(e))
            return self._gm.bad_request(_FAILED)

    @action(detail=False, methods=["post"])
    def validate(self, request):
        """Validate a set of custom properties against the org's schemas."""
        try:
            properties = request.data.get("properties", {})
            if not isinstance(properties, dict):
                return self._gm.bad_request("properties must be a JSON object")

            errors = validate_metadata(
                properties,
                self.get_queryset().values(
                    "name", "property_type", "required", "allowed_values"
                ),
            )

            return self._gm.success_response(
                {
                    "valid": len(errors) == 0,
                    "errors": errors,
                }
            )
        except Exception as e:
            logger.exception("custom_property_validate_error", error=str(e))
            return self._gm.bad_request(_FAILED)
