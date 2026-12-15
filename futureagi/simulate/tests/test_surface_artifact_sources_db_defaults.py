"""Columns a previous build does not know keep a database default.

simulate 0163 and 0166 added NOT NULL columns with only a Python default.
Pods of the previous release insert rows without them during a rollout and
after a rollback, so each column needs a database default too (0174).
"""

import json

import pytest
from django.db import connection

from simulate.models.harness_image_world import HarnessImageWorldInspection
from simulate.models.hosted_harness import HostedHarnessScenario


def _column(table, column):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        return cursor.fetchone()


def test_fields_declare_a_db_default_equal_to_their_default():
    surface = HostedHarnessScenario._meta.get_field("surface_kind")
    assert (surface.default, surface.db_default) == ("", "")
    sources = HarnessImageWorldInspection._meta.get_field("artifact_sources")
    assert sources.default is dict
    assert sources.db_default == {}


@pytest.mark.django_db
def test_surface_kind_column_has_a_database_default():
    field = HostedHarnessScenario._meta.get_field("surface_kind")
    default, nullable = _column(HostedHarnessScenario._meta.db_table, field.column)
    assert nullable == "NO"
    assert default is not None
    assert default.split("::")[0] == "''"


@pytest.mark.django_db
def test_artifact_sources_column_has_a_database_default():
    field = HarnessImageWorldInspection._meta.get_field("artifact_sources")
    default, nullable = _column(
        HarnessImageWorldInspection._meta.db_table, field.column
    )
    assert nullable == "NO"
    assert default is not None
    assert json.loads(default.split("::")[0].strip("'")) == {}
