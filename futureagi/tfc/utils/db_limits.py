"""Per-transaction PostgreSQL time limits that are safe behind PgBouncer.

PgBouncer runs in transaction mode, so a session ``SET`` would stay on a
server connection that the next client then gets. ``set_config(..., true)``
is ``SET LOCAL``: it ends with the transaction that set it. That is why
``local_limits`` refuses to run outside ``transaction.atomic``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from django.db import connections
from django.db.transaction import TransactionManagementError


@contextmanager
def local_limits(
    *, statement_ms: int, lock_ms: int, using: str = "default"
) -> Iterator[None]:
    """Bound every statement and every lock wait in the enclosing transaction.

    A statement that runs longer than ``statement_ms``, or waits longer than
    ``lock_ms`` for a lock, fails with ``OperationalError`` (a
    ``DatabaseError``) instead of holding its thread. 0 means no limit, as
    in PostgreSQL. On another database vendor this does nothing.
    """
    connection = connections[using]
    if not connection.in_atomic_block:
        raise TransactionManagementError(
            "local_limits needs an enclosing transaction.atomic block"
        )
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('statement_timeout', %s, true),"
                " set_config('lock_timeout', %s, true)",
                [str(max(0, int(statement_ms))), str(max(0, int(lock_ms)))],
            )
    yield
