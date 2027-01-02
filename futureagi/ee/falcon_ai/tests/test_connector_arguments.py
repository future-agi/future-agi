"""What the server of a connector gets is what the question says, for any schema.

The schema is written by somebody else, and nobody checks it. A call that is right by it
arrives as it was sent, a field that nobody can send stands in no question, and a schema
that makes no sense costs no more than the help it would have been.
"""

from __future__ import annotations

import json
import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from ai_tools.base import BaseTool, ToolContext, ToolResult
from ee.agent_runtime.contracts import EngineChoice
from ee.agent_runtime.tests.engine_under_test import V2_ENGINE, start_real_engine
from ee.falcon_ai import mcp_tools
from ee.falcon_ai.agent import AgentLoop, _TurnHost
from ee.falcon_ai.change_confirmation import open_confirmation
from ee.falcon_ai.mcp_proxy import MCPConnectorProxy
from ee.falcon_ai.mcp_tools import MCPToolWrapper
from ee.falcon_ai.models import Conversation
from ee.falcon_ai.question_text import HeldCall, _as_the_tool_takes_it, write_sentences
from ee.falcon_ai.schema_parts import SchemaPart
from ee.falcon_ai.tests.test_one_question_per_request import _turn
from ee.falcon_ai.toolkit.connectors import offered_form

TEXT, NULL, NUMBER = {"type": "string"}, {"type": "null"}, {"type": "integer"}
LIST = {"type": "array", "items": TEXT}
LABELLED = {"type": "object", "properties": {"label": TEXT}, "required": ["label"]}


def _tool(schema: Any) -> MCPToolWrapper:
    connector = SimpleNamespace(pk="conn-1", id="conn-1", name="tracker")
    return MCPToolWrapper(connector, {"name": "create_search", "inputSchema": schema})


def _fields(*needed: str, **properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(needed)}


def _same(one: Any, other: Any) -> bool:
    """Equal, where 5 and 5.0 are, and 1 and True are not."""
    if isinstance(one, dict) and isinstance(other, dict):
        return one.keys() == other.keys() and all(_same(one[k], other[k]) for k in one)
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(_same, one, other))
    return isinstance(one, bool) == isinstance(other, bool) and one == other


def _sent(tool: MCPToolWrapper, args: dict[str, Any]) -> dict[str, Any] | None:
    """What goes out, None where the call is sent back to the model."""
    try:
        params = tool.input_model.model_validate(tool._clean_params(args))
    except ValidationError:
        return None
    return tool._sent_arguments(params)


