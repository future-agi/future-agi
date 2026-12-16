import json

import pytest
from django.test import override_settings
from django.urls import path, re_path

from mcp_server.generated_registry import (
    DEFAULT_MANIFEST_PATH,
    GeneratedTool,
    GeneratedToolRegistry,
    GeneratedToolRegistryError,
)
from tfc.ee_gating import EE_FEATURES_OSS


def test_committed_generated_registry_loads_all_tools():
    registry = GeneratedToolRegistry.from_manifest()

    assert registry.count() == 249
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
    category: browsing agents and their runs (test executions). The legacy
    scenario, saved-test and run-detail tools are retired; the environment run
    tools replace them under `simulation`, with the rest of the simulate
    surface, so existing configs keep working after the OpenAPI migration.
    """
    registry = GeneratedToolRegistry.from_manifest()

    assert {tool.name for tool in registry.list_by_groups(["agents"])} == {
        "list_agents",
        "get_agent",
        "list_test_executions",
    }
    assert {tool.name for tool in registry.list_by_groups(["simulation"])} == {
        "create_agent",
        "update_agent",
        "archive_agent",
        "list_integration_connections",
        "list_source_repositories",
        "list_source_branches",
        "scan_agent_source",
        "get_agent_scan",
        "connect_agent",
        "get_agent_reading",
        "confirm_agent_found_check",
        "change_agent_version",
        "list_agent_versions",
        "get_agent_version",
        "get_agent_version_values",
        "retry_agent_version",
        "discard_agent_version",
        "set_production_version",
        "list_agent_runs",
        "get_build_preflight",
        "find_connected_agent",
        "check_agent_version_compatibility",
        "get_agent_connect_availability",
        "get_agent_version_code_tree",
        "get_agent_version_code_file",
        "list_agent_version_code_changes",
        "compare_agent_version_code",
        "get_agent_version_code_patches",
        "list_harness_environments",
        "create_environment_build",
        "get_environment_build",
        "cancel_environment_build",
        "get_harness_environment",
        "preflight_environment_build",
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
        "get_scenario_records",
        "list_scenario_revisions",
        "get_environment_readiness",
        "get_environment_readiness_for_scenarios",
        "list_environment_readiness_cases",
        "recheck_environment_readiness",
        "list_certified_pairings",
        "create_environment_agent_version",
        "retry_environment_agent_version",
        "discard_environment_agent_version",
        "set_environment_default_version",
        "get_environment_version_diff",
        "list_suite_version_members",
        "set_environment_agent_policy",
        "preview_environment_lock",
        "lock_environment_versions",
        "unlock_environment_version",
        "list_environment_nudges",
        "answer_environment_nudge",
        "stop_environment_nudge",
        "amend_environment_scenarios",
        "get_scenario_coverage",
        "get_scenario_starting_records",
        "rework_scenario_starting_record",
        "decide_environment_draft_changes",
        "discard_environment_draft",
        "get_environment_design_review",
        "edit_environment_design",
        "undo_environment_design_edit",
        "get_environment_design_impact",
        "approve_environment_design",
        "retry_environment_design_source",
        "remove_environment_design_source",
        "discard_environment_design",
        "get_scratch_design_edits",
        "edit_scratch_design",
        "undo_scratch_design_edit",
        "get_scratch_design_impact",
        "approve_scratch_design",
        "retry_environment_build",
        "list_environment_scenario_tags",
        "change_environment_scenario_tags",
        "set_scenario_tags",
        "list_environment_runs",
        "list_run_calls",
        "get_run_analytics",
        "get_run_reliability",
        "get_run_trial_routes",
        "get_run_call_traces",
        "compare_environment_runs",
        "add_run_evaluation",
        "rerun_run_evaluations",
        "create_rl_run",
        "list_rl_run_episodes",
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


def _committed_tools():
    manifest = json.loads(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    return manifest["tools"]


def test_every_catalog_entitlement_is_a_gated_feature():
    entitlements = {t["entitlement"] for t in _committed_tools() if "entitlement" in t}

    assert entitlements
    assert entitlements <= EE_FEATURES_OSS


@pytest.mark.parametrize("entitlement", ["no_such_feature", "Fix_My_Agent", 7])
def test_a_tool_with_an_unknown_entitlement_is_rejected(entitlement):
    tool = dict(_committed_tools()[0], entitlement=entitlement)

    with pytest.raises(GeneratedToolRegistryError, match="Unknown tool entitlement"):
        GeneratedTool.from_dict(tool)


def test_a_tool_with_a_gated_entitlement_keeps_it():
    tool = dict(_committed_tools()[0], entitlement="fix_my_agent")

    assert GeneratedTool.from_dict(tool).entitlement == "fix_my_agent"


CLOUD_ONLY_TOOLS = {"get_usage_overview"}


def test_every_catalog_tool_route_is_mounted():
    registry = GeneratedToolRegistry.from_manifest()

    unmounted = {tool.name for tool in registry.list_all() if not tool.is_available()}

    assert unmounted <= CLOUD_ONLY_TOOLS


urlpatterns = [
    re_path(r"^things/(?P<kind>alpha|beta)/(?P<number>[0-9]+)/$", lambda r: None),
    path("items/<slug:key>/<uuid:item_id>/", lambda r: None),
]


def _tool(route):
    return GeneratedTool(
        name="probe",
        description="",
        group="context",
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string"},
                "number": {"type": "integer"},
                "key": {"type": "string"},
                "item_id": {"type": "string"},
            },
        },
        annotations={},
        request={"method": "GET", "path": route},
        response={},
        source={},
    )


@pytest.mark.parametrize(
    "route,mounted",
    [
        ("/things/{kind}/{number}/", True),
        ("/items/{key}/{item_id}/", True),
        ("/things/{kind}/", False),
        ("/items/{key}/", False),
    ],
)
def test_availability_follows_route_shape_not_param_values(route, mounted):
    with override_settings(ROOT_URLCONF=__name__):
        assert _tool(route).is_available() is mounted
