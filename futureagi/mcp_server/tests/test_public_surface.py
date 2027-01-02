"""The short default tool list, and the tools that reach everything else."""

import difflib
import json
import re
from pathlib import Path

import httpx
import pytest
import yaml
from asgiref.sync import sync_to_async

from mcp_server import mcp_app, surface
from mcp_server.generated_registry import registry
from mcp_server.input_schemas import for_the_default_list
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.models.usage import MCPUsageRecord
from mcp_server.surface import (
    META_TOOLS,
    Surface,
    SurfaceError,
    listed_tools,
    nearest,
    run_search,
    surface_from_request,
)
from mcp_server.tests.test_streamable_transport import (  # noqa: F401 - fixtures
    oauth_protocol_client,
    protocol_client,
)

CATALOG = Path(mcp_app.__file__).parent / "catalog"
ALL_NAMES = {tool.name for tool in registry.list_all()}
CORE = {tool.name for tool in registry.list_all() if tool.tier == "core"}

# What the default list may cost every user of every coding agent, in bytes.
DEFAULT_LIST_BUDGET = 48_000
# Room for the next correction of a text.
DEFAULT_LIST_SPARE = 200
# Codex removes the help texts of a tool whose input schema is larger.
CORE_SCHEMA_BUDGET = 5_000
# Claude Code cuts descriptions and server instructions here.
CLIENT_TEXT_LIMIT = 2_048
# The two texts that every user pays for stay below that.
SERVER_TEXT_LIMIT = 2_000


def _ask(url="", headers=()):
    return surface_from_request(url.encode(), headers)


def _names(tools):
    return [tool.name for tool in tools]


# --- the list ---------------------------------------------------------------


def test_the_default_list_is_the_core_file_in_order_then_the_meta_tools():
    core = yaml.safe_load((CATALOG / "surface.yaml").read_text())["core"]
    assert _names(listed_tools(Surface(), ALL_NAMES)) == [
        *core,
        "search_tools",
        "run_read_tool",
        "run_write_tool",
    ]
    assert len(core) <= 35


def test_the_default_list_stays_small():
    tools = [
        tool.model_dump(exclude_none=True)
        for tool in listed_tools(Surface(), ALL_NAMES)
    ]
    assert len(json.dumps(tools)) <= DEFAULT_LIST_BUDGET - DEFAULT_LIST_SPARE
    for tool in tools:
        size = len(json.dumps(tool["inputSchema"]))
        assert size <= CORE_SCHEMA_BUDGET, f"{tool['name']} input schema: {size} bytes"


SHORT = [tool for tool in registry.list_all() if tool.short]


@pytest.mark.parametrize("tool", SHORT, ids=lambda tool: tool.name)
def test_an_input_left_out_of_the_default_list_is_named_and_found(tool):
    [listed] = [t for t in listed_tools(Surface(), ALL_NAMES) if t.name == tool.name]
    fields = tool.input_schema["properties"]
    assert set(listed.inputSchema["properties"]) == set(fields) - set(tool.short)
    assert set(listed.inputSchema.get("required", ())) == set(
        tool.input_schema.get("required", ())
    )
    assert all(name in listed.description for name in tool.short)
    # A client that checks a call against the listed schema must let the input pass.
    assert listed.inputSchema.get("additionalProperties") is not False

    found = run_search(Surface(), ALL_NAMES, {"query": tool.name, "limit": 1})
    assert found["tools"][0]["input_schema"] == tool.input_schema

    # Without search_tools the list itself has to explain every input.
    [whole] = [
        t for t in listed_tools(_ask("toolsets=core"), ALL_NAMES) if t.name == tool.name
    ]
    assert whole.inputSchema == tool.input_schema
    assert whole.description == tool.description


