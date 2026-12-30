import json

import structlog
from django.db.models import Prefetch
from drf_yasg.utils import swagger_auto_schema
from rest_framework.permissions import IsAuthenticated
from rest_framework.viewsets import GenericViewSet

from agent_playground.models.choices import (
    NodeExecutionStatus,
    NodeType,
    PortDirection,
)
from agent_playground.models.edge import Edge
from agent_playground.models.execution_data import ExecutionData
from agent_playground.models.graph_execution import GraphExecution
from agent_playground.models.node import Node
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
    prefetch_run_version_detail,
)
from agent_playground.utils.reference_locks import (
    ReferenceChecks,
    node_reference_unusable,
    port_reference_unusable,
    reference_allowed,
)
from common.utils.pagination import paginate_queryset
from tfc.utils.base_viewset import reads_every_workspace_of
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _child_run_hidden(
    owner_graph, node_execution, checks: ReferenceChecks, seen: set
) -> bool:
    """Return whether an inner run of ``node_execution`` belongs to a graph
    ``owner_graph`` may not use, or used such a graph itself at any depth,
    through a link or a port (see ``_run_used_hidden_graph``)."""
    if node_execution is None:
        return False
    return any(
        not reference_allowed(owner_graph, child.graph_version.graph)
        or _run_used_hidden_graph(child, checks, seen)
        for child in node_execution.child_graph_executions.all()
    )


def _run_used_hidden_graph(run, checks: ReferenceChecks, seen: set) -> bool:
    """Return whether ``run`` used a graph its own graph may not use.

    That holds when a node of its version, deleted ones included, links such
    a graph (see ``node_reference_unusable``), when a port of its version
    mirrors such a graph while its node's link may be used (see
    ``_ports_with_hidden_values``), or when an inner run of one of its node
    runs does, at any depth. A run's outputs are copied onto the node that
    started it, so they may carry what the run's own detail hides. ``seen``
    holds the runs already read, so each is read once, in 5 queries plus the
    reference checks.
    """
    if run.id in seen:
        return False
    seen.add(run.id)
    version = run.graph_version
    nodes = Node.all_objects.filter(graph_version_id=version.id)
    nodes = nodes.select_related("graph_version__graph", "ref_graph_version__graph")
    if any(node_reference_unusable(node, checks) for node in nodes):
        return True
    if _ports_with_hidden_values(version.id, checks, set()):
        return True
    return any(
        _child_run_hidden(version.graph, inner, checks, seen)
        for inner in _run_node_executions(run, with_deleted=True)
    )


def _run_node_executions(graph_execution, with_deleted: bool = False):
    """Return the node runs of ``graph_execution``, each with its inner runs.

    Inner runs include deleted ones, so an inner run deleted after the run
    still hides what it used; a view showing inner runs skips deleted ones
    itself. With ``with_deleted``, deleted node runs are included too.
    """
    child_runs = GraphExecution.all_objects.select_related("graph_version__graph")
    child_prefetch = Prefetch("child_graph_executions", queryset=child_runs)
    runs = NodeExecution.all_objects.filter(graph_execution=graph_execution)
    if not with_deleted:
        runs = runs.filter(deleted=False)
    return runs.prefetch_related(child_prefetch)


def _ports_with_hidden_values(
    version_id, checks: ReferenceChecks, hidden_nodes: set
) -> dict:
    """Return the ports of a graph version whose run values are not shown, as
    a map from port id to port.

    A value is not shown when it may come from a graph the version's graph
    may not use. That holds for every port of a node in ``hidden_nodes`` and
    for every port that mirrors such a graph (see ``port_reference_unusable``),
    and it carries on at any depth: an output's value is copied into every
    input it feeds, and a node with such an input may pass it on through any
    of its outputs. Deleted ports and edges are included, so a value copied
    before a deletion stays blank.

    Reads the version's ports and edges in 2 queries, plus the queries of the
    reference checks.
    """
    ports = Port.all_objects.filter(node__graph_version_id=version_id)
    ports = ports.select_related(
        "node__graph_version__graph",
        "node__ref_graph_version__graph",
        "ref_port__node",
    )
    edges = Edge.all_objects.filter(graph_version_id=version_id)
    fed: dict = {}
    for source_id, target_id in edges.values_list("source_port_id", "target_port_id"):
        fed.setdefault(source_id, []).append(target_id)

    by_id: dict = {}
    outputs: dict = {}
    pending: list = []
    for port in ports:
        by_id[port.id] = port
        if port.direction == PortDirection.OUTPUT:
            outputs.setdefault(port.node_id, []).append(port.id)
        if port.node_id in hidden_nodes or port_reference_unusable(port, checks):
            pending.append(port.id)

    hidden: dict = {}
    while pending:
        port_id = pending.pop()
        # Each port is visited once, so a cycle of edges ends here.
        if port_id in hidden or port_id not in by_id:
            continue
        port = by_id[port_id]
        hidden[port_id] = port
        if port.direction == PortDirection.INPUT:
            pending.extend(outputs.get(port.node_id, ()))
        else:
            pending.extend(fed.get(port_id, ()))
    return hidden


