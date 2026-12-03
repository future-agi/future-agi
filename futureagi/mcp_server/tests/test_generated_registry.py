import json

import pytest

from mcp_server.generated_registry import (
    GeneratedToolRegistry,
    GeneratedToolRegistryError,
)


def test_committed_generated_registry_loads_all_tools():
    registry = GeneratedToolRegistry.from_manifest()

    assert registry.count() == 184
    for name in ("run_sql", "get_sql_result", "cancel_sql", "get_sql_catalog"):
        assert registry.get(name).group == "observability"
    for name, group in [
        ("list_datasets", "datasets"),
        ("get_dashboard", "dashboards"),
        ("get_gateway_config", "gateway"),
    ]:
        tool = registry.get(name)
        assert tool is not None
        assert tool.group == group
    assert registry.get("missing") is None


def test_registry_returns_mcp_protocol_tools():
    registry = GeneratedToolRegistry.from_manifest()

    generated = registry.get("create_prompt_template")
    assert generated is not None
    tool = generated.to_mcp_tool()

    assert tool.name == "create_prompt_template"
    assert tool.inputSchema["type"] == "object"
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is False


def test_registry_filters_tools_by_group():
    registry = GeneratedToolRegistry.from_manifest()

    assert [tool.name for tool in registry.list_by_groups(["context"])] == [
        "whoami",
        "list_workspaces",
        "get_workspace",
    ]
    assert {tool.name for tool in registry.list_by_groups(["prompts"])} == {
        "list_prompt_templates",
        "get_prompt_template",
        "list_prompt_versions",
        "create_prompt_template",
        "update_prompt_template",
        "run_prompt",
        "get_prompt_run",
    }


def test_agents_group_matches_legacy_agents_category():
    """`agents` and `simulation` are separate opt-in groups (and OAuth scopes).

    A connection that only enabled `agents` on dev saw the legacy agents
    category: browsing agents/scenarios/executions plus running a saved test.
    The catalog must keep exposing exactly those tools under `agents`, and the
    rest of the simulate surface under `simulation`, so existing configs keep
    working after the OpenAPI migration.
    """
    registry = GeneratedToolRegistry.from_manifest()

    assert {tool.name for tool in registry.list_by_groups(["agents"])} == {
        "list_agents",
        "get_agent",
        "list_scenarios",
        "list_test_executions",
        "get_test_execution",
        "run_simulation",
    }
    assert {tool.name for tool in registry.list_by_groups(["simulation"])} == {
        "get_scenario",
        "get_test_execution_analytics",
        "create_environment_build",
        "create_agent",
        "update_agent",
        "create_agent_version",
        "create_scenario",
        "update_scenario",
        "list_simulation_tests",
        "get_simulation_test",
        "create_simulation_test",
        "list_harness_environments",
        "get_harness_environment",
        "list_environment_actors",
        "get_environment_actor",
        "validate_environment_actor",
        "create_environment_actor",
        "update_environment_actor",
        "delete_environment_actor",
        "set_environment_actor_limits",
        "accept_environment_actor_unresolved",
        "list_environment_drafts",
        "save_environment_drafts",
        "review_environment_drafts",
        "validate_environment_drafts",
        "get_environment_run_plan",
        "run_environment",
        "get_call_execution",
        "get_call_workers",
        "list_harness_scenarios",
        "list_environment_versions",
        "get_environment_source_changes",
        "validate_environment_scenarios",
        "get_scenario_validation",
        "get_running_scenario_validation",
        "archive_environment_scenario",
        "restore_environment_scenario",
        "list_scenario_revisions",
        "get_scenario_records",
        "get_environment_readiness_for_scenarios",
        "list_environment_readiness_cases",
        "get_environment_readiness",
        "recheck_environment_readiness",
        "list_certified_pairings",
    }
    assert not {tool.name for tool in registry.list_by_groups(["agents"])} & {
        tool.name for tool in registry.list_by_groups(["simulation"])
    }


def test_account_administration_is_not_exposed():
    """Org and credential administration stays out of the MCP surface.

    Minting an API key or inviting a member over MCP would let a tool call widen
    the caller's own access beyond the credential it authenticated with, so the
    catalog exposes no `users` group at all. `context` keeps the read-only
    workspace discovery an agent needs to address the right tenant.
    """
    registry = GeneratedToolRegistry.from_manifest()

    assert registry.list_by_groups(["users"]) == []
    assert registry.list_by_groups(["docs"]) == []
    for name in (
        "list_org_members",
        "invite_org_member",
        "list_api_keys",
        "create_api_key",
        "create_workspace",
        "list_workspace_members",
        "update_workspace",
    ):
        assert registry.get(name) is None


def test_registry_rejects_incorrect_manifest_count(tmp_path):
    path = tmp_path / "tools.generated.json"
    path.write_text(json.dumps({"tool_count": 1, "tools": []}), encoding="utf-8")

    with pytest.raises(GeneratedToolRegistryError, match="declares 1 tools"):
        GeneratedToolRegistry.from_manifest(path)
