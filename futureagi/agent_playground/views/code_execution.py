from uuid import UUID

import structlog
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.permissions import RefusesSupportSession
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
from agent_playground.throttles import (
    CONCURRENCY_MESSAGE,
    CodeTestRunGuardUnavailable,
    CodeTestRunSlotsFull,
    CodeTestRunThrottle,
    code_test_run_slot,
)
from agent_playground.utils.graph import get_graph_and_version
from model_hub.throttles import PlatformFeatureLimited
from tfc.permissions.rbac import IsNotViewer
from tfc.utils.api_contracts import validated_request
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import caller_organization

logger = structlog.get_logger(__name__)


class CodeNodeTestRunView(PlatformFeatureLimited, APIView):
    """
    POST /agent-playground/graphs/{pk}/versions/{version_id}/nodes/{node_id}/test-run/

    Runs a code node's saved code once with sample inputs. Nothing is stored.
    Viewers cannot test-run; runs are rate limited and capped per organization.
    """

    permission_classes = [IsAuthenticated, IsNotViewer, RefusesSupportSession]
    platform_throttle = CodeTestRunThrottle
    viewer_denied_action = "test-run code"
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=CodeTestRunRequestSerializer,
        responses={
            200: CodeTestRunResponseSerializer,
            **AGENT_PLAYGROUND_ERROR_RESPONSES,
            429: AgentPlaygroundErrorResponseSerializer,
            503: AgentPlaygroundErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, pk: UUID, version_id: UUID, node_id: UUID):
        if not code_node_enabled(caller_organization(request)):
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

        organization_id = str(graph.organization_id)
        try:
            with code_test_run_slot(organization_id):
                result = run_code(
                    node.config or {},
                    request.validated_data["inputs"],
                    organization_id=organization_id,
                    workspace_id=(
                        str(graph.workspace_id) if graph.workspace_id else None
                    ),
                    node_id=str(node.id),
                )
        except CodeTestRunSlotsFull:
            response = self._gm.too_many_requests(CONCURRENCY_MESSAGE)
            response["Retry-After"] = "5"
            return response
        except CodeTestRunGuardUnavailable:
            logger.warning("code_node_test_run_guard_unavailable")
            response = self._gm.custom_error_response(
                503, "Code test runs are unavailable right now. Try again shortly."
            )
            response["Retry-After"] = "5"
            return response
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
