import structlog
from django.core.exceptions import ValidationError
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from agent_playground.models.node_template import NodeTemplate
from agent_playground.serializers.contracts import AGENT_PLAYGROUND_ERROR_RESPONSES
from agent_playground.serializers.node_template import (
    DerivePortsRequestSerializer,
    DerivePortsResponseSerializer,
    NodeTemplateDetailSerializer,
    NodeTemplateListResponseSerializer,
    NodeTemplateListSerializer,
)
from agent_playground.services.handlers import get_handler
from agent_playground.services.handlers.base import DerivedPorts
from agent_playground.services.node_crud import template_config_errors
from agent_playground.templates._registry import template_availability
from agent_playground.templates.code_execution import (
    CODE_EXECUTION_TEMPLATE_NAME,
    code_node_enabled,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.base_viewset import workspace_read_allowed
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import caller_organization

logger = structlog.get_logger(__name__)

agent_playground_errors = swagger_auto_schema(
    responses=AGENT_PLAYGROUND_ERROR_RESPONSES
)


@method_decorator(
    name="list",
    decorator=swagger_auto_schema(
        responses={
            200: NodeTemplateListResponseSerializer,
            **AGENT_PLAYGROUND_ERROR_RESPONSES,
        }
    ),
)
@method_decorator(name="retrieve", decorator=agent_playground_errors)
class NodeTemplateViewSet(ModelViewSet):
    """
    Read-only ViewSet for NodeTemplate.

    Node templates are system-wide and have no org/workspace filtering.
    """

    permission_classes = [IsAuthenticated]
    http_method_names = ["get", "head", "options"]  # Read-only
    _gm = GeneralMethods()

    def get_queryset(self):
        """Get all non-deleted node templates (code nodes only when enabled)."""
        queryset = NodeTemplate.no_workspace_objects.all().order_by("name")
        if not code_node_enabled(caller_organization(self.request)):
            queryset = queryset.exclude(name=CODE_EXECUTION_TEMPLATE_NAME)
        return queryset

    def get_serializer_class(self):
        """Return appropriate serializer based on action."""
        if self.action == "list":
            return NodeTemplateListSerializer
        return NodeTemplateDetailSerializer

    def get_object(self):
        queryset = self.filter_queryset(self.get_queryset())
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        filter_kwargs = {self.lookup_field: self.kwargs[lookup_url_kwarg]}
        obj = queryset.get(**filter_kwargs)
        self.check_object_permissions(self.request, obj)
        return obj

    def list(self, request, *args, **kwargs):
        """
        List all node templates, disabled ones included.

        Each entry carries the builder contract (presentation, form, ports,
        availability) from the code registry, ordered by palette_order, then
        display_name.
        """
        try:
            queryset = self.get_queryset()
            serializer = self.get_serializer(queryset, many=True)
            node_templates = sorted(
                serializer.data,
                key=lambda t: (t["presentation"]["palette_order"], t["display_name"]),
            )
            return self._gm.success_response({"node_templates": node_templates})
        except Exception as e:
            logger.exception("Error listing node templates", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LIST_NODE_TEMPLATES")
            )

    def retrieve(self, request, *args, **kwargs):
        """
        Get a single node template with full details.

        Returns full template detail: + input_definition, output_definition,
        input_mode, output_mode, config_schema.
        """
        try:
            instance = self.get_object()
            serializer = self.get_serializer(instance)
            return self._gm.success_response(serializer.data)
        except (NodeTemplate.DoesNotExist, ValidationError):
            return self._gm.not_found(get_error_message("NODE_TEMPLATE_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error retrieving node template", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RETRIEVE_NODE_TEMPLATE")
            )


class NodeTemplateDerivePortsView(APIView):
    """
    POST /agent-playground/node-templates/{name}/derive-ports/

    Preview the ports a config would give a node of this template. Stateless:
    takes no node, graph or version ids and writes nothing.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=DerivePortsRequestSerializer,
        responses={
            200: DerivePortsResponseSerializer,
            **AGENT_PLAYGROUND_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, name: str):
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if organization is None or not workspace_read_allowed(request, organization):
            return self._gm.bad_request(get_error_message("ORGANIZATION_ID_MISSING"))
        try:
            template = NodeTemplate.no_workspace_objects.get(name=name)
        except NodeTemplate.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_TEMPLATE_NOT_FOUND"))
        try:
            availability = template_availability(name, request)
            if not availability["editable"]:
                return self._gm.bad_request(
                    availability["reason"] or "This node type is not available."
                )
            config = request.validated_data["config"]
            handler = get_handler(template_name=name)
            errors = template_config_errors(
                template, handler, config, organization, workspace
            )
            ports = DerivedPorts() if errors else handler.derive_ports(config)
            return self._gm.success_response(
                {
                    "derives_ports": handler.derives_ports,
                    "inputs": [{"name": port.name} for port in ports.inputs],
                    "outputs": [
                        {"name": port.name, "metadata": port.metadata}
                        for port in ports.outputs
                    ],
                    "errors": errors,
                }
            )
        except Exception as e:
            logger.exception("Error deriving node template ports", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RETRIEVE_NODE_TEMPLATE")
            )
