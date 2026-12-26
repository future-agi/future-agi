from __future__ import annotations

import logging

from django.db import OperationalError
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.authentication import HarnessAttemptAuthentication
from simulate.serializers.harness_usage import (
    HarnessUsageRequestSerializer,
    HarnessUsageResponseSerializer,
)
from simulate.serializers.hosted_harness import (
    HarnessAcceptedResponseSerializer,
    HarnessArtifactUploadResponseSerializer,
    HarnessEventBatchResponseSerializer,
    HarnessEventBatchSerializer,
    HarnessIngressRequestSerializer,
    HarnessIngressResponseSerializer,
    HarnessManifestSerializer,
    HarnessResultReceiptSerializer,
    HarnessScenarioOperationResponseSerializer,
    HarnessScenarioOperationSerializer,
)
from simulate.services.harness_usage import check_harness_usage, record_harness_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    begin_scenarios,
    provision_scenarios,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_artifact,
    ingest_event_batch,
    ingest_manifest,
    ingest_result_receipt,
    ingestion_busy_error,
    is_ingestion_lock_timeout_error,
)
from simulate.services.hosted_harness_ingress import (
    create_ingress_proxy_url,
    proxy_ingress_request,
)
from tfc.utils.api_contracts import validated_request

logger = logging.getLogger(__name__)
_INGRESS_REQUEST_SCHEMA = openapi.Schema(
    type=openapi.TYPE_STRING,
    format=openapi.FORMAT_BINARY,
    description="Original callback bytes, forwarded with the incoming Content-Type.",
)
_INGRESS_RESPONSE = openapi.Response(
    description="Raw response returned by the sandbox callback service.",
    schema=openapi.Schema(type=openapi.TYPE_STRING, format=openapi.FORMAT_BINARY),
)


