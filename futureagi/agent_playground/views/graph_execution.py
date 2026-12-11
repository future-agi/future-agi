import structlog
from django.db.models import Prefetch
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import GenericViewSet

from agent_playground.models.choices import NodeType, PortDirection
from agent_playground.models.edge import Edge
from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.node_execution import NodeExecution
from agent_playground.models.port import Port
from agent_playground.serializers.contracts import AGENT_PLAYGROUND_ERROR_RESPONSES
from agent_playground.serializers.graph_execution import (
    GraphExecutionDetailResponseSerializer,
    GraphExecutionListResponseSerializer,
    GraphExecutionListSerializer,
    GraphExecutionSerializer,
    NodeExecutionBriefSerializer,
    NodeExecutionDetailResponseSerializer,
)
from agent_playground.serializers.graph_version import (
    GraphVersionDetailSerializer,
    prefetch_version_detail,
)
from agent_playground.utils.reference_locks import (
    ReferenceChecks,
    node_reference_unusable,
    port_reference_unusable,
    reference_allowed,
)
from common.utils.pagination import paginate_queryset
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _child_run_hidden(owner_graph, node_execution) -> bool:
    """Return whether an inner run of ``node_execution`` belongs to a graph
    ``owner_graph`` may not use."""
    if node_execution is None:
        return False
    return any(
        not reference_allowed(owner_graph, child.graph_version.graph)
        for child in node_execution.child_graph_executions.all()
    )


