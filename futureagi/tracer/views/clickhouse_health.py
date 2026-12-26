"""
ClickHouse Health Check View

Exposes a JSON endpoint for monitoring ClickHouse connectivity, CDC replication
lag, and per-query-type routing configuration.
"""

import structlog
from drf_yasg.utils import swagger_auto_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.authentication import InternalServiceAuthentication
from tfc.utils.api_errors import build_error_envelope
from tracer.serializers.health import (
    ClickHouseHealthErrorResponseSerializer,
    ClickHouseHealthResponseSerializer,
)
from tracer.services.clickhouse.consistency import ConsistencyChecker

logger = structlog.get_logger(__name__)


class ClickHouseHealthView(APIView):
    """
    Health check endpoint for the ClickHouse analytics backend.

    Returns JSON with:
    - status: healthy | degraded | unhealthy | disabled
    - clickhouse_connected: bool
    - cdc_lag: per-table replication lag in seconds; -1 means unverified
    - cdc_lag_verified: optional per-table boolean. In outbox mode with an empty
      outbox, every ready mirror reports lag 0 and verified true, even if the
      mirror is empty. No ClickHouse sample is taken or metadata coverage evaluated.
      In PeerDB mode or with a non-empty outbox, verification requires complete
      coverage and an observed sync timestamp on every relevant destination.
      Incomplete coverage alone does not degrade health; metadata denial during
      sampling does.
    - routing: per-query-type routing configuration

    Unauthenticated readiness checks receive only the readiness status.
    Internal monitoring callers authenticated with ``INTERNAL_API_SECRET``
    receive the full replication and routing diagnostics.
    """

    authentication_classes = [InternalServiceAuthentication]
    permission_classes = []

    @staticmethod
    def _is_internal_monitoring(request) -> bool:
        return bool(getattr(request.user, "is_internal_service", False))

    @swagger_auto_schema(
        responses={
            200: ClickHouseHealthResponseSerializer,
            503: ClickHouseHealthErrorResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        include_diagnostics = self._is_internal_monitoring(request)
        try:
            checker = ConsistencyChecker()
            health = checker.get_health_status()

            if not include_diagnostics:
                return Response({"status": health.status}, status=200)

            return Response(
                {
                    "status": health.status,
                    "clickhouse_connected": health.clickhouse_connected,
                    "cdc_lag": health.cdc_lag,
                    "cdc_lag_verified": health.cdc_lag_verified,
                    "routing": health.details.get("routing", {}),
                },
                status=200,
            )
        except Exception as e:
            logger.error("clickhouse_health_check_failed", error=str(e))
            if not include_diagnostics:
                return Response(
                    build_error_envelope(
                        "Service unavailable",
                        status_code=503,
                        code="service_unavailable",
                        extra={"health_status": "unhealthy"},
                    ),
                    status=503,
                )
            return Response(
                build_error_envelope(
                    str(e),
                    status_code=503,
                    code="service_unavailable",
                    extra={
                        "health_status": "unhealthy",
                        "clickhouse_connected": False,
                        "cdc_lag": {},
                        "cdc_lag_verified": {},
                        "routing": {},
                    },
                ),
                status=503,
            )
