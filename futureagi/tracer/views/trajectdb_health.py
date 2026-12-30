"""``GET /api/health/trajectdb/``: TrajectDB and its PostgreSQL mirror."""

import threading
import time
from dataclasses import asdict

import structlog
from django.conf import settings
from drf_yasg.utils import swagger_auto_schema
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.authentication import InternalServiceAuthentication
from tfc.utils.api_errors import build_error_envelope
from tracer.serializers.health import (
    TrajectDbHealthErrorResponseSerializer,
    TrajectDbHealthResponseSerializer,
)
from tracer.services.trajectdb.health import (
    PgMirrorHealthClient,
    TrajectDbHealthClient,
)

logger = structlog.get_logger(__name__)

# The endpoint is public, so one probe result per process serves every request
# for this many seconds.
_RESULT_SECONDS = 5.0
_probe_lock = threading.Lock()
_result: dict = {}


def _probe() -> dict:
    store = TrajectDbHealthClient().check()
    mirror = PgMirrorHealthClient(
        settings.TRAJECTDB["TRAJECTDB_PG_MIRROR_STATUS_URL"]
    ).check()
    status = store.status
    if status == "healthy" and mirror.status not in ("healthy", "disabled"):
        status = "degraded"
    if status != "healthy":
        logger.warning(
            "trajectdb_health_check_failed",
            status=status,
            error_type=store.error_type,
            mirror_status=mirror.status,
            mirror_error_type=mirror.error_type,
        )
    mirror_fields = asdict(mirror)
    mirror_fields.pop("details")
    return {**asdict(store), "status": status, "pg_mirror": mirror_fields}


def _cached_probe() -> dict:
    with _probe_lock:
        now = time.monotonic()
        if not _result or now - _result["checked_at"] >= _RESULT_SECONDS:
            _result["health"] = _probe()
            _result["checked_at"] = time.monotonic()
        return _result["health"]


class TrajectDbHealthView(APIView):
    """Readiness of the trace store.

    200 when it is healthy or degraded, 503 when queries do not run. A caller
    authenticated with ``INTERNAL_API_SECRET`` also gets the single checks and
    the mirror's lag; anyone else gets the status only.
    """

    authentication_classes = [InternalServiceAuthentication]
    permission_classes = []

    @swagger_auto_schema(
        responses={
            200: TrajectDbHealthResponseSerializer,
            503: TrajectDbHealthErrorResponseSerializer,
        },
    )
    def get(self, request, *args, **kwargs):
        health = _cached_probe()
        internal = bool(getattr(request.user, "is_internal_service", False))
        if health["status"] != "unhealthy":
            return Response(health if internal else {"status": health["status"]})
        details = {
            key: health[key]
            for key in ("alive", "ready", "query_ok", "error_type", "pg_mirror")
        }
        return Response(
            build_error_envelope(
                "Service unavailable",
                status_code=503,
                code="service_unavailable",
                extra={
                    "health_status": "unhealthy",
                    **(details if internal else {}),
                },
            ),
            status=503,
        )
