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
# The answer the gateway reads as "the app's migrations have not finished and
# it has made no key", and counts as a loaded key list
# (agentcc-gateway internal/auth/sync.go MigrationsPendingCode).
MIGRATIONS_PENDING_CODE = "migrations_pending"
INITIALIZING_MESSAGE = "The platform is still initializing; retry shortly."
MIGRATIONS_PENDING_MESSAGE = (
    "The database holds no gateway key yet: its migrations have not finished."
)


def _app_has_no_gateway_key() -> bool:
    """Whether the default database holds no gateway key.

    True with no key table yet, and with a key table that has no row (the
    bootstrap job is still migrating a new install: the gateway must stay
    ready until the job ends, or a `helm test` right after it fails). False
    when the database cannot say: only a known absence tells the gateway that
    no key exists.
    """
    from agentcc.models.api_key import AgentccAPIKey

    connection = connections[DEFAULT_DB_ALIAS]
    table = AgentccAPIKey._meta.db_table
    try:
        if table not in connection.introspection.table_names():
            return True
        with connection.cursor() as cursor:
            # Plain SQL: later migrations may not have added every column yet.
            cursor.execute(f"SELECT 1 FROM {connection.ops.quote_name(table)} LIMIT 1")
            return cursor.fetchone() is None
    except (DatabaseError, InterfaceError):
        return False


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
            # told when the database holds no key yet. A pending schema with a
            # key in it stays "initializing".
            if (
                request.method == "GET"
                and request.path_info == GATEWAY_KEY_SYNC_PATH
                and _app_has_no_gateway_key()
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
