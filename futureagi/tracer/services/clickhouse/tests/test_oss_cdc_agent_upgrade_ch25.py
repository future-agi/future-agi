"""Qualify fresh and retained PeerDB landing shapes against PostgreSQL and CH25."""

import os
from contextlib import closing

import pytest
from django.db import connection

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from model_hub.models.ai_model import AIModel
from simulate.models.agent_definition import AgentDefinition
from tracer.models.project import Project
from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse.oss_cdc_source import inspect_source
from tracer.services.clickhouse.oss_native_bootstrap import bootstrap_native
from tracer.services.clickhouse.oss_outbox_cdc import landing_definitions

TABLE = "simulate_agent_definition"
FIELDS = {
    "found_checked_at": "Nullable(DateTime64(6))",
    "production_project_id": "Nullable(UUID)",
    "source_checked_at": "Nullable(DateTime64(6))",
}


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_agent_fields(organization, workspace, retained):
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

    project = Project.no_workspace_objects.create(
        name="CDC upgrade",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    agent = AgentDefinition.objects.create(
        agent_name="CDC upgrade",
        inbound=True,
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        organization=organization,
        workspace=workspace,
        production_project=project,
    )
    assert query(
        f"SELECT production_project_id FROM {TABLE} WHERE id = %s", [agent.id]
    ) == [(project.id,)]
    with (
        _ch_test_owned_database("test_cdc_agent_") as db,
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
        if retained:
            for field in FIELDS:
                ch.command(f"ALTER TABLE {TABLE} DROP COLUMN {field}")
            ch.insert(TABLE, [[agent.id]], column_names=["id"])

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
                f"SELECT production_project_id FROM {TABLE} WHERE id=%(id)s",
                parameters={"id": str(agent.id)},
            ).result_rows == [(None,)]
        assert bootstrap() == core.BootstrapResult((), False)
        assert ch.query(
            "SELECT count() FROM schema_versions WHERE filename='cdc_003_agent_definition_fields.sql'"
        ).result_rows == [(1,)]
