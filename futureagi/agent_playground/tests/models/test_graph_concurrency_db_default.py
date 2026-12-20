"""The step concurrency column keeps working for builds that predate it.

During a rolling deploy, and after a rollback, a build without the field still
inserts graphs. The column must have a database default for those inserts.
"""

import uuid

import pytest
from django.db import connection
from django.utils import timezone

from agent_playground.models.graph import Graph
from tfc.temporal.agent_playground.types import DEFAULT_MAX_CONCURRENT_NODES


def test_field_declares_db_default():
    field = Graph._meta.get_field("max_concurrent_nodes")
    assert field.default == DEFAULT_MAX_CONCURRENT_NODES
    assert field.db_default == DEFAULT_MAX_CONCURRENT_NODES


@pytest.mark.django_db
def test_column_has_postgres_default():
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [Graph._meta.db_table, "max_concurrent_nodes"],
        )
        column_default, is_nullable = cursor.fetchone()
    assert is_nullable == "NO"
    assert column_default is not None
    assert column_default.split("::")[0] == str(DEFAULT_MAX_CONCURRENT_NODES)


@pytest.mark.django_db
def test_insert_without_the_column_uses_the_default(organization, workspace, user):
    """An insert that omits the column, as an older build does, still succeeds."""
    draft = Graph(
        id=uuid.uuid4(),
        name="Older build agent",
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    now = timezone.now()
    for field in Graph._meta.concrete_fields:
        if getattr(field, "auto_now", False) or getattr(field, "auto_now_add", False):
            setattr(draft, field.attname, now)

    fields = [
        f for f in Graph._meta.concrete_fields if f.name != "max_concurrent_nodes"
    ]
    columns = ", ".join(connection.ops.quote_name(f.column) for f in fields)
    placeholders = ", ".join(["%s"] * len(fields))
    values = [
        f.get_db_prep_save(getattr(draft, f.attname), connection) for f in fields
    ]
    table = connection.ops.quote_name(Graph._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", values
        )

    stored = Graph.no_workspace_objects.get(pk=draft.pk)
    assert stored.max_concurrent_nodes == DEFAULT_MAX_CONCURRENT_NODES
