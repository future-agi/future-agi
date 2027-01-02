"""Unit tests for ``_inline_refs`` in ``ee.falcon_ai.llm_client``.

The helper flattens JSON Schema ``$defs`` / ``$ref`` so that schemas survive
upstream providers that reject those features in tool function declarations.
Every assertion below pins one observable contract of the helper.

These tests are intentionally pure-Python — no Django, no DB, no network —
so they run fast in CI and prevent regressions on the contract itself.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Import the helper through a path that does not require the Falcon Django app
# to be installed. _inline_refs is a pure-Python function; the surrounding
# module imports httpx + structlog only, which are dev deps.
# ---------------------------------------------------------------------------
from ee.falcon_ai.llm_client import _inline_refs
from ee.falcon_ai.tool_schema import tool_form, tools_form

# ---------------------------------------------------------------------------
# Helpers shared by the assertion suite
# ---------------------------------------------------------------------------


def _walk_count(node: Any, key: str) -> int:
    """Recursively count occurrences of ``key`` in dict/list structure."""
    if isinstance(node, dict):
        n = 1 if key in node else 0
        return n + sum(_walk_count(v, key) for v in node.values())
    if isinstance(node, list):
        return sum(_walk_count(x, key) for x in node)
    return 0


def _property_names(node: Any, out: set[str] | None = None) -> set[str]:
    """Collect every property name declared under any ``properties:`` block."""
    if out is None:
        out = set()
    if isinstance(node, dict):
        if isinstance(node.get("properties"), dict):
            out.update(node["properties"].keys())
        for v in node.values():
            _property_names(v, out)
    elif isinstance(node, list):
        for x in node:
            _property_names(x, out)
    return out


def _assert_no_refs(node: Any) -> None:
    """Assert no $defs / $ref keys anywhere in the structure."""
    assert _walk_count(node, "$defs") == 0, "leaked $defs"
    assert _walk_count(node, "$ref") == 0, "leaked $ref"


# ---------------------------------------------------------------------------
# Basic flatten — the bug the helper was written to fix
# ---------------------------------------------------------------------------


class TestBasicFlatten:
    def test_single_ref_inlines_target(self):
        schema = {
            "type": "object",
            "properties": {"cfg": {"$ref": "#/$defs/Cfg"}},
            "$defs": {
                "Cfg": {"type": "object", "properties": {"name": {"type": "string"}}}
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert flat["properties"]["cfg"]["type"] == "object"
        assert flat["properties"]["cfg"]["properties"]["name"] == {"type": "string"}

    def test_ref_inside_array_items(self):
        schema = {
            "type": "object",
            "properties": {
                "items": {"type": "array", "items": {"$ref": "#/$defs/Item"}}
            },
            "$defs": {"Item": {"type": "integer"}},
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert flat["properties"]["items"]["items"] == {"type": "integer"}

    def test_same_def_referenced_multiple_times(self):
        schema = {
            "type": "object",
            "properties": {
                "a": {"$ref": "#/$defs/Shared"},
                "b": {"$ref": "#/$defs/Shared"},
                "c": {"$ref": "#/$defs/Shared"},
            },
            "$defs": {
                "Shared": {"type": "object", "properties": {"x": {"type": "string"}}}
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        for slot in ("a", "b", "c"):
            assert flat["properties"][slot]["type"] == "object"
            assert flat["properties"][slot]["properties"]["x"] == {"type": "string"}

    def test_nested_refs_resolve_transitively(self):
        schema = {
            "type": "object",
            "properties": {"top": {"$ref": "#/$defs/A"}},
            "$defs": {
                "A": {"type": "object", "properties": {"b": {"$ref": "#/$defs/B"}}},
                "B": {"type": "object", "properties": {"c": {"$ref": "#/$defs/C"}}},
                "C": {"type": "integer"},
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert flat["properties"]["top"]["properties"]["b"]["properties"]["c"] == {
            "type": "integer"
        }


# ---------------------------------------------------------------------------
# Sibling-key preservation — the reviewer's catch
# ---------------------------------------------------------------------------


class TestSiblingPreservation:
    def test_sibling_description_preserved(self):
        schema = {
            "type": "object",
            "properties": {
                "cfg": {
                    "$ref": "#/$defs/Cfg",
                    "description": "Per-slot description",
                }
            },
            "$defs": {
                "Cfg": {"type": "object", "properties": {"x": {"type": "string"}}}
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert flat["properties"]["cfg"]["description"] == "Per-slot description"

    def test_sibling_default_preserved(self):
        schema = {
            "type": "object",
            "properties": {
                "cfg": {
                    "$ref": "#/$defs/Cfg",
                    "default": {"name": "fallback"},
                }
            },
            "$defs": {
                "Cfg": {"type": "object", "properties": {"name": {"type": "string"}}}
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert flat["properties"]["cfg"]["default"] == {"name": "fallback"}

    def test_sibling_title_and_examples_preserved(self):
        schema = {
            "type": "object",
            "properties": {
                "cfg": {
                    "$ref": "#/$defs/Cfg",
                    "title": "Pinned title",
                    "examples": [{"name": "a"}, {"name": "b"}],
                }
            },
            "$defs": {
                "Cfg": {"type": "object", "properties": {"name": {"type": "string"}}}
            },
        }
        flat = _inline_refs(schema)
        assert flat["properties"]["cfg"]["title"] == "Pinned title"
        assert flat["properties"]["cfg"]["examples"] == [{"name": "a"}, {"name": "b"}]

    def test_sibling_wins_on_overlap_per_2020_12(self):
        """JSON Schema 2020-12: siblings constrain the referenced target; on key
        conflict the sibling wins."""
        schema = {
            "type": "object",
            "properties": {
                "cfg": {
                    "$ref": "#/$defs/Cfg",
                    "description": "OVERRIDE",
                }
            },
            "$defs": {
                "Cfg": {
                    "type": "object",
                    "properties": {"x": {"type": "string"}},
                    "description": "TARGET",
                }
            },
        }
        flat = _inline_refs(schema)
        assert flat["properties"]["cfg"]["description"] == "OVERRIDE"

    def test_sibling_value_can_contain_nested_ref(self):
        """A sibling key whose value contains its own $ref must also resolve."""
        schema = {
            "type": "object",
            "properties": {
                "x": {
                    "$ref": "#/$defs/Base",
                    "description": "with nested",
                    "examples": [{"$ref": "#/$defs/Example"}],
                }
            },
            "$defs": {
                "Base": {"type": "object", "properties": {"v": {"type": "integer"}}},
                "Example": {"v": 42},
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert flat["properties"]["x"]["examples"] == [{"v": 42}]
        assert flat["properties"]["x"]["description"] == "with nested"


# ---------------------------------------------------------------------------
# Pass-through / edge cases
# ---------------------------------------------------------------------------


class TestPassThrough:
    def test_primitives_returned_unchanged(self):
        assert _inline_refs(None) is None
        assert _inline_refs(42) == 42
        assert _inline_refs("hello") == "hello"
        assert _inline_refs(True) is True

    def test_empty_dict(self):
        assert _inline_refs({}) == {}

    def test_empty_list(self):
        assert _inline_refs([]) == []

    def test_schema_without_refs_is_unchanged_structurally(self):
        schema = {
            "type": "object",
            "properties": {
                "a": {"type": "string"},
                "b": {"type": "array", "items": {"type": "integer"}},
            },
        }
        before = copy.deepcopy(schema)
        flat = _inline_refs(schema)
        assert flat == schema
        # Input not mutated
        assert schema == before

    def test_ref_to_missing_def_is_passed_through(self):
        """If $ref points into #/$defs/ but the def doesn't exist, leave the
        node alone — Vertex will reject it loudly. Don't silently mangle."""
        schema = {"$ref": "#/$defs/Missing", "$defs": {"Other": {"type": "string"}}}
        flat = _inline_refs(schema)
        # $defs is dropped, $ref survives because no resolution happened
        assert "$ref" in flat
        assert "$defs" not in flat

    def test_external_ref_is_passed_through(self):
        """Refs not pointing into #/$defs/ are out of scope — left alone."""
        schema = {
            "type": "object",
            "properties": {"x": {"$ref": "https://example.com/schema.json"}},
        }
        flat = _inline_refs(schema)
        assert flat["properties"]["x"]["$ref"] == "https://example.com/schema.json"