class HostedHarnessAttemptViewSet(viewsets.ViewSet):
    authentication_classes = [HarnessAttemptAuthentication]
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(
                exc.as_dict(), status=exc.status_code, headers=exc.headers()
            )
        if isinstance(exc, OperationalError) and is_ingestion_lock_timeout_error(exc):
            busy = ingestion_busy_error()
            return Response(
                busy.as_dict(), status=busy.status_code, headers=busy.headers()
            )
        if isinstance(exc, ValidationError):
            return Response(
                {
                    "error": "validation_error",
                    "message": str(exc.detail),
                    "retryable": False,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().handle_exception(exc)

    @property
    def _attempt(self):
        return self.request.auth

    @validated_request(
        request_serializer=HarnessUsageRequestSerializer,
        responses={
            200: HarnessUsageResponseSerializer,
            402: HarnessUsageResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def usage(self, request, pk=None):
        payload = request.validated_data
        if payload["operation"] == "check":
            decision = check_harness_usage(self._attempt, payload["action"])
            return Response(decision, status=200 if decision["allowed"] else 402)
        return Response(record_harness_usage(self._attempt, payload, guest=True))

    @validated_request(
        request_serializer=HarnessEventBatchSerializer,
        responses={200: HarnessEventBatchResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def events(self, request, pk=None):
        result = ingest_event_batch(self._attempt, request.validated_data["events"])
        return Response(result)

    @validated_request(
        request_serializer=HarnessResultReceiptSerializer,
        responses={200: HarnessAcceptedResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def results(self, request, pk=None):
        _, created = ingest_result_receipt(
            self._attempt,
            request.validated_data,
            digest_body=request.data,
            repair_existing=False,
        )
        return Response({"accepted": True, "duplicate": not created})

    @validated_request(
        request_serializer=HarnessScenarioOperationSerializer,
        responses={200: HarnessScenarioOperationResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def scenarios(self, request, pk=None):
        payload = request.validated_data
        if payload["operation"] == "provision":
            result = provision_scenarios(self._attempt, payload)
        else:
            result = begin_scenarios(self._attempt, payload)
        return Response(result)

    @validated_request(
        request_serializer=HarnessIngressRequestSerializer,
        responses={200: HarnessIngressResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"])
    def ingress(self, request, pk=None):
        """Mint a short-lived, no-header URL for one guest-selected HTTP port.

        The attempt capability authenticates the trusted ALK guest. Customer processes never
        receive that bearer and therefore cannot expose arbitrary sandbox ports themselves.
        """

        # Refused before anything else: a provider without public ingress never has one.
        from simulate.services.hosted_sandbox import (
            sandbox_provider_name,
            sandbox_supports_public_ingress,
        )

        if not sandbox_supports_public_ingress():
            raise HostedHarnessError(
                "ingress_unsupported",
                f"public callbacks are not supported on {sandbox_provider_name()} sandboxes",
                status_code=501,
            )
        attempt = self._attempt
        if not attempt.provider_ref:
            raise HostedHarnessError(
                "sandbox_not_ready",
                "the hosted sandbox has not been created",
                status_code=409,
            )
        requested_ttl = request.validated_data["expires_in_seconds"]
        remaining = max(60, int((attempt.expires_at - timezone.now()).total_seconds()))
        expires_in_seconds = min(requested_ttl, remaining, 86400)
        try:
            # Import inside the guard so a backend image missing the selected provider SDK
            # surfaces as the typed 502 below rather than an unhandled server error.
            from simulate.services.hosted_sandbox import get_sandbox_provider

            provider = get_sandbox_provider()
            sandbox = provider.get(str(attempt.provider_ref))
            preview = provider.create_preview_url(
                sandbox,
                request.validated_data["port"],
                expires_in_seconds=expires_in_seconds,
            )
            relay_headers = getattr(preview, "headers", {}) or {}
            preview_url = (
                create_ingress_proxy_url(
                    request,
                    attempt,
                    request.validated_data["port"],
                    expires_in_seconds=expires_in_seconds,
                )
                if relay_headers
                else preview.url
            )
            if not preview_url.startswith("https://"):
                raise ValueError("signed preview URL is missing or not HTTPS")
        except Exception as exc:
            logger.warning(
                "hosted ingress failed attempt=%s provider_ref=%s: %s: %s",
                attempt.id,
                attempt.provider_ref,
                type(exc).__name__,
                exc,
            )
            raise HostedHarnessError(
                "ingress_unavailable",
                "the hosted callback URL could not be created; retry the run",
                status_code=502,
                retryable=True,
            ) from exc
        return Response({"url": preview_url, "expires_in_seconds": expires_in_seconds})

    @validated_request(
        request_serializer=HarnessManifestSerializer,
        responses={200: HarnessAcceptedResponseSerializer},
        reject_unknown_fields=True,
    )
    @action(detail=True, methods=["post"], url_path=r"artifacts/manifest")
    def artifact_manifest(self, request, pk=None):
        _, created = ingest_manifest(
            self._attempt,
            request.validated_data,
            digest_body=request.data,
        )
        return Response({"accepted": True, "duplicate": not created})

    @swagger_auto_schema(
        method="put",
        request_body=openapi.Schema(type=openapi.TYPE_STRING, format="binary"),
        # Raw binary body, so size and digest are checked in the handler rather
        # than by serializer binding.
        runtime_request_validation=True,
        responses={
            200: HarnessArtifactUploadResponseSerializer,
            201: HarnessArtifactUploadResponseSerializer,
        },
    )
    @action(
        detail=True,
        methods=["put"],
        url_path=r"artifacts/(?P<artifact_digest>[0-9a-f]{64})",
    )
    def artifact_upload(self, request, pk=None, artifact_digest=None):
        try:
            size = int(request.headers.get("X-Artifact-Size", ""))
        except ValueError as exc:
            raise HostedHarnessError(
                "size_invalid",
                "X-Artifact-Size must be a non-negative integer",
                status_code=400,
            ) from exc
        kind = request.headers.get("X-Artifact-Kind", "")
        content_type = request.content_type or "application/octet-stream"
        scenario_key = request.headers.get("X-Scenario-Key") or None
        _, created = ingest_artifact(
            self._attempt,
            digest=str(artifact_digest),
            kind=kind,
            size=size,
            content_type=content_type,
            scenario_key=scenario_key,
            stream=request.stream,
        )
        return Response(
            {"artifact_id": f"sha256:{artifact_digest}", "duplicate": not created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class HostedHarnessIngressProxyView(APIView):
    """Relay a signed callback URL to the active sandbox without exposing provider headers."""

    authentication_classes = []
    permission_classes = [AllowAny]
    # Reading request.data would consume the original callback bytes before authorization.
    parser_classes = []
    http_method_names = ["get", "post", "put", "patch", "delete", "head", "options"]

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            return Response(exc.as_dict(), status=exc.status_code)
        return super().handle_exception(exc)

    def _proxy(self, request, token, target_path=""):
        return proxy_ingress_request(request, token, target_path)

    get = _proxy

    @swagger_auto_schema(
        request_body=_INGRESS_REQUEST_SCHEMA,
        consumes=["*/*"],
        runtime_request_validation=True,
        responses={200: _INGRESS_RESPONSE, 201: _INGRESS_RESPONSE},
    )
    def post(self, request, token, target_path=""):
        return self._proxy(request, token, target_path)

    @swagger_auto_schema(
        request_body=_INGRESS_REQUEST_SCHEMA,
        consumes=["*/*"],
        runtime_request_validation=True,
        responses={200: _INGRESS_RESPONSE, 201: _INGRESS_RESPONSE},
    )
    def put(self, request, token, target_path=""):
        return self._proxy(request, token, target_path)

    @swagger_auto_schema(
        request_body=_INGRESS_REQUEST_SCHEMA,
        consumes=["*/*"],
        runtime_request_validation=True,
        responses={200: _INGRESS_RESPONSE, 201: _INGRESS_RESPONSE},
    )
    def patch(self, request, token, target_path=""):
        return self._proxy(request, token, target_path)

    delete = _proxy
    head = _proxy
    options = _proxy