def test_a_listed_schema_leaves_out_only_what_the_server_checks():
    schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["id"],
        "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 50},
            "filters": {"type": "string", "default": "[]", "maxLength": 32768},
            "kind": {"anyOf": [{"$ref": "#/definitions/Kind"}, {"type": "null"}]},
            "rows": {"$ref": "#/definitions/Rows"},
            "page": {"type": "integer", "default": 0},
        },
        "definitions": {"Kind": {"type": "string"}, "Rows": {"type": "array"}},
    }
    before = json.dumps(schema)

    assert for_the_default_list(schema, ("rows",)) == {
        "type": "object",
        "required": ["id"],
        "properties": {
            "id": {"type": "string", "maxLength": 50},
            "filters": {"type": "string"},
            "kind": {"$ref": "#/definitions/Kind"},
            "page": {"type": "integer", "default": 0},
        },
        "definitions": {"Kind": {"type": "string"}},
    }
    assert for_the_default_list(schema, ())["additionalProperties"] is False
    assert json.dumps(schema) == before


def test_every_input_of_a_listed_tool_is_explained():
    unexplained = [
        f"{tool.name}.{field}"
        for tool in listed_tools(Surface(), ALL_NAMES)
        for field, schema in tool.inputSchema.get("properties", {}).items()
        if not schema.get("description")
    ]
    assert unexplained == []


def test_every_listed_tool_has_a_title_and_a_description_clients_do_not_cut():
    for tool in listed_tools(Surface(frozenset({"all"})), ALL_NAMES):
        assert len(tool.description) <= CLIENT_TEXT_LIMIT, tool.name
    for tool in listed_tools(Surface(), ALL_NAMES):
        assert tool.title and len(tool.title) <= 60, tool.name
    assert len(surface.INSTRUCTIONS) < SERVER_TEXT_LIMIT
    assert len(surface.SEARCH_DESCRIPTION) < SERVER_TEXT_LIMIT


def test_a_tool_is_described_in_one_place():
    catalog = yaml.safe_load((CATALOG / "tools.yaml").read_text())["tools"]
    described = {tool["name"] for tool in catalog if tool.get("description")}
    guided = {
        name
        for path in (CATALOG / "guide").glob("*.yaml")
        for name, words in yaml.safe_load(path.read_text()).items()
        if words.get("description")
    }
    assert described & guided == set()


def test_core_offers_nothing_that_deletes():
    assert [
        name for name in CORE if registry.get(name).annotations["destructiveHint"]
    ] == []


def test_the_instructions_name_only_tools_that_exist():
    words = set(surface.INSTRUCTIONS.replace(",", " ").replace(".", " ").split())
    named = {word for word in words if "_" in word and not word.startswith("_")}
    assert named - ALL_NAMES - META_TOOLS == set()


def test_the_instructions_are_true_with_and_without_the_search_tools():
    # Every list gets the same text, and app directories connect with toolsets=core.
    paragraphs = surface.INSTRUCTIONS.split("\n")
    with_meta = [
        text for text in paragraphs if any(name in text for name in META_TOOLS)
    ]
    assert len(with_meta) == 1
    assert with_meta[0].startswith("If search_tools is in your list, ")
    assert with_meta[0].endswith("Without search_tools, use the tools you see.")
    # What the other paragraphs send an agent to is listed in both cases.
    rest = " ".join(text for text in paragraphs if text not in with_meta)
    named = set(re.findall(r"\w+", rest)) & ALL_NAMES
    assert named and named <= CORE
    for url in ("", "toolsets=core"):
        assert named <= set(_names(listed_tools(_ask(url), ALL_NAMES)))


@pytest.mark.parametrize(
    ("url", "headers", "expected"),
    [
        ("", (), Surface()),
        ("toolsets=simulation,epoch", (), Surface(frozenset({"simulation", "epoch"}))),
        ("toolsets=core&toolsets=epoch", (), Surface(frozenset({"core", "epoch"}))),
        ("toolsets=ALL&read_only=true", (), Surface(frozenset({"all"}), True)),
        ("", ((b"x-mcp-read-only", b""),), Surface()),
        ("other=1", ((b"X-MCP-Toolsets", b"all"),), Surface(frozenset({"all"}))),
        # The URL is what a person can see in the client's settings, so it wins.
        (
            "toolsets=core&read_only=false",
            ((b"x-mcp-toolsets", b"all"), (b"x-mcp-read-only", b"true")),
            Surface(frozenset({"core"})),
        ),
    ],
)
def test_the_url_or_a_header_chooses_the_list(url, headers, expected):
    assert _ask(url, headers) == expected


