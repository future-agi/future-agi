"""Qualify fresh and retained PeerDB landing shapes for cdc_008 against PG16 + CH25."""

import os
from contextlib import closing

import pytest
from django.db import connection

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from simulate.models import AgentDefinition, AgentVersion
from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse import oss_cdc_upgrade as upgrade
from tracer.services.clickhouse.oss_cdc_source import inspect_source
from tracer.services.clickhouse.oss_native_bootstrap import bootstrap_native
from tracer.services.clickhouse.oss_outbox_cdc import landing_definitions

AGENT_VERSION_TABLE = "simulate_agent_version"
AGENT_VERSION_ACTIVATED_AT_FIELDS = {
    "activated_at": "Nullable(DateTime64(6))",
}


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_agent_version_activated_at_field(organization, workspace, retained):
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

    agent = AgentDefinition.objects.create(
        agent_name="CDC agent version",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="CDC agent version",
        organization=organization,
        workspace=workspace,
        provider="retell",
        assistant_id="cdc-assistant-1",
    )
    version = agent.create_version(
        description="v1",
        commit_message="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    version.refresh_from_db()
    assert version.activated_at is not None
    assert query(
        "SELECT activated_at FROM simulate_agent_version WHERE id = %s",
        [version.id],
    ) == [(version.activated_at,)]

    with (
        _ch_test_owned_database("test_cdc_agent_version_activated_at_") as db,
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
            for field in AGENT_VERSION_ACTIVATED_AT_FIELDS:
                ch.command(f"ALTER TABLE {AGENT_VERSION_TABLE} DROP COLUMN {field}")
            ch.insert(AGENT_VERSION_TABLE, [[version.id]], column_names=["id"])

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
        version_rows = ch.query(
            "SELECT name, type FROM system.columns "
            "WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={
                "table": AGENT_VERSION_TABLE,
                "fields": tuple(AGENT_VERSION_ACTIVATED_AT_FIELDS),
            },
        ).result_rows
        assert dict(version_rows) == AGENT_VERSION_ACTIVATED_AT_FIELDS

        assert not bootstrap().upgrade_applied
        filename = "cdc_008_agent_version_activated_at.sql"
        assert upgrade.migration_file(filename).sha256
        assert ch.query(
            "SELECT count() FROM schema_versions WHERE filename=%(fn)s",
            parameters={"fn": filename},
        ).result_rows == [(1,)]