class GraphExecutionViewSet(GenericViewSet):
    """
    ViewSet for Graph Execution results.

    Provides execution detail and node execution detail.
    """

    permission_classes = [IsAuthenticated]
    lookup_url_kwarg = "execution_id"
    _gm = GeneralMethods()

    def get_queryset(self, exclude_children=True):
        """GraphExecution filtered by user's organization and workspace."""
        organization = self.request.organization
        workspace = self.request.workspace

        queryset = GraphExecution.no_workspace_objects.filter(
            graph_version__graph__organization=organization,
            graph_version__graph__is_template=False,
        )

        if exclude_children:
            queryset = queryset.filter(parent_node_execution__isnull=True)

        if workspace:
            queryset = queryset.filter(graph_version__graph__workspace=workspace)

        return queryset

    def get_object(self):
        """Get GraphExecution for the execution_id in the URL."""
        queryset = self.get_queryset()
        return queryset.get(
            id=self.kwargs["execution_id"],
            graph_version__graph_id=self.kwargs["graph_id"],
        )

    @swagger_auto_schema(
        responses={
            200: GraphExecutionListResponseSerializer,
            500: AGENT_PLAYGROUND_ERROR_RESPONSES[500],
        },
    )
    def list(self, request, graph_id=None):
        """List all executions for a graph, with optional status filter."""
        try:
            queryset = (
                self.get_queryset()
                .filter(graph_version__graph_id=graph_id)
                .order_by("-created_at")
            )

            page, metadata = paginate_queryset(queryset, request)
            serializer = GraphExecutionListSerializer(page, many=True)

            return self._gm.success_response(
                {"executions": serializer.data, "metadata": metadata}
            )
        except Exception as e:
            logger.exception("Error listing executions", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_LIST_EXECUTIONS")
            )

    @swagger_auto_schema(
        responses={
            200: GraphExecutionDetailResponseSerializer,
            404: AGENT_PLAYGROUND_ERROR_RESPONSES[404],
            500: AGENT_PLAYGROUND_ERROR_RESPONSES[500],
        },
    )
    def retrieve(self, request, *args, **kwargs):
        """
        Returns the full Graph execution detail.

        Response includes basic execution data, the graph version DAG
        (nodes with ports, edges), and each node's execution status.
        Subgraph nodes include a nested ``sub_graph`` with their inner
        graph version and execution details (recursive).
        """
        try:
            graph_execution = self.get_object()
            data = self._build_execution_detail(graph_execution)
            return self._gm.success_response(data)
        except GraphExecution.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_EXECUTION_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error getting execution detail", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_EXECUTION_DETAIL")
            )

    def _build_execution_detail(self, graph_execution):
        """Build hierarchical execution detail for a graph execution.

        Returns a dict with:
        - Basic execution fields (id, status, timing, payloads)
        - ``nodes`` with ports and attached ``node_execution`` details
        - Subgraph nodes augmented with ``sub_graph`` containing the
          inner execution detail (recursive)

        A node whose link, or whose inner run, belongs to a graph this graph
        may not use is hidden: it gets no ``sub_graph`` and its run shows no
        error message. The run's payloads drop the keys of ports that mirror
        such a graph, unless a shown port uses the same key.
        """
        data = GraphExecutionSerializer(graph_execution).data

        version = prefetch_version_detail(graph_execution.graph_version)
        checks: ReferenceChecks = {}
        version_data = GraphVersionDetailSerializer(
            version, context={"reference_checks": checks}
        ).data
        owner_graph = version.graph

        child_runs = GraphExecution.no_workspace_objects.select_related(
            "graph_version__graph"
        )
        child_prefetch = Prefetch("child_graph_executions", queryset=child_runs)
        node_executions = (
            NodeExecution.no_workspace_objects.filter(
                graph_execution=graph_execution,
            )
            .select_related("node")
            .prefetch_related(child_prefetch)
        )
        exec_map = {str(ne.node_id): ne for ne in node_executions}

        hidden_nodes: set[str] = set()
        hidden_keys: dict[str, set[str]] = {}
        shown_keys: dict[str, set[str]] = {}
        for node in version.nodes.all():
            node_id = str(node.id)
            if node_reference_unusable(node, checks):
                hidden_nodes.add(node_id)
            elif _child_run_hidden(owner_graph, exec_map.get(node_id)):
                hidden_nodes.add(node_id)
            node_hidden = node_id in hidden_nodes
            for port in node.ports.all():
                if node_hidden or port_reference_unusable(port, checks):
                    keys = hidden_keys
                else:
                    keys = shown_keys
                keys.setdefault(port.direction, set()).add(port.routing_key)

        for node_data in version_data.get("nodes", []):
            node_id = str(node_data["id"])
            node_exec = exec_map.get(node_id)
            hidden = node_id in hidden_nodes

            brief: dict | None = None
            if node_exec:
                brief = NodeExecutionBriefSerializer(node_exec).data
                if hidden:
                    # The run's message may describe the linked graph.
                    brief["error_message"] = None
            node_data["node_execution"] = brief

            # For subgraph nodes, recursively attach inner graph
            is_subgraph = node_data["type"] == NodeType.SUBGRAPH
            if is_subgraph and node_exec and not hidden:
                child_exec = node_exec.child_graph_executions.first()
                node_data["sub_graph"] = (
                    self._build_execution_detail(child_exec) if child_exec else None
                )
            else:
                node_data["sub_graph"] = None

        for field, direction in (
            ("input_payload", PortDirection.INPUT),
            ("output_payload", PortDirection.OUTPUT),
        ):
            drop = hidden_keys.get(direction, set())
            drop = drop - shown_keys.get(direction, set())
            payload = data.get(field)
            if drop and isinstance(payload, dict):
                data[field] = {k: v for k, v in payload.items() if k not in drop}

        data["nodes"] = version_data.get("nodes", [])
        data["node_connections"] = version_data.get("node_connections", [])
        return data

    @swagger_auto_schema(
        responses={
            200: NodeExecutionDetailResponseSerializer,
            404: AGENT_PLAYGROUND_ERROR_RESPONSES[404],
            500: AGENT_PLAYGROUND_ERROR_RESPONSES[500],
        },
    )
    def node_detail(self, request, execution_id=None, node_execution_id=None):
        """
        Returns detailed results for a specific node execution.

        All execution data (inputs/outputs) organized by port.
        """
        # When the node's link, or its inner run, belongs to a graph this
        # graph may not use, the payloads, validation errors and error
        # message are left blank; so are the payloads and validation errors
        # of a port that mirrors such a graph, and of an input fed by one.
        try:
            graph_execution = self.get_queryset(exclude_children=False).get(
                id=execution_id
            )

            node_execution = NodeExecution.no_workspace_objects.get(
                id=node_execution_id,
                graph_execution=graph_execution,
            )

            node = node_execution.node

            checks: ReferenceChecks = {}
            run_hidden = node_reference_unusable(node, checks)
            if not run_hidden:
                owner_graph = graph_execution.graph_version.graph
                run_hidden = _child_run_hidden(owner_graph, node_execution)
            node_ports = Port.all_objects.filter(node=node).select_related(
                "node__graph_version__graph",
                "node__ref_graph_version__graph",
                "ref_port__node",
            )
            hidden_ports = {
                port.id
                for port in node_ports
                if run_hidden or port_reference_unusable(port, checks)
            }
            # An input copied from a port that mirrors a graph this graph may
            # not use is left blank too.
            fed_edges = Edge.no_workspace_objects.filter(target_port__node=node)
            fed_edges = fed_edges.select_related(
                "source_port__node__graph_version__graph",
                "source_port__node__ref_graph_version__graph",
                "source_port__ref_port__node",
            )
            for edge in fed_edges:
                if port_reference_unusable(edge.source_port, checks):
                    hidden_ports.add(edge.target_port_id)
            error_message: str | None = node_execution.error_message
            if run_hidden:
                error_message = None

            # Duration
            duration = None
            if node_execution.started_at and node_execution.completed_at:
                duration = (
                    node_execution.completed_at - node_execution.started_at
                ).total_seconds()

            # Get all execution data, grouped by port direction
            exec_data_qs = (
                ExecutionData.no_workspace_objects.filter(node_execution=node_execution)
                .select_related("port")
                .order_by("port__direction", "port__key")
            )

            inputs = []
            outputs = []
            for ed in exec_data_qs:
                blank = run_hidden or ed.port_id in hidden_ports
                entry = {
                    "port_id": ed.port_id,
                    "port_key": ed.port.key,
                    "port_direction": ed.port.direction,
                    "payload": None if blank else ed.payload,
                    "is_valid": ed.is_valid,
                    "validation_errors": None if blank else ed.validation_errors,
                }
                if ed.port.direction == "input":
                    inputs.append(entry)
                else:
                    outputs.append(entry)

            return self._gm.success_response(
                {
                    "node_execution_id": node_execution.id,
                    "node_id": node.id,
                    "node_name": node.name,
                    "node_type": node.type,
                    "status": node_execution.status,
                    "started_at": node_execution.started_at,
                    "completed_at": node_execution.completed_at,
                    "duration_seconds": duration,
                    "error_message": error_message,
                    "inputs": inputs,
                    "outputs": outputs,
                }
            )
        except GraphExecution.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_EXECUTION_NOT_FOUND"))
        except NodeExecution.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_EXECUTION_NOT_FOUND"))
        except Exception as e:
            logger.exception("Error getting node execution detail", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_GET_NODE_EXECUTION_DETAIL")
            )