@pytest.mark.parametrize(
    "url",
    [
        "toolsets=simulatoin",
        "toolsets=core,nope",
        "read_only=maybe",
        "read_only",
        "read_only=",
        "readonly=true",
        "read-only=true",
        "toolset=core",
    ],
)
def test_a_typo_is_an_error_and_not_an_empty_list(url):
    with pytest.raises(SurfaceError):
        _ask(url)


def test_a_misspelt_header_is_an_error():
    with pytest.raises(SurfaceError, match="Use X-MCP-Read-Only"):
        _ask("", ((b"X-MCP-Readonly", b"true"),))


def test_toolsets():
    everything = _names(listed_tools(_ask("toolsets=all"), ALL_NAMES))
    hidden = {tool.name for tool in registry.list_all() if tool.tier == "hidden"}
    assert set(everything) == ALL_NAMES - hidden
    assert not META_TOOLS & set(everything)

    # App directories review each tool and refuse a generic runner.
    assert set(_names(listed_tools(_ask("toolsets=core"), ALL_NAMES))) == CORE

    group = {tool.name for tool in registry.list_by_groups(["epoch"])} - hidden
    assert (
        set(_names(listed_tools(_ask("toolsets=epoch"), ALL_NAMES)))
        == group | META_TOOLS
    )
    assert (
        set(_names(listed_tools(_ask("toolsets=core,epoch"), ALL_NAMES)))
        == CORE | group | META_TOOLS
    )


def test_read_only_lists_and_finds_nothing_that_writes():
    shown = listed_tools(_ask("read_only=true"), ALL_NAMES)
    assert all(tool.annotations.readOnlyHint for tool in shown)
    assert "run_write_tool" not in _names(shown)
    found = run_search(_ask("read_only=true"), ALL_NAMES, {"query": "delete datasets"})
    assert all(tool["access"] == "read" for tool in found["tools"])


def test_a_tool_the_caller_may_not_use_is_neither_listed_nor_found():
    allowed = ALL_NAMES - {"list_datasets", "launch_epoch"}
    assert "list_datasets" not in _names(listed_tools(Surface(), allowed))
    found = run_search(Surface(), allowed, {"query": "launch_epoch"})
    assert "launch_epoch" not in [tool["name"] for tool in found["tools"]]
    assert "launch_epoch" not in found.get("more", [])
    assert _names(listed_tools(Surface(), set())) == []


# --- search -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("words", "wanted"),
    [
        ("pause an online eval task", "pause_eval_task"),
        ("delete a dataset", "delete_datasets"),
        ("guardrail that blocked requests", "list_guardrail_rules"),
        ("which alerts fired", "list_fired_alerts"),
        ("add a chart to a dashboard", "create_dashboard_widget"),
        ("get_usage_overview", "get_usage_overview"),
        ("how much did we spend this month", "get_usage_overview"),
        ("token usage by model", "query_dashboard_metrics"),
        ("compare models", "create_experiment"),
        ("start a prompt optimization", "create_optimization_run"),
        ("human annotation queue items", "list_annotation_queue_items"),
        ("run simulated calls against my agent", "run_environment"),
        ("who changed the prompt last and roll back", "list_prompt_versions"),
        # The four that left the default list.
        ("make my own judge", "create_eval_template"),
        ("score again only the failed rows", "run_dataset_evals"),
        ("how many eval tasks are live", "list_eval_tasks"),
        ("which online evaluations are running right now", "list_eval_tasks"),
        ("show me my simulation environments", "list_harness_environments"),
        ("show me my sim env", "list_harness_environments"),
    ],
)
def test_search_finds_the_tool_for_plain_words(words, wanted):
    found = run_search(Surface(), ALL_NAMES, {"query": words})
    assert wanted in [tool["name"] for tool in found["tools"]]


