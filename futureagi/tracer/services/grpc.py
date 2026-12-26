import grpc
import structlog
from asgiref.sync import sync_to_async
from django.conf import settings
from django_socio_grpc import generics
from opentelemetry.proto.collector.trace.v1 import (
    trace_service_pb2,
    trace_service_pb2_grpc,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2_grpc import (
    TraceServiceServicer,
)
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.permissions import IsAuthenticated

from tfc.utils.error_codes import get_error_message
from tfc.utils.payload_storage import PAYLOAD_DEFAULT_TTL, payload_storage
from tracer.utils.otlp_file_evidence import sanitize_otlp_proto
from tracer.utils.trace_ingestion import bulk_create_observation_span_task

logger = structlog.get_logger(__name__)

_UNSET = object()
_UNAUTHENTICATED_MESSAGE = "Authentication failed."


def _authenticated_organization(context):
    """Resolve the organization bound on ``context`` by authentication.

    Honours an explicit ``context.organization = None`` as a denial. Uses
    ``context.organization`` when bound, then ``_authenticated_request_scope``.
    Never falls back to the legacy ``user.organization`` FK or ambient context.
    """
    organization = getattr(context, "organization", _UNSET)
    if organization is not _UNSET:
        return organization
    scope = getattr(context, "_authenticated_request_scope", None)
    if isinstance(scope, tuple) and scope:
        return scope[0]
    return None


def _authenticated_workspace(context):
    """Resolve the workspace bound on ``context`` by authentication.

    Honours an explicit ``context.workspace = None``. Uses ``context.workspace``
    when bound, then ``_authenticated_request_scope``. Never falls back to
    ambient context.
    """
    workspace = getattr(context, "workspace", _UNSET)
    if workspace is not _UNSET:
        return workspace
    scope = getattr(context, "_authenticated_request_scope", None)
    if isinstance(scope, tuple) and len(scope) > 1:
        return scope[1]
    return None


class ObservationSpanService(generics.GenericService, TraceServiceServicer):
    """
    gRPC Service for Observation Span related actions.
    This service implements the OTLP/gRPC protocol for traces.
    """

    permission_classes = [IsAuthenticated]

    class Meta:
        pb2_grpc_module = trace_service_pb2_grpc
        registration_function = "add_TraceServiceServicer_to_server"

    async def Export(
        self,
        request: trace_service_pb2.ExportTraceServiceRequest,
        context: grpc.aio.RpcContext,
    ) -> trace_service_pb2.ExportTraceServiceResponse:
        """
        gRPC method to create ObservationSpans from OTEL data.
        """
        try:
            user = getattr(context, "user", None)
            workspace = _authenticated_workspace(context)
            ws_id = getattr(workspace, "id", None) if workspace else None
            workspace_id = str(ws_id) if ws_id is not None else None

            organization = _authenticated_organization(context)
            user_id = getattr(user, "id", None)
            organization_id = getattr(organization, "id", None)

            if not user_id or not organization_id:
                raise PermissionDenied("User has no organization.")

            # Ingestion rate limit check
            try:
                from ee.usage.services.rate_limiter import RateLimiter
            except ImportError:
                RateLimiter = None

            if RateLimiter is not None:
                rl_result = await sync_to_async(RateLimiter.check)(
                    str(organization_id), "ingestion"
                )
                if not rl_result.allowed:
                    await context.abort(
                        grpc.StatusCode.RESOURCE_EXHAUSTED, rl_result.reason
                    )

            sanitize_otlp_proto(request)
            request_bytes = request.SerializeToString()

            payload_key = payload_storage.store(request_bytes, ttl=PAYLOAD_DEFAULT_TTL)

            logger.info(
                "trace_payload_stored_in_redis",
                payload_key=payload_key,
                payload_size=len(request_bytes),
                source="grpc",
            )

            bulk_create_observation_span_task.apply_async(
                args=[payload_key, organization_id, user_id, workspace_id, "protobuf"],
                queue="trace_ingestion",
            )

            return trace_service_pb2.ExportTraceServiceResponse()

        except (AuthenticationFailed, PermissionDenied) as e:
            logger.warning(
                "grpc_export_unauthenticated",
                error_type=type(e).__name__,
                detail=str(e),
            )
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                _UNAUTHENTICATED_MESSAGE,
            )
        except Exception as e:
            logger.exception(f"Error in creating observation span (gRPC): {str(e)}")
            await context.abort(
                grpc.StatusCode.INTERNAL,
                get_error_message("FAILED_CREATION_OBSERVATION_SPAN"),
            )
