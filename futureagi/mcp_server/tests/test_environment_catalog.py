"""Check MCP routing without resolving a view or dispatching any provider work."""

import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest

from mcp_server.api_executor import DjangoAPIExecutor, MCPRequestContext
from mcp_server.generated_registry import GeneratedToolRegistry

ENVIRONMENTS = "/simulate/api/harness-environments/"
ENV_ID = str(UUID(int=1))
KEY = str(UUID(int=2))
BUILD = {"agent": {"connector": "auto"}, "artifacts": {"level": "metadata-only"}}
RUN = {
    "scenario_ids": ["case-one", "case-two"],
    "agent_version_id": str(UUID(int=3)),
    "environment_version_id": str(UUID(int=4)),
    "suite_version_id": str(UUID(int=5)),
}


class CapturedRequest(Exception):
    pass


@pytest.mark.parametrize(
    "name,arguments,method,path,body",
    [
        (
            "list_harness_environments",
            {"search": "demo"},
            "GET",
            ENVIRONMENTS + "?search=demo",
            None,
        ),
        (
            "get_harness_environment",
            {"id": ENV_ID},
            "GET",
            ENVIRONMENTS + ENV_ID + "/",
            None,
        ),
        (
            "create_environment_build",
            {**BUILD, "Idempotency-Key": KEY},
            "POST",
            "/simulate/api/harness-jobs/",
            BUILD,
        ),
        (
            "run_environment",
            {"id": ENV_ID, **RUN, "idempotency_key": KEY},
            "POST",
            ENVIRONMENTS + ENV_ID + "/run/",
            RUN,
        ),
    ],
)
def test_environment_tool_request(monkeypatch, name, arguments, method, path, body):
    registry = GeneratedToolRegistry.from_manifest()
    tool = registry.get(name)
    assert tool is not None, f"Missing environment tool: {name}"
    assert tool.annotations["readOnlyHint"] is (method == "GET")
    assert tool.annotations["openWorldHint"] is (method == "POST")
    if method == "POST":
        key_name = "idempotency_key" if name == "run_environment" else "Idempotency-Key"
        assert key_name in tool.input_schema["required"]
    saved_test = registry.get("run_simulation")
    assert saved_test is not None
    assert saved_test.request["path"] == "/simulate/run-tests/{run_test_id}/execute/"

    executor = DjangoAPIExecutor()
    transport = Mock(side_effect=CapturedRequest)
    monkeypatch.setattr(executor._request_factory, "generic", transport)
    tenant = SimpleNamespace(id=UUID(int=6))
    context = MCPRequestContext(user=None, organization=tenant, workspace=tenant)
    with pytest.raises(CapturedRequest):
        executor.execute_sync(tool, arguments, context)
    args, kwargs = transport.call_args
    assert args == (method, path)
    if body is not None:
        assert json.loads(kwargs["data"]) == body
        assert kwargs["HTTP_IDEMPOTENCY_KEY"] == KEY
    else:
        assert "data" not in kwargs and "HTTP_IDEMPOTENCY_KEY" not in kwargs