@pytest.mark.parametrize(
    "query",
    [
        "evaluate a new model",
        "test a model on my dataset",
        "evaluating a new model",
        "evaluated a new model",
        "evaluating models on my dataset",
        "model evaluation",
        "model evaluations",
        "testing models",
        "tested models",
    ],
)
def test_model_evaluation_finds_create_experiment_in_the_first_five(query):
    found = run_search(Surface(), ALL_NAMES, {"query": query})
    assert "create_experiment" in [tool["name"] for tool in found["tools"][:5]]


@pytest.mark.parametrize(
    "query",
    [
        "cost by model",
        "token usage by model",
        "evaluate cost by model",
        "token usage by model in the test project",
        "latency by model for test traffic",
        "latencies by model for test traffic",
        "test my model provider connection",
    ],
)
def test_model_usage_search_does_not_suggest_starting_an_experiment(query):
    found = run_search(Surface(), ALL_NAMES, {"query": query})
    assert found["tools"]
    assert "create_experiment" not in [tool["name"] for tool in found["tools"]]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("cost by model", "query_dashboard_metrics"),
        ("model cost", "query_dashboard_metrics"),
        ("cost per model", "query_dashboard_metrics"),
    ],
)
def test_cost_by_model_ranks_query_dashboard_metrics_first(query, expected):
    found = run_search(Surface(), ALL_NAMES, {"query": query})
    names = [tool["name"] for tool in found["tools"]]
    assert names[0] == expected
    assert "run_sql" in names[:4]


def test_search_adds_the_tool_that_gives_the_id():
    query = {"query": "candidate patch diff to git apply locally"}
    found = [tool["name"] for tool in run_search(Surface(), ALL_NAMES, query)["tools"]]
    assert found[0] == "get_epoch_candidate_patch"
    assert found[-1] == "list_epochs" and len(found) == 6
    # Not when the caller has it in its own list.
    everything = run_search(_ask("toolsets=core,epoch"), ALL_NAMES, query)
    assert "list_epochs" not in [tool["name"] for tool in everything["tools"]]
    # And never a tool that this caller may not run.
    allowed = ALL_NAMES - {"list_epochs"}
    assert "list_epochs" not in str(
        run_search(Surface(), allowed, query)["tools"][-1]["name"]
    )


def test_search_returns_every_tool_that_the_query_names():
    query = {"query": "pause_eval_task resume_eval_task", "limit": 2}
    found = run_search(Surface(), ALL_NAMES, query)["tools"]
    assert {tool["name"] for tool in found} == {"pause_eval_task", "resume_eval_task"}


def test_the_options_of_the_url_ignore_upper_and_lower_case():
    assert _ask("READ_ONLY=true") == Surface(read_only=True)
    assert _ask("TOOLSETS=core") == Surface(frozenset({"core"}))


def test_a_found_tool_says_how_to_run_it():
    found = run_search(Surface(), ALL_NAMES, {"query": "delete_datasets", "limit": 1})
    assert found["tools"][0]["name"] == "delete_datasets"
    assert found["tools"][0]["access"] == "destructive"
    assert found["tools"][0]["run_with"] == "run_write_tool"
    assert (
        found["tools"][0]["input_schema"]
        == registry.get("delete_datasets").input_schema
    )


def test_a_group_alone_lists_its_tools():
    found = run_search(Surface(), ALL_NAMES, {"group": "epoch", "limit": 10})
    assert {tool["group"] for tool in found["tools"]} == {"epoch"}


def test_a_large_group_alone_names_all_its_tools():
    found = run_search(Surface(), ALL_NAMES, {"group": "simulation"})
    names = {tool["name"] for tool in found["tools"]} | set(found["more"])
    group = registry.list_by_groups(["simulation"])
    assert names == {tool.name for tool in group if tool.tier != "hidden"}


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"query": 5},
        {"query": "x", "limit": "3"},
        {"query": "x", "limit": True},
        {"group": "nope"},
        {"group": ["epoch"]},
        {"group": {"name": "epoch"}},
        {"query": "x", "group": []},
    ],
)
def test_wrong_search_arguments_are_errors(arguments):
    with pytest.raises(SurfaceError):
        run_search(Surface(), ALL_NAMES, arguments)


def test_nearest_names():
    assert "search_traces" in nearest("search_trace", ALL_NAMES)
    assert nearest("zzzzzzzz", ALL_NAMES) == []


