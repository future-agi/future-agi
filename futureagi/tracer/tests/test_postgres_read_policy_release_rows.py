"""Rows read under the per-statement release path, against a real PostgreSQL."""

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction

from tracer.services.postgres_read_policy import application_postgres_reads


def _scope(release):
    return application_postgres_reads(
        connection=connection,
        atomic=transaction.atomic,
        check_request=lambda: 1000,
        release_after_statement=release,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("release", [False, True])
def test_raw_select_rows_survive(release):
    with _scope(release):
        with connection.cursor() as cur:
            cur.execute("SELECT 7 AS a, 'x' AS b UNION ALL SELECT 8, 'y'")
            rows = cur.fetchall()
    assert rows == [(7, "x"), (8, "y")]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("release", [False, True])
def test_orm_count_and_list_survive(release):
    User = get_user_model()
    with _scope(release):
        n = User.objects.count()
        ids = list(User.objects.values_list("pk", flat=True)[:5])
    assert isinstance(n, int)
    assert len(ids) == min(n, 5)


@pytest.mark.django_db(transaction=True)
def test_release_path_leaves_no_transaction_or_setting_behind():
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        before = cur.fetchone()[0]
    with _scope(True):
        with connection.cursor() as cur:
            cur.execute("SELECT current_setting('statement_timeout')")
            inside = cur.fetchone()[0]
        assert not connection.in_atomic_block
    with connection.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        after = cur.fetchone()[0]
    assert inside == "0"
    assert after == before
