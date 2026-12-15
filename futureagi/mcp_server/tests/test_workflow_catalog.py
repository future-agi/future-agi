"""Contract and routing coverage for the MCP workflow expansion."""

import json
import re
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from django.urls import resolve
from jsonschema import Draft7Validator

from mcp_server.generated_registry import GeneratedToolRegistry
from mcp_server.tool_generation import ToolGenerationError, generate_tool_manifest

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = ROOT / "api_contracts/openapi/swagger.json"
CATALOG = Path(__file__).resolve().parents[1] / "catalog/tools.yaml"
MANIFEST = Path(__file__).resolve().parents[1] / "catalog/tools.generated.json"

OPERATIONS = [
    (
        "create_dataset_column",
        "POST",
        "/model-hub/develops/{dataset_id}/add_static_column/",
    ),
    (
        "rename_dataset_column",
        "PUT",
        "/model-hub/develops/{dataset_id}/update_column_name/{column_id}/",
    ),
    (
        "configure_dataset_evaluation",
        "POST",
        "/model-hub/develops/{dataset_id}/add_user_eval/",
    ),
    (
        "list_dataset_evaluations",
        "GET",
        "/model-hub/develops/{dataset_id}/get_evals_list/",
    ),
    ("add_dataset_prompt", "POST", "/model-hub/develops/add_run_prompt_column/"),
    ("update_dataset_prompt", "POST", "/model-hub/develops/edit_run_prompt_column/"),
    ("run_dataset_prompts", "POST", "/model-hub/run-prompt-for-rows/"),
    (
        "get_dataset_prompt_stats",
        "GET",
        "/model-hub/dataset/{dataset_id}/run-prompt-stats/",
    ),
    ("get_prompt_run", "GET", "/model-hub/prompt-templates/{id}/get-run-status/"),
    ("create_agent", "POST", "/simulate/agent-definitions/create/"),
    ("update_agent", "PUT", "/simulate/agent-definitions/{agent_id}/edit/"),
    ("archive_agent", "DELETE", "/simulate/agent-definitions/{agent_id}/delete/"),
    ("list_integration_connections", "GET", "/integrations/connections/"),
    (
        "list_source_repositories",
        "GET",
        "/integrations/connections/{connection_id}/repositories/",
    ),
    (
        "list_source_branches",
        "GET",
        "/integrations/connections/{connection_id}/repositories/{repository_id}/branches/",
    ),
    ("connect_agent", "POST", "/simulate/agents/connect/"),
    (
        "change_agent_version",
        "POST",
        "/simulate/agent-definitions/{agent_id}/versions/change/",
    ),
    ("list_agent_versions", "GET", "/simulate/agent-definitions/{agent_id}/versions/"),
    (
        "get_agent_version",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/",
    ),
    (
        "set_production_version",
        "POST",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/production/",
    ),
    (
        "get_build_preflight",
        "GET",
        "/simulate/agent-definitions/{agent_id}/build-preflight/",
    ),
    ("preflight_environment_build", "POST", "/simulate/api/harness-jobs/preflight/"),
    ("create_environment_build", "POST", "/simulate/api/harness-jobs/"),
    ("get_environment_build", "GET", "/simulate/api/harness-jobs/{id}/"),
    ("cancel_environment_build", "POST", "/simulate/api/harness-jobs/{id}/cancel/"),
    ("scan_agent_source", "POST", "/simulate/agents/scan/"),
    ("get_agent_scan", "GET", "/simulate/agents/scan/{scan_id}/"),
    (
        "confirm_agent_found_check",
        "POST",
        "/simulate/agent-definitions/{agent_id}/found-check/",
    ),
    (
        "create_environment_agent_version",
        "POST",
        "/simulate/api/harness-environments/{id}/versions/agent/",
    ),
    (
        "amend_environment_scenarios",
        "POST",
        "/simulate/api/harness-jobs/{id}/scenarios/amend/",
    ),
    (
        "list_environment_runs",
        "GET",
        "/simulate/run-tests/{run_test_id}/executions/",
    ),
    (
        "list_run_calls",
        "GET",
        "/simulate/v3/test-executions/{test_execution_id}/calls/",
    ),
    ("find_connected_agent", "GET", "/simulate/agents/connected/"),
    (
        "check_agent_version_compatibility",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/compatibility/",
    ),
    (
        "get_agent_connect_availability",
        "GET",
        "/simulate/agents/connect/availability/",
    ),
    (
        "get_agent_version_code_tree",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/tree/",
    ),
    (
        "get_agent_version_code_file",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/file/",
    ),
    (
        "list_agent_version_code_changes",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/changes/",
    ),
    (
        "compare_agent_version_code",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/compare/",
    ),
    (
        "get_agent_version_code_patches",
        "GET",
        "/simulate/agent-definitions/{agent_id}/versions/{version_id}/code/compare/patches/",
    ),
    (
        "get_environment_design_review",
        "GET",
        "/simulate/api/harness-environments/{id}/design-review/",
    ),
    (
        "edit_environment_design",
        "POST",
        "/simulate/api/harness-environments/{environment_id}/design-review/edits/",
    ),
    (
        "undo_environment_design_edit",
        "DELETE",
        "/simulate/api/harness-environments/{id}/design-review/edits/{edit_id}/",
    ),
    (
        "get_environment_design_impact",
        "GET",
        "/simulate/api/harness-environments/{environment_id}/design-review/impact/",
    ),
    (
        "approve_environment_design",
        "POST",
        "/simulate/api/harness-environments/{id}/design-review/approve/",
    ),
    (
        "retry_environment_design_source",
        "POST",
        "/simulate/api/harness-environments/{id}/design-review/sources/retry/",
    ),
    (
        "remove_environment_design_source",
        "POST",
        "/simulate/api/harness-environments/{id}/design-review/sources/remove/",
    ),
    (
        "discard_environment_design",
        "POST",
        "/simulate/api/harness-environments/{id}/design-review/discard/",
    ),
    (
        "get_scratch_design_edits",
        "GET",
        "/simulate/api/harness-environments/{id}/design-edits/",
    ),
    (
        "edit_scratch_design",
        "POST",
        "/simulate/api/harness-environments/{id}/design-edits/edits/",
    ),
    (
        "undo_scratch_design_edit",
        "DELETE",
        "/simulate/api/harness-environments/{id}/design-edits/edits/{edit_id}/",
    ),
    (
        "get_scratch_design_impact",
        "GET",
        "/simulate/api/harness-environments/{id}/design-edits/impact/",
    ),
    (
        "approve_scratch_design",
        "POST",
        "/simulate/api/harness-environments/{id}/design-edits/approve/",
    ),
    (
        "retry_environment_build",
        "POST",
        "/simulate/api/harness-environments/{id}/build/retry/",
    ),
    (
        "list_environment_scenario_tags",
        "GET",
        "/simulate/api/harness-environments/{environment_id}/scenario-tags/",
    ),
    (
        "change_environment_scenario_tags",
        "POST",
        "/simulate/api/harness-environments/{environment_id}/scenario-tags/change/",
    ),
    (
        "set_scenario_tags",
        "PUT",
        "/simulate/api/harness-environments/{environment_id}/scenario-tags/scenarios/{scenario_key}/",
    ),
    ("update_eval_task", "PATCH", "/tracer/eval-task/update_eval_task/"),
    ("pause_eval_task", "POST", "/tracer/eval-task/pause_eval_task/"),
    ("resume_eval_task", "POST", "/tracer/eval-task/unpause_eval_task/"),
]


