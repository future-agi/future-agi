"""Regression tests for SavedView.revision database-level default=1."""

from __future__ import annotations

from django.db import models
from django.db.backends.postgresql.schema import DatabaseSchemaEditor
from django.db.migrations.loader import MigrationLoader

from tracer.models.saved_view import SavedView


def test_saved_view_revision_field_declares_db_default():
    field = SavedView._meta.get_field("revision")
    assert isinstance(field, models.PositiveIntegerField)
    assert field.null is False
    assert field.default == 1
    assert field.db_default == 1


def test_saved_view_revision_migration_adds_db_default_on_latest_tracer_leaf():
    loader = MigrationLoader(connection=None, ignore_no_migrations=True)
    key = ("tracer", "0162_savedview_revision_db_default")
    assert key in loader.graph.nodes
    migration = loader.graph.nodes[key]
    assert migration.dependencies == [("tracer", "0161_merge_0160_excerpt_unavailable_and_0160_paused_reason")]
    (operation,) = migration.operations
    assert (operation.model_name, operation.name) == ("savedview", "revision")
    assert (operation.field.default, operation.field.db_default) == (1, 1)
    # Later merge migrations may follow it; the single tracer leaf must include it.
    (leaf,) = loader.graph.leaf_nodes("tracer")
    assert key in loader.graph.forwards_plan(leaf)


def test_saved_view_revision_column_sql_emits_database_default():
    from django.db import connection

    field = SavedView._meta.get_field("revision")
    editor = DatabaseSchemaEditor(connection, collect_sql=True, atomic=False)
    sql, params = editor.column_sql(SavedView, field)
    assert "DEFAULT" in sql.upper()
    assert "NOT NULL" in sql.upper()
    assert params == [1]