# ---------------------------------------------------------------------------
# Safety guards — depth limit, mutation, serialisability
# ---------------------------------------------------------------------------


class TestSafety:
    def test_input_is_not_mutated(self):
        schema = {
            "type": "object",
            "properties": {"cfg": {"$ref": "#/$defs/Cfg"}},
            "$defs": {
                "Cfg": {"type": "object", "properties": {"x": {"type": "string"}}}
            },
        }
        snapshot = copy.deepcopy(schema)
        _inline_refs(schema)
        assert schema == snapshot, "input dict was mutated"

    def test_output_is_json_serialisable(self):
        schema = {
            "type": "object",
            "properties": {"cfg": {"$ref": "#/$defs/Cfg", "description": "x"}},
            "$defs": {
                "Cfg": {"type": "object", "properties": {"v": {"type": "integer"}}}
            },
        }
        json.dumps(_inline_refs(schema))  # must not raise

    def test_depth_limit_stops_runaway(self):
        """A self-referential $defs would infinite-loop without the depth guard."""
        schema = {"$ref": "#/$defs/Loop", "$defs": {"Loop": {"$ref": "#/$defs/Loop"}}}
        # Should return in bounded time (depth limit kicks in)
        result = _inline_refs(schema)
        # We don't care about the exact shape — just that it terminated and
        # is serialisable / valid Python.
        json.dumps(result)

    def test_a_schema_inside_itself_ends_without_a_reference(self):
        """A filter group with groups in it: the inner one is an object, no more."""
        schema = {
            "type": "object",
            "properties": {"all": {"$ref": "#/definitions/Group"}},
            "definitions": {
                "Group": {
                    "type": "object",
                    "properties": {
                        "left": {"$ref": "#/definitions/Group"},
                        "right": {
                            "$ref": "#/definitions/Group",
                            "description": "the other side",
                        },
                    },
                }
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        sides = flat["properties"]["all"]["properties"]
        assert sides["left"] == {"type": "object"}
        assert sides["right"] == {"type": "object", "description": "the other side"}

    @pytest.mark.parametrize("keyword", ["$defs", "definitions"])
    def test_definitions_that_double_stay_small(self, keyword):
        """Forty definitions that each use the next one twice would be 2^40 nodes."""
        names = [f"D{i}" for i in range(40)]
        pool = {
            name: {
                "type": "object",
                "properties": {
                    side: {"$ref": f"#/{keyword}/{after}"} for side in ("a", "b")
                },
            }
            for name, after in zip(names, names[1:], strict=False)
        }
        pool[names[-1]] = {"type": "string"}
        tool = {
            "type": "object",
            "properties": {"x": {"$ref": f"#/{keyword}/D0"}},
            keyword: pool,
        }
        flat = _inline_refs([tool, tool])
        _assert_no_refs(flat)
        assert len(json.dumps(flat)) < 1_000_000
        # The second tool is not cut because of the first.
        assert flat[0] == flat[1]


# ---------------------------------------------------------------------------
# "#/definitions/": how the tools made from our own API name their types
# ---------------------------------------------------------------------------


class TestDefinitions:
    def test_reference_is_resolved_and_the_pool_is_gone(self):
        schema = {
            "type": "object",
            "properties": {
                "metrics": {
                    "type": "array",
                    "items": {"$ref": "#/definitions/Metric"},
                }
            },
            "definitions": {
                "Metric": {
                    "type": "object",
                    "properties": {"aggregation": {"$ref": "#/definitions/Agg"}},
                },
                "Agg": {"type": "string", "enum": ["sum", "avg"]},
            },
        }
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        assert "definitions" not in flat
        metric = flat["properties"]["metrics"]["items"]
        assert metric["properties"]["aggregation"]["enum"] == ["sum", "avg"]

    def test_an_argument_may_be_called_definitions(self):
        schema = {
            "type": "object",
            "properties": {
                "definitions": {"type": "object", "description": "word list"},
                "$defs": {"type": "string"},
            },
            "required": ["definitions"],
        }
        assert _inline_refs(schema) == schema

    def test_values_are_left_alone(self):
        value = {"definitions": {"a": 1}, "$ref": "#/definitions/A"}
        schema = {
            "type": "object",
            "properties": {"x": {"type": "object", "default": value}},
            "definitions": {"A": {"type": "string"}},
        }
        assert _inline_refs(schema)["properties"]["x"]["default"] == value


def _blank_lists(schema: object, path: str = "") -> list[str]:
    """Lists whose entries say nothing, as the gateway leaves them for Gemini."""
    found: list[str] = []
    if isinstance(schema, list):
        for item in schema:
            found += _blank_lists(item, path)
    elif isinstance(schema, dict):
        items = schema.get("items")
        if isinstance(items, dict) and not set(items) - {"$ref", "allOf", "title"}:
            found.append(path)
        for key in ("items", "anyOf", "oneOf"):
            found += _blank_lists(schema.get(key), f"{path}/{key}")
        for name, item in (schema.get("properties") or {}).items():
            found += _blank_lists(item, f"{path}.{name}")
    return found


def _query_language(kinds: list[str], keyword: str = "definitions") -> dict:
    """A search filter as Elastic, Mongo or a syntax tree has it: each kind of clause may
    hold every other one."""

    def ref(kind: str) -> dict:
        return {"$ref": f"#/{keyword}/{kind}"}

    clauses = {
        kind: {
            "type": "object",
            "description": f"A {kind} clause of the search",
            "properties": {
                "boost": {"type": "number", "description": "Weight of this clause"},
                **{other: ref(other) for other in kinds if other != kind},
            },
        }
        for kind in kinds
    }
    return {
        "type": "object",
        "properties": {
            "index": {"type": "string"},
            "query": {"anyOf": [ref(kind) for kind in kinds]},
        },
        keyword: clauses,
    }


KINDS = ["bool", "must", "should", "filter", "nested", "match", "range", "exists"]


class TestSizeOfATool:
    @pytest.mark.parametrize("keyword", ["$defs", "definitions"])
    @pytest.mark.parametrize("count", [3, 5, 6, 8])
    def test_types_that_refer_to_each_other_stay_small(self, keyword, count):
        """2.5 KB of a connector became 334 KB in every model call."""
        written = _query_language(KINDS[:count], keyword)
        sent = tool_form(written)
        _assert_no_refs(sent)
        assert keyword not in sent
        assert len(json.dumps(sent)) <= 2 * len(json.dumps(written))
        # Every kind is still told with its fields, and what it may hold by its name.
        clauses = sent["properties"]["query"]["anyOf"]
        assert [clause["description"] for clause in clauses] == [
            f"A {kind} clause of the search" for kind in KINDS[:count]
        ]
        assert set(clauses[0]["properties"]) == {"boost", *KINDS[1:count]}

    def test_the_short_form_is_shorter_than_what_was_written(self):
        written = _query_language(KINDS)
        sent = tool_form(written, short=True)
        _assert_no_refs(sent)
        assert len(json.dumps(sent)) < len(json.dumps(written)) / 4
        assert set(sent["properties"]) == {"index", "query"}

    def test_a_long_description_is_not_repeated_at_every_use(self):
        written = {
            "type": "object",
            "properties": {f"f{n}": {"$ref": "#/$defs/T"} for n in range(300)},
            "$defs": {"T": {"type": "string", "description": "words " * 1_000}},
        }
        sent = tool_form(written)
        assert len(json.dumps(sent)) <= 2 * len(json.dumps(written))
        assert sent["properties"]["f7"]["type"] == "string"

    def test_what_is_only_outlined_has_no_wrong_type(self):
        """A list needs its entries named, and a union has no type of its own."""
        long = {"type": "string", "description": "x" * 900}
        written = {
            "type": "object",
            "properties": {
                "many": {"$ref": "#/$defs/Many"},
                "either": {"$ref": "#/$defs/Either"},
            },
            "$defs": {
                "Many": {"type": "array", "items": long},
                "Either": {"anyOf": [long, {"type": "number"}]},
            },
        }
        sent = tool_form(written, short=True)["properties"]
        assert sent["many"] == {"type": "array", "items": {"type": "string"}}
        assert sent["either"] == {}

    def test_tools_in_a_list_do_not_share_their_room(self):
        tool = {
            "type": "function",
            "function": {"name": "search", "parameters": _query_language(KINDS)},
        }
        first, second = tools_form([tool, tool])
        assert first == second
        assert first["function"]["name"] == "search"
        assert "definitions" in tool["function"]["parameters"]


class TestPointers:
    """A reference is a path, and not only the name of a definition."""

    ROW = {"type": "object", "properties": {"a": {"type": "number"}}}

    @pytest.mark.parametrize("keyword", ["$defs", "definitions"])
    @pytest.mark.parametrize(
        ("path", "definitions"),
        [
            ("Record%3Cstring%2Cnumber%3E", {"Record<string,number>": ROW}),
            ("Record<string,number>", {"Record<string,number>": ROW}),
            ("api~1Row", {"api/Row": ROW}),
            ("a~0b", {"a~b": ROW}),
            ("Mail/properties/from", {"Mail": {"properties": {"from": ROW}}}),
            ("v1/definitions/Row", {"v1": {"definitions": {"Row": ROW}}}),
            ("Either/anyOf/1", {"Either": {"anyOf": [{"type": "null"}, ROW]}}),
        ],
    )
    def test_every_way_to_a_definition_is_followed(self, keyword, path, definitions):
        schema = {
            "type": "object",
            "properties": {"row": {"$ref": f"#/{keyword}/{path}", "title": "Row"}},
            keyword: definitions,
        }
        for form in (_inline_refs, tool_form):
            assert form(schema) == {
                "type": "object",
                "properties": {"row": {**self.ROW, "title": "Row"}},
            }

    def test_a_reference_to_another_argument(self):
        schema = {
            "type": "object",
            "properties": {
                "from": {"type": "string", "format": "email"},
                "to": {"$ref": "#/properties/from"},
                "next": {"$ref": "#"},
            },
        }
        sent = tool_form(schema)["properties"]
        assert sent["to"] == sent["from"]
        assert sent["next"] == {"type": "object"}

    def test_a_name_that_only_the_definitions_explain_keeps_them(self):
        """Claude and OpenAI can follow it. Without them nobody could."""
        schema = {
            "type": "object",
            "properties": {"row": {"$ref": "#row"}},
            "$defs": {"Row": {"$anchor": "row", "type": "object"}},
        }
        assert tool_form(schema) == schema


class TestEveryRegisteredTool:
    """What the model is told of the tools Falcon really has."""

    @pytest.fixture(scope="class")
    def tools(self):
        from ai_tools.registry import registry

        return registry.list_all()

    def test_no_reference_and_no_blank_list_is_left(self, tools):
        assert len(tools) > 250
        wrong = {}
        for tool in tools:
            flat = _inline_refs(tool.input_schema)
            left = _walk_count(flat, "$ref"), _blank_lists(flat)
            if any(left):
                wrong[tool.name] = left
        assert wrong == {}

    def test_none_is_cut(self, tools):
        for tool in tools:
            assert tool_form(tool.input_schema) == _inline_refs(tool.input_schema)

    def test_a_request_hardly_grows(self, tools):
        """The limits of the toolkit count the schema as it is written."""
        written = sum(len(json.dumps(tool.input_schema)) for tool in tools)
        sent = sum(len(json.dumps(_inline_refs(tool.input_schema))) for tool in tools)
        assert sent < written * 1.05

    def test_the_fields_of_a_dashboard_metric_are_told(self, tools):
        tool = next(t for t in tools if t.name == "query_dashboard_metrics")
        fields = _inline_refs(tool.input_schema)["properties"]
        metric = fields["metrics"]["items"]["properties"]
        assert {"name", "type", "aggregation"} <= set(metric)
        assert fields["time_range"]["properties"]


@pytest.mark.parametrize(
    ("beside", "stays"),
    [({"description": "When"}, False), ({"properties": {"b": {}}}, True)],
)
def test_a_described_reference_keeps_its_fields_for_every_provider(beside, stays):
    """{"allOf": [it], "description": ...} is how our catalogue describes a reference.
    The gateway passes no "allOf" on to Gemini."""
    written = {
        "definitions": {"Range": {"type": "object", "properties": {"preset": {}}}},
        "properties": {"when": {"allOf": [{"$ref": "#/definitions/Range"}], **beside}},
    }
    field = _inline_refs(written)["properties"]["when"]
    assert ("allOf" in field) is stays
    if not stays:
        assert field == {
            "type": "object",
            "properties": {"preset": {}},
            "description": "When",
        }


# ---------------------------------------------------------------------------
# Real Pydantic schemas — the actual shape Falcon's tool registry produces
# ---------------------------------------------------------------------------


class TestRealPydanticSchemas:
    def test_pydantic_model_with_nested_field_flattens_cleanly(self):
        class Inner(BaseModel):
            name: str = Field(..., description="Inner name")

        class Outer(BaseModel):
            primary: Inner = Field(..., description="The primary inner")
            fallback: Inner = Field(default=None, description="The fallback inner")  # type: ignore[assignment]

        schema = Outer.model_json_schema()
        # sanity — Pydantic should produce $defs/$ref for the shared Inner type
        assert _walk_count(schema, "$defs") >= 1
        assert _walk_count(schema, "$ref") >= 1

        flat = _inline_refs(schema)
        _assert_no_refs(flat)

        # Per-slot descriptions must survive
        assert flat["properties"]["primary"]["description"] == "The primary inner"
        assert flat["properties"]["fallback"]["description"] == "The fallback inner"

        # Inner field description must also survive into the inlined target
        primary = flat["properties"]["primary"]
        assert primary["properties"]["name"]["description"] == "Inner name"

    def test_pydantic_deeply_nested_models_flatten_cleanly(self):
        class Leaf(BaseModel):
            v: int

        class Mid(BaseModel):
            leaf: Leaf

        class Top(BaseModel):
            mid: Mid

        schema = Top.model_json_schema()
        flat = _inline_refs(schema)
        _assert_no_refs(flat)
        # Walk all the way down to the leaf
        assert (
            flat["properties"]["mid"]["properties"]["leaf"]["properties"]["v"]["type"]
            == "integer"
        )

    def test_property_count_is_preserved(self):
        """Inlining must not silently drop any property name."""

        class Sub(BaseModel):
            a: str
            b: int
            c: bool

        class Top(BaseModel):
            x: Sub
            y: Sub
            z: str

        schema = Top.model_json_schema()
        flat = _inline_refs(schema)
        names_in = _property_names(schema)
        names_out = _property_names(flat)
        assert names_in.issubset(names_out), f"lost properties: {names_in - names_out}"


# ---------------------------------------------------------------------------
# MCP tools — external schemas we don't control. These often arrive with
# $defs / $ref because well-developed MCP servers reuse type definitions.
# The wrapper's ``input_schema`` returns the raw MCP inputSchema verbatim,
# so the helper is the only line of defence before the schema goes on the
# wire.
# ---------------------------------------------------------------------------


class TestMCPToolSchemas:
    def _build_mcp_wrapper(self, tool_schema: dict):
        """Construct an ``MCPToolWrapper`` against a fake connector + supplied
        tool schema, so we can exercise the same path the agent does at
        runtime."""

        # Stand-in connector object; only ``name`` is used by the wrapper
        class _Connector:
            name = "test_connector"

        # Import here so the rest of the test module stays importable even if
        # the wrapper has a heavy import side-effect later.
        from ee.falcon_ai.mcp_tools import MCPToolWrapper

        return MCPToolWrapper(_Connector(), tool_schema)

    def test_mcp_schema_with_defs_ref_flattens_cleanly(self):
        """Representative MCP server response: input contains a reused
        sub-type via $defs / $ref."""
        tool_schema = {
            "name": "fetch_records",
            "description": "Fetch records from the connector",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "primary_filter": {"$ref": "#/$defs/Filter"},
                    "fallback_filter": {"$ref": "#/$defs/Filter"},
                },
                "required": ["primary_filter"],
                "$defs": {
                    "Filter": {
                        "type": "object",
                        "properties": {
                            "field": {"type": "string"},
                            "op": {"type": "string", "enum": ["eq", "neq", "gt", "lt"]},
                            "value": {"type": "string"},
                        },
                        "required": ["field", "op"],
                    }
                },
            },
        }
        wrapper = self._build_mcp_wrapper(tool_schema)

        # The path the agent takes: raw input_schema → flattener
        raw_schema = wrapper.input_schema
        flat = _inline_refs(raw_schema)
        _assert_no_refs(flat)
        # Both slots resolved to the full Filter shape
        for slot in ("primary_filter", "fallback_filter"):
            assert flat["properties"][slot]["type"] == "object"
            assert "field" in flat["properties"][slot]["properties"]
            assert flat["properties"][slot]["properties"]["op"]["enum"] == [
                "eq",
                "neq",
                "gt",
                "lt",
            ]

    def test_mcp_schema_with_per_slot_description_preserved(self):
        """MCP servers commonly attach a per-slot description on top of a
        shared $ref. That description must reach the model."""
        tool_schema = {
            "name": "search",
            "description": "Run a search",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include": {
                        "$ref": "#/$defs/Filter",
                        "description": "Records matching this filter are returned",
                    },
                    "exclude": {
                        "$ref": "#/$defs/Filter",
                        "description": "Records matching this filter are dropped",
                    },
                },
                "$defs": {
                    "Filter": {
                        "type": "object",
                        "properties": {"field": {"type": "string"}},
                    }
                },
            },
        }
        wrapper = self._build_mcp_wrapper(tool_schema)
        flat = _inline_refs(wrapper.input_schema)
        _assert_no_refs(flat)
        assert (
            flat["properties"]["include"]["description"]
            == "Records matching this filter are returned"
        )
        assert (
            flat["properties"]["exclude"]["description"]
            == "Records matching this filter are dropped"
        )

    def test_mcp_schema_without_properties_returns_safe_default(self):
        """If an MCP server returns a tool with no inputSchema.properties,
        the wrapper substitutes a safe default. Flattener must accept that."""
        tool_schema = {"name": "ping", "description": "ping", "inputSchema": {}}
        wrapper = self._build_mcp_wrapper(tool_schema)
        flat = _inline_refs(wrapper.input_schema)
        assert flat == {"type": "object", "properties": {}}

    def test_mcp_schema_deeply_nested_refs(self):
        """Some MCP servers expose deeply nested record types. Flattener must
        resolve refs at every depth."""
        tool_schema = {
            "name": "upsert",
            "description": "Upsert nested record",
            "inputSchema": {
                "type": "object",
                "properties": {"record": {"$ref": "#/$defs/Record"}},
                "$defs": {
                    "Record": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "metadata": {"$ref": "#/$defs/Metadata"},
                        },
                    },
                    "Metadata": {
                        "type": "object",
                        "properties": {
                            "owner": {"$ref": "#/$defs/User"},
                        },
                    },
                    "User": {
                        "type": "object",
                        "properties": {"email": {"type": "string"}},
                    },
                },
            },
        }
        wrapper = self._build_mcp_wrapper(tool_schema)
        flat = _inline_refs(wrapper.input_schema)
        _assert_no_refs(flat)
        leaf = flat["properties"]["record"]["properties"]["metadata"]["properties"][
            "owner"
        ]
        assert leaf == {"type": "object", "properties": {"email": {"type": "string"}}}
