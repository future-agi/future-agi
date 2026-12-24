"""Qualify fresh and retained PeerDB landing shapes for cdc_009 against PG16 + CH25."""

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

AGENT_VERSION_TABLE = "simulate_agent_version"
AGENT_VERSION_FIELDS = {"rule_change_kind": "Nullable(String)"}
FILENAME = "cdc_009_agent_version_rule_change_kind.sql"


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_agent_version_rule_change_kind(retained):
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

    with (
        _ch_test_owned_database("test_cdc_agent_version_kind_") as db,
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
            for field in AGENT_VERSION_FIELDS:
                ch.command(f"ALTER TABLE {AGENT_VERSION_TABLE} DROP COLUMN {field}")
            ch.insert(AGENT_VERSION_TABLE, [[uuid.uuid4()]], column_names=["id"])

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
            "SELECT name, type FROM system.columns "
            "WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={
                "table": AGENT_VERSION_TABLE,
                "fields": tuple(AGENT_VERSION_FIELDS),
            },
        ).result_rows
        assert dict(rows) == AGENT_VERSION_FIELDS
        if retained:
            # The retained row reads NULL: the add rewrites nothing.
            assert ch.query(
                f"SELECT count() FROM {AGENT_VERSION_TABLE} WHERE rule_change_kind IS NULL"
            ).result_rows == [(1,)]

        assert not bootstrap().upgrade_applied
        assert upgrade.migration_file(FILENAME).sha256
        assert ch.query(
            "SELECT count() FROM schema_versions WHERE filename=%(fn)s",
            parameters={"fn": FILENAME},
        ).result_rows == [(1,)]
