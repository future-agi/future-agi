"""Topics reads when Postgres is short of shared memory.

A parallel query shares rows between its workers through dynamic shared
memory, which a Postgres container takes from /dev/shm: 64 MB unless its
compose file sets ``shm_size``. A large grouped read past that fails with
SQLSTATE 53100 ("could not resize shared memory segment"), although the same
query needs no shared memory at all when one process reads it.

``parallel_fallback()`` is the one helper every Topics read path runs under:
the API's views (``gate.topics_gated``), the readers ``analytics.prefetch``
starts, and the reads' own entry points (the Topics list, a topic page, All
projects, Split by, Explore, the change cards and the map). Inside it, a
query that fails with 53100 runs once more at the point it failed, in a
transaction that first sets ``SET LOCAL max_parallel_workers_per_gather =
0``. A read that catches errors to leave out an optional part therefore
still gets the part, and the numbers are the ones a read with enough shared
memory gives.

Inside the caller's own transaction (a view under ``transaction.atomic``,
the demo seed, a test) a failed query aborts that transaction, so each read
there runs under a savepoint of its own: a 53100 rolls back to the
savepoint only, and the read runs once more after it with parallel workers
off for that one statement, the caller's transaction still live. Any other
failure is left as it would be without the helper. The savepoint is the
helper's own bookkeeping, sent on the driver's connection, so it passes no
execute wrapper and is not counted among the read's queries.

It works as a context manager and as a decorator, and entering it again
inside itself adds nothing.
"""

from __future__ import annotations

import contextvars
import re
from contextlib import ExitStack, contextmanager

import structlog

logger = structlog.get_logger(__name__)

# ``roomy()``: a grouped read's own memory for its hashes and sorts.
WORK_MEM_SQL = "SELECT set_config('work_mem', %s, true)"
CURRENT_WORK_MEM_SQL = "SELECT current_setting('work_mem')"
_WORK_MEM = re.compile(r"[1-9][0-9]{0,6}(kB|MB|GB)")

SHORT_OF_SHARED_MEMORY = "53100"
SERIAL_SQL = "SET LOCAL max_parallel_workers_per_gather = 0"
WORKERS_SQL = "SELECT current_setting('max_parallel_workers_per_gather')"
RESTORE_WORKERS_SQL = "SELECT set_config('max_parallel_workers_per_gather', %s, true)"
SAVEPOINT = "topics_pg_memory"
# Only a query (SELECT, or WITH ... SELECT) runs in parallel.
READ_HEADS = ("SELECT", "WITH")
# How far down an exception's causes the SQLSTATE is looked for.
CAUSE_DEPTH = 5

# Set while the retry runs, so its own statements pass straight through.
_retrying: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "topics_pg_memory_retrying", default=False
)


def short_of_memory(exc: BaseException | None) -> bool:
    """Whether ``exc`` is the database running short of shared memory for a
    parallel query (SQLSTATE 53100, "could not resize shared memory
    segment"). Django wraps the driver's error, so its causes are read
    too."""
    for _ in range(CAUSE_DEPTH):
        if exc is None:
            return False
        code = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
        if code == SHORT_OF_SHARED_MEMORY:
            return True
        exc = exc.__cause__
    return False


def _postgres_aliases() -> list[str]:
    from django.conf import settings

    return [
        alias
        for alias, conf in settings.DATABASES.items()
        if "postgresql" in str(conf.get("ENGINE", ""))
    ]


def _retryable(exc: BaseException, connection) -> bool:
    """A shortage on a connection in autocommit: the failed statement left
    no transaction behind, so a new one can read the same rows."""
    return (
        short_of_memory(exc)
        and not connection.in_atomic_block
        and connection.get_autocommit()
    )


def _reads_rows(sql, many: bool) -> bool:
    """One query: the only statement Postgres runs in parallel."""
    if many:
        return False
    return str(sql).lstrip(" \t\r\n(")[:6].upper().startswith(READ_HEADS)


def _own(connection, sql: str, params=None):
    """One statement of the helper's own on ``connection``'s driver
    connection: it passes no execute wrapper and is not logged among the
    read's queries. Its errors come back as Django's. Returns its first row,
    if it has rows."""
    with connection.wrap_database_errors:
        with connection.connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone() if cursor.description else None


def _read_in_transaction(execute, sql, params, many, context):
    """``execute`` inside the caller's transaction: under a savepoint, so a
    shortage rolls back to it alone, and then once more with parallel
    workers off for this statement (their setting is put back after it).
    Anything else that fails is raised as it is."""
    connection = context["connection"]
    if not _reads_rows(sql, many):
        return execute(sql, params, many, context)
    try:
        _own(connection, f"SAVEPOINT {SAVEPOINT}")
    except Exception:  # noqa: BLE001
        # A transaction already aborted: the read fails as it would anyway.
        return execute(sql, params, many, context)
    try:
        result = execute(sql, params, many, context)
    except Exception as exc:
        if not short_of_memory(exc):
            raise
    else:
        _own(connection, f"RELEASE SAVEPOINT {SAVEPOINT}")
        return result
    logger.warning(
        "topics_read_retried_serially", alias=connection.alias, in_transaction=True
    )
    _own(connection, f"ROLLBACK TO SAVEPOINT {SAVEPOINT}")
    (workers,) = _own(connection, WORKERS_SQL)
    _own(connection, SERIAL_SQL)
    token = _retrying.set(True)
    try:
        result = execute(sql, params, many, context)
    finally:
        _retrying.reset(token)
    _own(connection, RESTORE_WORKERS_SQL, (workers,))
    _own(connection, f"RELEASE SAVEPOINT {SAVEPOINT}")
    return result


