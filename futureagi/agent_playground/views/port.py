import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.port import Port
from agent_playground.serializers.contracts import AGENT_PLAYGROUND_ERROR_RESPONSES
from agent_playground.serializers.port import PortReadSerializer, UpdatePortSerializer
from agent_playground.services.dataset_bridge import sync_dataset_columns
from agent_playground.services.handlers.base import DERIVED_PORTS_MESSAGE
from agent_playground.services.node_crud import (
    _get_node_handler,
    lock_owner_for_granular_write,
)
from agent_playground.utils.graph import get_graph_and_version, require_draft
from agent_playground.utils.reference_locks import port_reference_unusable
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

agent_playground_errors = swagger_auto_schema(
    responses=AGENT_PLAYGROUND_ERROR_RESPONSES
)


@method_decorator(name="partial_update", decorator=agent_playground_errors)
class PortCrudViewSet(ModelViewSet):
    """Granular CRUD for ports within a graph version."""

    permission_classes = [IsAuthenticated]
    lookup_url_kwarg = "port_id"
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read ports, not change them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        return Port.no_workspace_objects.select_related(
            "node__graph_version__graph",
            "node__ref_graph_version__graph",
            "ref_port__node__graph_version__graph",
        )

    def get_serializer_class(self):
        if self.action == "partial_update":
            return UpdatePortSerializer
        return PortReadSerializer

    def partial_update(self, request, pk=None, version_id=None, port_id=None):
        """PATCH /graphs/{pk}/versions/{version_id}/ports/{port_id}/"""
        try:
            graph, version = get_graph_and_version(request, pk, version_id)
            if require_draft(version):
                return self._gm.bad_request(
                    get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
                )

            port = Port.no_workspace_objects.select_related(
                "node",
                "node__graph_version__graph",
                "node__node_template",
                "node__ref_graph_version__graph",
                "ref_port",
                "ref_port__node__graph_version__graph",
            ).get(id=port_id, node__graph_version=version)

            if _get_node_handler(port.node).derives_ports:
                return self._gm.bad_request(DERIVED_PORTS_MESSAGE)

            serializer = UpdatePortSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            with transaction.atomic():
                _, locked_version = lock_owner_for_granular_write(
                    version,
                    request.organization,
                    request.workspace,
                    require_draft_version=True,
                )
                port = (
                    Port.no_workspace_objects.using("default")
                    .select_related(
                        "node",
                        "node__graph_version__graph",
                        "node__node_template",
                        "node__ref_graph_version__graph",
                        "ref_port",
                        "ref_port__node__graph_version__graph",
                    )
                    .get(id=port_id, node__graph_version=locked_version)
                )
                masked = port_reference_unusable(port)
                port.display_name = serializer.validated_data["display_name"]
                saved = True
                if masked:
                    try:
                        with transaction.atomic():
                            port.save()
                    except IntegrityError:
                        # Keep masked-port responses uniform so a colliding rename
                        # does not reveal port names from an unavailable linked graph.
                        saved = False
                else:
                    port.save()

            if saved:
                try:
                    sync_dataset_columns(graph, version)
                except Exception:
                    logger.warning(
                        "Column sync failed after port update", exc_info=True
                    )

            port = (
                self.get_queryset().using("default").filter(id=port.id).first() or port
            )
            response_serializer = PortReadSerializer(port)
            return self._gm.success_response(response_serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Port.DoesNotExist:
            return self._gm.not_found(get_error_message("PORT_NOT_FOUND"))
        except ValidationError as e:
            return self._gm.bad_request(
                " ".join(e.messages)
                if e.messages
                else get_error_message("FAILED_TO_UPDATE_PORT")
            )
        except IntegrityError:
            return self._gm.bad_request(
                "A port with this display_name already exists on this node."
            )
        except Exception as e:
            logger.exception("Error updating port", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_PORT")
            )
