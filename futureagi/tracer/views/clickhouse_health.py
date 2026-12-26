"""
ClickHouse Health Check View

Exposes a JSON endpoint for monitoring ClickHouse connectivity, CDC replication
lag, and per-query-type routing configuration.
"""

import threading
import time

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

# Share one public readiness probe result per worker process for this many
# seconds so concurrent unauthenticated health checks reuse the same probe.
_PUBLIC_RESULT_SECONDS = 5.0
_public_probe_lock = threading.Lock()
_public_result: dict = {}


def _public_health_probe() -> tuple[str | None, bool]:
    """Return (status, ok) for the public readiness view, caching per process
    for ``_PUBLIC_RESULT_SECONDS`` under a lock."""
    with _public_probe_lock:
        checked_at = _public_result.get("checked_at")
        now = time.monotonic()
        if checked_at is None or now - checked_at >= _PUBLIC_RESULT_SECONDS:
            try:
                health = ConsistencyChecker().get_health_status()
                _public_result["status"] = health.status
                _public_result["ok"] = True
            except Exception as e:  # noqa: BLE001 - health probe boundary
                logger.error("clickhouse_health_check_failed", error=str(e))
                _public_result["status"] = None
                _public_result["ok"] = False
            _public_result["checked_at"] = time.monotonic()
        return _public_result["status"], bool(_public_result["ok"])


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
        if not include_diagnostics:
            health_status, ok = _public_health_probe()
            if ok:
                return Response({"status": health_status}, status=200)
            return Response(
                build_error_envelope(
                    "Service unavailable",
                    status_code=503,
                    code="service_unavailable",
                    extra={"health_status": "unhealthy"},
                ),
                status=503,
            )
        try:
            checker = ConsistencyChecker()
            health = checker.get_health_status()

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
