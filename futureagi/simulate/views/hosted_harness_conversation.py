from __future__ import annotations

import logging

from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from simulate.authentication import HarnessConversationAuthentication
from simulate.serializers.hosted_harness_conversation import (
    HarnessConversationAdjustmentResponseSerializer,
    HarnessConversationAdjustmentSerializer,
    HarnessConversationCommandQuerySerializer,
    HarnessConversationEventAckSerializer,
    HarnessConversationEventBatchSerializer,
    HarnessConversationOverviewQuerySerializer,
    HarnessConversationOverviewSerializer,
    HarnessConversationPublishSerializer,
    HarnessConversationRerunSerializer,
    HarnessConversationRunsQuerySerializer,
    HarnessConversationRunStartSerializer,
    HarnessConversationRunStatusSerializer,
    HarnessConversationScenarioQuerySerializer,
    HarnessConversationTranscriptAppendResponseSerializer,
    HarnessConversationTranscriptAppendSerializer,
    HarnessConversationTranscriptQuerySerializer,
    HarnessConversationTranscriptReadSerializer,
    HarnessConversationWorkspaceResponseSerializer,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_conversation import (
    WORKSPACE_MAX_BYTES,
    append_provider_transcript,
    conversation_overview,
    conversation_run_status,
    conversation_runs,
    conversation_scenarios,
    ingest_conversation_events,
    load_provider_transcript,
    pending_commands,
    promote_latest_checkpoint,
    publish_conversation_workspace,
    report_checkpoint_rejection,
    start_conversation_run,
    store_workspace_archive,
)
from simulate.throttles import HarnessConversationEventsThrottle
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer

logger = logging.getLogger(__name__)


class HostedHarnessConversationViewSet(viewsets.ViewSet):
    authentication_classes = [HarnessConversationAuthentication]
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(exc.as_dict(), status=exc.status_code)
        if isinstance(exc, ValidationError):
            return Response(
                build_error_envelope(
                    exc.detail,
                    code="validation_error",
                    extra={"error": "validation_error", "retryable": False},
                ),
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().handle_exception(exc)

    @property
    def _conversation(self):
        return self.request.auth

    @validated_request(query_serializer=HarnessConversationCommandQuerySerializer)
    @action(detail=True, methods=["get"])
    @swagger_auto_schema(responses={200: openapi.Schema(type=openapi.TYPE_OBJECT)})
    def commands(self, request, pk=None):
        return Response(
            pending_commands(
                self._conversation,
                after=request.validated_query_data["after"],
            )
        )

    @validated_request(
        request_serializer=HarnessConversationEventBatchSerializer,
        responses={200: HarnessConversationEventAckSerializer},
        reject_unknown_fields=True,
    )
    @action(
        detail=True,
        methods=["post"],
        throttle_classes=[HarnessConversationEventsThrottle],
    )
    def events(self, request, pk=None):
        for event in request.validated_data["events"]:
            if str(event["conversation_id"]) != str(self._conversation.id):
                raise HostedHarnessError(
                    "conversation_mismatch",
                    "event conversation_id does not match its lease",
                    status_code=403,
                )
        result = ingest_conversation_events(
            self._conversation,
            acknowledged_through=request.validated_data["acknowledged_through"],
            events=list(request.data["events"]),
        )
        return Response(result)

    @action(detail=True, methods=["get"], url_path="run-status")
    @swagger_auto_schema(responses={200: HarnessConversationRunStatusSerializer})
    def run_status(self, request, pk=None):
        return Response(conversation_run_status(self._conversation))

    @validated_request(
        request_serializer=HarnessConversationAdjustmentSerializer,
        responses={200: HarnessConversationAdjustmentResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        from simulate.services.evidence_drafts import refuse_for_drafting_job
        from simulate.services.harness_build_questions import (
            enforce_build_free_text_gate,
        )
        from simulate.services.hosted_harness_gateway import HostedHarnessGateway

        refuse_for_drafting_job(self._conversation.job)
        enforce_build_free_text_gate(self._conversation.job, is_adjust=True)
        body = request.validated_data
        job = HostedHarnessGateway().adjust(self._conversation.job, body)
        adjustments = ((job.payload or {}).get("metadata") or {}).get(
            "adjustments"
        ) or []
        client_request_id = body.get("client_request_id")
        adjustment = next(
            (
                item
                for item in reversed(adjustments)
                if not client_request_id
                or item.get("client_request_id") == client_request_id
            ),
            None,
        )
        return Response(adjustment or {})

    @validated_request(
        request_serializer=HarnessConversationRerunSerializer,
        responses={
            202: HarnessConversationRunStatusSerializer,
            402: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    @swagger_auto_schema(
        responses={
            202: HarnessConversationRunStatusSerializer,
            402: ApiTextErrorResponseSerializer,
        }
    )
    def rerun(self, request, pk=None):
        from simulate.services.evidence_drafts import refuse_for_drafting_job
        from simulate.services.harness_provider import (
            call_usage_response,
            get_harness_provider,
        )
        from simulate.services.harness_versioning.drafts import drafts_apply

        job = self._conversation.job
        refuse_for_drafting_job(job)
        refusal = call_usage_response(job=job)
        if refusal is not None:
            return refusal
        try:
            promote_latest_checkpoint(self._conversation)
        except HostedHarnessError as exc:
            # The run uses the saved versions; a refused draft write must not block it.
            if not drafts_apply(job.environment or job) or exc.code not in {
                "draft_changed",
                "scenario_key_retired",
                "scenario_key_taken",
            }:
                raise
            logger.info("harness_rerun_promote_refused code=%s", exc.code)
            report_checkpoint_rejection(str(self._conversation.id), exc.message)
        try:
            get_harness_provider().rerun_saved(
                str(job.id),
                organization=job.organization,
                workspace=job.workspace,
                environment_values={},
            )
        except HostedHarnessError:
            raise
        except Exception as exc:
            raise HostedHarnessError(
                "conversation_rerun_failed",
                "The saved harness run could not be scheduled",
                status_code=503,
                retryable=True,
            ) from exc
        return Response(
            conversation_run_status(self._conversation),
            status=status.HTTP_202_ACCEPTED,
        )

    @validated_request(query_serializer=HarnessConversationTranscriptQuerySerializer)
    @action(detail=True, methods=["get"], url_path="session-store")
    @swagger_auto_schema(responses={200: HarnessConversationTranscriptReadSerializer})
    def session_store(self, request, pk=None):
        query = request.validated_query_data
        return Response(
            load_provider_transcript(
                self._conversation,
                project_key=query["project_key"],
                provider_session_id=query["session_id"],
                subpath=query["subpath"],
            )
        )

    @validated_request(
        request_serializer=HarnessConversationTranscriptAppendSerializer,
        responses={200: HarnessConversationTranscriptAppendResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="session-store/append")
    def append_session_store(self, request, pk=None):
        body = request.validated_data
        return Response(
            append_provider_transcript(
                self._conversation,
                project_key=body["project_key"],
                provider_session_id=body["session_id"],
                subpath=body["subpath"],
                entries=list(body["entries"]),
            )
        )

    @action(detail=True, methods=["put"], parser_classes=[])
    @swagger_auto_schema(
        request_body=openapi.Schema(type=openapi.TYPE_STRING, format="binary"),
        runtime_request_validation=True,
        responses={200: HarnessConversationWorkspaceResponseSerializer},
    )
    def workspace(self, request, pk=None):
        digest = str(request.headers.get("X-Workspace-Digest") or "")
        try:
            size = int(request.headers.get("X-Workspace-Size") or "")
        except ValueError as exc:
            raise HostedHarnessError(
                "workspace_size_invalid",
                "X-Workspace-Size must be an integer",
                status_code=400,
            ) from exc
        if size < 0 or size > WORKSPACE_MAX_BYTES:
            raise HostedHarnessError(
                "workspace_size_invalid",
                "workspace archive size is invalid or exceeds 256 MiB",
                status_code=413,
            )
        # Stream raw binary bytes directly from the underlying WSGI/HttpRequest
        # stream capped at WORKSPACE_MAX_BYTES + 1 so large multi-page workspace
        # archives (>10 MiB DATA_UPLOAD_MAX_MEMORY_SIZE) do not trip Django's
        # JSON body cap while keeping global DATA_UPLOAD_MAX_MEMORY_SIZE intact.
        raw_request = getattr(request, "_request", request)
        read_fn = getattr(raw_request, "read", None)
        if callable(read_fn):
            body = read_fn(WORKSPACE_MAX_BYTES + 1)
        else:
            body = request.body
        result = store_workspace_archive(
            self._conversation,
            digest=digest,
            size=size,
            body=body,
        )
        return Response(result)

    @validated_request(
        request_serializer=HarnessConversationScenarioQuerySerializer,
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def scenarios(self, request, pk=None):
        return Response(
            conversation_scenarios(self._conversation, request.validated_data)
        )

    @validated_request(
        request_serializer=HarnessConversationPublishSerializer,
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def publish(self, request, pk=None):
        return Response(
            publish_conversation_workspace(
                self._conversation,
                digest=request.validated_data["digest"],
                failed_scenarios=request.validated_data.get("failed_scenarios"),
            )
        )

    @validated_request(
        request_serializer=HarnessConversationRunsQuerySerializer,
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def runs(self, request, pk=None):
        from simulate.services.harness_failure_attribution import viewer_audience

        body = request.validated_data
        return Response(
            conversation_runs(
                self._conversation,
                run_id=body.get("run_id") or "",
                limit=body.get("limit") or 10,
                audience=viewer_audience(request),
            )
        )

    @validated_request(
        request_serializer=HarnessConversationRunStartSerializer,
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path="runs/start")
    def start_run(self, request, pk=None):
        body = request.validated_data
        return Response(
            start_conversation_run(
                self._conversation,
                numbers=body.get("numbers") or [],
                ranges=body.get("ranges") or [],
                trials=body["trials"],
                operation_id=body.get("operation_id") or "",
            )
        )

    @validated_request(
        request_serializer=HarnessConversationOverviewQuerySerializer,
        responses={200: HarnessConversationOverviewSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def overview(self, request, pk=None):
        from simulate.services.harness_failure_attribution import viewer_audience

        return Response(
            conversation_overview(self._conversation, audience=viewer_audience(request))
        )
