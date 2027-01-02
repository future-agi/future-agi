"""Transaction-local application reads with an optional statement budget.

Admission/request checks are cooperative boundaries, not query timers. Keep
them separate from the setting lifetime, including across nested read scopes.
"""

from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from django.db import DatabaseError

# Per-connection active scope state for release_after_statement propagation
# across nested application_postgres_reads scopes. Stored in ContextVars keyed
# by id(connection) so state stays isolated per thread/async task without
# requiring weakrefs or mutating connection objects.
_RELEASE_SCOPE_DEPTH: ContextVar[dict[int, int] | None] = ContextVar(
    "postgres_read_policy_release_scope_depth", default=None
)
_RELEASE_READ_ONLY_DEPTH: ContextVar[dict[int, int] | None] = ContextVar(
    "postgres_read_policy_release_read_only_depth", default=None
)
_RELEASE_REPEATABLE_DEPTH: ContextVar[dict[int, int] | None] = ContextVar(
    "postgres_read_policy_release_repeatable_depth", default=None
)
_IN_RELEASE_STATEMENT_TX: ContextVar[dict[int, bool] | None] = ContextVar(
    "postgres_read_policy_in_release_statement_tx", default=None
)


def _get_conn_count(var: ContextVar[dict[int, int] | None], conn_id: int) -> int:
    current = var.get()
    return current.get(conn_id, 0) if current else 0


def _get_conn_flag(var: ContextVar[dict[int, bool] | None], conn_id: int) -> bool:
    current = var.get()
    return bool(current.get(conn_id, False)) if current else False


def _inc_conn_count(var: ContextVar[dict[int, int] | None], conn_id: int):
    updated = dict(var.get() or {})
    updated[conn_id] = updated.get(conn_id, 0) + 1
    return var.set(updated)


def _set_conn_flag(var: ContextVar[dict[int, bool] | None], conn_id: int, value: bool):
    updated = dict(var.get() or {})
    if value:
        updated[conn_id] = True
    else:
        updated.pop(conn_id, None)
    return var.set(updated)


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
    ClickHouse or external I/O. Nested non-repeatable-read scopes inside an
    active ``release_after_statement`` scope inherit per-statement release so
    inner helpers never pin an outer transaction open.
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

    def _apply_characteristics(cursor, *, extra_read_only: bool = False) -> None:
        effective_read_only = read_only or extra_read_only
        if effective_read_only or repeatable_read:
            characteristics = []
            if repeatable_read:
                characteristics.append("ISOLATION LEVEL REPEATABLE READ")
            if effective_read_only:
                characteristics.append("READ ONLY")
            control(cursor, "SET TRANSACTION " + ", ".join(characteristics))

    check()
    if connection.vendor != "postgresql":
        yield
        return

    conn_id = id(connection)
    enclosing_release = _get_conn_count(_RELEASE_SCOPE_DEPTH, conn_id) > 0
    release_candidate = (
        release_after_statement
        and not repeatable_read
        and not connection.in_atomic_block
    )
    opened = False
    opening = False
    previous_timeout: str | None = None
    with ExitStack() as transactions:
        if release_candidate:
            release_token = _inc_conn_count(_RELEASE_SCOPE_DEPTH, conn_id)
            transactions.callback(_RELEASE_SCOPE_DEPTH.reset, release_token)
        if (
            (release_candidate or enclosing_release)
            and read_only
            and not repeatable_read
        ):
            ro_token = _inc_conn_count(_RELEASE_READ_ONLY_DEPTH, conn_id)
            transactions.callback(_RELEASE_READ_ONLY_DEPTH.reset, ro_token)
        if enclosing_release and repeatable_read:
            rr_token = _inc_conn_count(_RELEASE_REPEATABLE_DEPTH, conn_id)
            transactions.callback(_RELEASE_REPEATABLE_DEPTH.reset, rr_token)

        def execute_read(execute, sql, params, many, context):
            nonlocal opened, opening, previous_timeout
            if opening or sql.lstrip().upper().startswith(
                ("SAVEPOINT ", "RELEASE SAVEPOINT ", "ROLLBACK TO SAVEPOINT ")
            ):
                # A SAVEPOINT emitted by an enclosing lazy scope must not
                # initialize an inner scope before the enclosing one is ready.
                return execute(sql, params, many, context)
            check()

            # An inner repeatable_read scope inside an outer release scope owns
            # its own snapshot transaction; let it open and close it without
            # pinning the outer release scope open after it exits.
            if (
                release_after_statement
                and not opened
                and not repeatable_read
                and _get_conn_count(_RELEASE_REPEATABLE_DEPTH, conn_id) > 0
            ):
                return execute(sql, params, many, context)

            # Already inside an enclosing per-statement release transaction:
            # inherit its commit boundary (no dangling savepoint in this inner
            # scope's ExitStack) and apply this inner scope's statement budget.
            if (
                not opened
                and not repeatable_read
                and _get_conn_flag(_IN_RELEASE_STATEMENT_TX, conn_id)
            ):
                _apply_timeout(context["cursor"].cursor)
                return execute(sql, params, many, context)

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
                    with atomic():
                        opening = False
                        check()
                        raw_cursor = context["cursor"].cursor
                        extra_ro = (
                            _get_conn_count(_RELEASE_READ_ONLY_DEPTH, conn_id) > 0
                        )
                        _apply_characteristics(raw_cursor, extra_read_only=extra_ro)
                        _apply_timeout(raw_cursor)
                        tx_token = _set_conn_flag(
                            _IN_RELEASE_STATEMENT_TX, conn_id, True
                        )
                        try:
                            # Nothing may run on this cursor after the statement:
                            # the caller still has to fetch its rows. The setting
                            # is transaction-local, so the commit restores it.
                            return execute(sql, params, many, context)
                        finally:
                            _IN_RELEASE_STATEMENT_TX.reset(tx_token)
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
