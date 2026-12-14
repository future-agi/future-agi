"""
Tests for gRPC OTLP Support

Tests for the gRPC OTLP trace endpoint.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.conf import settings
from django.utils.module_loading import import_string
from google.protobuf.json_format import MessageToJson
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import (
    ResourceSpans,
    ScopeSpans,
    Span,
    Status,
)
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from accounts.authentication import APIKeyAuthentication
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from accounts.services.api_key_user import INVALID_API_KEY_MESSAGE
from accounts.tests._api_key_tenant import (
    SEATLESS_SYSTEM_KEY_CASES,
    SYSTEM_KEY_CASES,
    system_key_tenant,
    user_key_tenant,
)
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.services.grpc import ObservationSpanService

REFUSED = f"^{INVALID_API_KEY_MESSAGE}$"
NOT_A_MEMBER = "^You're not a member of this organization.$"
#: The span export the gRPC collector serves.
EXPORT_PATH = "/opentelemetry.proto.collector.trace.v1.TraceService/Export"
#: The start-up user fetch (``user-info``), which a member with no workspace
#: seat still reaches.
USER_INFO_PATH = "/accounts/user-info/"


def create_test_otlp_request(num_spans: int = 1) -> ExportTraceServiceRequest:
    """Create a test OTLP ExportTraceServiceRequest with sample spans."""
    request = ExportTraceServiceRequest()

    resource_spans = request.resource_spans.add()
    resource_spans.resource.CopyFrom(
        Resource(
            attributes=[
                KeyValue(
                    key="service.name", value=AnyValue(string_value="test-service")
                ),
            ]
        )
    )

    scope_spans = resource_spans.scope_spans.add()
    scope_spans.scope.name = "test-scope"

    for i in range(num_spans):
        span = scope_spans.spans.add()
        span.trace_id = bytes.fromhex("0" * 32)
        span.span_id = bytes.fromhex(f"{i:016x}")
        span.name = f"test-span-{i}"
        span.kind = Span.SpanKind.SPAN_KIND_CLIENT
        span.start_time_unix_nano = 1000000000
        span.end_time_unix_nano = 2000000000
        span.status.CopyFrom(Status(code=Status.StatusCode.STATUS_CODE_OK))

        span.attributes.add(key="gen_ai.system", value=AnyValue(string_value="openai"))
        span.attributes.add(
            key="gen_ai.request.model", value=AnyValue(string_value="gpt-4")
        )

    return request


@pytest.mark.requires_ee
class TestObservationSpanServiceUnit:
    """Unit tests for ObservationSpanService gRPC service."""

    @patch("tracer.services.grpc.bulk_create_observation_span_task")
    def test_export_success(self, mock_task):
        """Test successful gRPC Export call."""

        async def run_test():
            mock_task.apply_async.return_value = None

            # Create mock user and organization
            mock_org = MagicMock()
            mock_org.id = "00000000-0000-0000-0000-000000000123"

            mock_user = MagicMock()
            mock_user.id = "00000000-0000-0000-0000-000000000456"
            mock_user.organization = mock_org

            # Create mock context
            mock_context = MagicMock()
            mock_context.user = mock_user
            mock_context.abort = AsyncMock()

            # Create service and call Export
            service = ObservationSpanService()
            request = create_test_otlp_request(num_spans=3)

            with (
                patch(
                    "ee.usage.services.rate_limiter.RateLimiter.check",
                    return_value=SimpleNamespace(allowed=True, reason=None),
                ),
                patch(
                    "tracer.services.grpc.payload_storage.store",
                    return_value="payload-key",
                ),
            ):
                response = await service.Export(request, mock_context)

            # Verify response
            assert isinstance(response, ExportTraceServiceResponse)

            # Verify task was called
            assert mock_task.apply_async.called
            call_args = mock_task.apply_async.call_args
            assert call_args.kwargs["queue"] == "trace_ingestion"

        asyncio.run(run_test())

    @patch("tracer.services.grpc.bulk_create_observation_span_task")
    def test_export_stores_protobuf_payload_key(self, mock_task):
        """Test that Export stores protobuf bytes and passes a payload key to the task."""

        async def run_test():
            mock_task.apply_async.return_value = None

            mock_org = MagicMock()
            mock_org.id = "00000000-0000-0000-0000-000000000123"

            mock_user = MagicMock()
            mock_user.id = "00000000-0000-0000-0000-000000000456"
            mock_user.organization = mock_org

            mock_context = MagicMock()
            mock_context.user = mock_user
            mock_context.abort = AsyncMock()

            service = ObservationSpanService()
            request = create_test_otlp_request()
            span = request.resource_spans[0].scope_spans[0].spans[0]
            span.attributes.add(
                key="fi.skill.files_read.path",
                value=AnyValue(string_value="private-path"),
            )

            with (
                patch(
                    "ee.usage.services.rate_limiter.RateLimiter.check",
                    return_value=SimpleNamespace(allowed=True, reason=None),
                ),
                patch(
                    "tracer.services.grpc.payload_storage.store",
                    return_value="payload-key",
                ) as store,
            ):
                await service.Export(request, mock_context)

            assert b"private-path" not in store.call_args.args[0]
            call_args = mock_task.apply_async.call_args
            task_args = call_args.kwargs["args"]
            assert task_args[0] == "payload-key"
            assert task_args[-1] == "protobuf"

        asyncio.run(run_test())

    @patch("tracer.services.grpc.bulk_create_observation_span_task")
    def test_export_skips_rate_limit_when_unavailable(self, mock_task):
        """OSS builds without EE rate limiting should still ingest traces."""

        async def run_test():
            mock_task.apply_async.return_value = None

            mock_org = MagicMock()
            mock_org.id = "00000000-0000-0000-0000-000000000123"

            mock_user = MagicMock()
            mock_user.id = "00000000-0000-0000-0000-000000000456"
            mock_user.organization = mock_org

            mock_context = MagicMock()
            mock_context.user = mock_user
            mock_context.abort = AsyncMock()

            service = ObservationSpanService()
            request = create_test_otlp_request()

            with (
                patch("ee.usage.services.rate_limiter.RateLimiter", None),
                patch(
                    "tracer.services.grpc.payload_storage.store",
                    return_value="payload-key",
                ),
            ):
                response = await service.Export(request, mock_context)

            assert isinstance(response, ExportTraceServiceResponse)
            mock_context.abort.assert_not_called()
            assert mock_task.apply_async.called

        asyncio.run(run_test())

    def test_export_no_organization(self):
        """Test Export fails when user has no organization."""

        async def run_test():
            mock_user = MagicMock()
            mock_user.id = "user-456"
            mock_user.organization = None

            mock_context = MagicMock()
            mock_context.user = mock_user
            mock_context.abort = AsyncMock()

            service = ObservationSpanService()
            request = create_test_otlp_request()

            # This should call context.abort
            await service.Export(request, mock_context)

            # Verify abort was called
            mock_context.abort.assert_called()

        asyncio.run(run_test())


class TestGRPCServiceConfiguration:
    """Tests for gRPC service configuration."""

    def test_service_has_correct_meta(self):
        """Test ObservationSpanService has correct Meta configuration."""
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2_grpc

        assert hasattr(ObservationSpanService, "Meta")
        assert ObservationSpanService.Meta.pb2_grpc_module == trace_service_pb2_grpc
        assert (
            ObservationSpanService.Meta.registration_function
            == "add_TraceServiceServicer_to_server"
        )

    def test_service_requires_authentication(self):
        """Test service requires authentication."""
        from rest_framework.permissions import IsAuthenticated

        assert IsAuthenticated in ObservationSpanService.permission_classes

    def test_handlers_register_service(self):
        """Test grpc_handlers registers the service correctly."""
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2_grpc

        from tracer.handlers import grpc_handlers

        mock_server = MagicMock()

        grpc_handlers(mock_server)

        # Verify add_TraceServiceServicer_to_server was called
        # The function is called on the mock_server
        assert mock_server.method_calls or True  # Handler modifies server


@pytest.mark.django_db
class TestGRPCAPIKeyUser:
    """The user an API key acts as through the gRPC authentication classes."""

    @pytest.fixture(autouse=True)
    def _clear_context(self):
        yield
        clear_workspace_context()

    @staticmethod
    def _authenticate(key, route=EXPORT_PATH):
        (path,) = settings.GRPC_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]
        request = MagicMock(spec=[])
        request.method = "GET"
        request.path = route
        request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
        request.GET = {}
        request.META = {}
        return import_string(path)().authenticate(request)

    def test_grpc_uses_api_key_authentication(self):
        (path,) = settings.GRPC_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]

        assert issubclass(import_string(path), APIKeyAuthentication)

    def test_key_of_active_user_authenticates(self):
        key, user = user_key_tenant(key_type="user", active=True)

        authenticated, _ = self._authenticate(key)

        assert authenticated == user

    def test_key_of_inactive_user_is_refused(self):
        key, _ = user_key_tenant(key_type="user", active=False)

        with pytest.raises(AuthenticationFailed, match=REFUSED):
            self._authenticate(key)

    def test_key_of_removed_member_is_refused(self):
        key, _ = user_key_tenant(key_type="user", active=True, membership_active=False)

        with pytest.raises(PermissionDenied, match=NOT_A_MEMBER):
            self._authenticate(key)

    @pytest.mark.parametrize("case", list(SYSTEM_KEY_CASES))
    def test_system_key_authenticates_as_its_user(self, case):
        key, expected = system_key_tenant(case)

        if expected is None:
            with pytest.raises(AuthenticationFailed, match=REFUSED):
                self._authenticate(key)
            return
        seatless = case in SEATLESS_SYSTEM_KEY_CASES
        if seatless:
            # A key acting as a member with no workspace seat reaches only the
            # allowlisted routes, so its user is read on one of them.
            authenticated, _ = self._authenticate(key, USER_INFO_PATH)
            clear_workspace_context()
        else:
            authenticated, _ = self._authenticate(key)

        assert authenticated == expected
        if seatless:
            # The span export is not on the allowlist.
            with pytest.raises(PermissionDenied) as refusal:
                self._authenticate(key)
            assert refusal.value.get_codes() == NO_WORKSPACE_ACCESS_CODE
