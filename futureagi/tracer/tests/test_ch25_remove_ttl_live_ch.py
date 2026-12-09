"""Schema 020 (REMOVE TTL) on a real ClickHouse: a spans table that has no
table TTL no longer stops the v2 schema apply, so 021-028 run, and every other
statement error still stops it.

The fake-client half is test_ch25_remove_ttl_rerunnable.py. This half applies
the packaged v2 schema files to an owned database on the test ClickHouse
(same harness as test_eval_quality_routing_exact_ch.py); skipped/NOT RUN only
when no test ClickHouse is named.

002_spans_v2.sql creates ``spans`` WITH a table TTL (7 days to the 'cold'
volume, 90 days delete), so a fresh apply passes 020. Staging's spans had no
TTL (020 stopped at its first statement with Code 36 and 021-028 never ran);
test 1 reproduces that state by removing the TTL before 020.

Before the fix (apply_file re-raising every statement error),
test_apply_completes_through_028_when_spans_has_no_ttl FAILS at
020_remove_ttls.sql statement 1 with ClickHouse Code 36 (BAD_ARGUMENTS:
"Table doesn't have any table TTL expression, cannot remove").
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import apply_schema

pytestmark = pytest.mark.integration

SCHEMA_DIR = Path(apply_schema.__file__).parent / "schema"
APPLIED_BY = "test_ch25_remove_ttl_live_ch"


def _credentials() -> tuple[str, str]:
    """The user/password the schema apply connects with (as conftest's apply)."""

    user = os.environ.get("CH25_USER") or os.environ.get("CH_USERNAME") or "default"
    password = os.environ.get("CH25_PASSWORD") or os.environ.get("CH_PASSWORD") or ""
    return user, password


@contextmanager
def _owned(prefix):
    with _ch_test_owned_database(prefix) as database:
        client = _open_ch_test_http_client(database=database)
        try:
            yield database, client
        finally:
            client.close()


def _apply(client, files):
    user, password = _credentials()
    for schema_file in files:
        apply_schema.apply_file(
            client, schema_file, APPLIED_BY, ch_user=user, ch_password=password
        )


def _versions(client) -> dict[str, int]:
    rows = client.query(
        "SELECT filename, count() FROM schema_versions GROUP BY filename"
    ).result_rows
    return {str(name): int(count) for name, count in rows}


def _spans_engine(client) -> str:
    rows = client.query(
        "SELECT engine_full FROM system.tables "
        "WHERE database = currentDatabase() AND name = 'spans'"
    ).result_rows
    assert len(rows) == 1
    return str(rows[0][0])


def test_apply_completes_through_028_when_spans_has_no_ttl():
    files = apply_schema.discover_files(SCHEMA_DIR, None)
    names = [schema_file.path.name for schema_file in files]
    assert names[0].startswith("002_") and names[-1].startswith("028_")
    split = names.index("020_remove_ttls.sql")
    with _owned("test_ch25_ttl_staging_") as (_database, client):
        apply_schema.ensure_versions_table(client)
        _apply(client, files[:split])
        # 002 creates spans with a table TTL; staging's spans had none.
        assert " TTL " in f" {_spans_engine(client)} "
        client.command("ALTER TABLE spans REMOVE TTL")
        assert " TTL " not in f" {_spans_engine(client)} "

        # Before the fix this raises Code 36 at 020 statement 1.
        _apply(client, files[split:])

        assert _versions(client) == dict.fromkeys(names, 1)


def test_full_apply_twice_stays_green():
    names = [f.path.name for f in apply_schema.discover_files(SCHEMA_DIR, None)]
    with _owned("test_ch25_ttl_twice_") as (database, client):
        # conftest's apply runs apply_schema.main() and asserts rc == 0.
        _ch_test_apply_v2_schema(database)
        assert _versions(client) == dict.fromkeys(names, 1)
        _ch_test_apply_v2_schema(database)
        assert _versions(client) == dict.fromkeys(names, 1)


def test_other_errors_still_raise_live(tmp_path):
    path = tmp_path / "999_remove_ttl_missing_table.sql"
    path.write_text("ALTER TABLE no_such_table_for_remove_ttl REMOVE TTL;\n")
    with _owned("test_ch25_ttl_error_") as (_database, client):
        apply_schema.ensure_versions_table(client)
        with pytest.raises(
            DatabaseError, match="UNKNOWN_TABLE|no_such_table_for_remove_ttl"
        ):
            _apply(client, [apply_schema.SchemaFile.from_path(path)])
        assert path.name not in _versions(client)
