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
    assert "env_name" in create.input_schema["required"]
    assert "idempotency_key" in create.input_schema["required"]
    assert create.request["parameters"].get("headers") == {
        "idempotency_key": "Idempotency-Key"
    }
    assert {
        "env_name",
        "task_specs",
        "trials",
        "parallelism",
        "policy",
        "lock_id",
        "release_digest",
        "training_run",
        "round",
        "checkpoint",
        "max_credits",
        "harness",
    } == set(create.request["parameters"]["body"])
    trials_schema = create.input_schema["properties"]["trials"]
    assert trials_schema["minimum"] == 1
    assert trials_schema["maximum"] == 20

    episodes = registry.get("list_rl_run_episodes")
    assert episodes.request["parameters"]["path"] == ["run_id"]
    assert "include_tool_calls" not in episodes.input_schema["properties"]
    assert "include_tool_calls" not in episodes.request["parameters"]["query"]
    assert set(episodes.request["parameters"]["query"]) == {
        "finished",
        "limit",
        "offset",
    }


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
    assert exc_info.value.status_code == 403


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
    assert create_exc.value.data["error"] == "environment_not_found"

    # list_rl_run_episodes reaches RunEpisodesView -> rl_runs.run_of (404 run_not_found)
    with pytest.raises(APIExecutionError) as episodes_exc:
        executor.execute_sync(
            registry.get("list_rl_run_episodes"),
            {"run_id": str(uuid4())},
            keyed_context,
        )
    assert episodes_exc.value.status_code == 404
    assert episodes_exc.value.data["error"] == "run_not_found"


@pytest.mark.django_db
def test_create_rl_run_records_rl_api_key_id_for_revocation(
    registry, user, organization, workspace, settings, monkeypatch
):
    from accounts.models import OrgApiKey
    from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
    from simulate.models import HostedHarnessJob
    from simulate.models.harness_versioning import HashKind
    from simulate.tests.test_harness_versioning_backfill import _RealisticStorage
    from simulate.tests.test_rl_front_door import published_lock
    from tfc.utils import storage_client

    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example"
    fake_storage = _RealisticStorage()
    monkeypatch.setattr(storage_client, "_client", fake_storage)
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "simulate.services.rl_sessions.require_rl_usage",
        lambda *args, **kwargs: None,
    )

    lock = published_lock(user, workspace, fake_storage, monkeypatch)
    env = lock.environment
    env.name = "retail-mcp-test"
    payload = dict(env.payload)
    payload["agent"] = {"connector": "auto", "config": {}, "secret_refs": {}}
    env.payload = payload
    env.stage_outputs = [
        *(env.stage_outputs or []),
        {"kind": "contract", "data": {"modality": "text"}},
    ]
    env.save(update_fields=["name", "payload", "stage_outputs", "updated_at"])
    for version in (lock.environment_version, lock.suite_version):
        version.hash_kind = HashKind.TREE_V1
        version.save(update_fields=["hash_kind"])

    key = OrgApiKey.objects.create(
        name="RL revocation test key",
        type="mcp",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace, api_key=key
    )
    result = DjangoAPIExecutor().execute_sync(
        registry.get("create_rl_run"),
        {
            "env_name": env.name,
            "policy": {
                "base_url": "https://trainer.example.com/v1",
                "api_key": "sk-test",
            },
            "trials": 1,
            "idempotency_key": str(uuid4()),
            "lock_id": str(lock.id),
            "release_digest": lock.environment_version.hash,
        },
        context,
    )
    run = HostedHarnessJob.no_workspace_objects.get(id=result["run_id"])
    assert run.payload["metadata"]["rl_api_key_id"] == str(key.id)

    with pytest.raises(Exception) as exc_info:
        DjangoAPIExecutor().execute_sync(
            registry.get("create_rl_run"),
            {
                "env_name": env.name,
                "policy": {
                    "base_url": "https://trainer.example.com/v1",
                    "api_key": "sk-test",
                },
                "trials": 1,
                "idempotency_key": str(uuid4()),
                "lock_id": str(uuid4()),
            },
            context,
        )
    assert exc_info.value.status_code == 409
    assert "is not on locked version" in str(exc_info.value)


