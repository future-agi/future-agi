import importlib
from pathlib import Path

from django.db import migrations

from simulate.models.agent_setup import (
    AgentBehaviourUnit,
    AgentTelephony,
    AgentTool,
    AgentVersionSetup,
)
from tracer.services.trajectdb.cdc_bootstrap import target_statements

MIGRATION = importlib.import_module("simulate.migrations.0098_agent_version_setup")


def test_migration_only_creates_the_four_tables():
    operations = MIGRATION.Migration.operations

    assert all(
        isinstance(operation, migrations.CreateModel) for operation in operations
    )
    assert sorted(operation.name for operation in operations) == [
        "AgentBehaviourUnit",
        "AgentTelephony",
        "AgentTool",
        "AgentVersionSetup",
    ]
    assert MIGRATION.Migration.dependencies == [
        ("simulate", "0097_merge_selected_runs_environment_v3")
    ]


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def test_setup_tables_are_in_no_mirror_list():
    tables = [
        model._meta.db_table
        for model in (AgentVersionSetup, AgentBehaviourUnit, AgentTool, AgentTelephony)
    ]
    mirrored = target_statements()

    assert mirrored
    assert [table for table in tables if table in mirrored] == []
