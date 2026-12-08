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
    assert tool.annotations["idempotentHint"] is True
    assert tool.annotations["openWorldHint"] is (name in SPENDING)


def test_rl_run_tool_schemas(registry):
    create = registry.get("create_rl_run")
    assert "policy" in create.input_schema["required"]
    assert "idempotency_key" in create.input_schema["required"]
    assert create.request["parameters"].get("headers") == {
        "idempotency_key": "Idempotency-Key"
    }
    assert {"env_name", "task_specs", "trials", "policy"} == set(
        create.request["parameters"]["body"]
    )

    episodes = registry.get("list_rl_run_episodes")
    assert episodes.request["parameters"]["path"] == ["run_id"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "name,arguments",
    [
        (
            "create_rl_run",
            {
                "env_name": "retail@retail_base",
                "policy": {"base_url": "https://example.invalid/v1", "api_key": "k"},
                "trials": 1,
                "idempotency_key": str(uuid4()),
            },
        ),
        ("list_rl_run_episodes", {"run_id": str(uuid4())}),
    ],
)
def test_rl_tools_refuse_oauth_without_api_key(
    registry, user, organization, workspace, name, arguments
):
    from mcp_server.api_executor import (
        APIExecutionError,
        DjangoAPIExecutor,
        MCPRequestContext,
    )

    executor = DjangoAPIExecutor()
    oauth_context = MCPRequestContext(
        user=user,
        organization=organization,
        workspace=workspace,
        api_key=None,
        oauth_scopes=frozenset({"simulation"}),
    )
    with pytest.raises(APIExecutionError) as exc_info:
        executor.execute_sync(registry.get(name), arguments, oauth_context)
    assert exc_info.value.status_code == 401


@pytest.mark.django_db
def test_rl_tools_execute_through_real_mcp_executor_with_api_key(
    registry, user, organization, workspace
):
    from accounts.models import OrgApiKey
    from mcp_server.api_executor import (
        APIExecutionError,
        DjangoAPIExecutor,
        MCPRequestContext,
    )

    key = OrgApiKey.objects.create(
        name="RL MCP test key",
        type="mcp",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    keyed_context = MCPRequestContext(
        user=user,
        organization=organization,
        workspace=workspace,
        api_key=key,
    )
    executor = DjangoAPIExecutor()

    # create_rl_run reaches RunsView -> validated_request -> rl_runs.start_run (404/422)
    with pytest.raises(APIExecutionError) as create_exc:
        executor.execute_sync(
            registry.get("create_rl_run"),
            {
                "env_name": "missing@missing_base",
                "policy": {"base_url": "https://example.invalid/v1", "api_key": "k"},
                "trials": 1,
                "idempotency_key": str(uuid4()),
            },
            keyed_context,
        )
    assert create_exc.value.status_code == 404

    # list_rl_run_episodes reaches RunEpisodesView -> rl_runs.run_of (404 run_not_found)
    with pytest.raises(APIExecutionError) as episodes_exc:
        executor.execute_sync(
            registry.get("list_rl_run_episodes"),
            {"run_id": str(uuid4())},
            keyed_context,
        )
    assert episodes_exc.value.status_code == 404
