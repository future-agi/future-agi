import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft7Validator

from mcp_server.generated_registry import registry
from mcp_server.tool_generation import (
    ToolGenerationError,
    _apply_guide,
    _drop_repeated_words,
    _json_schema,
    _load_document,
    generate_tool_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACT_PATH = REPO_ROOT / "api_contracts/openapi/swagger.json"
CATALOG_PATH = Path(__file__).resolve().parents[1] / "catalog/tools.yaml"


def test_committed_catalog_generates_expected_tools():
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)

    catalog_tools = _load_document(CATALOG_PATH)["tools"]
    assert manifest["tool_count"] == len(manifest["tools"]) == len(catalog_tools) > 0
    tool_names = [tool["name"] for tool in manifest["tools"]]
    assert len(tool_names) == len(set(tool_names))
    assert set(tool_names) == {tool["name"] for tool in catalog_tools}
    assert {
        "whoami",
        "list_datasets",
        "create_prompt_template",
        "test_evaluation",
        "search_traces",
        "submit_annotation",
        "create_experiment",
        "get_run_analytics",
        "get_gateway_analytics",
        "list_dashboards",
        "query_dashboard_widget",
        "get_usage_overview",
    }.issubset(tool_names)
    assert len(manifest["tool_names_sha256"]) == 64
    # No field may summarise the whole contract: it would change with every
    # API pull request and make any two of them conflict.
    assert "source_contract_sha256" not in manifest
    for tool in manifest["tools"]:
        Draft7Validator.check_schema(tool["inputSchema"])


def _catalog_with(tmp_path, *names):
    path = tmp_path / f"tools-{'-'.join(names)}.json"
    tools = [
        {
            "name": name,
            "group": "context",
            "description": "Read the signed-in user",
            "operation": {"method": "GET", "path": "/accounts/user-info/"},
        }
        for name in names
    ]
    path.write_text(
        json.dumps({"expected_tool_count": len(tools), "tools": tools}),
        encoding="utf-8",
    )
    return path


def test_the_fingerprint_follows_the_tool_set_and_not_the_contract(tmp_path):
    one = generate_tool_manifest(CONTRACT_PATH, _catalog_with(tmp_path, "alpha"))
    # A contract change that leaves the tools alone must not move the line
    # two unrelated pull requests would otherwise both rewrite.
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    contract.setdefault("info", {})["description"] = "edited by another change"
    edited = tmp_path / "swagger.json"
    edited.write_text(json.dumps(contract), encoding="utf-8")
    same_tools = generate_tool_manifest(edited, _catalog_with(tmp_path, "alpha"))
    assert same_tools["tool_names_sha256"] == one["tool_names_sha256"]

    # Two pull requests that each add a tool both bump the catalog count to
    # the same number. Their fingerprints differ, so the two edits conflict
    # instead of merging to a count that is one short.
    first = generate_tool_manifest(
        CONTRACT_PATH, _catalog_with(tmp_path, "alpha", "beta")
    )
    second = generate_tool_manifest(
        CONTRACT_PATH, _catalog_with(tmp_path, "alpha", "gamma")
    )
    assert first["tool_count"] == second["tool_count"] == 2
    fingerprints = {
        one["tool_names_sha256"],
        first["tool_names_sha256"],
        second["tool_names_sha256"],
    }
    assert len(fingerprints) == 3
    # The order of the catalog is not part of the fingerprint.
    reordered = generate_tool_manifest(
        CONTRACT_PATH, _catalog_with(tmp_path, "beta", "alpha")
    )
    assert reordered["tool_names_sha256"] == first["tool_names_sha256"]


