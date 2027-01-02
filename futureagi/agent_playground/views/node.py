import uuid

import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Prefetch
from django.utils.decorators import method_decorator
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.viewsets import ModelViewSet

from accounts.permissions import RefusesSupportSession
from agent_playground.models.choices import PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.models.node_connection import NodeConnection
from agent_playground.models.port import Port
from agent_playground.serializers.contracts import AGENT_PLAYGROUND_ERROR_RESPONSES
from agent_playground.serializers.edge import SourceNodeOutputPortsSerializer
from agent_playground.serializers.node import (
    CreateNodeSerializer,
    NodeReadSerializer,
    TestNodeRequestSerializer,
    TestNodeResponseSerializer,
    UpdateNodeSerializer,
)
from agent_playground.services.dataset_bridge import sync_dataset_columns
from agent_playground.services.node_crud import (
    cascade_soft_delete_node,
    create_node,
    lock_owner_for_granular_write,
    update_node,
)
from agent_playground.services.node_test import NodeNotTestableError, run_node_test
from agent_playground.utils.graph import get_graph_and_version, require_draft
from tfc.utils.db_deadlock import DEADLOCK_RETRY_MESSAGE, is_deadlock
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

agent_playground_errors = swagger_auto_schema(
    responses=AGENT_PLAYGROUND_ERROR_RESPONSES
)


