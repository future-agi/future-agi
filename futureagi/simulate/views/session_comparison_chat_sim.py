from uuid import UUID

import structlog
from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from model_hub.models.develop_dataset import Row
from simulate.models import CallExecution, RunTest, Scenarios
from simulate.serializers.response.call_execution import (
    CallExecutionErrorResponseSerializer,
    SessionComparisonResponseSerializer,
)
from simulate.utils.recording_visibility import call_recordings_kept
from simulate.utils.session_comparison import (
    SessionOutOfScopeError,
    fetch_baseline_trace_recordings,
    fetch_comparison_metrics,
    fetch_comparison_recordings,
    fetch_comparison_transcripts,
    fetch_voice_conversation_span,
    fetch_voice_trace_comparison_metrics,
    fetch_voice_trace_comparison_transcripts,
    resolve_session_project_id,
)
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.base_viewset import limit_to_readable_workspace
from tfc.utils.error_codes import get_error_message
from tfc.utils.errors import format_validation_error
from tfc.utils.general_methods import GeneralMethods
from tracer.models.replay_session import ReplaySession
from tracer.utils.workspace_scope import project_queryset_for_request

logger = structlog.get_logger(__name__)


class SessionComparisonChatSimView(APIView):
    """
    API View to compare session chat simulations
    """

    permission_classes = [IsAuthenticated]
    serializer_class = None
    _gm = GeneralMethods()

    def _validate(self, organization, call_exec) -> tuple[str, str]:
        """
        Validate the call execution and derive the baseline identifier.

        Returns:
            Tuple of (baseline_id, baseline_type) where:
            - baseline_type is "session" (multi-trace session), "intent_session"
              (session ID read from a replay row's intent ID) or "trace"
              (single voice trace)
            - baseline_id is the session_id or trace_id
        """
        if not call_exec:
            raise ValidationError("Call execution not found")
        if call_exec.simulation_call_type not in (
            CallExecution.SimulationCallType.TEXT,
            CallExecution.SimulationCallType.VOICE,
        ):
            raise ValidationError("Unsupported call execution type")
        if call_exec.status != CallExecution.CallStatus.COMPLETED:
            raise ValidationError("Call execution is not completed yet")

        row_id = call_exec.row_id
        if not row_id:
            raise ValidationError("Row ID is not associated which is required")
        row = get_object_or_404(Row, id=row_id, dataset__organization=organization)
        if not row:
            raise ValidationError("Row not found")

        metadata = row.metadata or {}
        is_voice = (
            call_exec.simulation_call_type == CallExecution.SimulationCallType.VOICE
        )

        if is_voice:
            # Voice replay: look for baseline trace ID
            trace_id = metadata.get("trace_id") or metadata.get("intent_id")
            if trace_id:
                return trace_id, "trace"

            # Fallback: look up via replay session
            run_test = None
            if getattr(call_exec, "test_execution_id", None):
                try:
                    run_test = call_exec.test_execution.run_test
                except (AttributeError, CallExecution.DoesNotExist):
                    pass
            if run_test:
                replay_session = ReplaySession.objects.filter(
                    run_test=run_test,
                    replay_type="trace",
                ).first()
                if replay_session and replay_session.ids:
                    return str(replay_session.ids[0]), "trace"

            raise ValidationError("Comparison is only available for replay sessions")

        # Trace replays store a trace UUID, not a session UUID, as the intent ID.
        session_id = metadata.get("session_id")
        baseline_type = "session"
        intent_id = metadata.get("intent_id")
        if (
            not session_id
            and isinstance(intent_id, str)
            and Scenarios.objects.filter(
                pk=call_exec.scenario_id,
                organization=organization,
                metadata__created_from="replay_session",
            )
            .exclude(replay_sessions__replay_type="trace")
            .exists()
        ):
            try:
                session_id = str(UUID(intent_id))
                baseline_type = "intent_session"
            except ValueError:
                session_id = None
        if not session_id:
            raise ValidationError("No session ID found for comparison")
        return session_id, baseline_type

    @swagger_auto_schema(
        responses={
            200: SessionComparisonResponseSerializer,
            400: CallExecutionErrorResponseSerializer,
            500: CallExecutionErrorResponseSerializer,
        },
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        try:
            organization = getattr(request, "organization", None)
            readable_runs = limit_to_readable_workspace(
                RunTest.objects.filter(
                    run_test_workspace_filter(request),
                    organization=organization,
                    deleted=False,
                ),
                request,
                organization=organization,
            )
            call_exec = get_object_or_404(
                CallExecution,
                id=call_execution_id,
                test_execution__run_test__in=readable_runs,
            )

            baseline_id, baseline_type = self._validate(organization, call_exec)

            if baseline_type == "trace":
                # Fetch the conversation span once and reuse across all
                # extractors. The baseline trace id comes from row metadata or
                # a replay session and may name a trace of another workspace,
                # so the read is pinned to the projects this request may read.
                try:
                    span = fetch_voice_conversation_span(
                        baseline_id,
                        project_ids=project_queryset_for_request(request).values_list(
                            "id", flat=True
                        ),
                    )
                except ValueError as exc:
                    # Only this trace having no conversation span in those
                    # projects is not found. The whole message is compared, so
                    # any other ValueError stays a server error.
                    no_span = f"No conversation span found for trace {baseline_id}"
                    if str(exc) != no_span:
                        raise
                    return self._gm.not_found("Session not found")
                result_metrics = fetch_voice_trace_comparison_metrics(
                    call_exec, baseline_id, _span=span
                )
                comparison_transcripts = fetch_voice_trace_comparison_transcripts(
                    call_exec, baseline_id, _span=span
                )
                # The simulated call's own recordings are read and served only
                # where its run keeps them; the baseline trace is not the run's.
                if call_recordings_kept(call_exec):
                    comparison_recordings = fetch_comparison_recordings(
                        call_exec, baseline_id, _span=span
                    )
                else:
                    comparison_recordings = {
                        "baseline": fetch_baseline_trace_recordings(
                            baseline_id, _span=span
                        ),
                        "simulated": {},
                    }
            else:
                try:
                    project_id = resolve_session_project_id(
                        baseline_id,
                        organization=organization,
                        workspace=getattr(request, "workspace", None),
                        user=request.user,
                        scenario_id=call_exec.scenario_id,
                    )
                    result_metrics = fetch_comparison_metrics(
                        call_exec,
                        baseline_id,
                        project_id=project_id,
                    )
                except SessionOutOfScopeError as exc:
                    if baseline_type == "intent_session":
                        raise ValidationError(
                            "No session ID found for comparison"
                        ) from exc
                    return self._gm.not_found("Session not found")
                except ValueError as exc:
                    # An intent ID that names no session in scope, or a session
                    # with no recorded duration, such as a trace ID that a replay
                    # keyed its rows by, has no baseline to compare against.
                    if baseline_type != "intent_session":
                        raise
                    raise ValidationError("No session ID found for comparison") from exc
                comparison_transcripts = fetch_comparison_transcripts(
                    call_exec,
                    baseline_id,
                    project_id=project_id,
                )
                comparison_recordings = None

            logger.info(
                "Result metrics calculated successfully",
                baseline_id=baseline_id,
                call_exec_id=str(call_exec.id),
            )

            result = {
                "comparison_metrics": result_metrics,
                "comparison_transcripts": comparison_transcripts,
            }

            if comparison_recordings:
                result["comparison_recordings"] = comparison_recordings

            return self._gm.success_response(result)
        except Http404:
            return self._gm.not_found("Call execution not found")
        except ValidationError as e:
            logger.exception("Validation error", error=str(e))
            return self._gm.bad_request(format_validation_error(e))
        except Exception as e:
            logger.exception("Error comparing session chat simulations", error=str(e))
            return self._gm.internal_server_error_response(
                get_error_message("SESSION_COMPARISON_FAILED_CHAT_SIM")
            )
