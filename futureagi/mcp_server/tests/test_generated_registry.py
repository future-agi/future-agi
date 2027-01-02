import json
from pathlib import Path

import pytest
from django.test import override_settings
from django.urls import path, re_path

from mcp_server.generated_registry import (
    DEFAULT_MANIFEST_PATH,
    GeneratedTool,
    GeneratedToolRegistry,
    GeneratedToolRegistryError,
)
from mcp_server.tool_generation import _load_document
from tfc.ee_gating import EE_FEATURES_OSS

CATALOG_PATH = Path(__file__).resolve().parents[1] / "catalog/tools.yaml"


def test_committed_generated_registry_loads_all_tools():
    registry = GeneratedToolRegistry.from_manifest()
    manifest = json.loads(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    catalog_tools = _load_document(CATALOG_PATH)["tools"]

    all_tools = registry.list_all()
    tool_names = [tool.name for tool in all_tools]
    assert registry.count() == manifest["tool_count"] == len(manifest["tools"]) > 0
    assert registry.count() == len(catalog_tools)
    assert len(tool_names) == len(set(tool_names))
    assert set(tool_names) == {t["name"] for t in manifest["tools"]}
    assert set(tool_names) == {t["name"] for t in catalog_tools}
    for tool in all_tools:
        assert tool.group
        assert tool.input_schema.get("type") == "object"
        assert tool.request.get("method")
        assert tool.request.get("path")
        mcp_tool = tool.to_mcp_tool()
        assert mcp_tool.name == tool.name
        assert mcp_tool.inputSchema["type"] == "object"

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
        "create_prompt_with_text",
        "list_prompt_labels",
        "set_default_prompt_version",
        "delete_prompt_template",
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
    catalog_simulation_tools = {
        entry["name"]
        for entry in _load_document(CATALOG_PATH)["tools"]
        if entry["group"] == "simulation"
    }
    simulation_tools = {tool.name for tool in registry.list_by_groups(["simulation"])}
    assert simulation_tools == catalog_simulation_tools
    assert {
        "create_agent",
        "list_harness_environments",
        "create_environment_build",
        "list_environment_runs",
        "get_run_analytics",
        "create_rl_run",
        "list_rl_run_episodes",
    } <= simulation_tools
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


@pytest.mark.parametrize("names", [["NO_SUCH_SETTING"], [7], "HARNESS_ACTORS_ENABLED"])
def test_a_tool_that_needs_an_unknown_setting_is_rejected(names):
    tool = dict(_committed_tools()[0], requires_settings=names)

    with pytest.raises(GeneratedToolRegistryError, match="Unknown required setting"):
        GeneratedTool.from_dict(tool)


def test_a_tool_is_on_only_while_all_its_settings_are(settings):
    tool = GeneratedTool.from_dict(
        dict(
            _committed_tools()[0],
            requires_settings=["HARNESS_VERSIONING_ENABLED", "HARNESS_ACTORS_ENABLED"],
        )
    )
    for versioning, actors in ((True, True), (True, False), (False, True)):
        settings.HARNESS_VERSIONING_ENABLED = versioning
        settings.HARNESS_ACTORS_ENABLED = actors
        assert tool.is_switched_on() is (versioning and actors)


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
