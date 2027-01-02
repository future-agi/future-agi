from django.shortcuts import get_object_or_404
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.selectors.agent_fix_outside import held_back_calls
from simulate.selectors.runs import user_executions
from simulate.serializers.test_execution import (
    TestExecutionDebugAnalysisErrorSerializer,
    TestExecutionDebugAnalysisNotFoundSerializer,
    TestExecutionDebugAnalysisResponseSerializer,
)
from simulate.views import epoch_agent_answers
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import EmptyRequestSerializer
from tracer.services.simulation_investigation import (
    SimulationInvestigationConflict,
    SimulationInvestigationUsageDenied,
    debug_analysis_state,
    ensure_simulation_investigation,
)


class TestExecutionDebugAnalysisView(APIView):
    permission_classes = [IsAuthenticated]

    def _execution(self, request, test_execution_id):
        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        return get_object_or_404(
            user_executions().select_related("run_test", "run_test__agent_definition"),
            run_test_workspace_filter(request, "run_test"),
            id=test_execution_id,
            run_test__organization=organization,
            run_test__deleted=False,
        )

    def _state(self, request, execution):
        """The run's analysis as this caller may read it: an MCP sign-in granted only a
        coding agent's tools reads none of the calls on cases its environment holds back,
        as no other read it has names them. An agent reads it in short."""
        state = debug_analysis_state(
            execution, hidden_calls=held_back_calls(execution, request)
        )
        if epoch_agent_answers.from_agent(request):
            return epoch_agent_answers.debug_failures(state)
        return state

    @swagger_auto_schema(
        operation_id="simulate_test_execution_debug_analysis_retrieve",
        operation_summary="Get Test Execution debug analysis",
        responses={
            200: TestExecutionDebugAnalysisResponseSerializer,
            404: TestExecutionDebugAnalysisNotFoundSerializer,
        },
    )
    def get(self, request, test_execution_id):
        execution = self._execution(request, test_execution_id)
        return Response(self._state(request, execution), status=status.HTTP_200_OK)

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        operation_id="simulate_test_execution_debug_analysis_create",
        operation_summary="Request Test Execution debug analysis",
        responses={
            202: TestExecutionDebugAnalysisResponseSerializer,
            404: TestExecutionDebugAnalysisNotFoundSerializer,
            409: TestExecutionDebugAnalysisErrorSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, test_execution_id):
        execution = self._execution(request, test_execution_id)
        query_params = (
            getattr(request, "query_params", None)
            or getattr(request, "GET", None)
            or {}
        )
        force = str(query_params.get("force", "")).strip().lower() in (
            "1",
            "true",
            "yes",
        )
        try:
            ensure_simulation_investigation(execution, force=force)
        except SimulationInvestigationUsageDenied as exc:
            return Response(
                build_error_envelope(
                    str(exc),
                    status_code=exc.status_code,
                    code=exc.code,
                ),
                status=exc.status_code,
            )
        except SimulationInvestigationConflict as exc:
            return Response(
                build_error_envelope(
                    str(exc),
                    status_code=status.HTTP_409_CONFLICT,
                    code=exc.code,
                ),
                status=status.HTTP_409_CONFLICT,
            )
        return Response(
            self._state(request, execution),
            status=status.HTTP_202_ACCEPTED,
        )