def test_generator_maps_path_query_and_body_parameters():
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)
    tools = {tool["name"]: tool for tool in manifest["tools"]}

    assert "id" in tools["get_prompt_template"]["request"]["parameters"]["path"]
    assert tools["list_datasets"]["request"]["parameters"]["query"]
    assert tools["create_prompt_template"]["request"]["parameters"]["body"]
    assert tools["update_prompt_template"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    for tool in tools.values():
        request = tool["request"]
        assert set(re.findall(r"{([^}]+)}", request["path"])) == set(
            request["parameters"]["path"]
        )
        mapped_fields = {
            name for fields in request["parameters"].values() for name in fields
        }
        assert mapped_fields <= set(tool["inputSchema"]["properties"])


def test_open_world_hint_is_reviewed_catalog_metadata():
    """Tools that reach an external provider must advertise an open domain.

    The generator cannot infer this: the view looks local, and only a reviewer
    knows a run/eval/simulation call ends up at a third-party model provider.
    """
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)
    tools = {tool["name"]: tool for tool in manifest["tools"]}

    external = {
        name for name, tool in tools.items() if tool["annotations"]["openWorldHint"]
    }
    assert external == {
        "run_prompt",
        "update_agent",
        "add_dataset_prompt",
        "update_dataset_prompt",
        "run_dataset_prompts",
        "run_dataset_evals",
        "test_evaluation",
        "run_evaluation",
        # run=true scores every row at once.
        "configure_dataset_evaluation",
        # An AI agent reads the trace.
        "start_error_cluster_analysis",
        # A rule sends email and Slack messages.
        "create_alert_rule",
        "update_alert_rule",
        # Read the agent's source in a sandbox, or reach GitHub or the provider.
        "scan_agent_source",
        # Reads a Vapi or Retell assistant and checks its credentials with the provider.
        "create_agent",
        "connect_agent",
        "list_source_repositories",
        "list_source_branches",
        "change_agent_version",
        "preflight_environment_build",
        # A new or retried agent version is checked in a sandbox.
        "retry_agent_version",
        "create_environment_agent_version",
        "retry_environment_agent_version",
        # A version move can start a certify_only sandbox validation (billable).
        "set_environment_default_version",
        "set_production_version",
        "set_environment_agent_policy",
        "make_epoch_candidate_default",
        # The environment's builder calls models.
        "create_environment_build",
        "approve_environment_design",
        "approve_scratch_design",
        "retry_environment_build",
        "answer_environment_nudge",
        "rework_scenario_starting_record",
        # Grading a run's calls calls models.
        "add_run_evaluation",
        "rerun_run_evaluations",
        # RL train-split run executes episodes in sandboxes.
        "create_rl_run",
        "run_environment",
        "validate_environment_scenarios",
        "recheck_environment_readiness",
        "validate_environment_drafts",
        "create_experiment",
        "create_optimization_run",
        "create_eval_task",
        "update_eval_task",
        "resume_eval_task",
        "run_debug_failures",
        "draft_evidence_import",
        "launch_epoch",
        # Runs the coding agent's change on the run's cases, as launch_epoch does.
        "submit_epoch_attempt",
        "retry_epoch",
        "start_issue_epoch",
        "run_issue_epoch",
        # Opens a pull request on the agent's GitHub repository.
        "open_epoch_candidate_pull_request",
    }
    # A version move can queue a billable sandbox validation.
    for name in (
        "set_environment_default_version",
        "set_production_version",
        "set_environment_agent_policy",
        "make_epoch_candidate_default",
    ):
        assert tools[name]["annotations"]["openWorldHint"] is True
        assert "usage charges" in tools[name]["description"]
    # Pausing stops work; it never reaches a provider.
    assert tools["pause_eval_task"]["annotations"]["openWorldHint"] is False
    assert tools["whoami"]["annotations"]["openWorldHint"] is False


@pytest.mark.parametrize("declared", [True, False])
def test_generator_honours_the_open_world_override(tmp_path, declared):
    catalog = {
        "expected_tool_count": 1,
        "tools": [
            {
                "name": "whoami",
                "group": "context",
                "description": "Current user",
                "operation": {"method": "GET", "path": "/accounts/user-info/"},
                "open_world": declared,
            }
        ],
    }
    catalog_path = tmp_path / "tools.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    manifest = generate_tool_manifest(CONTRACT_PATH, catalog_path)
    assert manifest["tools"][0]["annotations"]["openWorldHint"] is declared


