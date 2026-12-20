"""Qualify fresh and retained PeerDB landing shapes for cdc_006 against PG16 + CH25."""

import os
from contextlib import closing

import pytest
from django.db import connection

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from model_hub.models.develop_dataset import Dataset
from tracer.services.clickhouse import oss_cdc_bootstrap as core
from tracer.services.clickhouse import oss_cdc_upgrade as upgrade
from tracer.services.clickhouse.oss_cdc_source import inspect_source
from tracer.services.clickhouse.oss_native_bootstrap import bootstrap_native
from tracer.services.clickhouse.oss_outbox_cdc import landing_definitions

DATASET_TABLE = "model_hub_dataset"
SCORE_TABLE = "model_hub_score"
DATASET_FIELDS = {
    "description": "String",
    "metadata": "String",
    "tags": "String",
    "folder_id": "Nullable(UUID)",
}
SCORE_FIELDS = {
    "value_updated_at": "Nullable(DateTime64(6))",
}


@pytest.mark.django_db
@pytest.mark.parametrize("retained", [True, False], ids=["retained", "fresh"])
def test_bootstrap_datasets_v2_and_score_fields(organization, workspace, retained):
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

    dataset = Dataset.objects.create(
        name="CDC v2 dataset",
        organization=organization,
        workspace=workspace,
        description="v2 description",
        metadata={"origin": "cdc-test"},
        tags=["v2"],
    )
    assert query(
        f"SELECT description FROM {DATASET_TABLE} WHERE id = %s",
        [dataset.id],
    ) == [("v2 description",)]

    with (
        _ch_test_owned_database("test_cdc_datasets_v2_") as db,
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
            for field in DATASET_FIELDS:
                ch.command(f"ALTER TABLE {DATASET_TABLE} DROP COLUMN {field}")
            for field in SCORE_FIELDS:
                ch.command(f"ALTER TABLE {SCORE_TABLE} DROP COLUMN {field}")
            ch.insert(DATASET_TABLE, [[dataset.id]], column_names=["id"])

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
        dataset_rows = ch.query(
            "SELECT name, type FROM system.columns WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={"table": DATASET_TABLE, "fields": tuple(DATASET_FIELDS)},
        ).result_rows
        assert dict(dataset_rows) == DATASET_FIELDS

        score_rows = ch.query(
            "SELECT name, type FROM system.columns WHERE database=currentDatabase() AND table=%(table)s AND name IN %(fields)s",
            parameters={"table": SCORE_TABLE, "fields": tuple(SCORE_FIELDS)},
        ).result_rows
        assert dict(score_rows) == SCORE_FIELDS

        if retained:
            assert ch.query(
                f"SELECT description, folder_id FROM {DATASET_TABLE} WHERE id=%(id)s",
                parameters={"id": str(dataset.id)},
            ).result_rows == [("", None)]

        # Idempotent second run issues no changes and records receipt for cdc_006.
        assert bootstrap() == core.BootstrapResult((), False)
        filename = "cdc_006_datasets_experiments_v2_fields.sql"
        assert filename in upgrade.MIGRATIONS
        assert ch.query(
            "SELECT count() FROM schema_versions WHERE filename=%(fn)s",
            parameters={"fn": filename},
        ).result_rows == [(1,)]
