from collections.abc import Callable

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, InterfaceError, connections
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.log import log_response

from tfc.schema_readiness import RECHECK_SECONDS, SchemaState, schema_readiness
from tfc.utils.api_errors import build_error_envelope

# The gateway's key sync. Its /readyz waits for the first answer here, and with
# bundled datastores the Helm chart runs the bootstrap job that migrates the
# database as a post-install hook, which `helm install --wait` starts only once
# the gateway is ready.
GATEWAY_KEY_SYNC_PATH = "/agentcc/api-keys/bulk/"
# The answer the gateway reads as "the database has no key table yet, so the
# app has made no key", and counts as a loaded key list
# (agentcc-gateway internal/auth/sync.go MigrationsPendingCode).
MIGRATIONS_PENDING_CODE = "migrations_pending"
INITIALIZING_MESSAGE = "The platform is still initializing; retry shortly."
MIGRATIONS_PENDING_MESSAGE = (
    "The database has no gateway key table yet: its migrations have not run."
)


def _gateway_key_table_missing() -> bool:
    """Whether the default database has no gateway key table.

    False when the database cannot say: only a table known to be missing tells
    the gateway that no key exists.
    """
    from agentcc.models.api_key import AgentccAPIKey

    try:
        tables = connections[DEFAULT_DB_ALIAS].introspection.table_names()
    except (DatabaseError, InterfaceError):
        return False
    return AgentccAPIKey._meta.db_table not in tables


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
            # The gateway's readiness waits for its key sync, so that sync is
            # told when the key table does not exist yet. A pending schema that
            # has the table may hold keys: it stays "initializing".
            if (
                request.method == "GET"
                and request.path_info == GATEWAY_KEY_SYNC_PATH
                and _gateway_key_table_missing()
            ):
                code, message = MIGRATIONS_PENDING_CODE, MIGRATIONS_PENDING_MESSAGE
            else:
                code, message = "initializing", INITIALIZING_MESSAGE
            response = JsonResponse(
                build_error_envelope(message, status_code=503, code=code),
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