@pytest.mark.parametrize("name,method,path", OPERATIONS)
def test_workflow_tools_reuse_existing_operations(name, method, path):
    tool = GeneratedToolRegistry.from_manifest().get(name)
    assert tool.request["method"] == method
    assert tool.request["path"] == path
    assert tool.is_available()
    concrete = path
    for field in tool.request["parameters"]["path"]:
        if field == "edit_id":
            value = uuid4().hex
        elif field == "repository_id":
            value = "12345"
        else:
            value = str(uuid4())
        concrete = concrete.replace("{" + field + "}", value)
    match = resolve(concrete)
    view = match.func
    actions = getattr(view, "actions", {})
    cls = getattr(view, "cls", None) or getattr(view, "view_class", None)
    assert method.lower() in actions or hasattr(cls, method.lower())
    assert tool.annotations["readOnlyHint"] is (method == "GET")


def test_execution_arguments_and_safety_hints():
    tools = {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT, CATALOG)["tools"]
    }
    assert (
        "template_version" in tools["get_prompt_run"]["request"]["parameters"]["query"]
    )
    for name in ("pause_eval_task", "resume_eval_task"):
        assert "eval_task_id" in tools[name]["request"]["parameters"]["query"]
    update = tools["update_eval_task"]
    assert update["annotations"]["destructiveHint"] is True
    assert update["annotations"]["idempotentHint"] is False
    # Rerunning an eval task dispatches work to external model providers.
    assert update["annotations"]["openWorldHint"] is True
    assert tools["run_prompt"]["annotations"]["openWorldHint"] is True
    assert tools["get_prompt_run"]["annotations"]["openWorldHint"] is False
    # PATCH bodies are partial; path-less custom PATCH still exposes the
    # fields without copying the create serializer's required list.
    assert {"eval_task_id", "edit_type"} <= set(update["inputSchema"]["properties"])
    assert "eval_task_id" not in update["inputSchema"].get("required", [])
    assert {"run_prompt_ids"} <= set(
        tools["run_dataset_prompts"]["inputSchema"]["required"]
    )
    environment = tools["create_environment_build"]
    assert {"agent", "artifacts", "Idempotency-Key"} <= set(
        environment["inputSchema"]["required"]
    )
    assert environment["request"]["parameters"]["header"] == ["Idempotency-Key"]
    key = environment["inputSchema"]["properties"]["Idempotency-Key"]
    assert key["format"] == "uuid"
    assert "fresh UUID" in key["description"]
    for tool in tools.values():
        schema = tool["inputSchema"]["properties"]
        for header in tool["request"]["parameters"].get("header", []):
            assert schema[header]["format"] == "uuid", tool["name"]
    assert "Idempotency-Key" not in environment["request"]["parameters"]["body"]
    assert environment["annotations"]["openWorldHint"] is True
    change = tools["change_agent_version"]
    assert {"agent_id", "kind"} <= set(change["inputSchema"]["required"])
    assert {"prompt", "settings", "archive_artifact_id", "secret_values"} <= set(
        change["request"]["parameters"]["body"]
    )
    assert "remove_names" in change["request"]["parameters"]["body"]