def test_rl_tools_require_api_key_in_catalog(registry):
    for name in sorted(NAMES):
        assert registry.get(name).requires_api_key is True


def test_falcon_ai_skips_requires_api_key_tools():
    from ai_tools.generated import register_generated_tools
    from ai_tools.registry import ToolRegistry

    target = ToolRegistry()
    register_generated_tools(target=target)
    for name in sorted(NAMES):
        assert target.get(name) is None


@pytest.mark.django_db
def test_enabled_tools_for_context_hides_requires_api_key_without_key(
    user, organization, workspace
):
    from accounts.models import OrgApiKey
    from mcp_server.api_executor import MCPRequestContext
    from mcp_server.mcp_app import _enabled_tools_for_context

    _, without_key = _enabled_tools_for_context(
        MCPRequestContext(user=user, organization=organization, workspace=workspace)
    )
    assert not (NAMES & without_key)

    key = OrgApiKey.objects.create(
        name="RL context key",
        type="mcp",
        user=user,
        api_key=f"test-{uuid4()}",
        secret_key=f"test-{uuid4()}",
        organization=organization,
        workspace=workspace,
    )
    _, with_key = _enabled_tools_for_context(
        MCPRequestContext(
            user=user, organization=organization, workspace=workspace, api_key=key
        )
    )
    assert NAMES <= with_key


@pytest.mark.django_db
def test_transport_views_list_and_refuse_requires_api_key_without_org_api_key(
    user, organization, workspace
):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from mcp_server.views.transport import MCPToolCallView, MCPToolListView

    factory = APIRequestFactory()

    list_req = factory.get("/mcp/tools/")
    list_req.organization = organization
    list_req.workspace = workspace
    force_authenticate(list_req, user=user)
    list_resp = MCPToolListView.as_view()(list_req)
    assert list_resp.status_code == 200
    listed_names = {t["name"] for t in list_resp.data["result"]["tools"]}
    assert NAMES <= listed_names

    call_req = factory.post(
        "/mcp/tools/call/",
        {"tool_name": "list_rl_run_episodes", "params": {"run_id": str(uuid4())}},
        format="json",
    )
    call_req.organization = organization
    call_req.workspace = workspace
    force_authenticate(call_req, user=user)
    call_resp = MCPToolCallView.as_view()(call_req)
    assert call_resp.status_code == 403


@pytest.mark.django_db
def test_executor_blocks_any_requires_api_key_tool_without_key(
    registry, user, organization, workspace
):
    from dataclasses import replace

    from mcp_server.api_executor import (
        APIExecutionError,
        DjangoAPIExecutor,
        MCPRequestContext,
    )

    non_rl_tool = replace(registry.get("whoami"), requires_api_key=True)
    context = MCPRequestContext(
        user=user, organization=organization, workspace=workspace, api_key=None
    )
    with pytest.raises(APIExecutionError) as exc_info:
        DjangoAPIExecutor().execute_sync(non_rl_tool, {}, context)
    assert exc_info.value.status_code == 403


@pytest.mark.django_db
def test_trainer_view_refuses_authenticated_caller_without_org_api_key(user):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from simulate.views.rl_front_door import RunEpisodesView

    factory = APIRequestFactory()
    request = factory.get(f"/simulate/api/rl/v1/runs/{uuid4()}/episodes/")
    force_authenticate(request, user=user)
    response = RunEpisodesView.as_view()(request, run_id=str(uuid4()))
    assert response.status_code == 403


def test_list_rl_run_episodes_omits_episode_transcripts(registry):
    from rest_framework.response import Response

    from mcp_server.api_executor import DjangoAPIExecutor

    tool = registry.get("list_rl_run_episodes")
    assert tool.response == {"unwrap": None, "omit": ["episodes.transcript"]}

    payload = {
        "run_id": str(uuid4()),
        "state": "finished",
        "episodes": [
            {
                "episode_id": str(uuid4()),
                "task_spec": "t1",
                "trial_index": 0,
                "finished": True,
                "reward": 1.0,
                "transcript": [{"role": "user", "content": "huge transcript"}],
            }
        ],
    }
    normalized = DjangoAPIExecutor._normalize_response(tool, Response(payload))
    assert "transcript" not in normalized["episodes"][0]
    assert normalized["episodes"][0]["reward"] == 1.0