def test_generator_rejects_a_non_boolean_open_world_hint(tmp_path):
    catalog = {
        "expected_tool_count": 1,
        "tools": [
            {
                "name": "whoami",
                "group": "context",
                "description": "Current user",
                "operation": {"method": "GET", "path": "/accounts/user-info/"},
                "open_world": "yes",
            }
        ],
    }
    catalog_path = tmp_path / "tools.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    with pytest.raises(ToolGenerationError, match="Invalid open_world hint"):
        generate_tool_manifest(CONTRACT_PATH, catalog_path)


def test_generator_rejects_omitting_a_field_the_response_lacks(tmp_path):
    catalog = {
        "expected_tool_count": 1,
        "tools": [
            {
                "name": "get_error_cluster",
                "group": "error_feed",
                "description": "Cluster detail",
                "operation": {
                    "method": "GET",
                    "path": "/tracer/feed/issues/{cluster_id}/",
                },
                "response": {"omit": ["rca.trail"]},
            }
        ],
    }
    catalog_path = tmp_path / "tools.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    with pytest.raises(ToolGenerationError, match="Response field to omit not found"):
        generate_tool_manifest(CONTRACT_PATH, catalog_path)


def test_generator_rejects_missing_operation(tmp_path):
    catalog = {
        "expected_tool_count": 1,
        "tools": [
            {
                "name": "missing",
                "group": "context",
                "description": "Missing operation",
                "operation": {"method": "GET", "path": "/does-not-exist/"},
            }
        ],
    }
    catalog_path = tmp_path / "tools.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")

    with pytest.raises(ToolGenerationError, match="OpenAPI operation not found"):
        generate_tool_manifest(CONTRACT_PATH, catalog_path)


def test_generator_rejects_duplicate_tool_names(tmp_path):
    entry = {
        "name": "duplicate",
        "group": "context",
        "description": "Duplicate operation",
        "operation": {"method": "GET", "path": "/accounts/user-info/"},
    }
    catalog_path = tmp_path / "tools.json"
    catalog_path.write_text(
        json.dumps({"expected_tool_count": 2, "tools": [entry, entry]}),
        encoding="utf-8",
    )

    with pytest.raises(ToolGenerationError, match="Duplicate MCP tool name"):
        generate_tool_manifest(CONTRACT_PATH, catalog_path)


@pytest.mark.parametrize(
    "schema,accepted,rejected",
    [
        ({"type": "string", "enum": ["a"], "x-nullable": True}, [None, "a"], ["b", 1]),
        ({"type": "object", "x-string-or-array": True}, ["text", [1, 2]], [{}, 1]),
        ({"type": "object", "x-string-or-object": True}, ["text", {"a": 1}], [[1], 1]),
        ({"type": "object", "x-json-value": True}, [None, 1, "text", [], {}], []),
    ],
)
def test_swagger_extensions_preserve_accepted_values(schema, accepted, rejected):
    validator = Draft7Validator(_json_schema(schema))
    for value in accepted:
        assert validator.is_valid(value), value
    for value in rejected:
        assert not validator.is_valid(value), value


def test_nullable_reference_and_nested_fields():
    schema = {
        "type": "object",
        "properties": {"item": {"$ref": "#/definitions/Item", "x-nullable": True}},
        "definitions": {
            "Item": {
                "type": "object",
                "properties": {"label": {"type": "string", "x-nullable": True}},
            }
        },
    }
    validator = Draft7Validator(_json_schema(schema))
    for value in [{"item": None}, {"item": {"label": None}}, {"item": {"label": "a"}}]:
        assert validator.is_valid(value)
    assert not validator.is_valid({"item": {"label": 42}})


