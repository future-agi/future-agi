"""The question is written from the arguments that the tool will work with.

Every tool that asks is called in a chat, the question is answered with yes, and what the
question was written from is compared with what the tool was given to do its work. The
arguments come in every form in which models send them.
"""

from __future__ import annotations

import json
import re
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from asgiref.sync import sync_to_async

import ee.falcon_ai.agent as agent_module
from ai_tools.base import BaseTool, ToolResult
from ai_tools.generated import GeneratedAPITool, register_generated_tools
from ai_tools.registry import registry
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.policy import says_it_changes, sends_text_out
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE, start_real_engine
from ee.agent_runtime.tool_effects import effect_of
from ee.falcon_ai.access_change_gate import (
    build_access_change_effects,
    is_access_change_tool,
)
from ee.falcon_ai.agent import AgentLoop
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper
from ee.falcon_ai.question_text import _as_the_tool_takes_it
from ee.falcon_ai.tests.test_one_question_per_request import _turn
from ee.falcon_ai.toolkit.tests.conftest import switch_on_every_tool
from mcp_server.api_executor import (
    ARGUMENT_ERROR_PREFIX,
    DjangoAPIExecutor,
    argument_errors,
)
from mcp_server.usage_helpers import redact_params

ID = "3F0C1A52-9A51-4C4F-8F5C-0A5F6F1F2F3A"
_NULL = {"type": "null"}
_CONNECTOR = {
    "title": {"type": "string"},
    "notify": {"type": "boolean", "default": True},
    "draft": {"type": "boolean"},
    "count": {"type": "integer", "default": 3},
    "price": {"type": "number"},
    "labels": {"type": "array", "items": {"type": "string"}},
    "people": {"anyOf": [{"type": "array", "items": {"type": "string"}}, _NULL]},
    "place": {"$ref": "#/$defs/Place"},
    "either": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
    "note": {"type": ["string", "null"]},
    "anything": {},
}
_PLACE = {"Place": {"type": "object", "properties": {"city": {"type": "string"}}}}


def _connector_tool(name: str, properties: dict[str, Any]) -> MCPToolWrapper:
    schema = {"type": "object", "properties": properties, "required": ["title"]}
    connector = SimpleNamespace(pk="conn-1", id="conn-1", name="tracker")
    return MCPToolWrapper(
        connector,
        {"name": name, "description": name, "inputSchema": {**schema, "$defs": _PLACE}},
    )


def _tools_that_ask(*, v2: bool) -> list[Any]:
    """Every tool of the platform that can wait for a yes, and two of a connector."""
    register_generated_tools()
    own = [
        tool
        for tool in registry.list_all()
        if agent_module._requires_turn_confirmation(tool, outside_content=True)
        or is_access_change_tool(tool, tool.name)
        # The new loops also ask about these, where the page does not offer them.
        or (
            v2
            and (
                effect_of(tool) != "read"
                or says_it_changes(tool)
                or sends_text_out(tool)
            )
        )
    ]
    return [
        *own,
        _connector_tool("create_ticket", _CONNECTOR),
        # No names for the fields of a Python class, and good ones for a server.
        _connector_tool(
            "update_ticket", {**_CONNECTOR, "_id": {"type": "string"}, "copy": {}}
        ),
    ]


def _sample(schema: Any, root: dict[str, Any], depth: int = 0) -> Any:
    """A value that the schema takes."""
    schema = schema if isinstance(schema, dict) else {}
    if there := str(schema.get("$ref", "")).rpartition("/")[2]:
        named = root.get("$defs") or root.get("definitions") or {}
        return _sample(named.get(there), root, depth + 1)
    if "const" in schema:
        return schema["const"]
    if schema.get("enum"):
        return schema["enum"][-1]
    for key in ("anyOf", "oneOf", "allOf"):
        for part in schema.get(key) or ():
            if part != _NULL:
                return _sample(part, root, depth + 1)
    kinds = schema.get("type") or "string"
    kind = kinds if isinstance(kinds, str) else next(k for k in kinds if k != "null")
    if kind == "boolean":
        return not schema.get("default", False)
    if kind in ("integer", "number"):
        return max(schema.get("minimum", 1), schema.get("exclusiveMinimum", 0) + 1)
    if kind == "array":
        least = max(1, schema.get("minItems", 1))
        return [_sample(schema.get("items"), root, depth + 1)] * least
    if kind == "object":
        known = schema.get("properties") or {}
        wanted = known if depth < 3 else schema.get("required") or ()
        return {name: _sample(known.get(name), root, depth + 1) for name in wanted}
    if schema.get("format") == "uuid":
        return ID
    if schema.get("format") == "date-time":
        return "2027-01-01T00:00:00Z"
    if schema.get("format") in ("uri", "url"):
        return "https://example.com/a"
    pattern = schema.get("pattern") or ""
    texts = ("x" * max(1, schema.get("minLength", 1)), f"sha256:{'0' * 64}", "0" * 64)
    return next((text for text in texts if re.search(pattern, text)), texts[0])