def _hidden_nodes_and_ports(
    owner_graph, version_id, runs, checks: ReferenceChecks
) -> tuple[set, dict]:
    """Return the hidden nodes of a graph version, and its ports whose run
    values are not shown (see ``_ports_with_hidden_values``).

    A node is hidden when its link may not be used, or when an inner run of
    its run belongs to a graph ``owner_graph`` may not use or used one at any
    depth (see ``_child_run_hidden``). ``runs`` are the run's node executions
    with their inner runs (see ``_run_node_executions``). Both execution
    views call this, so they hide the same values.
    """
    runs_by_node: dict = {}
    for run in runs:
        runs_by_node.setdefault(run.node_id, []).append(run)
    nodes = Node.all_objects.filter(graph_version_id=version_id)
    nodes = nodes.select_related("graph_version__graph", "ref_graph_version__graph")
    hidden_nodes: set = set()
    seen: set = set()
    for node in nodes:
        if node_reference_unusable(node, checks):
            hidden_nodes.add(node.id)
        elif any(
            _child_run_hidden(owner_graph, ne, checks, seen)
            for ne in runs_by_node.get(node.id, ())
        ):
            hidden_nodes.add(node.id)
    hidden_ports = _ports_with_hidden_values(version_id, checks, hidden_nodes)
    return hidden_nodes, hidden_ports


