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

from .compiler import MAX_COMPILED_BYTES, MAX_RESULT_BYTES, MAX_RESULT_ROWS

MAX_SECONDS = 30
ESTIMATE_SECONDS = 5
QUERY_SETTINGS = {
    "readonly": 2,
    "max_execution_time": MAX_SECONDS,
    "max_result_rows": MAX_RESULT_ROWS + 1,
    "max_result_bytes": MAX_RESULT_BYTES,
    "max_query_size": MAX_COMPILED_BYTES,
    "max_rows_to_read": 10_000_000,
}
ESTIMATE_SETTINGS = {**QUERY_SETTINGS, "max_execution_time": ESTIMATE_SECONDS}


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
    return {"url": config["TRAJECTDB_URL"], "database": config.get("TRAJECTDB_DATABASE", "default"), "role": "sql_workbench"}


def sql_connection_availability() -> tuple[bool, str | None]:
    try:
        connection_config()
        get_trajectdb_client("sql_workbench").healthz(timeout_seconds=2)
    except Exception:
        return False, "TrajectDB SQL Workbench service is unavailable."
    return True, None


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


def run(compiled_sql, query_id, cancelled, *, table_filters=None, project_id=None, dialect="sql", tier=1):
    """Execute one bounded request and normalize both TrajectDB wire shapes."""
    if project_id is None:
        raise QueryUnavailable("A project-scoped TrajectDB token is required.")
    started = time.monotonic()
    deadline = started + MAX_SECONDS
    client = get_trajectdb_client("sql_workbench")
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
        if tier == 2:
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


def estimate(compiled_sql, *, project_id, dialect="sql", tier=1, **_kwargs):
    if tier == 2:
        return {"tables": [], "layout": {}, "advisory_note": "Diagnostic ATQL has no scan estimate."}
    try:
        result = get_trajectdb_client("sql_workbench").query(f"EXPLAIN ESTIMATE {compiled_sql}", auth_token=_token(project_id), timeout_seconds=ESTIMATE_SECONDS, database=settings.TRAJECTDB.get("TRAJECTDB_DATABASE", "default"), dialect="standard", max_response_bytes=256_000)
    except Exception as exc:
        raise QueryUnavailable("Estimate unavailable. Run is not affected.") from exc
    return {"tables": [], "layout": {}, "estimated_rows": result.row_count, "estimated_segments": None, "advisory_note": "TrajectDB returned an advisory estimate."}


def derived_metrics_availability():
    if os.environ.get("SQL_WORKBENCH_DERIVED_METRICS_ENABLED", "false").lower() != "true":
        return False, "Derived metrics schema is not enabled."
    return True, ""
