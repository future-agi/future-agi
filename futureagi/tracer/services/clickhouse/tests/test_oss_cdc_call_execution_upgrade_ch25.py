"""Qualify fresh and retained PeerDB landing shapes for cdc_004 and cdc_005 against PG16 + CH25."""

import os
import uuid
from contextlib import closing

import pytest
from django.apps import apps
from django.db import connection

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from simulate.models import CallExecution, RunTest, Scenarios, TestExecution
from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse import oss_cdc_upgrade as upgrade
from tracer.services.clickhouse.oss_cdc_source import inspect_source
from tracer.services.clickhouse.oss_native_bootstrap import bootstrap_native
from tracer.services.clickhouse.oss_outbox_cdc import landing_definitions
from tracer.services.clickhouse.v2 import apply_schema

CALL_EXEC_TABLE = "simulate_call_execution"
EVAL_LOGGER_TABLE = "tracer_eval_logger"
CALL_EXEC_FIELDS = {"surface_measurement_status": "Nullable(String)"}
EVAL_LOGGER_FIELDS = {
    "next_attempt_at": "Nullable(DateTime64(6))",
    "upstream_wait": "Nullable(String)",
}


def test_every_mirrored_table_column_is_declared_in_cdc_schema():
    """Guard: every concrete DB column on a LANDING model must be covered by schema.py (or known legacy exception)."""
    table_to_models = {}
    for model in apps.get_models():
        if not model._meta.proxy:
            table_to_models.setdefault(model._meta.db_table, []).append(model)

    # Pre-v1.66.0 PeerDB-mirrored column validated via oss_cdc_source (simulate.0092).
    known_pre_release_exemptions = {("simulate_test_execution", "trials")}
    missing = []
    for table_name, ddl in core.LANDING.items():
        ch_cols = set(core._table(ddl)[0].keys())
        for model in table_to_models.get(table_name, ()):
            for field in model._meta.concrete_fields:
                if (
                    field.column not in ch_cols
                    and (table_name, field.column) not in known_pre_release_exemptions
                ):
                    missing.append(f"{table_name}.{field.column}")
    assert missing == [], (
        "Mirrored PostgreSQL columns missing from ClickHouse CDC landing schema / "
        f"oss_cdc_upgrade.MIGRATIONS: {missing}"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_call_execution_and_eval_logger_fields(organization, retained):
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

    scenario = Scenarios.objects.create(
        name="CDC scenario", organization=organization, description="CDC scenario"
    )
    run_test = RunTest.objects.create(name="CDC call exec", organization=organization)
    execution = TestExecution.objects.create(run_test=run_test)
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        surface_measurement_status=CallExecution.SurfaceMeasurementStatus.MEASURED,
    )
    assert query(
        f"SELECT surface_measurement_status FROM {CALL_EXEC_TABLE} WHERE id = %s",
        [call.id],
    ) == [("measured",)]

    with (
        _ch_test_owned_database("test_cdc_call_exec_") as db,
        closing(_open_ch_test_http_client(database=db)) as ch,
    ):
        password = os.getenv("CH25_PASSWORD") or os.getenv("CH_PASSWORD") or ""
        credentials = {
            "ch_user": os.getenv("CH25_USER") or "default",
            "ch_password": password,
        }
        bootstrap_native(ch, database=db, **credentials)
        for ddl in landing_definitions(source(), include_usage_schema=False).values():
            ch.command(ddl)

        def parts(table):
            return sorted(
                ch.query(
                    "SELECT name, modification_time, rows, active FROM system.parts"
                    " WHERE database=currentDatabase() AND table=%(table)s",
                    parameters={"table": table},
                ).result_rows
            )

        def mutations(table):
            return ch.query(
                "SELECT count() FROM system.mutations"
                " WHERE database=currentDatabase() AND table=%(table)s",
                parameters={"table": table},
            ).result_rows[0][0]

        def storage():
            return {
                table: (parts(table), mutations(table))
                for table in (CALL_EXEC_TABLE, EVAL_LOGGER_TABLE)
            }

        eval_logger_id = uuid.uuid4()
        if retained:
            for field in CALL_EXEC_FIELDS:
                ch.command(f"ALTER TABLE {CALL_EXEC_TABLE} DROP COLUMN {field}")
            for field in EVAL_LOGGER_FIELDS:
                ch.command(f"ALTER TABLE {EVAL_LOGGER_TABLE} DROP COLUMN {field}")
            ch.insert(CALL_EXEC_TABLE, [[call.id]], column_names=["id"])
            ch.insert(EVAL_LOGGER_TABLE, [[eval_logger_id]], column_names=["id"])
            # The previous release's state: PeerDB tables created before the
            # PostgreSQL columns existed, each holding a row, with cdc_003
            # already recorded, so cdc_004 and cdc_005 are the pending migrations.
            apply_schema.ensure_versions_table(ch)
            apply_schema.apply_file(
                ch,
                upgrade.migration_file("cdc_003_agent_definition_fields.sql"),
                "test",
                **credentials,
            )
            storage_before = storage()
            assert all(table_parts for table_parts, _ in storage_before.values())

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
        call_rows = ch.query(
            "SELECT name, type FROM system.columns WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={"table": CALL_EXEC_TABLE, "fields": tuple(CALL_EXEC_FIELDS)},
        ).result_rows
        assert dict(call_rows) == CALL_EXEC_FIELDS

        eval_rows = ch.query(
            "SELECT name, type FROM system.columns WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={
                "table": EVAL_LOGGER_TABLE,
                "fields": tuple(EVAL_LOGGER_FIELDS),
            },
        ).result_rows
        assert dict(eval_rows) == EVAL_LOGGER_FIELDS

        if retained:
            assert ch.query(
                f"SELECT surface_measurement_status FROM {CALL_EXEC_TABLE} WHERE id=%(id)s",
                parameters={"id": str(call.id)},
            ).result_rows == [(None,)]
            assert ch.query(
                f"SELECT {', '.join(EVAL_LOGGER_FIELDS)} FROM {EVAL_LOGGER_TABLE}"
                " WHERE id=%(id)s",
                parameters={"id": str(eval_logger_id)},
            ).result_rows == [(None,) * len(EVAL_LOGGER_FIELDS)]
            # Metadata-only: neither table's existing part is rewritten or
            # mutated, so the upgrade costs the same on a table of any size.
            assert storage() == storage_before

        # Idempotent second run issues no changes and records receipts for cdc_004 and cdc_005.
        assert bootstrap() == core.BootstrapResult((), False)
        if retained:
            assert storage() == storage_before
        # Each receipt exists exactly once; a retained cdc_003 is not re-recorded.
        for filename in (
            "cdc_003_agent_definition_fields.sql",
            "cdc_004_call_execution_fields.sql",
            "cdc_005_eval_logger_retry_fields.sql",
        ):
            assert filename in upgrade.MIGRATIONS
            assert ch.query(
                "SELECT count() FROM schema_versions WHERE filename=%(fn)s",
                parameters={"fn": filename},
            ).result_rows == [(1,)]