def _canonical(value) -> str:
    """Return a payload value as canonical JSON, so equal values compare equal
    and ``True`` does not match ``1``."""
    return json.dumps(value, sort_keys=True)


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
        organization = getattr(self.request, "organization", None)
        workspace = getattr(self.request, "workspace", None)

        if organization is None:
            return GraphExecution.no_workspace_objects.none()

        queryset = GraphExecution.no_workspace_objects.filter(
            graph_version__graph__organization=organization,
            graph_version__graph__is_template=False,
        )

        if exclude_children:
            queryset = queryset.filter(parent_node_execution__isnull=True)

        if workspace is not None:
            if getattr(workspace, "organization_id", None) != getattr(
                organization, "pk", None
            ):
                return GraphExecution.no_workspace_objects.none()
            return queryset.filter(graph_version__graph__workspace=workspace)

        if not reads_every_workspace_of(self.request, organization):
            return GraphExecution.no_workspace_objects.none()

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
        may not use is hidden. The values of its ports, and of every port they
        reach through edges and nodes, are not shown (see
        ``_hidden_nodes_and_ports``). A node with such a port shows its run
        like one that never started (pending, no timings, no error message)
        and gets no ``sub_graph``, and while the version has any such node or
        port the run shows no error message either.

        A key of the run's payloads is kept only when a live port that is not
        hidden and has no live edge carries that key and recorded the same
        value in this run. Any other key is dropped, so a port renamed, joined
        to an edge or deleted after the run brings no key back. An output key
        whose value a hidden port also recorded in this run is dropped too.
        """
        data = GraphExecutionSerializer(graph_execution).data

        version = prefetch_run_version_detail(graph_execution.graph_version)
        checks: ReferenceChecks = {}
        version_data = GraphVersionDetailSerializer(
            version, context={"reference_checks": checks}
        ).data

        all_runs = list(
            _run_node_executions(graph_execution, with_deleted=True).select_related(
                "node"
            )
        )
        exec_map = {str(ne.node_id): ne for ne in all_runs if not ne.deleted}
        hidden_nodes, hidden_ports = _hidden_nodes_and_ports(
            version.graph, version.id, all_runs, checks
        )

        ports = [port for node in version.nodes.all() for port in node.ports.all()]
        connected = {
            port_id
            for port in ports
            for edge in port.incoming_edges.all()
            for port_id in (edge.source_port_id, edge.target_port_id)
        }
        shown = {
            port.id: port
            for port in ports
            if port.id not in hidden_ports and port.id not in connected
        }
        # What this run recorded on each shown exposed port, by payload field
        # and key, and every value it recorded on a hidden output.
        recorded: dict[str, dict[str, set[str]]] = {
            "input_payload": {},
            "output_payload": {},
        }
        hidden_values: set[str] = set()
        rows = ExecutionData.all_objects.filter(
            node_execution__graph_execution=graph_execution
        ).values_list("port_id", "payload")
        for port_id, value in rows:
            if port_id in shown:
                port = shown[port_id]
                is_input = port.direction == PortDirection.INPUT
                field = "input_payload" if is_input else "output_payload"
                values = recorded[field].setdefault(port.routing_key, set())
                values.add(_canonical(value))
            elif port_id in hidden_ports:
                if hidden_ports[port_id].direction == PortDirection.OUTPUT:
                    hidden_values.add(_canonical(value))

        # A node with a hidden port shows no run message, which may name the
        # port or the linked graph, and no inner run, which may hold the value.
        blank_ids = {str(node_id) for node_id in hidden_nodes}
        blank_ids.update(str(port.node_id) for port in hidden_ports.values())
        if blank_ids:
            # The run's message may name a hidden input, as a missing
            # required input does.
            data["error_message"] = None

        for node_data in version_data.get("nodes", []):
            node_id = str(node_data["id"])
            node_exec = exec_map.get(node_id)
            blank = node_id in blank_ids

            brief: dict | None = None
            if node_exec:
                brief = NodeExecutionBriefSerializer(node_exec).data
                if blank:
                    # Shown like a run that never started.
                    brief["status"] = NodeExecutionStatus.PENDING
                    brief["started_at"] = None
                    brief["completed_at"] = None
                    brief["error_message"] = None
            node_data["node_execution"] = brief

            # For subgraph nodes, recursively attach inner graph
            is_subgraph = node_data["type"] == NodeType.SUBGRAPH
            if is_subgraph and node_exec and not blank:
                # Inner runs are read with deleted ones; only a live one shows,
                # the first by id as before.
                children = node_exec.child_graph_executions.all()
                live = [child for child in children if not child.deleted]
                live.sort(key=lambda child: child.pk)
                node_data["sub_graph"] = (
                    self._build_execution_detail(live[0]) if live else None
                )
            else:
                node_data["sub_graph"] = None

        for field, field_recorded in recorded.items():
            payload = data.get(field)
            if not isinstance(payload, dict):
                continue
            kept: dict = {}
            for key, value in payload.items():
                value_json = _canonical(value)
                if value_json not in field_recorded.get(key, ()):
                    continue
                if field == "output_payload" and value_json in hidden_values:
                    # Graph outputs sharing a key leave one value under it,
                    # and an equal hidden value may be the one left.
                    continue
                kept[key] = value
            data[field] = kept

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
        # message are left blank. So are the payloads and validation errors
        # of a port whose value may come from such a graph, at any depth
        # (see _hidden_nodes_and_ports, which the execution detail uses too),
        # and the error message of a node with such a port, since a skip
        # reason names the port. A blank entry shows is_valid True, the value
        # of an entry with no validation errors, as is_valid is never null.
        # The run of a hidden node, or of a node with such a port, is shown
        # like one that never started: pending, with no timings.
        try:
            graph_execution = self.get_queryset(exclude_children=False).get(
                id=execution_id
            )

            node_execution = NodeExecution.no_workspace_objects.select_related(
                "node__node_template"
            ).get(
                id=node_execution_id,
                graph_execution=graph_execution,
            )

            node = node_execution.node

            checks: ReferenceChecks = {}
            owner_graph = graph_execution.graph_version.graph
            runs = _run_node_executions(graph_execution, with_deleted=True)
            hidden_nodes, hidden_ports = _hidden_nodes_and_ports(
                owner_graph, node.graph_version_id, runs, checks
            )
            run_hidden = node.id in hidden_nodes
            has_hidden_port = any(p.node_id == node.id for p in hidden_ports.values())
            # Such a run is shown like one that never started.
            quiet = run_hidden or has_hidden_port
            error_message: str | None = node_execution.error_message
            run_status = node_execution.status
            started_at = node_execution.started_at
            completed_at = node_execution.completed_at
            if quiet:
                error_message = None
                run_status = NodeExecutionStatus.PENDING
                started_at = None
                completed_at = None

            # Duration
            duration = None
            if started_at and completed_at:
                duration = (completed_at - started_at).total_seconds()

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
                    "port_display_name": ed.port.display_name,
                    "port_direction": ed.port.direction,
                    "payload": None if blank else ed.payload,
                    "is_valid": True if blank else ed.is_valid,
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
                    "node_template_name": (
                        node.node_template.name if node.node_template else None
                    ),
                    "status": run_status,
                    "started_at": started_at,
                    "completed_at": completed_at,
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
