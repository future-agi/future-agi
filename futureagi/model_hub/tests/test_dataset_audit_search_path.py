"""The dataset audit trigger functions resolve their tables through a pinned path.

0162_dataset_audit_retention's plpgsql functions name their tables without a
schema. Pinned to pg_catalog and the schema they live in, no object in a schema
earlier on a writing role's search_path can stand in for those tables
(fi-security S7).
"""

import pytest
from django.db import connection

FUNCTIONS = (
    "mh_audit_row_retained",
    "mh_audit_run_inserted",
    "mh_audit_run_started",
)


@pytest.mark.django_db
def test_audit_trigger_functions_pin_their_search_path():
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        (schema,) = cursor.fetchone()
        cursor.execute(
            "SELECT p.proname, p.proconfig FROM pg_catalog.pg_proc p "
            "JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
            "WHERE p.proname = ANY(%s) AND n.nspname = %s",
            [list(FUNCTIONS), schema],
        )
        config = dict(cursor.fetchall())

    assert sorted(config) == sorted(FUNCTIONS)
    for name in FUNCTIONS:
        assert config[name] == [f"search_path=pg_catalog, {schema}"], name
