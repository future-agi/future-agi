from collections.abc import Callable

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.log import log_response

from tfc.schema_readiness import RECHECK_SECONDS, SchemaState, schema_readiness
from tfc.utils.api_errors import build_error_envelope

GATEWAY_API_KEYS_BULK_PATH = "/agentcc/api-keys/bulk/"
MIGRATIONS_PENDING_CODE = "migrations_pending"


def _is_gateway_admin_token(request: HttpRequest) -> bool:
    """Verify the gateway admin token without touching the database."""
    from agentcc.permissions import IsAdminToken

    return bool(IsAdminToken().has_permission(request, None))


class SchemaReadinessMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Process probes must not wait for post-install hooks: Helm --wait would
        # otherwise wait for the API before starting the job that migrates it.
        # CORS preflights are answered by CorsMiddleware before this runs.
        if (
            settings.STARTUP_SCHEMA_GUARD_ENABLED
            and request.path_info != "/health/"
            and schema_readiness.check() is SchemaState.PENDING
        ):
            # On a brand-new unmigrated database (no django_migrations table yet,
            # so zero gateway keys exist), return `migrations_pending` to the
            # authenticated gateway key sync so bundled-datastore `helm install
            # --wait` can reach its post-install bootstrap job while keeping
            # upgrades on migrated databases and unauthenticated callers closed.
            if (
                request.method == "GET"
                and request.path_info == GATEWAY_API_KEYS_BULK_PATH
                and schema_readiness.has_no_migrations_table()
                and _is_gateway_admin_token(request)
            ):
                code = MIGRATIONS_PENDING_CODE
            else:
                code = "initializing"
            response = JsonResponse(
                build_error_envelope(
                    "The platform is still initializing; retry shortly.",
                    status_code=503,
                    code=code,
                ),
                status=503,
                headers={"Retry-After": str(RECHECK_SECONDS)},
            )
            # An expected, retryable 503: Django would otherwise log each one
            # at ERROR. The checker logs the pending state instead.
            log_response(
                "Service Unavailable (%s): %s",
                code,
                request.path,
                response=response,
                request=request,
                level="debug",
            )
            return response
        # UNAVAILABLE is not evidence of pending migrations. Preserve diagnostic
        # routes such as setup-checks rather than hiding database outages.
        return self.get_response(request)
