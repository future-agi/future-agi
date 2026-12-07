"""Contract coverage for RL run MCP tools."""

from uuid import uuid4

import pytest
from django.urls import resolve

from mcp_server.generated_registry import GeneratedToolRegistry

RL_RUNS = "/simulate/api/rl/v1/runs/"

TOOLS = [
    ("create_rl_run", "POST", RL_RUNS),
    ("list_rl_run_episodes", "GET", RL_RUNS + "{run_id}/episodes/"),
]

NAMES = {name for name, _, _ in TOOLS}
READS = {"list_rl_run_episodes"}
SPENDING = {"create_rl_run"}


@pytest.fixture(scope="module")
def registry():
    return GeneratedToolRegistry.from_manifest()


def test_rl_tools_are_in_simulation_group(registry):
    assert NAMES <= {tool.name for tool in registry.list_by_groups(["simulation"])}


@pytest.mark.parametrize("name,method,path", TOOLS)
def test_rl_tools_reuse_mounted_operations(registry, name, method, path):
    tool = registry.get(name)
    assert tool is not None
    assert tool.request["method"] == method
    assert tool.request["path"] == path
    assert tool.is_available()

    concrete = path
    for field in tool.request["parameters"]["path"]:
        concrete = concrete.replace("{" + field + "}", str(uuid4()))
    match = resolve(concrete)
    view = match.func
    assert (getattr(view, "cls", None) or getattr(view, "view_class", None)) is not None


@pytest.mark.parametrize("name", sorted(NAMES))
def test_rl_access_and_annotations(registry, name):
    tool = registry.get(name)
    assert tool is not None
    assert tool.annotations["readOnlyHint"] is (name in READS)
    assert tool.annotations["destructiveHint"] is False
    assert tool.annotations["idempotentHint"] is (name in READS)
    assert tool.annotations["openWorldHint"] is (name in SPENDING)


def test_rl_run_tool_schemas(registry):
    create = registry.get("create_rl_run")
    assert "policy" in create.input_schema["required"]
    assert {"env_name", "task_specs", "trials", "policy"} == set(
        create.request["parameters"]["body"]
    )

    episodes = registry.get("list_rl_run_episodes")
    assert episodes.request["parameters"]["path"] == ["run_id"]
