import hmac
import os
from typing import Any

import structlog
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from agentcc.serializers.contracts import (
    AgentccErrorResponseSerializer,
    WebhookIngestResponseSerializer,
    WebhookLogsRequestSerializer,
)
from agentcc.services.log_ingestion import ingest_request_logs
from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

_UNSET = object()
AGENTCC_WEBHOOK_SECRET: Any = _UNSET


def _configured_webhook_secret() -> str:
    if AGENTCC_WEBHOOK_SECRET is not _UNSET:
        return str(AGENTCC_WEBHOOK_SECRET or "")
    return os.environ.get("AGENTCC_WEBHOOK_SECRET", "")


class GatewayWebhookView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WebhookLogsRequestSerializer,
        responses={
            200: WebhookIngestResponseSerializer,
            400: AgentccErrorResponseSerializer,
            401: AgentccErrorResponseSerializer,
            500: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        expected_secret = _configured_webhook_secret()
        if not expected_secret:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Webhook secret not configured",
                code="webhook_not_configured",
            )
        provided = request.headers.get("X-Webhook-Secret", "")
        # Compared as bytes: compare_digest refuses non-ASCII str input.
        if not hmac.compare_digest(provided.encode(), expected_secret.encode()):
            return self._gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                "Invalid webhook secret",
                code="invalid_webhook_secret",
            )

        logs = request.validated_data.get("logs", [])
        if not logs:
            return self._gm.success_response({"ingested": 0})

        gateway_id = (request.validated_data.get("gateway_id") or "").strip()
        if gateway_id:
            prepared_logs = []
            for entry in logs:
                if (
                    isinstance(entry, dict)
                    and entry.get("kind") == "tool_call"
                    and not str(entry.get("gateway_id") or "").strip()
                    and not (
                        isinstance(entry.get("evidence"), dict)
                        and str(entry["evidence"].get("gateway_id") or "").strip()
                    )
                    and (
                        gateway_id.lower() != "default"
                        or not str(entry.get("virtual_server_id") or "").strip()
                    )
                ):
                    prepared_logs.append({**entry, "gateway_id": gateway_id})
                else:
                    prepared_logs.append(entry)
            logs = prepared_logs

        try:
            count = ingest_request_logs(logs)
            return self._gm.success_response({"ingested": count})
        except Exception as e:
            logger.exception("webhook_ingestion_error", error_type=type(e).__name__)
            return self._gm.internal_server_error_response(
                "Failed to ingest request logs"
            )
