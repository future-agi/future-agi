"""Bounded SQL Workbench execution over TrajectDB HTTP."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from django.conf import settings

from tfc.utils.trajectdb_auth import mint_project_token
from tracer.services.trajectdb import (
    TrajectDbCancelledError,
    TrajectDbError,
    get_trajectdb_client,
)

from .atql_compiler import privileged_command, verify_sole_owner
from .compiler import MAX_COMPILED_BYTES, MAX_RESULT_BYTES, MAX_RESULT_ROWS, UnsafeQuery

MAX_SECONDS = 30
ESTIMATE_SECONDS = 5
# The limits of a run. TrajectDB 1.14.2 refuses SETTINGS and has no option for
# them, so none is sent: ``run`` keeps the time and the bytes, the compiler the
# rows and the size of the text, and ``check_scan_bound`` the rows to read.
QUERY_SETTINGS = {
    "readonly": 2,
    "max_execution_time": MAX_SECONDS,
    "max_result_rows": MAX_RESULT_ROWS + 1,
    "max_result_bytes": MAX_RESULT_BYTES,
    "max_query_size": MAX_COMPILED_BYTES,
    "max_rows_to_read": 10_000_000,
}
ESTIMATE_SETTINGS = {**QUERY_SETTINGS, "max_execution_time": ESTIMATE_SECONDS}
# Names no project: a token for it sees no rows.
_NO_PROJECT = "00000000-0000-0000-0000-000000000000"
SECRET_MISSING = "SQL Workbench needs TRAJECTDB_OIDC_HS256_SECRET, of at least 32 bytes, on this installation."
TOKEN_REFUSED = "TrajectDB refuses SQL Workbench's project token. It must run with the same TRAJECTDB_OIDC_HS256_SECRET."


class QueryUnavailable(Exception):
    pass


class QueryCancelled(Exception):
    pass


class QueryTimedOut(QueryUnavailable):
    def __init__(self):
        super().__init__("Query exceeded the 30-second execution limit. Narrow the window or simplify the query.")


class QueryDeadlineExpired(QueryUnavailable):
    def __init__(self):
        super().__init__("Query deadline expired. Run the query again.")


class QueryControlLost(QueryUnavailable):
    def __init__(self):
        super().__init__("Query stopped because its control connection was unavailable. Retry later.")


class QueryBusy(QueryUnavailable):
    def __init__(self):
        super().__init__("SQL service is busy. Try again shortly.")


def _secret() -> str:
    secret = settings.TRAJECTDB.get("TRAJECTDB_OIDC_HS256_SECRET", "")
    if not secret:
        raise QueryUnavailable("TrajectDB OIDC token signing is not configured.")
    return secret


def _token(project_id) -> str:
    try:
        return mint_project_token(project_id, secret=_secret())
    except (TypeError, ValueError) as exc:
        raise QueryUnavailable("TrajectDB project authorization is not configured.") from exc


def project_token(project_id) -> str:
    """Mint the request-scoped token used by compiler preflight and execution."""
    return _token(project_id)


def connection_config():
    config = settings.TRAJECTDB
    if not config.get("TRAJECTDB_URL"):
        raise QueryUnavailable("Configure the TrajectDB URL first.")
    try:
        # Without a project token nothing limits a query to its project.
        mint_project_token(_NO_PROJECT, secret=config.get("TRAJECTDB_OIDC_HS256_SECRET") or "")
    except ValueError as exc:
        raise QueryUnavailable(SECRET_MISSING) from exc
    return {"url": config["TRAJECTDB_URL"], "database": config.get("TRAJECTDB_DATABASE", "default"), "role": "sql_workbench"}


def sql_connection_availability() -> tuple[bool, str | None]:
    """Whether a run would work: configured, reachable, and the token accepted."""
    try:
        connection_config()
    except QueryUnavailable as exc:
        return False, str(exc)
    try:
        get_trajectdb_client("sql_workbench").query("SELECT 1", auth_token=_token(_NO_PROJECT), timeout_seconds=2, dialect="standard")
    except TrajectDbError as exc:
        if exc.status in {401, 403}:
            return False, TOKEN_REFUSED
        return False, "TrajectDB SQL Workbench service is unavailable."
    except Exception:
        return False, "TrajectDB SQL Workbench service is unavailable."
    return True, None


def scan_rows(compiled_sql, scope, *, tier=1, timeout_seconds=ESTIMATE_SECONDS) -> int | None:
    """How many spans a compiled statement reads: those of the window, once for
    each time it names them. None for one that reads no window of spans."""
    if tier == 2:
        reads = int(compiled_sql.startswith("CLUSTER "))
    else:
        reads = compiled_sql.count(f"FROM {scope.database}.spans ")
    if not reads:
        return None
    result = get_trajectdb_client("sql_workbench").query(
        "SELECT count() FROM spans WHERE project_id = {project:String} "
        "AND start_ns >= {start:Int64} AND start_ns < {end:Int64}",
        {
            "project": str(scope.project_id),
            "start": int(scope.start.timestamp() * 1_000_000_000),
            "end": int(scope.end.timestamp() * 1_000_000_000),
        },
        auth_token=_token(scope.project_id),
        timeout_seconds=timeout_seconds,
        database=scope.database,
        dialect="standard",
    )
    return reads * int(result.rows[0][0])


def check_scan_bound(compiled_sql, scope, *, tier=1) -> None:
    """Refuse a run over the read limit before it starts. A count that fails
    refuses nothing: the run has its own time limit, and reports the failure."""
    try:
        rows = scan_rows(compiled_sql, scope, tier=tier)
    except (TrajectDbError, QueryUnavailable):
        return
    bound = QUERY_SETTINGS["max_rows_to_read"]
    if rows is not None and rows > bound:
        raise QueryUnavailable(f"This query would read more than {bound:,} spans. Choose a shorter time range, or name spans fewer times.")


def verify_profile(*_args, **_kwargs):
    try:
        client = get_trajectdb_client("sql_workbench")
        client.readyz(timeout_seconds=2)
        # A read-only canary proves the listener is accepting the same role
        # used by execution without sending any user query or mutation.
        client.select_one(timeout_seconds=2)
    except Exception as exc:
        raise QueryUnavailable("TrajectDB SQL Workbench service is unavailable.") from exc


def cell(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value if abs(value) <= 2**53 - 1 else str(value)
    if value is None or isinstance(value, str | bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime | date | UUID):
        return str(value) if isinstance(value, UUID) else value.isoformat()
    return json.dumps(value, default=str, ensure_ascii=False)


def _columns(result):
    # ``/api/v1/query`` intentionally omits types.  Keep every returned name
    # and use the stable wire fallback so empty and diagnostic results retain
    # the same frontend contract as JSONCompact SQL results.
    return [
        {"name": name, "type": result.column_types[index] if index < len(result.column_types) and result.column_types[index] else "String"}
        for index, name in enumerate(result.columns)
    ]


def _run_privileged(command, project_id, *, client, **options):
    """Run ``SHOW TREE`` or ``ANALYZE VOICE`` with the service's own key.

    TrajectDB 1.14.2 refuses both under a project token, and to every key
    without the admin role. Under that role nothing filters by project, so the
    statement runs only while every span it can show is the project's. That is
    checked before, and again after: a span another project stored in between
    would be in the result. The client marks each request read-only, which the
    server enforces for the admin role as well.
    """
    verify_sole_owner(client, command, project_id)
    result = client.atql(command.statement, **options)
    owned = verify_sole_owner(client, command, project_id)
    if command.command == "SHOW TREE":
        shown = dict(zip(result.columns, result.rows[0], strict=False)).get("spans") if result.rows else None
        if shown != owned:
            raise UnsafeQuery("Trace not found")
    return result


def run(compiled_sql, query_id, cancelled, *, table_filters=None, project_id=None, dialect="sql", tier=1):
    """Execute one bounded request and normalize both TrajectDB wire shapes."""
    if project_id is None:
        raise QueryUnavailable("A project-scoped TrajectDB token is required.")
    started = time.monotonic()
    deadline = started + MAX_SECONDS
    # Only the two commands a tenant token cannot run leave the token's client.
    privileged = privileged_command(compiled_sql) if tier == 2 else None
    client = get_trajectdb_client("admin" if privileged else "sql_workbench")
    token = _token(project_id)
    stopped = threading.Event()
    abort_reason: list[BaseException] = []

    def check_control():
        if abort_reason:
            raise abort_reason[0]
        try:
            if cancelled():
                raise QueryCancelled()
        except (QueryDeadlineExpired, QueryCancelled):
            raise
        except Exception as exc:
            raise QueryControlLost() from exc
        if time.monotonic() >= deadline:
            raise QueryTimedOut()

    def monitor():
        while not stopped.wait(0.5):
            try:
                check_control()
            except (QueryCancelled, QueryUnavailable) as exc:
                abort_reason.append(exc)
                try:
                    client.kill_query(str(query_id))
                except Exception:
                    pass
                return

    thread = threading.Thread(target=monitor, daemon=True)
    try:
        check_control()
        thread.start()
        if privileged:
            result = _run_privileged(privileged, project_id, client=client, query_id=str(query_id), timeout_seconds=max(0.1, deadline - time.monotonic()), max_response_bytes=MAX_RESULT_BYTES)
        elif tier == 2:
            result = client.atql(compiled_sql, auth_token=token, query_id=str(query_id), timeout_seconds=max(0.1, deadline - time.monotonic()), max_response_bytes=MAX_RESULT_BYTES)
        else:
            result = client.query(compiled_sql, auth_token=token, query_id=str(query_id), timeout_seconds=max(0.1, deadline - time.monotonic()), database=settings.TRAJECTDB.get("TRAJECTDB_DATABASE", "default"), dialect="standard", max_response_bytes=MAX_RESULT_BYTES)
        check_control()
        rows = [[cell(value) for value in row] for row in result.rows[: MAX_RESULT_ROWS + 1]]
        truncated = len(rows) > MAX_RESULT_ROWS
        rows = rows[:MAX_RESULT_ROWS]
        columns = _columns(result)
        payload = {
            "columns": columns,
            "rows": rows,
            "truncated": truncated,
            "row_count": len(rows),
            "result_bytes": len(
                json.dumps(
                    {
                        "columns": columns,
                        "rows": rows,
                        "text": result.text,
                        "detail": result.detail,
                    },
                    ensure_ascii=False,
                    default=str,
                ).encode()
            ),
            "elapsed_ms": round(result.elapsed_ms or (time.monotonic() - started) * 1000),
            "dialect": dialect,
        }
        if result.text is not None:
            payload["text"] = str(result.text)
        if result.detail is not None:
            payload["detail"] = result.detail
        if payload["result_bytes"] > MAX_RESULT_BYTES:
            raise QueryUnavailable("Result exceeds 8 MB. Aggregate or narrow the query.")
        return payload
    except (QueryCancelled, QueryUnavailable):
        raise
    except TrajectDbError as exc:
        if isinstance(exc, TrajectDbCancelledError) or exc.error_class == "cancelled" or exc.code in {394, 499}:
            # The native cancellation response races the watchdog's control
            # exception. Preserve the worker cancellation state when the
            # watchdog already observed it, and classify an unsolicited server
            # cancellation the same way.
            if abort_reason:
                raise abort_reason[0] from exc
            raise QueryCancelled() from exc
        if exc.error_class == "timeout" or exc.code == 159:
            raise QueryTimedOut() from exc
        if exc.error_class in {"resource_exhausted", "limit_reached"} or exc.code == 241:
            raise QueryUnavailable("Query exceeded memory or result limits. Add aggregations or a tighter LIMIT.") from exc
        raise QueryUnavailable("TrajectDB refused the query.") from exc
    finally:
        stopped.set()
        if thread.is_alive():
            thread.join(timeout=2)


def estimate(compiled_sql, *, scope, tier=1, **_kwargs):
    """The rows a run would read, as ``check_scan_bound`` counts them. For a
    tenant's statement ``EXPLAIN ESTIMATE`` gives the rows it returns."""
    try:
        rows = scan_rows(compiled_sql, scope, tier=tier)
    except Exception as exc:
        raise QueryUnavailable("Estimate unavailable. Run is not affected.") from exc
    note = "This query reads no spans." if rows is None else f"Reads about {rows:,} spans."
    return {"tables": [], "layout": {}, "estimated_rows": rows, "advisory_note": note}


def derived_metrics_availability():
    if os.environ.get("SQL_WORKBENCH_DERIVED_METRICS_ENABLED", "false").lower() != "true":
        return False, "Derived metrics schema is not enabled."
    return True, ""