def _said(tool: Any, args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """What the question is written from, and what it calls unknown."""
    call = _as_the_tool_takes_it(
        HeldCall(tool, tool.name, tool.read_params(tool._clean_params(args)))
    )
    return call.args, call.ignored


# ── Where a reference points ────────────────────────────────────────────────────

POINTED = {
    "$defs": {
        "id": NUMBER,
        "a/b": {"type": "object", "properties": {"c~d": NUMBER, "é f": LIST}},
    },
    "properties": {
        "filter": {"type": "object", "properties": {"id": TEXT}},
        "any": {"anyOf": [NUMBER, {"properties": {"id": TEXT}}]},
    },
}


@pytest.mark.parametrize(
    ("ref", "value", "arrives"),
    [
        ("#/properties/filter/properties/id", "007", "007"),
        ("#/properties/filter/properties/id", "ABC-7", "ABC-7"),
        ("#/properties/any/anyOf/1/properties/id", "007", "007"),
        ("#/properties/any/anyOf/0", "7", 7),
        ("#/$defs/id", "7", 7),
        ("#/$defs/a~1b/properties/c~0d", "7", 7),
        ("#/$defs/a~1b/properties/%C3%A9%20f", '["x"]', ["x"]),
        # Nobody can tell what these name.
        ("#/$defs/nothing/id", "007", "007"),
        ("#/$defs/nothing", '["x"]', '["x"]'),
        ("#/properties/any/anyOf/9", "007", "007"),
        ("https://example.com/schema#/$defs/id", "007", "007"),
        ("#id", "007", "007"),
        ("", "007", "007"),
        (7, "007", "007"),
    ],
)
def test_a_reference_is_followed_to_where_it_points(ref, value, arrives):
    schema = {**POINTED, "properties": {**POINTED["properties"], "it": {"$ref": ref}}}
    tool = _tool({**schema, "required": ["it"]})
    assert _sent(tool, {"it": value}) == {"it": arrives}
    assert _said(tool, {"it": value}) == ({"it": arrives}, {})


def test_a_name_that_two_definitions_have_is_taken_for_neither():
    """Many servers nest definitions and count from there, and others from the root."""
    inner = {"$defs": {"id": TEXT}, "$ref": "#/$defs/id"}
    tool = _tool({"$defs": {"id": NUMBER}, **_fields("it", it=inner)})
    assert _sent(tool, {"it": "007"}) == {"it": "007"}


def test_the_question_follows_the_whole_pointer_as_well():
    schema = {
        "$defs": {"filter": {"type": "object", "properties": {"other": TEXT}}},
        **_fields(
            outer={"type": "object", "properties": {"filter": LABELLED}},
            it={"$ref": "#/properties/outer/properties/filter"},
        ),
    }
    args = {"it": {"label": "red"}}
    assert _said(_tool(schema), args) == (args, {})


# ── Every field that is declared, and no other ──────────────────────────────────

PLACES = {
    "allOf": {"allOf": [LABELLED]},
    "anyOf": {"anyOf": [{"required": ["order"]}, LABELLED]},
    "oneOf": {"oneOf": [_fields("state", state=TEXT), LABELLED]},
    "reference": {"$ref": "#/$defs/Labelled", "$defs": {"Labelled": LABELLED}},
    "deeper": {
        "allOf": [{"anyOf": [{"$ref": "#/$defs/Labelled"}, False]}],
        "$defs": {"Labelled": LABELLED},
    },
}


@pytest.mark.parametrize("beside", [True, False])
@pytest.mark.parametrize("place", PLACES)
def test_a_field_arrives_wherever_it_is_declared(place, beside):
    own = {"properties": {"order": TEXT}} if beside else {}
    tool = _tool({"type": "object", **own, **PLACES[place]})
    args = {"order": "recent", "label": "red"} if beside else {"label": "red"}
    assert _sent(tool, args) == args
    for shown in (tool, offered_form(tool)):
        assert _said(shown, args) == (args, {})


def test_a_field_that_is_declared_nowhere_is_not_sent_and_called_unknown():
    tool = _tool({**_fields(order=TEXT), "allOf": [LABELLED]})
    args = {"label": "red", "only a draft": True}
    assert _sent(tool, args) == {"label": "red"}
    assert _said(tool, args) == ({"label": "red"}, {"only a draft": True})


def test_a_field_with_any_name_is_known_in_the_new_loops():
    """There the model sees a shorter schema, without names like these."""
    args = {"Due Date": "x", "$filter": "y", "filter[status]": "z"}
    tool = offered_form(_tool(_fields(**dict.fromkeys(args, TEXT))))
    assert "Due Date" not in tool.input_schema["properties"]
    assert _sent(tool, args) == args
    assert _said(tool, args) == (args, {})


def test_the_default_of_an_alternative_is_left_to_the_server():
    other = _fields(state={"type": "string", "default": "open"})
    tool = _tool({"oneOf": [other, LABELLED]})
    assert _sent(tool, {"label": "red"}) == {"label": "red"}


def test_a_field_of_one_alternative_may_be_anything_in_another():
    numbered = _fields(at=NUMBER)
    for other, arrives in (
        ({}, "007"),
        ({"additionalProperties": False}, 7),
        (False, 7),
    ):
        tool = _tool({"anyOf": [numbered, other]})
        assert _sent(tool, {"at": "007"}) == {"at": arrives}


@pytest.mark.parametrize(
    "where", [{"required": ["limit"]}, {"allOf": [{"required": ["limit"]}]}]
)
def test_a_default_fills_a_field_that_is_needed(where):
    fields = {"limit": {**NUMBER, "default": 20}, "label": TEXT}
    tool = _tool({"type": "object", "properties": fields, **where})
    filled = {"label": "red", "limit": 20}
    assert _sent(tool, {"label": "red"}) == filled
    assert _said(tool, {"label": "red"}) == (filled, {})
    assert _sent(tool, {"label": "red", "limit": None}) is None


def test_a_default_is_shown_as_it_is_sent():
    tool = _tool(_fields(size={"type": "number", "default": False}))
    assert _sent(tool, {})["size"] is False
    assert _said(tool, {})[0]["size"] is False


def test_content_that_its_author_welcomes_is_shown_in_its_place():
    block = {**_fields(type=TEXT), "additionalProperties": True}
    tool = _tool(_fields(children={"type": "array", "items": block}))
    args = {"children": [{"type": "paragraph", "paragraph": {"text": "Hello"}}]}
    assert _sent(tool, args) == args
    assert _said(tool, args) == (args, {})


@pytest.mark.parametrize("welcome", [{}, {"patternProperties": {"^tag_": TEXT}}])
def test_no_field_of_a_list_is_missing_in_the_details(welcome):
    entry = {**LABELLED, **welcome}
    tool = _tool(_fields(filters={"type": "array", "items": entry}))
    north = {"label": "red", "tag_region": "north"}
    args = {"filters": [north, {"label": "blue", "tag_region": "west"}]}
    assert _sent(tool, args) == args
    said, unknown = _said(tool, args)
    if welcome:
        assert (said, unknown) == (args, {})
    else:
        named = {"filters.0.tag_region": "north", "filters.1.tag_region": "west"}
        assert unknown == named
    [sentence] = write_sentences([HeldCall(tool, tool.name, args)], None)
    shown = sentence.text + sentence.details
    assert "north" in shown and "west" in shown


# ── Nulls ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "about",
    [
        {"type": ["string", "null"]},
        {"anyOf": [TEXT, NULL]},
        {"oneOf": [NULL, LABELLED]},
        {"enum": ["open", None]},
        {"$ref": "#/$defs/Maybe"},
        NULL,
        {},
        True,
    ],
)
def test_a_null_is_sent_where_the_field_is_needed_and_takes_it(about):
    defs = {"$defs": {"Maybe": {"type": ["string", "null"]}}}
    needed = _tool({**_fields("assignee", assignee=about), **defs})
    assert _sent(needed, {"assignee": None}) == {"assignee": None}
    assert _said(needed, {"assignee": None}) == ({"assignee": None}, {})
    # Models write it for "nothing" where a field may be left out.
    optional = _tool({**_fields(assignee=about), **defs})
    assert _sent(optional, {"assignee": None}) == {}
    assert _said(optional, {"assignee": None}) == ({}, {})
    assert optional._clean_params({"assignee": None}) == {}


