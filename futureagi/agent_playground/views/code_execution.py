from uuid import UUID

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from agent_playground.models.node import Node
from agent_playground.serializers.code_execution import (
    CodeTestRunRequestSerializer,
    CodeTestRunResponseSerializer,
)
from agent_playground.serializers.contracts import (
    AGENT_PLAYGROUND_ERROR_RESPONSES,
    AgentPlaygroundErrorResponseSerializer,
)
from agent_playground.services.engine.utils.code_execution import run_code
from agent_playground.templates.code_execution import (
    CODE_EXECUTION_TEMPLATE_NAME,
    CODE_NODE_DISABLED_MESSAGE,
    code_node_enabled,
)
from agent_playground.utils.graph import get_graph_and_version
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class CodeNodeTestRunView(APIView):
    """
    POST /agent-playground/graphs/{pk}/versions/{version_id}/nodes/{node_id}/test-run/

    Runs a code node's saved code once with sample inputs. Nothing is stored.
    """

    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=CodeTestRunRequestSerializer,
        responses={
            200: CodeTestRunResponseSerializer,
            **AGENT_PLAYGROUND_ERROR_RESPONSES,
            503: AgentPlaygroundErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, pk: UUID, version_id: UUID, node_id: UUID):
        if not code_node_enabled():
            return self._gm.bad_request(CODE_NODE_DISABLED_MESSAGE)
        try:
            graph, version = get_graph_and_version(request, pk, version_id)
            node = Node.no_workspace_objects.select_related("node_template").get(
                id=node_id, graph_version=version
            )
        except Graph.DoesNotExist:
            return self._gm.not_found(get_error_message("GRAPH_NOT_FOUND"))
        except GraphVersion.DoesNotExist:
            return self._gm.not_found(get_error_message("VERSION_NOT_FOUND"))
        except Node.DoesNotExist:
            return self._gm.not_found(get_error_message("NODE_NOT_FOUND"))

        template = node.node_template
        if template is None or template.name != CODE_EXECUTION_TEMPLATE_NAME:
            return self._gm.bad_request(get_error_message("TEST_RUN_CODE_NODES_ONLY"))

        try:
            result = run_code(
                node.config or {},
                request.validated_data["inputs"],
                organization_id=str(graph.organization_id),
                workspace_id=str(graph.workspace_id) if graph.workspace_id else None,
                node_id=str(node.id),
            )
        except ValueError as e:
            return self._gm.bad_request(str(e))
        except Exception:
            logger.exception("code_node_test_run_failed", node_id=str(node.id))
            return self._gm.internal_server_error_response(
                get_error_message("FAILED_TO_TEST_RUN_NODE")
            )

        if result.executor_failed:
            return self._gm.custom_error_response(503, result.error)
        return self._gm.success_response(
            {
                "ok": result.ok,
                "output": result.value,
                "error": result.error,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "execution_time": result.execution_time,
            }
        )
