"""Columns a previous build does not know keep a database default.

Migrations run while pods of the previous release still serve, and a Helm
rollback never reverts them. Those pods insert rows without the columns that
simulate 0103, 0106, 0115, 0163, 0166 and 0188, tracer 0123, 0151, 0162
and 0168, and agentcc 0032 added, so each column needs a database default,
not only Django's Python one.
"""

import pytest
from django.db import connection

from agentcc.models.account_pool import AgentccAccountPoolRecord
from simulate.models.agent_setup import AgentVersionSetup
from simulate.models.harness_image_world import HarnessImageWorldInspection
from simulate.models.hosted_harness import HostedHarnessJob, HostedHarnessScenario
from tracer.models.derived_metric import MetricProjectRefresh
from tracer.models.feed_alert import ErrorFeedAlertRule
from tracer.models.monitor import UserAlertMonitor
from tracer.models.saved_view import SavedView, SavedViewTabOrder

CASES = [
    (AgentVersionSetup, "contract_object_key", ""),
    (AgentVersionSetup, "origin", "build"),
    (HostedHarnessJob, "cancel_confirmed_by", ""),
    (UserAlertMonitor, "alert_when", "point"),
    (MetricProjectRefresh, "paused_reason", ""),
    (HostedHarnessScenario, "surface_kind", ""),
]

# Non-text columns: (model, field, the database default PostgreSQL reports).
NON_TEXT_CASES = [
    (HostedHarnessJob, "credentials_revoked_through", 0, "0"),
    (SavedView, "revision", 1, "1"),
    (ErrorFeedAlertRule, "slack_enabled", True, "true"),
    (ErrorFeedAlertRule, "email_enabled", False, "false"),
    (ErrorFeedAlertRule, "email_recipients", [], "'[]'::jsonb"),
    (AgentccAccountPoolRecord, "user_models", [], "'[]'::jsonb"),
    (AgentccAccountPoolRecord, "discovered_models", [], "'[]'::jsonb"),
    (AgentccAccountPoolRecord, "models_verified", False, "false"),
    (HarnessImageWorldInspection, "artifact_sources", {}, "'{}'::jsonb"),
    # New table in tracer 0168; its revision keeps the same default as SavedView.
    (SavedViewTabOrder, "revision", 1, "1"),
]


def _column(table, column):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default, is_nullable FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name = %s",
            [table, column],
        )
        return cursor.fetchone()


@pytest.mark.django_db
@pytest.mark.parametrize(("model", "name", "value"), CASES)
def test_column_keeps_a_database_default_equal_to_its_default(model, name, value):
    field = model._meta.get_field(name)
    # The database default must match what the current code would write.
    assert (field.default, field.db_default) == (value, value)

    default, nullable = _column(model._meta.db_table, field.column)
    assert nullable == "NO"
    # PostgreSQL reports a text literal default as e.g. 'point'::character varying.
    assert default is not None
    assert default.split("::")[0] == f"'{value}'"


@pytest.mark.django_db
@pytest.mark.parametrize(("model", "name", "value", "reported"), NON_TEXT_CASES)
def test_non_text_column_keeps_a_database_default_equal_to_its_default(
    model, name, value, reported
):
    field = model._meta.get_field(name)
    python_default = field.default() if callable(field.default) else field.default
    assert (python_default, field.db_default) == (value, value)

    default, nullable = _column(model._meta.db_table, field.column)
    assert nullable == "NO"
    assert default == reported


@pytest.mark.django_db
def test_instant_eval_row_excerpt_unavailable_keeps_a_database_default():
    """tracer 0158 adds InstantEvalRow.excerpt_unavailable; a previous build's
    rows are written without it and read as available."""
    from django.db.migrations.loader import MigrationLoader

    from tracer.models.instant_eval import InstantEvalRow

    field = InstantEvalRow._meta.get_field("excerpt_unavailable")
    assert (field.default, field.db_default) == (False, False)
    default, nullable = _column(InstantEvalRow._meta.db_table, field.column)
    assert nullable == "NO"
    # PostgreSQL reports a boolean literal default as false, unquoted.
    assert default == "false"
    migration = MigrationLoader(connection).graph.nodes[
        ("tracer", "0158_instantevalrow_excerpt_unavailable")
    ]
    assert migration.dependencies == [("tracer", "0157_errorfeedalertrule_db_defaults")]
    (operation,) = migration.operations
    assert (operation.model_name, operation.name) == (
        "instantevalrow",
        "excerpt_unavailable",
    )
    assert (operation.field.default, operation.field.db_default) == (False, False)
