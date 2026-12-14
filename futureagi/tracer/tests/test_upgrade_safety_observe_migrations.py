"""Live Postgres & ClickHouse upgrade-safety tests for tracer/observe (OME-2323).

Covers:
- #3285: SavedView.revision db_default=1 migration (0153), legacy SQL INSERT, and idempotency
- #8099-#8105: Tolerant ClickHouse UNKNOWN_TABLE (code 60) fallback + cached system.tables probe
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from tfc.tests.app_rollback import migrate_from_state, unapply_app_from
from tracer.services.clickhouse.v2.saved_tags_guard import (
    clear_saved_tags_table_cache,
    is_clickhouse_unknown_table_error,
    read_saved_tags_tolerant,
    saved_tags_table_exists,
)


@pytest.mark.django_db(transaction=True)
def test_0154_saved_view_revision_db_default_and_legacy_insert():
    """#3285: Pre-upgrade SavedView rows and legacy INSERTs omitting revision get revision=1."""
    from accounts.models import Organization, User, Workspace
    from tracer.models.saved_view import SavedView

    uid = uuid.uuid4().hex[:10]
    user = User.objects.create(
        email=f"sv-{uid}@example.com",
        name=f"sv-{uid}",
        password="!",
    )
    org = Organization.objects.create(
        name=f"sv-org-{uid}",
        display_name=f"SV Org {uid}",
    )
    ws = Workspace.objects.create(
        name=f"sv-ws-{uid}",
        display_name=f"SV WS {uid}",
        description="saved view upgrade test",
        organization=org,
        created_by=user,
    )

    executor = MigrationExecutor(connection)
    latest = executor.loader.graph.leaf_nodes()
    assert not executor.loader.detect_conflicts()

    state = unapply_app_from(executor, ("tracer", "0154_savedview_revision_db_default"))
    try:
        OldSavedView = state.apps.get_model("tracer", "SavedView")
        personal = OldSavedView._base_manager.create(
            workspace_id=ws.pk,
            created_by_id=user.pk,
            name="Personal Legacy",
            tab_type="traces",
            visibility="personal",
        )
        shared = OldSavedView._base_manager.create(
            workspace_id=ws.pk,
            created_by_id=user.pk,
            name="Workspace Shared Legacy",
            tab_type="spans",
            visibility="workspace",
        )
        deleted_view = OldSavedView._base_manager.create(
            workspace_id=ws.pk,
            created_by_id=user.pk,
            name="Soft Deleted Legacy",
            tab_type="sessions",
            visibility="personal",
            deleted=True,
        )

        executor.loader.build_graph()
        state = migrate_from_state(
            executor, [("tracer", "0154_savedview_revision_db_default")], state
        )
        NewSavedView = state.apps.get_model("tracer", "SavedView")
        for view_id in (personal.pk, shared.pk, deleted_view.pk):
            row = NewSavedView._base_manager.get(pk=view_id)
            assert row.revision == 1
    finally:
        executor.loader.build_graph()
        executor.migrate(latest)

    legacy_insert_id = uuid.uuid4()
    now = timezone.now()
    with connection.cursor() as cur:
        cur.execute(
            """
            INSERT INTO tracer_saved_view (
                id, created_at, updated_at, deleted, workspace_id, created_by_id,
                name, tab_type, visibility, position, icon, config
            ) VALUES (
                %s, %s, %s, false, %s, %s,
                'Rolling Legacy Insert', 'traces', 'personal', 0, '', '{}'::jsonb
            )
            """,
            [str(legacy_insert_id), now, now, str(ws.pk), str(user.pk)],
        )
    assert SavedView._base_manager.get(pk=legacy_insert_id).revision == 1


def test_8099_saved_tags_guard_degrades_on_live_clickhouse_unknown_table():
    """#8099-#8105: Real ClickHouse UNKNOWN_TABLE (code 60) degrades cleanly; other errors propagate."""
    clear_saved_tags_table_cache()

    with _ch_test_owned_database("upg_saved_tags_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            assert saved_tags_table_exists(client, database=database) is False

            empty_rows: list[Any] = []
            result: list[Any] = read_saved_tags_tolerant(
                lambda: (
                    client.query(
                        f"SELECT tag_name FROM {database}.saved_tags"
                    ).result_rows
                ),
                default=empty_rows,
                log_once_key=f"{database}.saved_tags",
            )
            assert result == []

            with pytest.raises(Exception) as exc_info:
                read_saved_tags_tolerant(
                    lambda: client.query("SELECT FROM INVALID SYNTAX !!!"),
                    default=empty_rows,
                    log_once_key=f"{database}.saved_tags",
                )
            assert not is_clickhouse_unknown_table_error(exc_info.value)

            client.command(
                f"""
                CREATE TABLE {database}.saved_tags (
                    tag_name String
                ) ENGINE = MergeTree
                ORDER BY tag_name
                """
            )
            client.command(
                f"INSERT INTO {database}.saved_tags VALUES ('production'), ('canary')"
            )
            clear_saved_tags_table_cache()
            assert saved_tags_table_exists(client, database=database) is True
            rows: list[Any] = read_saved_tags_tolerant(
                lambda: (
                    client.query(
                        f"SELECT tag_name FROM {database}.saved_tags ORDER BY tag_name"
                    ).result_rows
                ),
                default=empty_rows,
                log_once_key=f"{database}.saved_tags",
            )
            assert rows == [("canary",), ("production",)]
        finally:
            clear_saved_tags_table_cache()
            client.close()
