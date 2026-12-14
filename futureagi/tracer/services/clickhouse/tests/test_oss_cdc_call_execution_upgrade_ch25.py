"""Qualify fresh and retained PeerDB CallExecution landing shapes against PostgreSQL and CH25."""

import os
from contextlib import closing

import pytest
from django.db import connection

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution, TestExecution
from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse.oss_cdc_source import inspect_source
from tracer.services.clickhouse.oss_native_bootstrap import bootstrap_native
from tracer.services.clickhouse.oss_outbox_cdc import landing_definitions

TABLE = "simulate_call_execution"
FIELDS = {
    "surface_measurement_status": "Nullable(String)",
}


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_call_execution_surface_measurement_status(
    organization, workspace, retained
):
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
        name="CDC call upgrade",
        organization=organization,
        workspace=workspace,
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        source="Confirm status",
    )
    run_test = RunTest.objects.create(
        name="CDC call upgrade",
        organization=organization,
        workspace=workspace,
    )
    test_exec = TestExecution.objects.create(run_test=run_test)
    call = CallExecution.objects.create(
        test_execution=test_exec,
        scenario=scenario,
        simulation_call_type=AgentDefinition.AgentTypeChoices.TEXT,
        status=CallExecution.CallStatus.COMPLETED,
        surface_measurement_status=CallExecution.SurfaceMeasurementStatus.MEASURED,
    )
    assert query(
        f"SELECT surface_measurement_status FROM {TABLE} WHERE id = %s", [call.id]
    ) == [("measured",)]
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
        for ddl in landing_definitions(source(), include_usage_schema=False).values():
            ch.command(ddl)
        if retained:
            for field in FIELDS:
                ch.command(f"ALTER TABLE {TABLE} DROP COLUMN {field}")
            ch.insert(TABLE, [[call.id]], column_names=["id"])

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
                parameters={"id": str(call.id)},
            ).result_rows == [(None,)]
        assert bootstrap() == core.BootstrapResult((), False)
        assert ch.query(
            "SELECT count() FROM schema_versions WHERE filename='cdc_004_call_execution_surface_measurement_status.sql'"
        ).result_rows == [(1,)]
