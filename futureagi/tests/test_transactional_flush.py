"""The transactional teardown flush (conftest._force_flush_cascade).

It truncates only the tables that hold rows, plus those a non-Django table
references, with CASCADE, and leaves every table empty, exactly as truncating
all of them did.
"""

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.color import no_style
from django.db import connection
from django.test.utils import CaptureQueriesContext


def _django_tables():
    return connection.introspection.django_table_names(
        only_existing=True, include_views=False
    )


def _tables_with_rows(tables):
    # Independent oracle: one query per table.
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        found = []
        for table in tables:
            cursor.execute(f"SELECT EXISTS (SELECT 1 FROM {quote(table)})")
            if cursor.fetchone()[0]:
                found.append(table)
    return found


def _truncated(sql):
    """The table names of one ``TRUNCATE "a", "b" ... CASCADE;`` statement."""
    body = sql.removeprefix("TRUNCATE ").split(" RESTART IDENTITY")[0]
    body = body.removesuffix(";").removesuffix(" CASCADE")
    return {name.strip().strip('"') for name in body.split(",")}


def _referenced_from_outside(tables):
    # Independent oracle: Django tables that a non-Django table references.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT DISTINCT parent.relname FROM pg_constraint c "
            "JOIN pg_class parent ON parent.oid = c.confrelid "
            "JOIN pg_class child ON child.oid = c.conrelid "
            "WHERE c.contype = 'f' AND NOT (child.relname = ANY(%s))",
            [list(tables)],
        )
        return {name for (name,) in cursor.fetchall()}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("parent_row", [True, False], ids=["parent-row", "null-key"])
def test_teardown_flush_truncates_only_what_cascade_needs_and_clears_all(parent_row):
    Group.objects.all().delete()
    key = Group.objects.create(name="flush-probe").pk if parent_row else None
    with connection.cursor() as cursor:
        # Not a Django table, so never in the flush list: only CASCADE from
        # auth_group clears it, even when auth_group is empty (a NULL key).
        cursor.execute(
            "CREATE TEMPORARY TABLE flush_probe_child "
            "(group_id integer REFERENCES auth_group (id))"
        )
        cursor.execute("INSERT INTO flush_probe_child VALUES (%s)", [key])
    try:
        tables = _django_tables()
        with_rows = set(_tables_with_rows(tables))
        assert ("auth_group" in with_rows) is parent_row

        with CaptureQueriesContext(connection) as queries:
            # The same call TransactionTestCase._fixture_teardown makes.
            call_command(
                "flush",
                verbosity=0,
                interactive=False,
                reset_sequences=False,
                allow_cascade=False,
                inhibit_post_migrate=True,
            )

        (truncate,) = [q["sql"] for q in queries if q["sql"].startswith("TRUNCATE")]
        truncated = _truncated(truncate)
        assert truncate.endswith(" CASCADE;")
        assert with_rows | {"auth_group"} <= truncated
        assert truncated - with_rows <= _referenced_from_outside(tables)
        assert len(truncated) < len(tables)
        assert _tables_with_rows(tables) == []
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM flush_probe_child")
            assert cursor.fetchone() == (0,)
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE IF EXISTS flush_probe_child")


@pytest.mark.django_db(transaction=True)
def test_flush_with_no_rows_still_truncates_every_table():
    # An empty list would make `flush` skip both the TRUNCATE and post_migrate.
    all_tables = _django_tables()
    with_rows = set(_tables_with_rows(all_tables))
    referenced = _referenced_from_outside([])
    empty = [t for t in all_tables if t not in with_rows and t not in referenced]
    assert empty
    (sql,) = connection.ops.sql_flush(no_style(), empty[:3])
    assert _truncated(sql) == set(empty[:3])
    assert sql.endswith(" CASCADE;")


def test_reset_sequences_truncates_every_table_without_reading_them():
    # No database access here: a probe query would be refused.
    tables = ["tracer_project", "auth_group"]
    (sql,) = connection.ops.sql_flush(no_style(), tables, reset_sequences=True)
    assert sql == 'TRUNCATE "tracer_project", "auth_group" RESTART IDENTITY CASCADE;'