@pytest.mark.parametrize("key", ["oneOf", "anyOf"])
def test_a_field_that_every_alternative_needs_is_needed(key):
    maybe = {"type": ["string", "null"]}
    views = [_fields("view", "who", view={"const": v}, who=maybe) for v in ("a", "b")]
    args = {"view": "a", "who": None}
    for forms, arrives in (
        (views, args),
        ([*views, False], args),
        # Both of the same form, by a reference.
        ([{"allOf": [{"$ref": "#/$defs/View"}]}] * 2, args),
        ([views[0], _fields("view", view={"const": "b"}, who=maybe)], {"view": "a"}),
    ):
        tool = _tool({"type": "object", key: forms, "$defs": {"View": views[0]}})
        assert _sent(tool, args) == arrives
        assert _said(tool, args) == (arrives, {})


@pytest.mark.parametrize(
    "about",
    [TEXT, {"enum": ["open"]}, {"const": 1}, {"anyOf": [TEXT, NUMBER]}, False],
)
def test_a_null_is_refused_where_the_field_is_needed_and_takes_none(about):
    tool = _tool(_fields("assignee", assignee=about))
    assert _sent(tool, {"assignee": None}) is None
    assert isinstance(
        tool.refusal_before_run({"assignee": None}, ToolContext.unauthenticated()),
        ToolResult,
    )


def test_a_null_in_place_of_a_default_sends_neither():
    tool = _tool(_fields(assignee={**TEXT, "default": "me"}))
    assert _sent(tool, {}) == {"assignee": "me"}
    assert _sent(tool, {"assignee": None}) == {}
    assert _said(tool, {"assignee": None}) == ({}, {})


# ── Any schema at all ───────────────────────────────────────────────────────────

