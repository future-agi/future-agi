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
memory gives. A query inside the caller's own transaction is not retried:
its failure has already aborted that transaction, which the caller owns.

It works as a context manager and as a decorator, and entering it again
inside itself adds nothing.
"""

from __future__ import annotations

import contextvars
from contextlib import ExitStack, contextmanager

import structlog

logger = structlog.get_logger(__name__)

SHORT_OF_SHARED_MEMORY = "53100"
SERIAL_SQL = "SET LOCAL max_parallel_workers_per_gather = 0"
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


def _serial_retry(execute, sql, params, many, context):
    """The execute wrapper ``parallel_fallback`` installs: ``execute``, and
    when it fails for want of shared memory, once more with parallel workers
    off for one transaction."""
    connection = context["connection"]
    if _retrying.get():
        return execute(sql, params, many, context)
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