def test_generated_tools_accept_real_prompt_inputs():
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)
    tools = {tool["name"]: tool for tool in manifest["tools"]}
    tool_id = "00000000-0000-0000-0000-000000000001"
    Draft7Validator(tools["create_prompt_template"]["inputSchema"]).validate(
        {"name": "test", "description": None}
    )
    Draft7Validator(tools["update_prompt_template"]["inputSchema"]).validate(
        {"id": tool_id, "description": "updated", "prompt_folder": None}
    )
    Draft7Validator(tools["run_prompt"]["inputSchema"]).validate(
        {
            "id": tool_id,
            "version": "v1",
            "is_run": "prompt",
            "prompt_config": [
                {
                    "messages": [{"role": "user", "content": "Hello"}],
                    "configuration": {"model": "test-model"},
                }
            ],
        }
    )


def test_catalog_exposes_actual_pagination_and_typed_dataset_rows():
    tools = {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)["tools"]
    }
    for name in [
        "list_projects",
        "list_eval_groups",
        "search_traces",
        "list_sessions",
    ]:
        fields = tools[name]["inputSchema"]["properties"]
        assert {"page_number", "page_size"} <= fields.keys(), name
        assert not {"page", "limit"} & fields.keys(), name
    # Spans have no numbered page for an agent: a cursor reads on.
    spans = tools["list_spans"]["inputSchema"]["properties"]
    assert {"cursor", "page_size"} <= spans.keys()
    assert not {"page_number", "page", "limit"} & spans.keys()
    assert {"page", "limit", "search", "status"} <= tools["list_test_executions"][
        "inputSchema"
    ]["properties"].keys()
    assert {"page", "limit"} <= tools["list_prompt_versions"]["inputSchema"][
        "properties"
    ].keys()
    for name, field in [
        ("list_projects", "page_size"),
        ("list_eval_groups", "page_size"),
        ("list_test_executions", "limit"),
        ("list_prompt_versions", "limit"),
        ("list_gateway_request_logs", "limit"),
        ("list_optimization_runs", "limit"),
    ]:
        assert tools[name]["inputSchema"]["properties"][field]["maximum"] == 100
    # The app keeps its knowledge bases there; /model-hub/kb/ is an older table.
    assert {
        name: tools[name]["request"]["path"]
        for name in ("list_knowledge_bases", "get_knowledge_base")
    } == {
        "list_knowledge_bases": "/model-hub/knowledge-base/get/",
        "get_knowledge_base": "/model-hub/knowledge-base/files/",
    }
    rows = Draft7Validator(tools["add_dataset_rows"]["inputSchema"])
    tool_id = "00000000-0000-0000-0000-000000000001"
    assert rows.is_valid(
        {
            "dataset_id": tool_id,
            "rows": [{"cells": [{"column_name": "input", "value": "hello"}]}],
        }
    )
    # The API has always treated a row without cells as an empty row, so the
    # contract must keep accepting it; cells themselves stay typed.
    assert rows.is_valid({"dataset_id": tool_id, "rows": [{}]})
    assert not rows.is_valid(
        {"dataset_id": tool_id, "rows": [{"input": "must not be discarded"}]}
    )
    assert not rows.is_valid(
        {
            "dataset_id": tool_id,
            "rows": [{"cells": [{"column_name": "input", "values": "typo"}]}],
        }
    )
    assert not rows.is_valid(
        {"dataset_id": tool_id, "rows": [{"cells": [{"value": "hello"}]}]}
    )
    assert not rows.is_valid({"dataset_id": tool_id, "rows": [{"cells": "hello"}]})