@pytest.mark.parametrize("hint", ["false", 0, None, {}])
def test_invalid_idempotency_override_fails_generation(tmp_path, hint):
    catalog = {
        "tools": [
            {
                "name": "invalid_hint",
                "group": "context",
                "description": "Invalid hint",
                "operation": {"method": "GET", "path": "/accounts/user-info/"},
                "idempotent": hint,
            }
        ]
    }
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps(catalog))
    with pytest.raises(ToolGenerationError, match="Invalid idempotent hint"):
        generate_tool_manifest(CONTRACT, path)


def test_workflow_schemas_accept_real_nested_payloads():
    tools = {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT, CATALOG)["tools"]
    }
    identifier = str(uuid4())
    payloads = {
        "add_dataset_prompt": {
            "dataset_id": identifier,
            "name": "answer",
            "config": {
                "model": "test-model",
                "messages": [{"role": "user", "content": "{{question}}"}],
                "run_prompt_config": {"temperature": None},
                "response_format": {"type": "text"},
            },
        },
        "configure_dataset_evaluation": {
            "dataset_id": identifier,
            "name": "quality",
            "template_id": identifier,
            "config": {"text": "question"},
            "run": False,
        },
        "run_dataset_prompts": {
            "run_prompt_ids": [identifier],
            "row_ids": [],
            "selected_all_rows": True,
        },
        "create_agent": {
            "agent_name": "Support",
            "agent_type": "text",
            "commit_message": "Initial",
        },
        "change_agent_version": {
            "agent_id": identifier,
            "kind": "manual",
            "prompt": "Answer in one sentence.",
        },
        "create_environment_build": {
            "Idempotency-Key": identifier,
            "schema_version": "futureagi.harness-job.v1",
            "scenario_count": 10,
            "artifacts": {"level": "full"},
            "source": {
                "kind": "github",
                "repository": "acme/support-agent",
                "ref": "main",
                "visibility": "public",
            },
            "agent": {"connector": "auto", "config": {}, "secret_refs": {}},
            "metadata": {
                "name": "support-agent",
                "authoring_key": "support-agent",
                "agent_definition_id": identifier,
                "agent_version_id": identifier,
            },
        },
        "get_prompt_run": {"id": identifier, "template_version": "v1"},
    }
    for name, payload in payloads.items():
        validator = Draft7Validator(tools[name]["inputSchema"])
        assert not list(validator.iter_errors(payload)), name
        assert not validator.is_valid({**payload, "unexpected_field": True}), name


PLATFORM_BUILD_BODIES = {
    "livekit": {
        "agent": {
            "connector": "livekit",
            "mode": "connect_only",
            "config": {
                "agent_name": "support-agent",
                "livekit_url": "wss://support.livekit.cloud",
                "target_system_prompt": "You are a support agent.",
            },
            "secret_refs": {},
            "call_direction": "inbound",
        },
        "credential_values": {
            "LIVEKIT_API_KEY": "key",
            "LIVEKIT_API_SECRET": "secret",
        },
    },
    "vapi": {
        "agent": {
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"assistant_id": "assistant-1"},
            "secret_refs": {},
            "call_direction": "inbound",
        },
        "credential_values": {"VAPI_API_KEY": "key"},
    },
    "phone": {
        "agent": {
            "connector": "phone",
            "mode": "connect_only",
            "config": {
                "phone_number": "+14155550100",
                "target_system_prompt": "You are a support agent.",
                "inbound": True,
                "target_speaks_first": False,
            },
            "secret_refs": {},
            "call_direction": "inbound",
        },
    },
}


