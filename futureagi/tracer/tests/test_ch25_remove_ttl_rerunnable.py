"""Schema 020 strips the table TTLs from the v2 spans tables. A table that was
created without a TTL (or a re-run after 020 stopped part-way) answers
ClickHouse Code 36 BAD_ARGUMENTS "doesn't have any table TTL expression"; that
table is already in the state 020 wants, so the file still counts as applied
and the later files (021-028) run. Every other failure still stops the apply.
"""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from tracer.services.clickhouse.v2 import apply_schema

SCHEMA_020 = Path(apply_schema.__file__).parent / "schema" / "020_remove_ttls.sql"
NO_TTL = (
    "Received ClickHouse exception, code: 36, server response: Code: 36. "
    "DB::Exception: Table doesn't have any table TTL expression, cannot "
    "remove. (BAD_ARGUMENTS)"
)


class _ClickHouseError(Exception):
    pass


def _client_refusing(match, message):
    client = mock.Mock()

    def command(sql):
        if match(sql):
            raise _ClickHouseError(message)
        return None

    client.command.side_effect = command
    return client


def test_a_table_without_a_ttl_does_not_stop_020():
    client = _client_refusing(
        lambda sql: sql.strip().startswith("ALTER TABLE spans "), NO_TTL
    )

    applied = apply_schema.apply_file(
        client, apply_schema.SchemaFile.from_path(SCHEMA_020), "test-user"
    )

    assert applied == 7
    assert client.command.call_count == 7
    rows = client.insert.call_args.args[1]
    assert rows[0][0] == "020_remove_ttls.sql"


def test_every_table_without_a_ttl_still_records_020_once():
    client = _client_refusing(lambda sql: "REMOVE TTL" in sql, NO_TTL)

    apply_schema.apply_file(
        client, apply_schema.SchemaFile.from_path(SCHEMA_020), "test-user"
    )

    assert client.insert.call_count == 1


def test_a_missing_table_still_stops_020():
    client = _client_refusing(
        lambda sql: sql.strip().startswith("ALTER TABLE spans "),
        "Code: 60. DB::Exception: Table default.spans does not exist. (UNKNOWN_TABLE)",
    )

    with pytest.raises(_ClickHouseError):
        apply_schema.apply_file(
            client, apply_schema.SchemaFile.from_path(SCHEMA_020), "test-user"
        )
    client.insert.assert_not_called()


def test_code_36_on_any_other_statement_still_fails(tmp_path):
    path = tmp_path / "999_other.sql"
    path.write_text("ALTER TABLE spans MODIFY TTL start_time + INTERVAL 1 DAY;\n")
    client = _client_refusing(lambda sql: True, NO_TTL)

    with pytest.raises(_ClickHouseError):
        apply_schema.apply_file(
            client, apply_schema.SchemaFile.from_path(path), "test-user"
        )
    client.insert.assert_not_called()


def test_a_remove_ttl_on_a_cluster_without_a_ttl_also_counts_as_applied(tmp_path):
    path = tmp_path / "998_cluster.sql"
    path.write_text("ALTER TABLE spans ON CLUSTER 'us_prod' REMOVE TTL;\n")
    client = _client_refusing(lambda sql: True, NO_TTL)

    applied = apply_schema.apply_file(
        client, apply_schema.SchemaFile.from_path(path), "test-user"
    )

    assert applied == 1
    assert client.insert.call_count == 1