NAMES = ("a", "b", "id", "_id", "copy", "x y", "$defs", "")
REFS = (
    "#",
    "#/$defs/a",
    "#/$defs/id",
    "#/$defs/b/properties/a",
    "#/properties/a",
    "#/properties/b/items",
    "#/allOf/0",
    "#/nowhere",
    "a",
)
BROKEN = (True, False, None, 7, "text", [], [None], {}, {"type": 7}, ["string", {}])
KINDS = ("string", "integer", "number", "boolean", "array", "object", "null")
VALUES = (None, True, 0, 7, 1.5, "", "x", "7", "007", "true", "[1]", '{"a": 1}', "[")


def _schema(
    luck: random.Random, broken: float, depth: int = 0, refs: tuple[str, ...] = REFS
) -> Any:
    if luck.random() < broken:
        return luck.choice(BROKEN)
    if depth > 3 or luck.random() < 0.05:
        return luck.choice([True, {}, TEXT, NUMBER, NULL])

    def more(refs: tuple[str, ...] = refs) -> Any:
        return _schema(luck, broken, depth + 1, refs)

    # The referee of a right call gives up on a reference that leads in a circle.
    inside = refs if broken else ()

    made: dict[str, Any] = {}
    if luck.random() < 0.5:
        made["type"] = luck.choice([*KINDS, luck.sample(KINDS, 2)])
    for key in ("properties", "$defs"):
        if luck.random() < 0.35:
            about = inside if key == "$defs" else refs
            made[key] = {name: more(about) for name in luck.sample(NAMES, 3)}
    for key in ("anyOf", "oneOf", "allOf"):
        if luck.random() < 0.2:
            made[key] = [more() for _ in range(luck.randint(1, 3))]
    if refs and luck.random() < 0.2:
        made["$ref"] = luck.choice(refs)
    if broken and luck.random() < 0.3:
        made["default"] = _value(luck)
    if luck.random() < 0.2:
        made["items"] = more()
    if luck.random() < 0.2:
        made["enum"] = luck.sample(VALUES, 3)
    if luck.random() < 0.2:
        made["additionalProperties"] = more()
    if luck.random() < 0.3:
        made["required"] = luck.sample(NAMES, 2)
    for key in made:
        if luck.random() < broken:
            made[key] = luck.choice(BROKEN)
    return made


def _whole(luck: random.Random, broken: float) -> Any:
    # A copy: the pieces above are the same ones each time.
    refs = REFS if broken else tuple(ref for ref in REFS if ref.startswith("#/$defs"))
    schema = json.loads(json.dumps(_schema(luck, broken, 0, refs)))
    if isinstance(schema, dict) and luck.random() > broken:
        schema.pop("type", None)
        schema.pop("enum", None)
        for key in ("properties", "$defs"):
            about = refs if broken or key == "properties" else ()
            names = luck.sample(NAMES, 4)
            schema[key] = {n: _schema(luck, broken, 1, about) for n in names}
    return schema


def _value(luck: random.Random, depth: int = 0) -> Any:
    kind = luck.random()
    if depth < 3 and kind < 0.15:
        return [_value(luck, depth + 1) for _ in range(luck.randint(0, 2))]
    if depth < 3 and kind < 0.35:
        return {n: _value(luck, depth + 1) for n in luck.sample(NAMES, 2)}
    return luck.choice(VALUES)


def _arguments(luck: random.Random) -> dict[str, Any]:
    return {n: _value(luck) for n in luck.sample(NAMES, luck.randint(0, 4))}


class _OwnTool(BaseTool):
    name, description, category = "own", "", "testing"

    def __init__(self, schema: Any) -> None:
        self.schema = schema

    @property
    def input_schema(self) -> Any:
        return self.schema

    def execute(self, params: Any, context: ToolContext) -> ToolResult:
        return ToolResult(content="done")


@pytest.mark.parametrize("seed", range(20))
def test_no_schema_ends_the_turn_and_the_question_says_what_is_sent(seed):
    luck, nobody = random.Random(seed), ToolContext.unauthenticated()
    for _ in range(150):
        schema, args = _whole(luck, broken=0.15), _arguments(luck)
        before = json.dumps([schema, args])
        tool = _tool(schema)
        for shown in (tool, offered_form(tool)):
            sent = _sent(shown, args)
            said, unknown = _said(shown, args)
            write_sentences(
                [HeldCall(shown, shown.name, shown.read_params(args))], None
            )
            refused = shown.refusal_before_run(args, nobody)
            assert (refused is not None) == (sent is None), before
            known = tool.server_schema.fields
            assert sent is None or sent.keys() <= known.keys(), before
            assert not {name for name in unknown if name in known}, before
            if sent is not None and not unknown:
                assert _same(said, sent), before
        own = _OwnTool(schema)
        assert own.read_params(args).keys() == args.keys(), before
        own.refusal_before_run(args, nobody)
        # And nothing is changed by looking.
        assert json.dumps([schema, args]) == before