def _is_taken(tool: Any, args: dict[str, Any]) -> bool:
    if isinstance(tool, GeneratedAPITool):
        return not argument_errors(tool.generated, args)
    return not isinstance(tool._validated(args), ToolResult)


def _arguments(tool: Any, *, only_required: bool) -> dict[str, Any]:
    """Arguments the tool takes: those it needs, and as many more as fit together."""
    schema = tool.input_schema
    known = schema.get("properties") or {}
    needed = schema.get("required") or []
    if "webhook_url" in known:
        known = {**known, "webhook_url": {"enum": ["https://hooks.slack.com/a/b"]}}
    if "dry_run" in known:
        # A dry run changes nothing, so nobody is asked.
        known = {**known, "dry_run": {"const": False}}
    if "emails" in known:
        known = {**known, "emails": {"enum": [["carla@acme.com"]]}}
    for wanted in (needed, *([*needed, name] for name in known if name not in needed)):
        args = {name: _sample(known[name], schema) for name in wanted}
        if _is_taken(tool, args):
            break
    for name in () if only_required else known:
        more = {**args, name: _sample(known[name], schema)}
        if name not in args and _is_taken(tool, more):
            args = more
    return args


def _lists_as_text(value: Any) -> Any:
    return json.dumps(value) if isinstance(value, (list, dict)) else value


def _all_as_text(value: Any) -> Any:
    return value if isinstance(value, str) else json.dumps(value)


FORMS = {
    "as they are": lambda args: args,
    "only what is needed": lambda args: args,
    "lists and objects as text": lambda args: {
        name: _lists_as_text(value) for name, value in args.items()
    },
    "everything as text": lambda args: {
        name: _all_as_text(value) for name, value in args.items()
    },
    "with a field nobody knows": lambda args: {**args, "this is only a draft": True},
}


