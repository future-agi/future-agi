"""Per-transaction PostgreSQL limits: bounded, and gone with the transaction."""

import pytest
from django.db import OperationalError, connection, transaction
from django.db.transaction import TransactionManagementError

from tfc.temporal.common.db_limits import local_limits

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _needs_postgres():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL statement_timeout and lock_timeout")


def _limits_now():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_setting('statement_timeout'),"
            " current_setting('lock_timeout')"
        )
        return cursor.fetchone()


def test_limits_refuse_to_run_outside_a_transaction():
    # A session-level SET would stay on a pooled PgBouncer server connection.
    with pytest.raises(TransactionManagementError):
        with local_limits(statement_ms=1_000, lock_ms=500):
            pass


def test_limits_apply_inside_their_transaction_and_end_with_it():
    _needs_postgres()
    before = _limits_now()
    with transaction.atomic(), local_limits(statement_ms=1_500, lock_ms=250):
        inside = _limits_now()
    assert inside == ("1500ms", "250ms")
    assert _limits_now() == before


def test_a_statement_past_its_limit_fails_instead_of_holding_the_thread():
    _needs_postgres()
    with pytest.raises(OperationalError):
        with transaction.atomic(), local_limits(statement_ms=50, lock_ms=50):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(2)")