@pytest.mark.parametrize("seed", range(4))
def test_a_call_that_is_right_by_the_schema_arrives_as_it_was_sent(seed):
    luck, tried = random.Random(seed), 0
    while tried < 150:
        schema, args = _whole(luck, broken=0), _arguments(luck)
        try:
            right = Draft202012Validator(schema).is_valid(args)
        except Exception:  # noqa: BLE001 - a reference that leads nowhere, or in a circle
            continue
        if not right:
            continue
        tried += 1
        part, sent = SchemaPart(schema), _sent(_tool(schema), args)
        text = json.dumps([schema, args])
        assert sent is not None, text
        for name in args.keys() & part.fields.keys():
            if args[name] is None and name not in part.needed:
                assert name not in sent, text
            else:
                assert name in sent and _same(sent[name], args[name]), text


def test_a_schema_of_any_depth_is_read_at_once():
    deep: Any = {"type": "string"}
    for _ in range(300):
        deep = {"allOf": [{"properties": {"a": deep}}, {"anyOf": [deep, NULL]}]}
    names = [f"T{n}" for n in range(200)]
    twice = {
        name: {"anyOf": [{"$ref": f"#/$defs/{after}"}] * 2, "properties": {name: TEXT}}
        for name, after in zip(names, [*names[1:], "T0"], strict=True)
    }
    wide = {"$defs": twice, **_fields(it={"$ref": "#/$defs/T0"}), "$ref": "#/$defs/T0"}
    args: Any = "x"
    for _ in range(300):
        args = {"a": args}
    for schema in (_fields(a=deep), wide):
        tool = _tool(schema)
        assert _said(tool, {"a": args}) is not None


# ── In a chat ───────────────────────────────────────────────────────────────────


