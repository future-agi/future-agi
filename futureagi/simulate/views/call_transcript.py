import traceback
from typing import Any

from django.core.cache import cache
from django.db.models import Prefetch
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.utils import get_request_organization
from simulate.models import CallExecution, CallTranscript
from simulate.selectors.call_transcripts import with_speakers
from simulate.serializers.response.test_execution import ErrorResponseSerializer
from simulate.serializers.test_execution import (
    CallBranchAnalysisResponseSerializer,
    CallBranchDeviationCreateResponseSerializer,
    CallTranscriptResponseSerializer,
    CallTranscriptSerializer,
    TestExecutionTranscriptsResponseSerializer,
)
from simulate.services.branch_deviation_analyzer import BranchDeviationAnalyzer
from simulate.utils.stored_transcript_roles import get_displayable_transcript_roles
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import EmptyRequestSerializer
from tfc.utils.evaluation_denials import EvaluationDenied
from tfc.utils.general_methods import GeneralMethods

_gm = GeneralMethods()
_BRANCH_ANALYSIS_FAIL_BACKOFF_TTL = 300


def _branch_analysis_backoff_key(
    call_execution_id: Any, fingerprint: str | None
) -> str:
    return f"simulate:branch_analysis:fail:{call_execution_id}:{fingerprint or 'none'}"


def _serialize_branch_analysis(
    analysis: Any, input_fingerprint: str | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "new_nodes": analysis.new_nodes,
        "new_edges": analysis.new_edges,
        "current_path": analysis.current_path,
        "expected_path": analysis.expected_path,
        "analysis_summary": analysis.analysis_summary,
    }
    if input_fingerprint:
        data["input_fingerprint"] = input_fingerprint
    return data


class CallTranscriptView(APIView):
    """
    API View to get call transcripts
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: CallTranscriptResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        """Get transcripts for a specific call execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = get_request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the call execution
            call_execution = get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            # Get all transcripts for this call
            transcripts = with_speakers(
                CallTranscript.objects.filter(
                    call_execution=call_execution,
                    speaker_role__in=get_displayable_transcript_roles(),
                )
            ).order_by("start_time_ms")

            from simulate.utils.speaker_roles import SpeakerRoleResolver

            rows: Any = CallTranscriptSerializer(transcripts, many=True).data
            if rows:
                rows = SpeakerRoleResolver.align_transcript_rows(
                    rows,
                    provider=SpeakerRoleResolver.detect_provider(
                        call_execution.provider_call_data
                    ),
                    is_outbound=SpeakerRoleResolver.detect_is_outbound(call_execution),
                )

            return Response(
                {
                    "call_execution_id": str(call_execution.id),
                    "phone_number": call_execution.phone_number,
                    "status": call_execution.status,
                    "transcripts": rows,
                    "total_transcripts": len(transcripts),
                },
                status=status.HTTP_200_OK,
            )

        except Http404:
            return _gm.not_found("Call execution not found.")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to get call transcripts: {str(e)}"
            )


class TestExecutionTranscriptsView(APIView):
    """
    API View to get all transcripts for a test execution
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: TestExecutionTranscriptsResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, test_execution_id, *args, **kwargs):
        """Get all transcripts for a test execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = get_request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get all call executions for this test execution with prefetched transcripts
            call_executions = CallExecution.objects.filter(
                run_test_workspace_filter(request, "test_execution__run_test"),
                test_execution_id=test_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            ).prefetch_related(
                Prefetch(
                    "transcripts", queryset=with_speakers(CallTranscript.objects.all())
                ),
                "scenario",
            )

            from simulate.utils.speaker_roles import SpeakerRoleResolver

            all_transcripts = []
            for call_execution in call_executions:
                # Filter transcripts by speaker role and order by start_time_ms
                # Since we prefetched, this filtering happens in Python
                displayable = get_displayable_transcript_roles()
                transcripts = [
                    t
                    for t in call_execution.transcripts.all()
                    if t.speaker_role in displayable
                ]
                transcripts.sort(key=lambda x: x.start_time_ms)

                rows: Any = CallTranscriptSerializer(transcripts, many=True).data
                if rows:
                    rows = SpeakerRoleResolver.align_transcript_rows(
                        rows,
                        provider=SpeakerRoleResolver.detect_provider(
                            call_execution.provider_call_data
                        ),
                        is_outbound=SpeakerRoleResolver.detect_is_outbound(
                            call_execution
                        ),
                    )

                call_data: dict[str, Any] = {
                    "call_execution_id": str(call_execution.id),
                    "phone_number": call_execution.phone_number,
                    "status": call_execution.status,
                    "scenario_name": (
                        call_execution.scenario.name
                        if call_execution.scenario
                        else "Unknown"
                    ),
                    "transcripts": rows,
                    "total_transcripts": len(transcripts),
                }
                all_transcripts.append(call_data)

            return Response(
                {
                    "test_execution_id": test_execution_id,
                    "calls": all_transcripts,
                    "total_calls": len(call_executions),
                    "total_transcripts": sum(
                        len(call["transcripts"]) for call in all_transcripts
                    ),
                },
                status=status.HTTP_200_OK,
            )

        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to get test execution transcripts: {str(e)}"
            )