def test_a_long_name_is_compared_by_its_start(monkeypatch):
    compared = []
    real = difflib.get_close_matches

    def record(word, *args, **kwargs):
        compared.append(word)
        return real(word, *args, **kwargs)

    monkeypatch.setattr(difflib, "get_close_matches", record)
    nearest("list_" * 100_000, ALL_NAMES)
    assert [len(word) for word in compared] == [100]


# --- over the wire ----------------------------------------------------------

wire = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


def _error(result):
    assert result.isError
    return result.structuredContent["error"]


async def _usage_names():
    return await sync_to_async(
        lambda: list(
            MCPUsageRecord.objects.order_by("called_at").values_list(
                "tool_name", flat=True
            )
        )
    )()


class TestOverTheWire:
    pytestmark = wire

    async def test_default_list_and_a_found_tool_runs(self, protocol_client):  # noqa: F811
        async with protocol_client() as session:
            shown = _names((await session.list_tools()).tools)
            assert shown[-3:] == ["search_tools", "run_read_tool", "run_write_tool"]
            assert "list_dashboards" not in shown

            found = await session.call_tool(
                "search_tools", {"query": "list dashboards"}
            )
            assert not found.isError
            names = [tool["name"] for tool in found.structuredContent["tools"]]
            assert "list_dashboards" in names

            ran = await session.call_tool("run_read_tool", {"name": "list_dashboards"})
            direct = await session.call_tool("list_dashboards", {})
            assert not ran.isError
            assert ran.structuredContent == direct.structuredContent
        # The record names the tool that ran, not the runner.
        assert await _usage_names() == [
            "search_tools",
            "list_dashboards",
            "list_dashboards",
        ]

    async def test_the_read_runner_never_writes(self, protocol_client):  # noqa: F811
        async with protocol_client() as session:
            refused = await session.call_tool(
                "run_read_tool",
                {"name": "create_dashboard", "arguments": {"name": "sneaky"}},
            )
            assert _error(refused)["code"] == "WRONG_RUNNER"
            assert _error(refused)["details"]["run_with"] == "run_write_tool"
            ran = await session.call_tool(
                "run_write_tool",
                {"name": "create_dashboard", "arguments": {"name": "allowed"}},
            )
            assert not ran.isError
            listed = await session.call_tool("list_dashboards", {})
            text = json.dumps(listed.structuredContent)
            assert "allowed" in text and "sneaky" not in text

    async def test_the_argument_gemini_cli_adds_is_ignored(self, protocol_client):  # noqa: F811
        wait = {"wait_for_previous": True}
        async with protocol_client() as session:
            for name, arguments in (
                ("list_dashboards", wait),
                ("search_tools", {"query": "list dashboards", **wait}),
                ("run_read_tool", {"name": "list_dashboards", **wait}),
                ("run_read_tool", {"name": "list_dashboards", "arguments": wait}),
            ):
                answer = await session.call_tool(name, arguments)
                assert not answer.isError, (name, _error(answer))
            unknown = await session.call_tool("list_dashboards", {"wait_for_all": True})
            assert _error(unknown)["code"] == "HTTP_400"

    async def test_a_runner_cannot_leave_the_tokens_scope(self, oauth_protocol_client):  # noqa: F811
        async with oauth_protocol_client() as session:
            shown = _names((await session.list_tools()).tools)
            assert "list_datasets" in shown and "search_traces" not in shown
            found = await session.call_tool(
                "search_tools", {"query": "list dashboards"}
            )
            assert "list_dashboards" not in json.dumps(found.structuredContent["tools"])
            refused = await session.call_tool(
                "run_read_tool", {"name": "list_dashboards"}
            )
            assert _error(refused)["code"] == "FORBIDDEN"
            assert _error(refused)["details"]["required_scope"] == "dashboards"

    async def test_a_disabled_tool_stays_disabled_through_a_runner(
        self,
        protocol_client,  # noqa: F811
    ):  # noqa: F811
        async with protocol_client() as session:
            await session.call_tool("whoami", {})
            await sync_to_async(MCPToolGroupConfig.no_workspace_objects.update)(
                disabled_tools=["list_dashboards"]
            )
            refused = await session.call_tool(
                "run_read_tool", {"name": "list_dashboards"}
            )
            assert _error(refused)["code"] == "FORBIDDEN"

    @pytest.mark.parametrize(
        ("arguments", "words"),
        [
            ({}, "name is required"),
            (
                {"name": "run_write_tool", "arguments": {"name": "delete_datasets"}},
                "Call it directly",
            ),
            ({"name": "search_tools"}, "Call it directly"),
            ({"name": "list_dashboards", "arguments": [1]}, "must be an object"),
            ({"name": "list_dashboards", "arguments": "{'a': 1"}, "must be an object"),
            ({"name": "list_dashboards", "arguments": "[1]"}, "must be an object"),
            ({"name": "list_dashboards", "page": 2}, "Put page inside arguments"),
        ],
    )
    async def test_a_malformed_run_says_what_to_change(
        self,
        protocol_client,  # noqa: F811
        arguments,
        words,
    ):  # noqa: F811
        async with protocol_client() as session:
            refused = await session.call_tool("run_read_tool", arguments)
            assert words in _error(refused)["message"]

    async def test_arguments_sent_as_json_text_work(self, protocol_client):  # noqa: F811
        async with protocol_client() as session:
            ran = await session.call_tool(
                "run_read_tool", {"name": "list_dashboards", "arguments": "{}"}
            )
            assert not ran.isError
            blank = await session.call_tool(
                "run_read_tool", {"name": "list_dashboards", "arguments": " "}
            )
            assert not blank.isError

    async def test_a_hint_names_only_tools_that_the_caller_can_find(
        self,
        protocol_client,  # noqa: F811
    ):
        hidden = next(t.name for t in registry.list_all() if t.tier == "hidden")
        async with protocol_client(with_http=True) as (session, http_client):
            refused = await session.call_tool(f"{hidden}s", {})
            assert hidden not in _error(refused)["details"]["similar"]
            answer = await http_client.post(
                "/mcp?read_only=true",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "create_dashbord", "arguments": {}},
                },
                headers={"accept": "application/json, text/event-stream"},
            )
            error = answer.json()["result"]["structuredContent"]["error"]
            assert "create_dashboard" not in error["details"]["similar"]

    async def test_an_unknown_tool_gets_the_nearest_names(self, protocol_client):  # noqa: F811
        async with protocol_client() as session:
            refused = await session.call_tool("list_dashboard", {})
            assert _error(refused)["code"] == "NOT_FOUND"
            assert "list_dashboards" in _error(refused)["message"]

    async def test_the_url_chooses_and_read_only_blocks_the_call(self, protocol_client):  # noqa: F811
        async with protocol_client(with_http=True) as (_, http_client):

            async def rpc(url, method, params=None) -> httpx.Response:
                return await http_client.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": method,
                        "params": params or {},
                    },
                    headers={"accept": "application/json, text/event-stream"},
                )

            listed = await rpc("/mcp?toolsets=all", "tools/list")
            assert len(listed.json()["result"]["tools"]) > 100

            typo = await rpc("/mcp?toolsets=nope", "tools/list")
            assert typo.status_code == 400
            assert "Unknown toolset: nope" in typo.json()["error_description"]

            for name, arguments in (
                ("create_dashboard", {"name": "x"}),
                (
                    "run_write_tool",
                    {"name": "create_dashboard", "arguments": {"name": "x"}},
                ),
                # Not "run it with run_write_tool", which is not listed here.
                (
                    "run_read_tool",
                    {"name": "create_dashboard", "arguments": {"name": "x"}},
                ),
            ):
                refused = await rpc(
                    "/mcp?read_only=true",
                    "tools/call",
                    {"name": name, "arguments": arguments},
                )
                error = refused.json()["result"]["structuredContent"]["error"]
                assert error["code"] == "READ_ONLY"

            # The choice belongs to one request and does not leak into the next.
            again = await rpc("/mcp", "tools/list")
            assert "run_write_tool" in [
                t["name"] for t in again.json()["result"]["tools"]
            ]