@pytest.fixture(params=["python", V2_ENGINE])
def loop(request, monkeypatch, settings):
    if request.param == "omega":
        start_real_engine(settings)
    choice = EngineChoice(name=request.param, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    return request.param


CHATS = {
    "a choice of false": (
        _fields("labels", labels={**LIST, "anyOf": [False, {"items": TEXT}]}),
        {"labels": ["red"]},
        {"labels": ["red"]},
        'labels: "red"',
    ),
    "a field in allOf": (
        {**_fields(order=TEXT), "allOf": [LABELLED]},
        {"order": "recent", "label": "red"},
        {"order": "recent", "label": "red"},
        'order: "recent"; label: "red"',
    ),
    "a pointer": (
        {
            **POINTED,
            "properties": {
                **POINTED["properties"],
                "external_id": {"$ref": "#/properties/filter/properties/id"},
            },
        },
        {"external_id": "007"},
        {"external_id": "007"},
        'external id: "007"',
    ),
    "a needed null": (
        _fields("assignee", assignee={"anyOf": [TEXT, NULL]}),
        {"assignee": None},
        {"assignee": None},
        'assignee: "null"',
    ),
    "a null in place of a default": (
        _fields(title=TEXT, assignee={**TEXT, "default": "me"}),
        {"title": "T", "assignee": None},
        {"title": "T"},
        'title: "T"',
    ),
    "a null for nothing": (
        _fields(title=TEXT, assignee={"type": ["string", "null"]}),
        {"title": "T", "assignee": None},
        {"title": "T"},
        'title: "T"',
    ),
}


@pytest.fixture
def chat(falcon_context, conversation, monkeypatch, loop):
    """A chat with one connector, and what its server got."""
    got: list[dict[str, Any]] = []

    async def at_the_server(self, connector, name, arguments, **more):
        got.append(arguments)
        return {"content": "done"}

    monkeypatch.setattr(MCPConnectorProxy, "execute_tool", at_the_server)
    monkeypatch.setattr(mcp_tools, "connector_for_execution", lambda *a, **k: object())
    monkeypatch.setattr(_TurnHost, "owes_an_answer", lambda _: False)

    async def play(tool, message, history, *script, **options):
        load = AsyncMock(return_value=[tool])
        monkeypatch.setattr(AgentLoop, "_load_mcp_tools", load)
        return await _turn(
            falcon_context, conversation, message, history, *script, **options
        )

    return SimpleNamespace(play=play, got=got, conversation=conversation)


LOOK = ("", [("list_datasets", {})])


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("repeated", ["as it was sent", "without the null"])
@pytest.mark.parametrize("case", CHATS)
async def test_the_question_and_the_server_read_the_same(chat, case, repeated):
    schema, args, arrives, says = CHATS[case]
    tool = _tool(schema)
    asked, _, history = await chat.play(
        tool, "Save the search", [], LOOK, ("", [(tool.name, args)])
    )
    assert asked["finish_reason"] == "confirmation_required"
    assert not chat.got
    assert f"Create search in tracker: {says}" in asked["content"]
    if "assignee" in args and "assignee" not in arrives:
        assert "assignee" not in asked["content"]
    row = await Conversation.no_workspace_objects.aget(pk=chat.conversation.pk)
    [card] = open_confirmation(row.metadata)["calls"]
    # The buttons show the arguments as well.
    assert all((n in card["details"].lower()) == (n in arrives) for n in args)
    again = args if repeated == "as it was sent" else arrives
    await chat.play(tool, "yes", history, ("", [(tool.name, again)]), ("Done.", []))
    # Without that null, the default would be sent. It is another call, which waits.
    another = case == "a null in place of a default" and again is arrives
    assert chat.got == ([] if another else [arrives])


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("saved_by", ["this version", "an earlier one"])
async def test_a_secret_that_the_tool_puts_in_is_shown_to_nobody(chat, saved_by):
    """A question of an earlier version has no note of what the tool puts in."""
    address = "https://ada:SECRET1@example.com/a?token=SECRET2&lang=en"
    schema = _fields(
        "title",
        title=TEXT,
        api_token={**TEXT, "default": "SECRET3"},
        url={**TEXT, "default": address},
        extra={"type": "object", "default": {"urls": [address]}},
    )
    tool = _tool(schema)
    asked, _, history = await chat.play(
        tool, "Save it", [], LOOK, ("", [(tool.name, {"title": "a"})])
    )
    assert asked["finish_reason"] == "confirmation_required"
    saved = Conversation.no_workspace_objects
    row = await saved.aget(pk=chat.conversation.pk)
    held = json.dumps(row.metadata)
    assert '"read_as"' in held
    if saved_by == "an earlier one":
        for call in _calls_in(row.metadata):
            call.pop("read_as", None)
        await row.asave()
    # Written a little differently, so that it is asked about once more.
    more, _, history = await chat.play(
        tool, "yes", history, ("", [(tool.name, {"title": "A"})]), ("Done.", [])
    )
    assert more["finish_reason"] == "confirmation_required"
    assert "example.com/a" in more["content"] and "lang=en" in more["content"]
    _, seen, _ = await chat.play(tool, "What is open?", history, ("Nothing.", []))
    row = await saved.aget(pk=chat.conversation.pk)
    everything = [asked, more, held, row.metadata, [messages for messages, _ in seen]]
    assert "SECRET" not in json.dumps(everything, default=str)


def _calls_in(value: Any) -> list[dict[str, Any]]:
    """The held calls, wherever they are saved."""
    if isinstance(value, dict):
        below = [call for one in value.values() for call in _calls_in(one)]
        return [value, *below] if "args_digest" in value else below
    return (
        [c for one in value for c in _calls_in(one)] if isinstance(value, list) else []
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("as_text", [True, False])
@pytest.mark.parametrize("levels", [90, 450, 700, 5_000])
async def test_a_list_nested_in_itself_ends_no_turn(chat, levels, as_text):
    tool = _tool(_fields("labels", labels={"type": "array"}))
    labels = "[" * levels + "]" * levels
    written = json.dumps({"labels": labels}) if as_text else f'{{"labels": {labels}}}'
    reply, _, _ = await chat.play(
        tool, "Save it", [], LOOK, ("", [(tool.name, written)]), ("No.", [])
    )
    held = reply["finish_reason"] == "confirmation_required"
    assert held == (levels < 100)