@pytest.fixture(params=["python", V2_ENGINE])
def loop(request, monkeypatch, settings):
    if request.param == "omega":
        start_real_engine(settings)
    choice = EngineChoice(name=request.param, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    return request.param


@pytest.fixture
def played(monkeypatch, settings, loop):
    """The tools that ask, what their questions were written from, and what each of them
    was given in the end. Nothing is changed and nothing is sent."""
    tools = _tools_that_ask(v2=loop != "python")
    asked: dict[str, Any] = {}
    ran: dict[str, dict[str, Any]] = {}

    def through_the_api(self, generated, arguments, context, *, check_only=False):
        if not check_only:
            ran[generated.name] = arguments
        return {"status": "ok"}

    def by_hand(tool):
        def execute(params, context):
            ran[tool.name] = params.model_dump(mode="json")
            return ToolResult(content="done")

        return execute

    async def at_the_server(self, connector, name, arguments, **more):
        ran[next(t.name for t in tools if t.name.endswith(name))] = arguments
        return {"content": "done"}

    write = agent_module.write_sentences

    def write_sentences(calls, context):
        asked.update({call.tool_name: call for call in calls})
        return write(calls, context)

    monkeypatch.setattr(DjangoAPIExecutor, "execute_sync", through_the_api)
    monkeypatch.setattr(MCPConnectorProxy, "execute_tool", at_the_server)
    monkeypatch.setattr(
        "ee.falcon_ai.mcp_tools.connector_for_execution", lambda *a, **k: object()
    )
    monkeypatch.setattr(agent_module, "write_sentences", write_sentences)
    for tool in tools:
        if not isinstance(tool, (GeneratedAPITool, MCPToolWrapper)):
            monkeypatch.setattr(tool, "execute", by_hand(tool), raising=False)
            look = partial(BaseTool.refusal_before_run, tool)
            monkeypatch.setattr(tool, "refusal_before_run", look, raising=False)
    every_tool = registry.list_all()
    monkeypatch.setattr(agent_module, "load_tools_for_mode", lambda *a, **k: every_tool)
    monkeypatch.setattr(
        AgentLoop, "_load_mcp_tools", AsyncMock(return_value=tools[-2:])
    )
    monkeypatch.setattr(agent_module._TurnHost, "owes_an_answer", lambda _: False)
    monkeypatch.setattr(agent_module._TurnHost, "on_page", lambda *_: False)
    # Neither the plan is the matter here, nor whether the things exist.
    switch_on_every_tool(settings)
    monkeypatch.setattr("ee.falcon_ai.modes.check_ee_feature", lambda *a, **k: None)
    monkeypatch.setattr(
        "ee.falcon_ai.before_asking._unknown_scenarios", lambda *a: None
    )
    return SimpleNamespace(tools=tools, asked=asked, ran=ran)


def _same(one: Any, other: Any) -> bool:
    """Equal, where 5 and 5.0 are, and 1 and True are not."""
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(
            _same(one[key], other[key]) for key in one
        )
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(_same, one, other))
    return isinstance(one, bool) == isinstance(other, bool) and one == other


def _given(args: Any) -> Any:
    """Without what is empty. A tool has None for what was not sent."""
    if isinstance(args, dict):
        return {k: _given(v) for k, v in args.items() if v is not None}
    return [_given(one) for one in args] if isinstance(args, list) else args


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("form", FORMS)
async def test_every_tool_gets_what_its_question_was_written_from(
    falcon_context, conversation, played, loop, form
):
    only_needed = form == "only what is needed"
    access = [t for t in played.tools if is_access_change_tool(t, t.name)]
    others = [t for t in played.tools if t not in access]
    history: list[dict[str, Any]] = []
    answers: dict[str, str] = {}
    # Who has access is always asked about, and the rest once something was read.
    for tools, before in ((access, []), (others, [("", [("list_datasets", {})])])):
        calls = [
            (tool.name, FORMS[form](_arguments(tool, only_required=only_needed)))
            for tool in tools
        ]
        asked, _, history = await _turn(
            falcon_context,
            conversation,
            "Do all of it",
            history,
            *before,
            ("", calls),
            ("I could not.", []),
        )
        assert asked["finish_reason"] == "confirmation_required"
        answers |= {c["tool_name"]: c["result_full"] for c in asked["tool_calls"]}
        assert not played.ran.keys() & {tool.name for tool in tools}
        _, _, history = await _turn(
            falcon_context, conversation, "yes", history, ("", calls), ("Done.", [])
        )
    played.ran.pop("list_datasets")
    wrong = {}
    for name in played.asked.keys() & played.ran.keys():
        shown = _as_the_tool_takes_it(played.asked[name]).args
        got = redact_params(played.ran[name])
        if not _same(_given(shown), _given(got)):
            wrong[name] = f"asked about {shown}, and the tool got {got}"
    assert not wrong
    assert played.ran.keys() == played.asked.keys()
    for name, call in played.asked.items():
        if call.effects:
            assert call.effects == await sync_to_async(build_access_change_effects)(
                name, played.ran[name], falcon_context
            )
    not_asked = {
        tool.name: answers.get(tool.name, "")[:300]
        for tool in played.tools
        if tool.name not in played.asked
    }
    if form not in ("as they are", "only what is needed"):
        # The platform's own API takes no number that is written as a text, and no name it
        # does not know. That goes back to the model before anybody is asked.
        api = {t.name for t in played.tools if isinstance(t, GeneratedAPITool)}
        for name in api & not_asked.keys():
            assert ARGUMENT_ERROR_PREFIX in not_asked.pop(name)
        assert bool(api & played.asked.keys()) == form.endswith("as text")
    assert not not_asked