def test_dashboard_tools_follow_the_real_dashboard_contract():
    tools = {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)["tools"]
    }
    dashboard_tools = {
        name for name, tool in tools.items() if tool["group"] == "dashboards"
    }
    assert dashboard_tools == {
        "list_dashboards",
        "get_dashboard",
        "create_dashboard",
        "update_dashboard",
        "delete_dashboard",
        "list_dashboard_widgets",
        "get_dashboard_widget",
        "create_dashboard_widget",
        "update_dashboard_widget",
        "query_dashboard_widget",
        "query_dashboard_metrics",
        "list_dashboard_metrics",
        "get_dashboard_filter_values",
    }
    # The dashboard list returns every dashboard at once; it must not advertise
    # the default paginator's parameters, while the widget list really paginates.
    assert tools["list_dashboards"]["inputSchema"]["properties"] == {}
    assert {"dashboard_pk", "page", "limit"} <= tools["list_dashboard_widgets"][
        "inputSchema"
    ]["properties"].keys()
    assert tools["query_dashboard_widget"]["annotations"]["readOnlyHint"] is True
    assert tools["create_dashboard_widget"]["annotations"]["readOnlyHint"] is False

    dashboard_id = "00000000-0000-0000-0000-000000000001"
    create = Draft7Validator(tools["create_dashboard"]["inputSchema"])
    assert create.is_valid({"name": "Latency", "description": "Weekly latency"})
    assert not create.is_valid({"description": "missing name"})
    update = Draft7Validator(tools["update_dashboard"]["inputSchema"])
    assert update.is_valid({"id": dashboard_id, "description": "Weekly latency"})
    assert "name" not in tools["update_dashboard"]["inputSchema"].get("required", [])
    assert not update.is_valid({"description": "missing id"})
    widget_schema = tools["create_dashboard_widget"]["inputSchema"]
    assert "time_range" in widget_schema["properties"]["query_config"]["description"]
    assert "chart_type" in widget_schema["properties"]["chart_config"]["description"]
    widget = Draft7Validator(widget_schema)
    assert widget.is_valid(
        {
            "dashboard_pk": dashboard_id,
            "name": "p95 latency",
            "query_config": {
                "time_range": {"preset": "7D"},
                "metrics": [{"name": "latency", "type": "system_metric"}],
            },
            "chart_config": {"chart_type": "line"},
        }
    )
    query = Draft7Validator(tools["query_dashboard_metrics"]["inputSchema"])
    assert query.is_valid(
        {
            "time_range": {"preset": "7D"},
            "metrics": [
                {"name": "latency", "type": "system_metric", "aggregation": "avg"}
            ],
            "refresh": True,
        }
    )
    assert not query.is_valid({"metrics": []})
    assert not query.is_valid(
        {"time_range": {"preset": "7D"}, "metrics": [{"name": "latency"}]}
    )
    assert {"property_id", "metric_name", "search", "cursor"} <= tools[
        "get_dashboard_filter_values"
    ]["inputSchema"]["properties"].keys()


def test_a_list_query_filter_takes_one_value_a_list_or_null():
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)
    tools = {tool["name"]: tool for tool in manifest["tools"]}
    agents = Draft7Validator(tools["list_agents"]["inputSchema"])

    assert agents.is_valid({"agent_type": "voice"})
    assert agents.is_valid({"agent_type": ["voice", "text"]})
    assert agents.is_valid({"agent_type": None})
    assert agents.is_valid({"source": "livekit", "environments": ["with"]})
    assert not agents.is_valid({"agent_type": "fax"})
    assert not agents.is_valid({"agent_type": ["voice", "fax"]})
    assert not agents.is_valid({"source": "not-a-source"})