@method_decorator(name="create", decorator=agent_playground_errors)
@method_decorator(name="retrieve", decorator=agent_playground_errors)
@method_decorator(name="partial_update", decorator=agent_playground_errors)
@method_decorator(name="destroy", decorator=agent_playground_errors)
@method_decorator(name="possible_edge_mappings", decorator=agent_playground_errors)
@method_decorator(name="test_run", decorator=agent_playground_errors)
class NodeCrudViewSet(ModelViewSet):
    """Granular CRUD for nodes within a graph version."""

    permission_classes = [IsAuthenticated]
    lookup_url_kwarg = "node_id"
    _gm = GeneralMethods()

    def get_permissions(self):
        # Support sessions may read nodes, not change or run them.
        permissions = list(super().get_permissions())
        request = getattr(self, "request", None)
        if request is not None and request.method not in SAFE_METHODS:
            permissions.append(RefusesSupportSession())
        return permissions

    def get_queryset(self):
        return Node.no_workspace_objects.select_related(
            "graph_version__graph",
            "node_template",
            "ref_graph_version__graph",
            "prompt_template_node__prompt_template",
            "prompt_template_node__prompt_version",
        ).prefetch_related(
            Prefetch(
                "ports",
                queryset=Port.no_workspace_objects.select_related(
                    "ref_port__node__graph_version__graph",
                ).prefetch_related(
                    Prefetch(
                        "incoming_edges",
                        queryset=Edge.no_workspace_objects.select_related(
                            "source_port__node__graph_version__graph",
                            "source_port__node__ref_graph_version__graph",
                            "source_port__ref_port__node__graph_version__graph",
                        ),
                    )
                ),
            )
        )

    def get_serializer_class(self):
        if self.action == "create":
            return CreateNodeSerializer
        if self.action == "partial_update":
            return UpdateNodeSerializer
        return NodeReadSerializer

    def create(self, request, pk=None, version_id=None):
        """POST /graphs/{pk}/versions/{version_id}/nodes/"""
        try:
            graph, version = get_graph_and_version(request, pk, version_id)
            if require_draft(version):
                return self._gm.bad_request(
                    get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
                )

            serializer = CreateNodeSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            user = request.user
            organization = request.organization
            workspace = request.workspace

            node, nc = create_node(
                version=version,
                data=serializer.validated_data,
                user=user,
                organization=organization,
                workspace=workspace,
                require_draft_version=True,
            )

            try:
                sync_dataset_columns(graph, version)
            except Exception:
                logger.warning("Column sync failed after node create", exc_info=True)

            node = self.get_queryset().filter(pk=node.pk).first() or node
            response_serializer = NodeReadSerializer(
                node, context={"node_connection": nc}
            )
            return self._gm.create_response(response_serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))
        except ValidationError as e:
            return self._gm.bad_request(
                " ".join(e.messages)
                if e.messages
                else get_error_message("FAILED_TO_CREATE_NODE")
            )
        except IntegrityError:
            return self._gm.bad_request(get_error_message("FAILED_TO_CREATE_NODE"))
        except Exception as e:
            logger.exception("Error creating node", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_CREATE_NODE")
            )

    def retrieve(self, request, pk=None, version_id=None, node_id=None):
        """GET /graphs/{pk}/versions/{version_id}/nodes/{node_id}/"""
        try:
            graph, version = get_graph_and_version(request, pk, version_id)

            node = self.get_queryset().get(id=node_id, graph_version=version)
            serializer = NodeReadSerializer(node)
            return self._gm.success_response(serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error retrieving node", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_RETRIEVE_NODE")
            )

    def partial_update(self, request, pk=None, version_id=None, node_id=None):
        """PATCH /graphs/{pk}/versions/{version_id}/nodes/{node_id}/"""
        try:
            graph, version = get_graph_and_version(request, pk, version_id)
            if require_draft(version):
                return self._gm.bad_request(
                    get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
                )

            node = Node.no_workspace_objects.get(id=node_id, graph_version=version)

            serializer = UpdateNodeSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            user = request.user
            organization = request.organization
            workspace = request.workspace

            node = update_node(
                node=node,
                data=serializer.validated_data,
                user=user,
                organization=organization,
                workspace=workspace,
                require_draft_version=True,
            )

            try:
                sync_dataset_columns(graph, version)
            except Exception:
                logger.warning("Column sync failed after node update", exc_info=True)

            node = self.get_queryset().filter(pk=node.pk).first() or node
            response_serializer = NodeReadSerializer(node)
            return self._gm.success_response(response_serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))
        except ValidationError as e:
            return self._gm.bad_request(
                " ".join(e.messages)
                if e.messages
                else get_error_message("FAILED_TO_UPDATE_NODE")
            )
        except IntegrityError:
            return self._gm.bad_request(get_error_message("FAILED_TO_UPDATE_NODE"))
        except Exception as e:
            logger.exception("Error updating node", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_UPDATE_NODE")
            )

    def destroy(self, request, pk=None, version_id=None, node_id=None):
        """DELETE /graphs/{pk}/versions/{version_id}/nodes/{node_id}/"""
        try:
            graph, version = get_graph_and_version(request, pk, version_id)
            if require_draft(version):
                return self._gm.bad_request(
                    get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
                )

            node = Node.no_workspace_objects.get(id=node_id, graph_version=version)

            with transaction.atomic():
                _, locked_version = lock_owner_for_granular_write(
                    version,
                    request.organization,
                    request.workspace,
                    require_draft_version=True,
                )
                node = Node.no_workspace_objects.using("default").get(
                    id=node_id, graph_version=locked_version
                )
                cascade_soft_delete_node(node)

            try:
                sync_dataset_columns(graph, version)
            except Exception:
                logger.warning("Column sync failed after node delete", exc_info=True)

            return self._gm.success_response({"message": "Node deleted successfully"})

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))
        except OperationalError as e:
            # A deadlock aborted the cascade and rolled its transaction back:
            # nothing was deleted, and the same request can be retried. Other
            # database errors go to the API's database-unavailable handler.
            if not is_deadlock(e):
                raise
            logger.warning("node_delete_deadlock", node_id=str(node_id))
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, DEADLOCK_RETRY_MESSAGE
            )
        except ValidationError:
            return self._gm.bad_request(
                get_error_message("ONLY_DRAFT_VERSIONS_UPDATABLE")
            )
        except Exception as e:
            logger.exception("Error deleting node", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_DELETE_NODE")
            )

    def possible_edge_mappings(self, request, pk=None, version_id=None, node_id=None):
        """
        GET /graphs/{pk}/versions/{version_id}/nodes/{node_id}/possible-edge-mappings/

        Returns all source nodes that have NodeConnections targeting this node,
        along with their output ports. This helps the frontend build UI for
        creating edges between specific ports.

        Response: Array of source nodes with their output ports.
        """
        try:
            graph, version = get_graph_and_version(request, pk, version_id)

            # Get the target node
            node = Node.no_workspace_objects.select_related("graph_version").get(
                id=node_id, graph_version=version
            )

            # Find all incoming NodeConnections and batch-load their output ports
            # with linked-graph relations so reference checks stay O(1) queries.
            incoming_connections = list(
                NodeConnection.no_workspace_objects.filter(
                    graph_version=version, target_node=node
                ).select_related("source_node")
            )
            source_node_ids = [nc.source_node_id for nc in incoming_connections]
            ports_by_node: dict[uuid.UUID, list[Port]] = {}
            if source_node_ids:
                output_ports = (
                    Port.no_workspace_objects.filter(
                        node_id__in=source_node_ids,
                        direction=PortDirection.OUTPUT,
                    )
                    .select_related(
                        "node__graph_version__graph",
                        "node__ref_graph_version__graph",
                        "ref_port__node__graph_version__graph",
                    )
                    .order_by("id")
                )
                for port in output_ports:
                    ports_by_node.setdefault(port.node_id, []).append(port)

            result = [
                {
                    "source_node_id": nc.source_node.id,
                    "source_node_name": nc.source_node.name,
                    "node_connection_id": nc.id,
                    "output_ports": ports_by_node.get(nc.source_node_id, []),
                }
                for nc in incoming_connections
            ]

            serializer = SourceNodeOutputPortsSerializer(result, many=True)
            return self._gm.success_response(serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error getting possible edge mappings", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EDGE_MAPPINGS")
            )

    def test_run(self, request, pk=None, version_id=None, node_id=None):
        """
        POST /graphs/{pk}/versions/{version_id}/nodes/{node_id}/test/

        Runs the node's registered runner with caller-supplied (possibly
        unsaved) configuration and sample inputs, and returns its output.

        This never persists anything: it does not write to Node.config,
        create a GraphExecution/ExecutionData record, or otherwise affect
        the saved workflow. It works regardless of version status (draft or
        active) since nothing is mutated.
        """
        try:
            graph, version = get_graph_and_version(request, pk, version_id)

            node = Node.no_workspace_objects.select_related("node_template").get(
                id=node_id, graph_version=version
            )

            serializer = TestNodeRequestSerializer(data=request.data)
            if not serializer.is_valid():
                return self._gm.bad_request(serializer.errors)

            organization = request.organization
            workspace = request.workspace

            try:
                result = run_node_test(
                    node=node,
                    prompt_template_data=serializer.validated_data.get(
                        "prompt_template"
                    ),
                    inputs=serializer.validated_data.get("inputs"),
                    organization_id=organization.id if organization else None,
                    workspace_id=workspace.id if workspace else None,
                )
            except NodeNotTestableError as e:
                return self._gm.bad_request(str(e))

            response_serializer = TestNodeResponseSerializer(result)
            return self._gm.success_response(response_serializer.data)

        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error testing node", error=str(e))
            return self._gm.internal_server_error_response("Failed to test node.")