@pytest.mark.parametrize("provider", sorted(PLATFORM_BUILD_BODIES))
def test_environment_build_tools_accept_the_platform_body(provider):
    tools = {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT, CATALOG)["tools"]
    }
    body = {
        "schema_version": "futureagi.harness-job.v1",
        "scenario_count": 10,
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
        },
        "metadata": {"name": "support-agent", "authoring_key": "support-agent"},
        **PLATFORM_BUILD_BODIES[provider],
    }
    preflight = tools["preflight_environment_build"]
    create = tools["create_environment_build"]
    for tool, payload in (
        (preflight, body),
        (create, {**body, "Idempotency-Key": str(uuid4())}),
    ):
        validator = Draft7Validator(tool["inputSchema"])
        assert not list(validator.iter_errors(payload)), tool["name"]
        assert "source" not in tool["inputSchema"].get("required", [])
    assert preflight["annotations"]["openWorldHint"] is True
    assert preflight["annotations"]["idempotentHint"] is True
    assert not preflight["request"]["parameters"].get("header")
    assert "credential_values" in preflight["request"]["parameters"]["body"]
    assert "credential_values" in create["request"]["parameters"]["body"]


RETIRED_LEGACY_PATHS = [
    re.compile(r"^/simulate/agent-definitions/\{agent_id\}/versions/create/$"),
    re.compile(
        r"^/simulate/agent-definitions/\{agent_id\}/versions/\{version_id\}/"
        r"(activate|restore)/$"
    ),
    re.compile(r"^/simulate/(api/)?scenarios/"),
    re.compile(r"^/simulate/(api/)?run-tests/"),
    re.compile(r"^/simulate/test-executions/\{test_execution_id\}/(analytics/)?$"),
]
ENVIRONMENT_RUN_READS = {"/simulate/run-tests/{run_test_id}/executions/"}


def _catalog_entries():
    return yaml.safe_load(CATALOG.read_text())["tools"]


@pytest.mark.parametrize("entry", _catalog_entries(), ids=lambda entry: entry["name"])
def test_no_tool_targets_a_retired_legacy_simulation_endpoint(entry):
    path = entry["operation"]["path"]
    if path in ENVIRONMENT_RUN_READS:
        assert entry["operation"]["method"] == "GET", entry["name"]
        return
    assert not any(pattern.match(path) for pattern in RETIRED_LEGACY_PATHS), (
        f"{entry['name']} targets the retired endpoint {path}"
    )


def test_agent_versions_are_made_through_the_version_engine():
    entries = {entry["name"]: entry for entry in _catalog_entries()}
    assert entries["change_agent_version"]["operation"] == {
        "method": "POST",
        "path": "/simulate/agent-definitions/{agent_id}/versions/change/",
    }
    for retired in (
        "create_agent_version",
        "create_scenario",
        "create_simulation_test",
        "run_simulation",
        "get_test_execution",
        "get_test_execution_analytics",
        "create_environment",
    ):
        assert retired not in entries


def test_a_registered_agent_is_described_as_buildable_once_connected():
    generated = {
        tool["name"]: tool["description"]
        for tool in generate_tool_manifest(CONTRACT, CATALOG)["tools"]
    }
    served = {
        tool["name"]: tool["description"]
        for tool in json.loads(MANIFEST.read_text())["tools"]
    }
    register, build = generated["create_agent"], generated["create_environment_build"]

    for name in ("create_agent", "create_environment_build"):
        assert served[name] == generated[name], name
    assert "cannot be built into a test environment" not in register
    assert "agent version body once get_build_preflight is ok" in register
    assert "version_not_buildable" in register
    assert "or with create_agent" in build


SHARED_OPERATIONS = {
    ("GET", "/tracer/dashboard/metrics/"): {
        "list_trace_properties",
        "list_dashboard_metrics",
    },
}


def test_no_two_tools_share_an_operation():
    owners = {}
    for entry in _catalog_entries():
        operation = entry["operation"]
        key = (operation["method"].upper(), operation["path"])
        owners.setdefault(key, set()).add(entry["name"])
    shared = {key: names for key, names in owners.items() if len(names) > 1}
    assert shared == SHARED_OPERATIONS
