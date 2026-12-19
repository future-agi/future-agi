"""Regression tests for SavedViewTabOrder.revision database-level default=1."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.db import migrations, models
from django.db.backends.postgresql.schema import DatabaseSchemaEditor
from django.db.migrations.loader import MigrationLoader

from tracer.models.saved_view import SavedView, SavedViewTabOrder

MIGRATION = ("tracer", "0168_savedviewtaborder_revision_db_default")


def test_tab_order_revision_field_mirrors_saved_view_revision():
    field = SavedViewTabOrder._meta.get_field("revision")
    saved_view_field = SavedView._meta.get_field("revision")
    assert isinstance(field, models.PositiveIntegerField)
    assert field.null is False
    assert (field.default, field.db_default) == (1, 1)
    assert (field.default, field.db_default) == (
        saved_view_field.default,
        saved_view_field.db_default,
    )


def test_tab_order_new_instance_starts_at_revision_one():
    assert SavedViewTabOrder().revision == 1
    assert SavedViewTabOrder().order == []


def test_tab_order_migration_creates_table_with_revision_db_default():
    loader = MigrationLoader(connection=None, ignore_no_migrations=True)
    assert MIGRATION in loader.graph.nodes
    migration = loader.graph.nodes[MIGRATION]
    assert ("tracer", "0167_merge_0162_savedview_revision_and_0166") in migration.dependencies
    (operation,) = migration.operations
    assert isinstance(operation, migrations.CreateModel)
    assert operation.name == "SavedViewTabOrder"
    assert operation.options["db_table"] == "tracer_saved_view_tab_order"
    revision = dict(operation.fields)["revision"]
    assert (revision.default, revision.db_default) == (1, 1)
    # Later merge migrations may follow it; the single tracer leaf must include it.
    (leaf,) = loader.graph.leaf_nodes("tracer")
    assert MIGRATION in loader.graph.forwards_plan(leaf)


def test_tab_order_revision_column_sql_emits_database_default():
    from django.db import connection

    field = SavedViewTabOrder._meta.get_field("revision")
    editor = DatabaseSchemaEditor(connection, collect_sql=True, atomic=False)
    sql, params = editor.column_sql(SavedViewTabOrder, field)
    assert "DEFAULT" in sql.upper()
    assert "NOT NULL" in sql.upper()
    assert params == [1]


def test_tab_order_tab_type_choices_follow_saved_view():
    field = SavedViewTabOrder._meta.get_field("tab_type")
    assert list(field.choices) == list(SavedView.TAB_TYPE_CHOICES)


@pytest.mark.parametrize(
    ("project_id", "tab_type"),
    [
        ("00000000-0000-0000-0000-000000000001", "traces"),
        (None, None),
        (None, ""),
    ],
)
def test_tab_order_clean_rejects_mismatched_bucket(project_id, tab_type):
    order = SavedViewTabOrder(project_id=project_id, tab_type=tab_type)
    with pytest.raises(ValidationError) as exc:
        order.clean()
    assert "tab_type" in exc.value.message_dict
