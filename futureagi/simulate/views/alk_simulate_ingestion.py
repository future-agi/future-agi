"""HTTP surface for ALK sim ingestion. Delegates all logic to services.

Endpoints exposed by `ALKSimulateIngestionViewSet` (mounted under the simulate
router at `simulate/api/alk-simulate/`):

  POST   test-executions/<uuid>/batch/       → batch-create PENDING VOICE rows
  PATCH  call-executions/<uuid>/result/      → ingest a completed sim result

Recording/artifact URLs are supplied by the client as strings pointing at its
own storage (same pattern the Vapi provider adapter uses — we save URLs, the
backend never touches the bytes).
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import IO, cast

import structlog
from django.core.files.uploadhandler import TemporaryFileUploadHandler
from django.http import Http404
from django.http.multipartparser import MultiPartParserError
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ParseError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from accounts.authentication import APIKeyAuthentication
from simulate.authentication import (
    ExecutionSubmitTokenAuthentication,
    InternalServiceAuthentication,
)
from simulate.ee_boundary import predates_pricing_v2
from simulate.models import CallExecution, RunTest, SimulatorAgent, TestExecution
from simulate.models.simulator_agent import run_test_simulator_agent_scope
from simulate.serializers.alk_simulate_ingestion import (
    ALKSimulateBatchCreateRequestSerializer,
    ALKSimulateBatchCreateResponseSerializer,
    ALKSimulateProvisionResponseSerializer,
    ALKSimulateProvisionRunTestRequestSerializer,
    ALKSimulateRecordingUploadRequestSerializer,
    ALKSimulateRecordingUploadResponseSerializer,
    ALKSimulateResultResponseSerializer,
    ALKSimulateResultSerializer,
    ALKSimulateStartTestExecutionRequestSerializer,
    ALKSimulateStartTestExecutionResponseSerializer,
    ALKSimulateStatusUpdateResponseSerializer,
    ALKSimulateStatusUpdateSerializer,
)
from simulate.services.alk_simulate_ingestion import (
    FINISHED_CALL_WRITE_REFUSAL,
    SDK_RESULT_SINK,
    ALKSimulateCallNotFoundError,
    ALKSimulateExecutionNotFoundError,
    ALKSimulateIdempotencyConflictError,
    ALKSimulateIngestionError,
    create_alk_sim_call_execution_batch,
    create_alk_sim_test_execution,
    ingest_alk_sim_result,
    is_sealed_result_retry,
    is_terminal_call,
    mark_alk_sim_call_ongoing,
    provision_alk_sim_run_test,
    sdk_writable_calls,
    sealed_retry_outcome,
    store_alk_recording,
)
from simulate.services.harness_provider import call_usage_response
from simulate.views.alk_recording_upload_asgi import recording_upload_limit_bytes
from simulate.views.scoping import run_test_workspace_filter
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


class _StartRefused(Exception):
    """Carries the usage refusal out of ``create_alk_sim_test_execution``."""

    def __init__(self, response: Response) -> None:
        super().__init__("usage_limit")
        self.response = response


_MAX_RECORDING_FIELD_BYTES = 64 * 1024
_FIELD_LIMIT_MESSAGE = "Recording form fields exceed the size limit."


class _RecordingFormStream:
    """Limit how far the parser may read without writing a file chunk.

    Only writes to the single temporary file renew the window. Reading another
    form field does not, so adding fields cannot extend the read allowance.
    """

    def __init__(self, stream, chunk_size):
        self.stream = stream
        # A boundary can straddle chunks, so allow for parser read-ahead.
        self.window = _MAX_RECORDING_FIELD_BYTES + 2 * chunk_size
        self.remaining = self.window

    def read(self, size=-1):
        limit = self.remaining + 1
        data = self.stream.read(min(size, limit) if size >= 0 else limit)
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ParseError(_FIELD_LIMIT_MESSAGE)
        return data


class RecordingUploadHandler(TemporaryFileUploadHandler):
    def __init__(self, request, stream, cleanup):
        super().__init__(request)
        self.stream = stream
        self.cleanup = cleanup

    def new_file(self, *args, **kwargs):
        if getattr(self, "file", None) is not None:
            raise MultiPartParserError("Only one recording file is accepted.")
        super().new_file(*args, **kwargs)
        self.cleanup.callback(self.file.close)

    def receive_data_chunk(self, raw_data, start):
        super().receive_data_chunk(raw_data, start)
        self.stream.remaining = self.stream.window


class RecordingMultiPartParser(MultiPartParser):
    """Keep one file on disk and only a small set of form fields in memory."""

    def parse(self, stream, media_type=None, parser_context=None):
        request = parser_context["request"]
        form_stream = _RecordingFormStream(stream, RecordingUploadHandler.chunk_size)
        with ExitStack() as cleanup:
            request.upload_handlers = [
                RecordingUploadHandler(request, form_stream, cleanup)
            ]
            # The parser only calls read() on its stream, which this wrapper
            # provides; it is not a full file object.
            result = super().parse(
                cast(IO[bytes], form_stream), media_type, parser_context
            )
            # Count the parsed fields exactly, including values read ahead with
            # the file and repeated fields with the same name.
            field_bytes = sum(
                len(name.encode()) + len(value.encode())
                for name, values in result.data.lists()
                for value in values
            )
            if field_bytes > _MAX_RECORDING_FIELD_BYTES:
                raise ParseError(_FIELD_LIMIT_MESSAGE)
            cleanup.pop_all()  # The request now owns the file.
            return result


class ALKSimulateIngestionViewSet(ViewSet):
    """Single view surface for all LiveKit sim ingestion HTTP endpoints.

    Views here are intentionally minimal: they resolve the tenant-scoped
    target row, hand the parsed payload to
    `simulate.services.alk_simulate_ingestion`, and format the response.
    """

    authentication_classes = [
        ExecutionSubmitTokenAuthentication,
        InternalServiceAuthentication,
        APIKeyAuthentication,
    ]
    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    # -- helpers ----------------------------------------------------------------

    def _resolve_organization(self, request):
        org = getattr(request, "organization", None)
        if org is not None:
            return org
        user = getattr(request, "user", None)
        return getattr(user, "organization", None) if user is not None else None

    def _is_internal_service(self, request):
        return bool(getattr(request.user, "is_internal_service", False))

    def _test_execution_or_404(self, test_execution_id, request):
        queryset = TestExecution.objects.select_related(
            "run_test",
            "run_test__agent_definition",
            "run_test__organization",
            "agent_version",
        )
        is_internal_service = self._is_internal_service(request)
        if not is_internal_service:
            # Only runs in the caller's active workspace are reachable.
            queryset = queryset.filter(run_test_workspace_filter(request, "run_test"))
        try:
            test_execution = queryset.get(id=test_execution_id, deleted=False)
        except TestExecution.DoesNotExist as exc:
            raise Http404 from exc
        execution_organization = test_execution.run_test.organization
        if is_internal_service:
            scoped_execution_id = getattr(
                request.user, "scoped_test_execution_id", None
            )
            scoped_org_id = getattr(request.user, "scoped_organization_id", None)
            if scoped_execution_id is not None and (
                test_execution.id != scoped_execution_id
                or execution_organization.id != scoped_org_id
            ):
                raise Http404
            return test_execution, execution_organization

        organization = self._resolve_organization(request)
        if organization is None or execution_organization.id != organization.id:
            raise Http404
        return test_execution, organization

    def _call_execution_or_404(self, call_execution_id, request):
        queryset = CallExecution.objects.select_related(
            "test_execution",
            "test_execution__run_test",
            "test_execution__run_test__organization",
        )
        is_internal_service = self._is_internal_service(request)
        if not is_internal_service:
            # Only calls of runs in the caller's active workspace are reachable,
            # and only calls an SDK caller may write (``sdk_writable_calls``).
            # Any other call answers as a missing call. The services check
            # again with the call's row locked.
            queryset = sdk_writable_calls(
                queryset.filter(
                    run_test_workspace_filter(request, "test_execution__run_test")
                )
            )
        call_execution = get_object_or_404(
            queryset,
            id=call_execution_id,
            deleted=False,
        )
        execution_organization = call_execution.test_execution.run_test.organization
        if is_internal_service:
            scoped_execution_id = getattr(
                request.user, "scoped_test_execution_id", None
            )
            scoped_org_id = getattr(request.user, "scoped_organization_id", None)
            if scoped_execution_id is not None and (
                call_execution.test_execution_id != scoped_execution_id
                or execution_organization.id != scoped_org_id
            ):
                raise Http404
            return call_execution, execution_organization

        organization = self._resolve_organization(request)
        if organization is None or execution_organization.id != organization.id:
            raise Http404
        return call_execution, organization

    def _run_test_or_404(self, run_test_id, request):
        try:
            # Only runs in the caller's active workspace are reachable.
            run_test = RunTest.objects.select_related(
                "agent_definition", "agent_version", "simulator_agent"
            ).get(run_test_workspace_filter(request), id=run_test_id, deleted=False)
        except RunTest.DoesNotExist as exc:
            raise Http404 from exc
        organization = self._resolve_organization(request)
        if organization is None or run_test.organization_id != organization.id:
            raise Http404
        return run_test, organization

    # -- endpoints --------------------------------------------------------------

    @action(detail=False, methods=["post"], url_path=r"run-tests/provision")
    @validated_request(
        request_serializer=ALKSimulateProvisionRunTestRequestSerializer,
        responses={
            200: ALKSimulateProvisionResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def provision_run_test(self, request):
        """Stand up a chat RunTest + scenario-of-record from SDK personas so an
        SDK-first run has somewhere to post — without the native UI's async
        scenario generation. See ``provision_alk_sim_run_test``."""
        organization = self._resolve_organization(request)
        if organization is None:
            return self.gm.not_found("Organization not found")

        payload = request.validated_data
        idempotency_key = request.headers.get("Idempotency-Key")
        try:
            run_test, scenarios, agent_definition = provision_alk_sim_run_test(
                organization,
                workspace=getattr(request, "workspace", None),
                name=payload["name"],
                personas=payload.get("personas"),
                scenario_ids=payload.get("scenario_ids"),
                agent_definition_id=payload.get("agent_definition_id"),
                agent_name=payload.get("agent_name"),
                description=payload.get("description", ""),
                modality=payload.get("modality", "text"),
                enable_tool_evaluation=payload.get("enable_tool_evaluation", False),
                idempotency_key=idempotency_key,
            )
        except ALKSimulateIdempotencyConflictError as e:
            return Response(
                build_error_envelope(str(e), status_code=status.HTTP_409_CONFLICT),
                status=status.HTTP_409_CONFLICT,
            )
        except ALKSimulateIngestionError as e:
            return self.gm.bad_request(str(e))
        except Exception:
            logger.exception("alk_provision_run_test_failed")
            return self.gm.internal_server_error_response(
                "Failed to provision ALK run test"
            )

        return self.gm.success_response(
            {
                "run_test_id": str(run_test.id),
                "scenario_ids": [str(s.id) for s in scenarios],
                "agent_definition_id": str(agent_definition.id),
            }
        )

    @action(
        detail=False,
        methods=["post"],
        url_path=r"run-tests/(?P<run_test_id>[0-9a-fA-F-]{36})/test-executions",
    )
    @validated_request(
        request_serializer=ALKSimulateStartTestExecutionRequestSerializer,
        responses={
            200: ALKSimulateStartTestExecutionResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            402: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            409: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def start_test_execution(self, request, run_test_id=None):
        try:
            run_test, _ = self._run_test_or_404(run_test_id, request)
        except Http404:
            return self.gm.not_found("Run test not found")

        payload = request.validated_data
        idempotency_key = request.headers.get("Idempotency-Key")
        simulator_agent = None
        simulator_agent_id = payload.get("simulator_agent_id")
        if simulator_agent_id:
            # Only an agent in the run test's organization and workspace
            # scope; any other id answers as a missing agent.
            try:
                simulator_agent = SimulatorAgent.objects.get(
                    run_test_simulator_agent_scope(run_test),
                    id=simulator_agent_id,
                    deleted=False,
                )
            except SimulatorAgent.DoesNotExist:
                return self.gm.bad_request(
                    f"Simulator agent {simulator_agent_id} not found"
                )

        def admit() -> None:
            # Calls started here are metered at ingest, so refuse a new start up
            # front once the org's allowance is used up; a replay is not refused.
            refusal = call_usage_response(
                run_test, job_id=payload.get("harness_job_id")
            )
            if refusal is not None:
                raise _StartRefused(refusal)

        # An organization from before Pricing V2 starts runs on its own runner
        # whatever its allowance, as it always could; ingest still meters them.
        limited = not predates_pricing_v2(run_test.organization_id)

        try:
            test_execution = create_alk_sim_test_execution(
                run_test,
                scenario_ids=payload.get("scenario_ids") or None,
                scenario_selectors=payload.get("scenario_selectors") or None,
                simulator_agent=simulator_agent,
                harness_job_id=payload.get("harness_job_id"),
                # The caller's own runner records this execution's results.
                result_sink=SDK_RESULT_SINK,
                idempotency_key=idempotency_key,
                admit=admit if limited else None,
            )
        except _StartRefused as refused:
            return refused.response
        except ALKSimulateIdempotencyConflictError as e:
            return Response(
                build_error_envelope(str(e), status_code=status.HTTP_409_CONFLICT),
                status=status.HTTP_409_CONFLICT,
            )
        except ALKSimulateIngestionError as e:
            return self.gm.bad_request(str(e))
        except Exception:
            logger.exception(
                "alk_start_test_execution_failed", run_test_id=str(run_test_id)
            )
            return self.gm.internal_server_error_response(
                "Failed to start ALK test execution"
            )

        return self.gm.success_response(
            {
                "test_execution_id": str(test_execution.id),
                "run_test_id": str(run_test.id),
                "scenario_ids": [str(sid) for sid in test_execution.scenario_ids],
                "total_scenarios": test_execution.total_scenarios,
                "status": test_execution.status,
            }
        )

    @action(
        detail=False,
        methods=["post"],
        url_path=r"test-executions/(?P<test_execution_id>[0-9a-fA-F-]{36})/batch",
    )
    @validated_request(
        request_serializer=ALKSimulateBatchCreateRequestSerializer,
        responses={
            200: ALKSimulateBatchCreateResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def batch(self, request, test_execution_id=None):
        try:
            test_execution, _ = self._test_execution_or_404(test_execution_id, request)
        except Http404:
            return self.gm.not_found("Test execution not found")

        try:
            result = create_alk_sim_call_execution_batch(
                test_execution,
                count=request.validated_data.get("count"),
                # An SDK caller allocates calls only for an execution it started.
                sdk_caller=not self._is_internal_service(request),
            )
        except ALKSimulateExecutionNotFoundError:
            return self.gm.not_found("Test execution not found")
        except ALKSimulateIngestionError as e:
            return self.gm.bad_request(str(e))
        except Exception:
            logger.exception(
                "livekit_batch_create_failed",
                test_execution_id=str(test_execution_id),
            )
            return self.gm.internal_server_error_response(
                "Failed to create LiveKit call execution batch"
            )

        return self.gm.success_response(
            {
                "call_execution_ids": result.call_execution_ids,
                "has_more": result.has_more,
                "batched_scenarios": result.batched_scenarios,
            }
        )

    @action(
        detail=False,
        methods=["post"],
        url_path=r"call-executions/(?P<call_execution_id>[0-9a-fA-F-]{36})/recording",
        parser_classes=[RecordingMultiPartParser],
    )
    @validated_request(
        request_serializer=ALKSimulateRecordingUploadRequestSerializer,
        responses={
            200: ALKSimulateRecordingUploadResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            413: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def recording_upload(self, request, call_execution_id=None, format=None):
        """Store one multipart recording from its temporary file.

        A request body above the file limit plus the multipart allowance returns 413.
        """
        try:
            call_execution, _ = self._call_execution_or_404(call_execution_id, request)
        except Http404:
            return self.gm.not_found("Call execution not found")
        # A finished call takes no new SDK recording; the trusted internal
        # runner is not refused. Checked by the service under the row lock,
        # where the same bytes again (an SDK reconciling a lost response) get
        # the stored link back instead.
        refuse_finished = not self._is_internal_service(request)

        uploaded = request.FILES.get("file")
        if uploaded is None:
            return self.gm.bad_request(
                "recording upload requires a 'file' multipart field"
            )

        limit = recording_upload_limit_bytes()
        if uploaded.size is not None and uploaded.size > limit:
            return self.gm.bad_request(
                f"recording exceeds the {limit // 1024**2} MB limit"
            )

        filename = (
            request.data.get("filename") or getattr(uploaded, "name", None) or None
        )

        try:
            outcome = store_alk_recording(
                call_execution,
                uploaded,
                filename=filename,
                expected_sha256=request.validated_data.get("sha256"),
                kind=request.validated_data.get("kind", "combined"),
                refuse_finished=refuse_finished,
                sdk_caller=refuse_finished,
            )
        except ALKSimulateCallNotFoundError:
            return self.gm.not_found("Call execution not found")
        except ALKSimulateIngestionError as e:
            return self.gm.bad_request(str(e))
        except Exception:
            logger.exception(
                "alk_recording_upload_failed",
                call_execution_id=str(call_execution_id),
            )
            return self.gm.internal_server_error_response("Failed to persist recording")

        return self.gm.success_response(
            {
                "recording_url": outcome.recording_url,
                "object_key": outcome.object_key,
            }
        )

    @action(
        detail=False,
        methods=["patch"],
        url_path=r"call-executions/(?P<call_execution_id>[0-9a-fA-F-]{36})/result",
    )
    @validated_request(
        request_serializer=ALKSimulateResultSerializer,
        responses={
            200: ALKSimulateResultResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def result(self, request, call_execution_id=None):
        try:
            call_execution, organization = self._call_execution_or_404(
                call_execution_id, request
            )
        except Http404:
            return self.gm.not_found("Call execution not found")

        # A finished call takes from an SDK caller only a retry of the result
        # it already holds (stored digest equals the incoming one), and that
        # retry writes, charges and dispatches nothing. The trusted internal
        # runner is not refused. The service checks again under the row lock.
        refuse_finished = not self._is_internal_service(request)
        if refuse_finished and is_terminal_call(call_execution):
            if not is_sealed_result_retry(call_execution, request.validated_data):
                return self.gm.bad_request(FINISHED_CALL_WRITE_REFUSAL)
            outcome = sealed_retry_outcome(call_execution)
        else:
            try:
                outcome = ingest_alk_sim_result(
                    call_execution,
                    organization,
                    request.validated_data,
                    refuse_finished=refuse_finished,
                    sdk_caller=refuse_finished,
                )
            except ALKSimulateCallNotFoundError:
                return self.gm.not_found("Call execution not found")
            except ALKSimulateIngestionError as e:
                return self.gm.bad_request(str(e))
            except Exception:
                logger.exception(
                    "livekit_result_ingest_failed",
                    call_execution_id=str(call_execution_id),
                )
                return self.gm.internal_server_error_response(
                    "Failed to ingest LiveKit result"
                )

        return self.gm.success_response(
            {
                "call_execution_id": outcome.call_execution_id,
                "status": outcome.status,
                "eval_dispatched": outcome.eval_dispatched,
            }
        )

    @action(
        detail=False,
        methods=["patch"],
        url_path=r"call-executions/(?P<call_execution_id>[0-9a-fA-F-]{36})/status",
    )
    @validated_request(
        request_serializer=ALKSimulateStatusUpdateSerializer,
        responses={
            200: ALKSimulateStatusUpdateResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def status(self, request, call_execution_id=None):
        """Non-terminal per-call status ping (currently only ``ongoing``): the
        SDK marks a pre-created PENDING row ONGOING the moment its call starts,
        so the UI shows progress instead of PENDING → terminal. PENDING-gated in
        the service, so a late ping never clobbers a result that already landed.
        """
        try:
            call_execution, _ = self._call_execution_or_404(call_execution_id, request)
        except Http404:
            return self.gm.not_found("Call execution not found")

        updated = mark_alk_sim_call_ongoing(
            call_execution, sdk_caller=not self._is_internal_service(request)
        )
        return self.gm.success_response({"updated": updated})