def test_a_new_chart_tells_the_fields_of_its_query():
    """The contract calls query_config an object and nothing more, so every model had
    to guess its fields."""
    manifest = generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)
    tools = {tool["name"]: tool for tool in manifest["tools"]}
    schema = tools["create_dashboard_widget"]["inputSchema"]
    # Both stand in every model call on the tracing page: one form is enough.
    sent = ("name", "description", "inputSchema")
    for name, most in (("create", 8_000), ("update", 2_500)):
        chart = tools[f"{name}_dashboard_widget"]
        assert len(json.dumps({key: chart[key] for key in sent})) < most
    assert "title" not in schema["definitions"]["DashboardMetric"]["properties"]["name"]
    assert "name" in schema["definitions"]["DashboardMetric"]["required"]
    # With another word than this one, the chart is saved and its filter is not used.
    assert "SPAN_ATTRIBUTE" in schema["properties"]["query_config"]["description"]
    query = schema["properties"]["query_config"]
    assert query["description"]
    assert query["anyOf"][0] == {"$ref": "#/definitions/DashboardQuery"}
    assert {"time_range", "metrics", "breakdowns"} <= schema["definitions"][
        "DashboardQuery"
    ]["properties"].keys()
    assert "aggregation" in schema["definitions"]["DashboardMetric"]["properties"]
    # What the view takes beside it stays possible.
    validator = Draft7Validator(schema)
    assert validator.is_valid(
        {"dashboard_pk": "d", "query_config": {"source": "topics"}}
    )
    assert not validator.is_valid({"dashboard_pk": "d", "query_config": "7D"})


@pytest.mark.parametrize(
    ("schemas", "message"),
    [
        ({"query_config": "NoSuchThing"}, "Missing schema definition"),
        ({"name": "DashboardQuery"}, "Only a bare object"),
        ({"no_such_field": "DashboardQuery"}, "Unknown body fields"),
    ],
)
def test_a_wrong_body_schema_fails_generation(tmp_path, schemas, message):
    catalog = tmp_path / "tools.json"
    entry = {
        "name": "create_dashboard_widget",
        "group": "dashboards",
        "description": "Add a widget",
        "operation": {
            "method": "POST",
            "path": "/tracer/dashboard/{dashboard_pk}/widgets/",
        },
        "body_schemas": schemas,
    }
    catalog.write_text(json.dumps({"tools": [entry]}))
    with pytest.raises(ToolGenerationError, match=message):
        generate_tool_manifest(CONTRACT_PATH, catalog)


def test_guide_takes_a_harmful_default_out_of_the_schema():
    schema = {
        "properties": {
            "cursor_mode": {"type": "boolean", "default": False},
            "page_number": {
                "anyOf": [{"type": "integer", "default": 0}, {"type": "null"}],
                "default": 0,
            },
            "page_size": {"type": "integer", "default": 30},
        }
    }
    mapping = {"path": [], "query": ["cursor_mode", "page_number", "page_size"]}
    mapping["body"] = []

    _apply_guide(
        "tool", {"no_default": ["cursor_mode", "page_number"]}, schema, mapping
    )

    assert schema["properties"] == {
        "cursor_mode": {"type": "boolean"},
        "page_number": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "page_size": {"type": "integer", "default": 30},
    }
    assert mapping["query"] == ["cursor_mode", "page_number", "page_size"]


def test_no_tool_shows_a_default_that_it_refuses():
    wrong = [
        (tool.name, name)
        for tool in registry.list_all()
        for name, node in tool.input_schema["properties"].items()
        if "enum" in node and node.get("default", node["enum"][0]) not in node["enum"]
    ]
    assert wrong == []
    paging = registry.get("list_trace_properties").input_schema["properties"]
    assert "default" not in paging["cursor_mode"]


def test_guide_refuses_no_default_for_an_unknown_input():
    schema = {"properties": {"page_size": {"type": "integer", "default": 30}}}

    with pytest.raises(ToolGenerationError, match="Cannot take the default of 'page'"):
        _apply_guide(
            "tool",
            {"no_default": ["page"]},
            schema,
            {"query": ["page_size"], "body": []},
        )


def test_guide_drops_nested_inputs_and_the_definitions_only_they_used():
    item = {
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string"},
            "label": {"$ref": "#/definitions/Label"},
        },
    }
    schema = {
        "type": "object",
        "properties": {
            "model": {"type": "string"},
            "items": {"type": "array", "items": {"$ref": "#/definitions/Item"}},
        },
        "definitions": {"Item": item, "Label": {"type": "string"}},
    }
    mapping = {"path": [], "query": [], "body": ["model", "items"]}

    _apply_guide("tool", {"drop": ["items.label"]}, schema, mapping)

    assert set(schema["definitions"]) == {"Item"}
    assert set(schema["definitions"]["Item"]["properties"]) == {"id"}
    assert mapping["body"] == ["model", "items"]
    with pytest.raises(ToolGenerationError, match="Cannot drop"):
        _apply_guide("tool", {"drop": ["items.id"]}, schema, mapping)