def _serial_retry(execute, sql, params, many, context):
    """The execute wrapper ``parallel_fallback`` installs: ``execute``, and
    when it fails for want of shared memory, once more with parallel workers
    off for one transaction (inside the caller's transaction, after its
    savepoint: ``_read_in_transaction``)."""
    connection = context["connection"]
    if _retrying.get():
        return execute(sql, params, many, context)
    if connection.in_atomic_block:
        return _read_in_transaction(execute, sql, params, many, context)
    try:
        return execute(sql, params, many, context)
    except Exception as exc:
        if not _retryable(exc, connection):
            raise
    logger.warning("topics_read_retried_serially", alias=connection.alias)
    from django.db import transaction

    token = _retrying.set(True)
    try:
        with transaction.atomic(using=connection.alias):
            with connection.cursor() as cursor:
                cursor.execute(SERIAL_SQL)
            return execute(sql, params, many, context)
    finally:
        _retrying.reset(token)


def read_work_mem() -> str:
    """``settings.TOPICS_READ_WORK_MEM`` ("256MB"), or "" when unset, off
    ("0") or not a Postgres memory size."""
    from django.conf import settings

    value = str(getattr(settings, "TOPICS_READ_WORK_MEM", "") or "").strip()
    return value if _WORK_MEM.fullmatch(value) else ""


@contextmanager
def roomy(alias: str = "default"):
    """The reads inside run with ``work_mem`` raised to
    ``settings.TOPICS_READ_WORK_MEM`` for one transaction, so a grouped
    read over a window's units hashes its join and its groups in memory
    instead of spilling them to temporary files. The setting is ``SET
    LOCAL`` (``set_config(..., true)``), which never outlives the
    transaction, so it is safe behind a transaction-pooling PgBouncer:
    outside the caller's transaction the reads run in one of their own;
    inside one, the caller's value is put back after them. Nothing changes
    when the setting is off or the database is not Postgres. Keep only
    leaf reads inside: a read at once (``analytics.prefetch``) inside a
    transaction reads its parts one after another."""
    from django.db import connections, transaction

    setting = read_work_mem()
    connection = connections[alias]
    if not setting or connection.vendor != "postgresql":
        yield
        return
    connection.ensure_connection()
    if connection.in_atomic_block:
        (before,) = _own(connection, CURRENT_WORK_MEM_SQL)
        _own(connection, WORK_MEM_SQL, (setting,))
        try:
            yield
        finally:
            try:
                _own(connection, WORK_MEM_SQL, (before,))
            except Exception:  # noqa: BLE001 - an aborted transaction ends it anyway
                logger.warning("topics_work_mem_not_restored", alias=alias)
        return
    with transaction.atomic(using=alias):
        _own(connection, WORK_MEM_SQL, (setting,))
        yield


@contextmanager
def parallel_fallback():
    """Reads inside retry a query once with parallel workers off when the
    database has no shared memory left for it (see the module's note). It
    covers this thread's connections; ``analytics.prefetch`` enters it in
    each reader it starts."""
    from django.db import connections

    with ExitStack() as stack:
        for alias in _postgres_aliases():
            connection = connections[alias]
            if _serial_retry not in connection.execute_wrappers:
                stack.enter_context(connection.execute_wrapper(_serial_retry))
        yield


# ``by_lookup()``: the joins that read a whole table to match a part of it.
SCAN_JOINS = ("enable_hashjoin", "enable_mergejoin")
SETTING_SQL = "SELECT current_setting(%s)"
SET_LOCAL_SQL = "SELECT set_config(%s, %s, true)"


@contextmanager
def by_lookup(alias: str = "default"):
    """The reads inside join by looking rows up (nested loops over indexes)
    and not by reading the joined table whole (SCAN_JOINS off), for one
    transaction: for a read whose rows are a known part of the table, which
    the planner takes for a larger one. The settings are ``SET LOCAL``
    (``set_config(..., true)``), which never outlive the transaction, so they
    are safe behind a transaction-pooling PgBouncer: outside the caller's
    transaction the reads run in one of their own; inside one, the caller's
    values are put back after them. Nothing changes on another database.
    Keep only leaf reads inside: a read at once (``analytics.prefetch``)
    inside a transaction reads its parts one after another."""
    from django.db import connections, transaction

    connection = connections[alias]
    if connection.vendor != "postgresql":
        yield
        return
    if not connection.in_atomic_block:
        with transaction.atomic(using=alias):
            for name in SCAN_JOINS:
                _own(connection, SET_LOCAL_SQL, (name, "off"))
            yield
        return
    before = {name: _own(connection, SETTING_SQL, (name,))[0] for name in SCAN_JOINS}
    for name in SCAN_JOINS:
        _own(connection, SET_LOCAL_SQL, (name, "off"))
    try:
        yield
    finally:
        try:
            for name, value in before.items():
                _own(connection, SET_LOCAL_SQL, (name, value))
        except Exception:  # noqa: BLE001 - an aborted transaction ends it anyway
            logger.warning("topics_scan_joins_not_restored", alias=alias)
