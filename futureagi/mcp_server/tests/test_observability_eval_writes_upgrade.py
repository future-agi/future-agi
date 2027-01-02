"""Upgrade keeps the online-eval write tools on existing MCP connections.

The five online-eval write tools moved from ``observability`` into the new
``observability_eval_writes`` group. Migration 0009 adds that group to every
stored tool config that has ``observability`` on when the migration runs, so a
connection made before the split keeps the tools it had. Its OAuth sign-in
keeps them too: see test_oauth_sign_in_from_v168.py.
"""

from importlib import import_module

import pytest
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from mcp_server.models.connection import MCPConnection
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.usage_helpers import get_enabled_tools

migration = import_module(
    "mcp_server.migrations.0009_enable_observability_eval_writes_group"
)

EVAL_WRITE_TOOLS = {
    "create_eval_task",
    "update_eval_task",
    "create_eval_config",
    "pause_eval_task",
    "resume_eval_task",
}


@pytest.fixture
def migrate_groups():
    historical_apps = (
        MigrationLoader(connection)
        .project_state([("mcp_server", "0008_oauth_access_revocation")])
        .apps
    )

    def run():
        with connection.schema_editor(atomic=False) as editor:
            migration.enable_observability_eval_writes_group(historical_apps, editor)

    return run


@pytest.mark.django_db
@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize(
    "before,after",
    [
        (
            ["context", "observability"],
            ["context", "observability", "observability_eval_writes"],
        ),
        (
            ["observability", "observability_eval_writes"],
            ["observability", "observability_eval_writes"],
        ),
        # Observability turned off: the eval write tools do not appear.
        (["context", "datasets"], ["context", "datasets"]),
        ([], []),
    ],
)
def test_upgrade_adds_eval_writes_only_where_observability_is_on(
    mcp_connection, migrate_groups, before, after, deleted
):
    configs = MCPToolGroupConfig._base_manager.filter(connection=mcp_connection)
    configs.update(
        enabled_groups=before, disabled_tools=["list_projects"], deleted=deleted
    )

    migrate_groups()
    migrate_groups()  # Safe when a non-atomic migration is resumed.

    config = configs.get()
    assert config.enabled_groups == after
    assert config.disabled_tools == ["list_projects"]
    assert config.deleted == deleted


@pytest.mark.django_db
def test_upgraded_connection_still_lists_eval_write_tools(
    mcp_connection, migrate_groups
):
    configs = MCPToolGroupConfig._base_manager.filter(connection=mcp_connection)
    # A connection saved before the split, with one eval write tool turned off.
    configs.update(
        enabled_groups=["context", "observability"],
        disabled_tools=["pause_eval_task"],
    )
    connections = MCPConnection._base_manager.filter(pk=mcp_connection.pk)
    assert not EVAL_WRITE_TOOLS & get_enabled_tools(connections.get())

    migrate_groups()

    enabled = get_enabled_tools(connections.get())
    assert EVAL_WRITE_TOOLS - {"pause_eval_task"} <= enabled
    assert "pause_eval_task" not in enabled


@pytest.mark.django_db
def test_a_new_connection_gets_the_eval_writes_group(mcp_connection):
    config = MCPToolGroupConfig._base_manager.get(connection=mcp_connection)
    assert "observability_eval_writes" in config.enabled_groups
