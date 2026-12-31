"""Bounded SQL Workbench execution over TrajectDB HTTP."""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from django.conf import settings

from tfc.utils.trajectdb_auth import mint_project_token
from tracer.services.trajectdb import (
    TrajectDbCancelledError,
    TrajectDbError,
    TrajectDbTimeoutError,
    get_trajectdb_client,
)

from .atql_compiler import privileged_command, verify_sole_owner
from .compiler import MAX_COMPILED_BYTES, MAX_RESULT_BYTES, MAX_RESULT_ROWS, UnsafeQuery
from .errors import user_message
from .privacy import link_words, safe_label, safe_payload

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


class ResultTooLarge(QueryUnavailable):
    def __init__(self):
        super().__init__("Result exceeds 8 MB. Aggregate, select fewer columns or add a tighter LIMIT.")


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


EPOCH = datetime(1970, 1, 1)
_CLOCK = re.compile(r"(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z?\Z")


def _iso(seconds_text, fraction):
    """``2026-12-30T01:00:05.250Z``: a fraction of 0, 3, 6 or 9 digits."""
    fraction = fraction.ljust(9, "0")
    while fraction.endswith("000"):
        fraction = fraction[:-3]
    return f"{seconds_text}{'.' if fraction else ''}{fraction}Z"


def iso_time(value):
    """A time of the server as ISO text in UTC.

    It sends integers of nanoseconds, as numbers or as digits, and for the
    columns of its custom tables a clock text without a zone. What is neither
    stays as it is.
    """
    if isinstance(value, float) and math.isfinite(value):
        value = round(value)
    if isinstance(value, str):
        if match := _CLOCK.match(value):
            return _iso(f"{match[1]}T{match[2]}", match[3] or "")
        if not re.fullmatch(r"-?\d{1,19}", value):
            return value
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        return value
    seconds, nanoseconds = divmod(value, 1_000_000_000)
    try:
        when = EPOCH + timedelta(seconds=seconds)
    except OverflowError:
        return value
    return _iso(when.isoformat(), f"{nanoseconds:09d}")


def _inner_types(kind):
    """``Array(T)`` as its name and the types in it."""
    name, bracket, rest = kind.partition("(")
    if not bracket or not rest.endswith(")"):
        return kind, []
    parts, depth, start = [], 0, 0
    rest = rest[:-1]
    for index, char in enumerate(rest):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth == 0:
            parts.append(rest[start:index].strip())
            start = index + 1
    return name, [*parts, rest[start:].strip()]


def _with_times(value, kind):
    """``value`` with ISO text wherever its type has a time."""
    name, inner = _inner_types(kind)
    if name.startswith("DateTime"):
        return iso_time(value)
    if name in {"Date", "Date32"}:
        text = iso_time(value)
        return text if text == value else str(text)[:10]
    if name in {"Nullable", "LowCardinality"} and inner:
        return _with_times(value, inner[0])
    if name == "Array" and inner and isinstance(value, list | tuple):
        return [_with_times(item, inner[0]) for item in value]
    if name == "Tuple" and isinstance(value, list | tuple) and len(inner) == len(value):
        return [_with_times(item, one) for item, one in zip(value, inner, strict=True)]
    return value


def _mark_times(columns, outputs):
    """Give the columns that the compiler knows to be times the type of one.

    TrajectDB types ``now()`` and ``min(start_time) OVER ()`` as Int64. An
    integer that only looks like a time, as ``toInt64(start_time)``, stays one.
    """
    names = [column["name"].lower() for column in columns]
    if len(names) == len(outputs) and all(
        not name or name.lower() == given
        for (name, _), given in zip(outputs, names, strict=True)
    ):
        types = [kind for _, kind in outputs]
    else:
        # A star gives the columns in the order of the source. Of two with one
        # name and different types nothing is said.
        known: dict[str, set[str | None]] = {}
        for name, kind in outputs:
            known.setdefault(name.lower(), set()).add(kind)
        types = [min(known[name]) if len(known.get(name, ())) == 1 else None for name in names]
    return [
        {**column, "type": kind} if kind else column
        for column, kind in zip(columns, types, strict=True)
    ]


def _without_recordings(result, command):
    """The rows, text and detail of a diagnostic, which TrajectDB makes from the
    stored spans, provider call logs included."""
    words = link_words([result.detail, result.rows]) if command == "CLUSTER" else frozenset()
    label = "root_cause_label"
    at = result.columns.index(label) if label in result.columns else -1

    def labelled(value):
        if isinstance(value, list):
            return [labelled(item) for item in value]
        if isinstance(value, dict) and "label" in value:
            return {**value, "label": safe_label(value["label"], words)}
        return value

    rows = [
        [safe_label(cell, words) if index == at else cell for index, cell in enumerate(safe_payload(row))]
        for row in result.rows
    ]
    detail = safe_payload(result.detail)
    # Line by line: what is left out of one line is not left out of the others.
    text = result.text
    if text is not None:
        text = "\n".join(map(safe_payload, str(text).split("\n")))
    return rows, text, labelled(detail) if words else detail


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
        found, text, detail = result.rows, result.text, result.detail
        if tier == 2:
            found, text, detail = _without_recordings(result, compiled_sql.partition(" ")[0])
        columns = _mark_times(_columns(result), getattr(compiled_sql, "outputs", ()))
        for name, label in getattr(compiled_sql, "labels", {}).items():
            columns = [{**column, "name": re.sub(rf"\b{name}\b", lambda _, label=label: label, column["name"], flags=re.I)} for column in columns]
        types = [column["type"] for column in columns]
        rows = [
            [cell(_with_times(value, kind)) for value, kind in zip(row, types, strict=True)]
            for row in found[: MAX_RESULT_ROWS + 1]
        ]
        truncated = len(rows) > MAX_RESULT_ROWS
        rows = rows[:MAX_RESULT_ROWS]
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
                        "text": text,
                        "detail": detail,
                    },
                    ensure_ascii=False,
                    default=str,
                ).encode()
            ),
            "elapsed_ms": round(result.elapsed_ms or (time.monotonic() - started) * 1000),
            "dialect": dialect,
        }
        if text is not None:
            payload["text"] = str(text)
        if detail is not None:
            payload["detail"] = detail
        if payload["result_bytes"] > MAX_RESULT_BYTES:
            raise ResultTooLarge()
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
        # The client's own deadline has neither a class nor a code, and may come
        # just before the watchdog's.
        if isinstance(exc, TrajectDbTimeoutError) or exc.error_class == "timeout" or exc.code == 159:
            raise QueryTimedOut() from exc
        if exc.error_class == "payload_too_large":
            raise ResultTooLarge() from exc
        raise QueryUnavailable(user_message(exc)) from exc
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
