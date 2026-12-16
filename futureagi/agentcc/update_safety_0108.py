"""Run the byte-pinned release remedy on a dedicated PostgreSQL session."""

import logging
import re
from contextlib import contextmanager, suppress
from hashlib import sha256
from threading import get_ident

import psycopg
from django.db import connections
from opentelemetry.instrumentation.utils import suppress_instrumentation

SQL_SHA256 = "b4177bf8f8dcfd6bfc1d8fb87ba6952ebd0a54fb66c3e51f28a95c730ebcbda9"
LOCK_TIMEOUT = "5s"
STATEMENT_TIMEOUT = "60s"
ADVISORY_LOCK_KEY = 0x0108_464B_4341_5343  # UPDATE-SAFETY-0108 FK CASCADE
OUTCOME_PREFIX = "UPDATE-SAFETY-0108 outcome="

_DIAGNOSTIC_PREFIX = "UPDATE-SAFETY-0108: "
_SQL_SHAPE = re.compile(
    rb"(?:--[^\n]*\n)*"
    rb"(BEGIN ISOLATION LEVEL READ COMMITTED;)\n"
    + rb"(SET LOCAL lock_timeout = '"
    + re.escape(LOCK_TIMEOUT.encode("ascii"))
    + rb"';)\n"
    rb"(DO \$\$\n(?:(?!\$\$).)+\n\$\$;)\n"
    rb"(COMMIT;)\n",
    re.DOTALL,
)
_NOTICE_PATTERNS = (
    (r"0108 not applied in .+; nothing to do", "not-applicable"),
    (r".+ on .+ already cascades; nothing to do", "already-cascades"),
    (r".+ on .+ now ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED", "applied"),
)
_RAISE_PATTERNS = (
    (
        r"agentcc_mcp_upstream_client or django_migrations is not on search_path \(",
        "tables-not-found",
    ),
    (r".+ and .+ are in different schemas;", "schema-mismatch"),
    (r"0108 recorded=", "applied-state-mismatch"),
    (r"expected one foreign key on ", "key-count"),
    (r"foreign key .+ has an unexpected shape \(", "key-shape"),
    (r"foreign key .+ has ON DELETE action ", "key-action"),
)


def _connect_default():
    db = connections["default"]
    # Use Django's normal connection parameters (including configured session
    # options), but bypass its wrapper and any pool: this session is ours alone.
    params = db.get_connection_params()
    params["autocommit"] = True
    return psycopg.connect(**params)


@contextmanager
def _quiet_driver():
    # Psycopg logs connection attempts (including hosts) at DEBUG and may log
    # callback exceptions. Filter this runner's thread, not other app sessions.
    logger = logging.getLogger("psycopg")
    runner_thread = get_ident()

    def unrelated(record):
        return record.thread != runner_thread

    logger.addFilter(unrelated)
    try:
        yield
    finally:
        logger.removeFilter(unrelated)


def _database_outcome(error):
    if isinstance(error, psycopg.Error):
        if error.sqlstate == "55P03":
            return "stopped-lock-timeout"
        if error.sqlstate == "57014":
            return "stopped-statement-timeout"
        if error.sqlstate == "P0001":
            message = error.diag.message_primary or ""
            if message.startswith(_DIAGNOSTIC_PREFIX):
                message = message.removeprefix(_DIAGNOSTIC_PREFIX)
                for pattern, reason in _RAISE_PATTERNS:
                    if re.match(pattern, message, re.DOTALL):
                        return f"stopped-{reason}"
    return "stopped-database-error"


def run_remedy(sql_bytes, *, connect=_connect_default):
    """Return one outcome word; ``connect`` opens a new owned psycopg session."""
    if sha256(sql_bytes).hexdigest() != SQL_SHA256:
        return "stopped-sql-changed"

    shape = _SQL_SHAPE.fullmatch(sql_bytes)
    if shape is None:
        return "stopped-sql-shape"
    begin, lock_timeout, block, commit = shape.groups()

    outcomes = []

    def handle_notice(diag):
        # psycopg diagnostics are only valid inside the callback. Keep words,
        # not the diagnostics or their interpolated constraint/schema names.
        message = diag.message_primary or ""
        if diag.severity_nonlocalized == "NOTICE" and message.startswith(
            _DIAGNOSTIC_PREFIX
        ):
            message = message.removeprefix(_DIAGNOSTIC_PREFIX)
            for pattern, outcome in _NOTICE_PATTERNS:
                if re.fullmatch(pattern, message, re.DOTALL):
                    outcomes.append(outcome)
                    break

    # Avoid tracing SQL, diagnostics or connection metadata, and keep SQL
    # commenters from modifying the pinned statement bytes before dispatch.
    with _quiet_driver(), suppress_instrumentation():
        try:
            native = connect()
        except Exception:  # noqa: BLE001 - fail closed: no connection means the key is left unchanged
            return "stopped-connection-failed"

        try:
            native.autocommit = (
                True  # Only the pinned BEGIN/COMMIT control the transaction.
            )
            native.execute(begin)
            native.execute(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'")
            native.execute(
                "SELECT pg_advisory_xact_lock(%s::bigint)", (ADVISORY_LOCK_KEY,)
            )
            native.execute(lock_timeout)
            native.add_notice_handler(handle_notice)
            try:
                native.execute(block, prepare=False)
            finally:
                native.remove_notice_handler(handle_notice)
            if len(outcomes) != 1:
                with suppress(Exception):
                    native.execute("ROLLBACK")
                return "stopped-no-outcome"
            try:
                native.execute(commit)
            except Exception:  # noqa: BLE001 - a lost commit acknowledgement leaves the key state unknown, reported as such
                # The server may have committed before its acknowledgement was
                # lost: the key's state is unknown, never "not changed".
                return "stopped-commit-unknown"
            return outcomes[0]
        except Exception as error:  # noqa: BLE001 - fail closed: roll back and report the database outcome by class
            with suppress(Exception):
                native.execute("ROLLBACK")
            return _database_outcome(error)
        finally:
            with suppress(Exception):
                native.close()
