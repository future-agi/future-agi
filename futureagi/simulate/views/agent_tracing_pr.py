"""Open a GitHub Draft PR wiring traceAI auto-tracing for a connected code agent."""

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import viewer_denied
from accounts.permissions import RefusesSupportSession
from simulate.serializers.response.agent_tracing_pr import (
    AgentTracingPullRequestForbiddenSerializer,
    AgentTracingPullRequestResponseSerializer,
)
from simulate.services.agent_tracing_pr import (
    open_tracing_pull_request,
    resolve_agent_for_tracing_pr,
)
from simulate.services.harness_provider import request_organization, request_workspace
from simulate.services.hosted_harness import HostedHarnessError
from tfc.middleware.workspace_context import get_current_workspace
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope, error_details
from tfc.utils.api_serializers import (
    ApiErrorWithDetailsResponseSerializer,
    EmptyRequestSerializer,
)


class AgentTracingPullRequestView(APIView):
    """POST /agent-definitions/{id}/tracing-pr/: open a GitHub Draft PR that wires
    traceAI auto-tracing for a connected GitHub code agent."""

    # The pull request goes to the customer's own repository, so a session started
    # by support cannot open one.
    permission_classes = [IsAuthenticated, RefusesSupportSession]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            body = build_error_envelope(
                exc.message,
                status_code=exc.status_code,
                code=exc.code,
                details=error_details(exc.details) if exc.details else None,
                extra={"retryable": exc.retryable},
            )
            return Response(body, status=exc.status_code, headers=exc.headers())
        return super().handle_exception(exc)

    @viewer_denied("open a tracing pull request")
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: AgentTracingPullRequestResponseSerializer,
            201: AgentTracingPullRequestResponseSerializer,
            400: ApiErrorWithDetailsResponseSerializer,
            403: AgentTracingPullRequestForbiddenSerializer,
            404: ApiErrorWithDetailsResponseSerializer,
            409: ApiErrorWithDetailsResponseSerializer,
            422: ApiErrorWithDetailsResponseSerializer,
            429: ApiErrorWithDetailsResponseSerializer,
            502: ApiErrorWithDetailsResponseSerializer,
            503: ApiErrorWithDetailsResponseSerializer,
        },
    )
    def post(self, request, agent_id, *args, **kwargs):
        organization = request_organization(request)
        workspace = request_workspace(request) or get_current_workspace()
        agent = resolve_agent_for_tracing_pr(
            agent_id,
            organization=organization,
            workspace=workspace,
            user=request.user,
        )
        if agent is None:
            raise HostedHarnessError(
                "agent_not_found", "Agent definition not found", status_code=404
            )
        result = open_tracing_pull_request(agent, workspace=workspace)
        return Response(
            AgentTracingPullRequestResponseSerializer(result).data,
            status=status.HTTP_201_CREATED if result.created else status.HTTP_200_OK,
        )