class CallBranchAnalysisView(APIView):
    """
    API View to analyze call execution against graph branches
    """

    permission_classes = [IsAuthenticated]

    @swagger_auto_schema(
        responses={
            200: CallBranchAnalysisResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
    )
    def get(self, request, call_execution_id, *args, **kwargs):
        """Analyze a call execution against graph branches and identify deviations"""
        try:
            # Get the organization of the logged-in user
            user_organization = get_request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            print(f"Getting call execution: {call_execution_id}")

            # Get the call execution
            call_execution = get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            # transcripts = CallTranscript.objects.filter(
            #     call_execution=call_execution,
            #     speaker_role__in=[CallTranscript.SpeakerRole.USER, CallTranscript.SpeakerRole.ASSISTANT]
            # ).order_by('start_time_ms')
            # transcript_data = []
            # for transcript in transcripts:
            #     print(f"Transcript: {transcript.speaker_role} - {transcript.content}")
            #     transcript_data.append({
            #         'speaker_role': transcript.speaker_role,
            #         'content': transcript.content,
            #         # 'start_time_ms': transcript.start_time_ms,
            #         # 'end_time_ms': transcript.end_time_ms
            #     })

            analyzer = BranchDeviationAnalyzer(org_id=str(user_organization.id))
            input_fingerprint = analyzer.input_fingerprint_for_call(call_execution)
            cached = analyzer.get_cached_analysis_dict(
                call_execution, input_fingerprint
            )
            if cached is not None:
                analysis_data = cached
            else:
                backoff_key = _branch_analysis_backoff_key(
                    call_execution.id, input_fingerprint
                )
                backed_off = cache.get(backoff_key)
                if isinstance(backed_off, dict):
                    analysis_data = backed_off
                else:
                    # Perform branch analysis
                    analysis = analyzer.analyze_call_execution_branch(call_execution)
                    analysis_data = _serialize_branch_analysis(
                        analysis, input_fingerprint
                    )
                    # An unavailable analysis has no path; do not store it in
                    # analysis_data, and back off automatic GET retries briefly.
                    if analysis.current_path:
                        if not call_execution.analysis_data:
                            call_execution.analysis_data = {}

                        call_execution.analysis_data["branch_analysis"] = analysis_data
                        call_execution.save(update_fields=["analysis_data"])
                        cache.delete(backoff_key)
                    else:
                        cache.set(
                            backoff_key,
                            analysis_data,
                            timeout=_BRANCH_ANALYSIS_FAIL_BACKOFF_TTL,
                        )

            # Format response
            response_data = {
                "call_execution_id": str(call_execution.id),
                "scenario_id": (
                    str(call_execution.scenario.id) if call_execution.scenario else None
                ),
                "scenario_name": (
                    call_execution.scenario.name
                    if call_execution.scenario
                    else "Unknown"
                ),
                "analysis": analysis_data,
                "analyzed_at": timezone.now().isoformat(),
                # 'transcripts': transcript_data
            }

            return Response(response_data, status=status.HTTP_200_OK)

        except EvaluationDenied as denied:
            return denied.response(_gm)
        except Http404:
            return _gm.not_found("Call execution not found.")
        except Exception as e:
            traceback.print_exc()
            return _gm.internal_server_error_response(
                f"Failed to analyze call execution: {str(e)}"
            )

    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: CallBranchDeviationCreateResponseSerializer,
            404: ErrorResponseSerializer,
            500: ErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, call_execution_id, *args, **kwargs):
        """Create deviation nodes and edges for a call execution"""
        try:
            # Get the organization of the logged-in user
            user_organization = get_request_organization(request)

            if not user_organization:
                return _gm.not_found("Organization not found for the user.")

            # Get the call execution
            call_execution = get_object_or_404(
                CallExecution,
                run_test_workspace_filter(request, "test_execution__run_test"),
                id=call_execution_id,
                test_execution__run_test__organization=user_organization,
                test_execution__run_test__deleted=False,
            )

            # Reuse cached branch analysis when inputs are unchanged; otherwise compute & cache.
            analyzer = BranchDeviationAnalyzer(org_id=str(user_organization.id))
            input_fingerprint = analyzer.input_fingerprint_for_call(call_execution)
            cached = analyzer.get_cached_analysis_dict(
                call_execution, input_fingerprint
            )
            if cached is not None:
                analysis = analyzer.analysis_from_cached_dict(cached)
            else:
                analysis = analyzer.analyze_call_execution_branch(call_execution)
                if analysis.current_path:
                    if not call_execution.analysis_data:
                        call_execution.analysis_data = {}
                    call_execution.analysis_data["branch_analysis"] = (
                        _serialize_branch_analysis(analysis, input_fingerprint)
                    )
                    call_execution.save(update_fields=["analysis_data"])
                    cache.delete(
                        _branch_analysis_backoff_key(
                            call_execution.id, input_fingerprint
                        )
                    )

            # Get scenario graph
            scenario_graph = analyzer._get_scenario_graph(call_execution)
            if not scenario_graph:
                return _gm.not_found("No scenario graph found for this call execution")

            # Create deviation nodes and edges
            deviation_data = analyzer.create_deviation_nodes_and_edges(
                analysis, scenario_graph
            )

            response_data = {
                "call_execution_id": str(call_execution.id),
                "scenario_graph_id": str(scenario_graph.id),
                "deviation_data": deviation_data,
                "message": f"Created {deviation_data.get('deviation_count', 0)} deviation nodes and edges",
            }

            return Response(response_data, status=status.HTTP_200_OK)

        except EvaluationDenied as denied:
            return denied.response(_gm)
        except Http404:
            return _gm.not_found("Call execution not found.")
        except Exception as e:
            return _gm.internal_server_error_response(
                f"Failed to create deviation nodes: {str(e)}"
            )
