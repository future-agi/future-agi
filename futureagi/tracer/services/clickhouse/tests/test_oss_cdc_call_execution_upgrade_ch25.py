"""Qualify fresh and retained PeerDB call execution shapes against PostgreSQL and CH25."""

import os
import uuid
from contextlib import closing

import pytest
from django.db import connection

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse import oss_cdc_upgrade as upgrade
from tracer.services.clickhouse.oss_cdc_source import inspect_source
from tracer.services.clickhouse.oss_native_bootstrap import bootstrap_native
from tracer.services.clickhouse.oss_outbox_cdc import landing_definitions
from tracer.services.clickhouse.v2 import apply_schema

TABLE = "simulate_call_execution"
FIELDS = {"surface_measurement_status": "Nullable(String)"}
MIGRATION = "cdc_004_call_execution_surface_status.sql"


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_call_execution_surface_status(retained):
    def query(sql, params):
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    pg = core.PeerTarget(
        "source", "localhost", 5432, query("SELECT current_database()", {})[0][0]
    )
    tables = core.landing_tables(include_usage_schema=False)

    def source():
        return inspect_source(query, source=pg, tables=tables)

    # The migrated PostgreSQL column maps to exactly the type cdc_004 adds.
    columns = dict(source().tables[TABLE].columns)
    assert {field: columns[field] for field in FIELDS} == FIELDS
    call_id = uuid.uuid4()
    with (
        _ch_test_owned_database("test_cdc_call_") as db,
        closing(_open_ch_test_http_client(database=db)) as ch,
    ):
        password = os.getenv("CH25_PASSWORD") or os.getenv("CH_PASSWORD") or ""
        credentials = {
            "ch_user": os.getenv("CH25_USER") or "default",
            "ch_password": password,
        }
        bootstrap_native(ch, database=db, **credentials)
        # Materialize the PeerDB transport shape separately from the bootstrap under test.
        for ddl in landing_definitions(source(), include_usage_schema=False).values():
            ch.command(ddl)

        def parts():
            return sorted(
                ch.query(
                    "SELECT name, modification_time, rows FROM system.parts"
                    " WHERE database=currentDatabase() AND table=%(table)s AND active",
                    parameters={"table": TABLE},
                ).result_rows
            )

        def mutations():
            return ch.query(
                "SELECT count() FROM system.mutations"
                " WHERE database=currentDatabase() AND table=%(table)s",
                parameters={"table": TABLE},
            ).result_rows[0][0]

        def recorded(name):
            return ch.query(
                "SELECT count() FROM schema_versions WHERE filename=%(name)s",
                parameters={"name": name},
            ).result_rows[0][0]

        if retained:
            # The previous release's state: a PeerDB table created before the
            # PostgreSQL column existed, holding a row, with cdc_003 already
            # recorded, so cdc_004 is the only pending CDC migration.
            for field in FIELDS:
                ch.command(f"ALTER TABLE {TABLE} DROP COLUMN {field}")
            ch.insert(TABLE, [[call_id]], column_names=["id"])
            apply_schema.ensure_versions_table(ch)
            apply_schema.apply_file(
                ch,
                upgrade.migration_file("cdc_003_agent_definition_fields.sql"),
                "test",
                **credentials,
            )
            parts_before, mutations_before = parts(), mutations()
            assert parts_before

        def bootstrap():
            return core.bootstrap_cdc(
                ch,
                database=db,
                inspect_source=source,
                applied_by="test",
                inspect_mirrors=lambda: core.MirrorInventory(
                    db, tuple(("mirror", table) for table in tables), pg
                ),
                include_usage_schema=False,
                **credentials,
            )

        assert bootstrap().upgrade_applied
        rows = ch.query(
            "SELECT name, type FROM system.columns WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={"table": TABLE, "fields": tuple(FIELDS)},
        ).result_rows
        assert dict(rows) == FIELDS
        if retained:
            assert ch.query(
                f"SELECT surface_measurement_status FROM {TABLE} WHERE id=%(id)s",
                parameters={"id": str(call_id)},
            ).result_rows == [(None,)]
            # Metadata-only: the existing part is neither rewritten nor mutated,
            # so the upgrade costs the same on a table of any size.
            assert parts() == parts_before
            assert mutations() == mutations_before
            assert recorded("cdc_003_agent_definition_fields.sql") == 1
        assert bootstrap() == core.BootstrapResult((), False)
        assert recorded(MIGRATION) == 1