def test_online_evaluation_tools_are_wired_for_an_agent():
    tools = {
        tool["name"]: tool
        for tool in generate_tool_manifest(CONTRACT_PATH, CATALOG_PATH)["tools"]
    }

    assert "project_id" in tools["list_eval_configs"]["inputSchema"]["properties"]
    for name in ("create_eval_task", "update_eval_task"):
        schema = tools[name]["inputSchema"]
        assert len(json.dumps(schema, separators=(",", ":"))) < 5000
        assert not {"status", "webhook_url"} & set(schema["properties"])


def test_words_that_say_the_same_twice_leave_the_schema():
    schema = {
        "properties": {
            "trace_id": {"title": "Trace id", "type": "string"},
            "title": {"title": "Heading", "type": "string"},
            "label": {
                "anyOf": [
                    {"title": "Label", "type": "string", "description": "Old words"},
                    {"type": "null"},
                ],
                "description": "Words of the guide",
            },
            "mode": {
                "anyOf": [
                    {"type": "string", "description": "Only text here"},
                    {"type": "null"},
                ]
            },
        }
    }

    _drop_repeated_words(schema)

    assert schema["properties"] == {
        "trace_id": {"type": "string"},
        "title": {"title": "Heading", "type": "string"},
        "label": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": "Words of the guide",
        },
        "mode": {
            "anyOf": [
                {"type": "string", "description": "Only text here"},
                {"type": "null"},
            ]
        },
    }


@pytest.mark.parametrize(
    ("surface", "message"),
    [
        ({"core": ["one"], "short": {"two": []}}, "Only a core tool can be short"),
        ({"core": ["one"], "short": {"one": ["nope"]}}, "Cannot leave 'nope' out"),
    ],
)
def test_short_names_optional_inputs_of_core_tools(tmp_path, surface, message):
    catalog = _catalog_with(tmp_path, "one", "two")
    (tmp_path / "surface.yaml").write_text(json.dumps(surface))
    with pytest.raises(ToolGenerationError, match=message):
        generate_tool_manifest(CONTRACT_PATH, catalog)


def test_a_required_input_stays_in_the_default_list(tmp_path):
    catalog = tmp_path / "tools.json"
    tool = {
        "name": "get_dataset",
        "group": "datasets",
        "description": "Read a dataset",
        "operation": {
            "method": "GET",
            "path": "/model-hub/develops/{dataset_id}/get-dataset-table/",
        },
    }
    catalog.write_text(json.dumps({"version": 1, "tools": [tool]}))
    for field, fails in (("dataset_id", True), ("sort", False)):
        surface = {"core": ["get_dataset"], "short": {"get_dataset": [field]}}
        (tmp_path / "surface.yaml").write_text(json.dumps(surface))
        if fails:
            with pytest.raises(ToolGenerationError, match="Cannot leave"):
                generate_tool_manifest(CONTRACT_PATH, catalog)
        else:
            [made] = generate_tool_manifest(CONTRACT_PATH, catalog)["tools"]
            assert made["short"] == ["sort"]
            assert "sort" in made["inputSchema"]["properties"]


def test_an_edit_of_a_prompt_column_requires_its_config():
    # The API refuses a request without it; an empty object keeps all settings.
    schema = registry.get("update_dataset_prompt").input_schema
    assert "config" in schema["required"]


def test_a_credit_limit_says_what_a_credit_is_worth():
    text = registry.get("run_environment").input_schema["properties"]["max_credits"]
    assert "100 credits are $1" in text["description"]
