"""List reads outside a transaction return the rows of the statement they ran.

The trace, span and voice lists read through ``bounded_list_postgres_reads`` and
the session list through ``_bounded_session_list_postgres_reads``. Outside an
atomic block each statement runs in its own short transaction, and the rows
Django fetches afterwards are the statement's own.
"""

import pytest
from django.db import connection

from tracer.services.clickhouse import list_request_deadline as list_deadline
from tracer.views import trace_session as trace_session_view

pytestmark = pytest.mark.django_db(transaction=True)


class _Deadline:
    def remaining_ms(self, floor_ms=1):
        return 8_000


def _statement_timeout():
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_setting('statement_timeout')")
        return cursor.fetchone()[0]


def _set_statement_timeout(value):
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, false)", [value])


@pytest.mark.parametrize(
    "scope",
    [
        list_deadline.bounded_list_postgres_reads,
        trace_session_view._bounded_session_list_postgres_reads,
    ],
    ids=["trace-span-voice-lists", "session-list"],
)
def test_a_list_read_outside_atomic_returns_its_own_rows(scope):
    before = _statement_timeout()
    _set_statement_timeout("750ms")
    try:
        assert not connection.in_atomic_block

        with scope(_Deadline()):
            with connection.cursor() as cursor:
                cursor.execute("SELECT n, %s FROM generate_series(1, 3) AS n", ["row"])
                rows = cursor.fetchall()
            assert not connection.in_atomic_block

        assert rows == [(1, "row"), (2, "row"), (3, "row")]
        # The statement's own transaction ended its setting.
        assert _statement_timeout() == "750ms"
    finally:
        _set_statement_timeout(before)
