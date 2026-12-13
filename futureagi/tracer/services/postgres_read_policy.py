"""Transaction-local application reads with an optional statement budget.

Admission/request checks are cooperative boundaries, not query timers. Keep
them separate from the setting lifetime, including across nested read scopes.
"""

from collections.abc import Callable
from contextlib import ExitStack, contextmanager

from django.db import DatabaseError


class ApplicationPostgresReadError(DatabaseError):
    """A PostgreSQL read/control failed; this does not imply a timeout."""


@contextmanager
def application_postgres_reads(
    *,
    connection,
    atomic,
    check_request: Callable[[], object] | None = None,
    statement_timeout_ms: Callable[[], int] | None = None,
    read_only: bool = False,
    repeatable_read: bool = False,
    release_after_statement: bool = False,
):
    """Lazily install the read policy, restoring an enclosing transaction.

    Only the first actual statement opens a transaction/savepoint. Mock-only
    readers stay connection-lazy. On success restore the previous setting before
    release; on failure rollback restores SET LOCAL, including inside an outer
    transaction. No background thread or session-global SET is used.
    Reads are uncapped by default. A caller supplying statement_timeout_ms must
    return a positive remaining budget, recalculated before each statement.
    When ``release_after_statement`` is True and the caller is not already
    inside an outer transaction (nor requesting a repeatable-read snapshot),
    each statement commits its own short transaction immediately upon
    completion so no PostgreSQL transaction is held open across subsequent
    ClickHouse or external I/O.
    """

    def check():
        if check_request is not None:
            check_request()

    def control(cursor, sql, params=None):
        try:
            cursor.execute(sql, params)
        except Exception as exc:
            # Driver cursors intentionally bypass Django's wrapper stack, so
            # their errors need an explicit, non-timeout database boundary.
            raise ApplicationPostgresReadError(
                "PostgreSQL application read control unavailable"
            ) from exc

    def _read_prior_timeout(cursor) -> str:
        control(cursor, "SELECT current_setting('statement_timeout')")
        try:
            prior = cursor.fetchone()[0]
        except Exception as exc:
            raise ApplicationPostgresReadError(
                "PostgreSQL prior statement setting unavailable"
            ) from exc
        if not isinstance(prior, str):
            raise ApplicationPostgresReadError(
                "PostgreSQL prior statement setting unavailable"
            )
        return prior

    def _apply_timeout(cursor) -> None:
        timeout = 0 if statement_timeout_ms is None else statement_timeout_ms()
        if statement_timeout_ms is not None and (
            type(timeout) is not int or timeout <= 0
        ):
            raise ValueError("PostgreSQL statement budget must be positive")
        control(
            cursor,
            "SELECT set_config('statement_timeout', %s, true)",
            (str(timeout),),
        )
        check()

    def _restore_timeout(cursor, previous_timeout: str) -> None:
        control(
            cursor,
            "SELECT set_config('statement_timeout', %s, true)",
            (previous_timeout,),
        )

    def _apply_characteristics(cursor) -> None:
        if read_only or repeatable_read:
            characteristics = []
            if repeatable_read:
                characteristics.append("ISOLATION LEVEL REPEATABLE READ")
            if read_only:
                characteristics.append("READ ONLY")
            control(cursor, "SET TRANSACTION " + ", ".join(characteristics))

    check()
    if connection.vendor != "postgresql":
        yield
        return

    opened = False
    opening = False
    previous_timeout: str | None = None
    with ExitStack() as transactions:

        def execute_read(execute, sql, params, many, context):
            nonlocal opened, opening, previous_timeout
            if opening or sql.lstrip().upper().startswith(
                ("SAVEPOINT ", "RELEASE SAVEPOINT ", "ROLLBACK TO SAVEPOINT ")
            ):
                # A SAVEPOINT emitted by an enclosing lazy scope must not
                # initialize an inner scope before the enclosing one is ready.
                return execute(sql, params, many, context)
            check()

            # When release_after_statement is requested outside an outer
            # transaction (and without a multi-statement snapshot), wrap each
            # statement in its own short transaction so connections are never
            # held idle-in-transaction while waiting on ClickHouse or network I/O.
            if (
                release_after_statement
                and not opened
                and not repeatable_read
                and not connection.in_atomic_block
            ):
                opening = True
                try:
                    # This is the outermost transaction, so its commit ends the
                    # transaction-local setting. Nothing runs on the cursor after
                    # the statement: Django still has to fetch its rows.
                    with atomic():
                        opening = False
                        check()
                        raw_cursor = context["cursor"].cursor
                        _apply_characteristics(raw_cursor)
                        _apply_timeout(raw_cursor)
                        return execute(sql, params, many, context)
                finally:
                    opening = False

            configure_timeout = not opened or statement_timeout_ms is not None
            if not opened:
                was_atomic = connection.in_atomic_block
                opening = True
                try:
                    transactions.enter_context(atomic())
                finally:
                    opening = False
                opened = True
                check()
                cursor = context["cursor"].cursor
                if not was_atomic:
                    _apply_characteristics(cursor)
                previous_timeout = _read_prior_timeout(cursor)
            if configure_timeout:
                _apply_timeout(context["cursor"].cursor)
            return execute(sql, params, many, context)

        # Remove this wrapper before restoration and RELEASE SAVEPOINT. Other
        # enclosing scopes remain active and retain their own setting lifetime.
        with connection.execute_wrapper(execute_read):
            yield
        if opened and previous_timeout is not None:
            with connection.cursor() as cursor:
                _restore_timeout(cursor.cursor, previous_timeout)
