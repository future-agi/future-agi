"""Unverified skill reads recognised from host tool calls.

A successful Read, Skill or loadSkill tool call on a file under
``skills/<name>/`` gets three flat ``fi.external.skill_read.*`` strings. It is
never a skill.load and never carries a fi.skill.*, fi.skills.* or fi.context.*
key, so no reader of verified loads counts it.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from model_hub.services.skills_hub import limits
from tracer.services.clickhouse.query_builders.filters import (
    validate_skill_filter_item,
)
from tracer.services.clickhouse.v2.adapter import adapt
from tracer.utils.adapters import normalize_span_attributes, skill_reads
from tracer.utils.adapters.base import _ADAPTER_REGISTRY, BaseTraceAdapter
from tracer.utils.otel import _convert_single_span

PROJECT_ID = "44444444-4444-4444-8444-444444444444"
SKILL_PATH = "/home/u/.claude/skills/refund-policy/SKILL.md"
OUTSIDE = json.dumps({"file_path": "/repo/skills/README.md"})
TRAVERSAL = json.dumps({"file_path": "/h/.claude/skills/../../etc/passwd"})
VERIFIED_PREFIXES = ("fi.skill.", "fi.skills.", "fi.context.")
LF_TYPE = "langfuse.observation.type"
LF_LEVEL = "langfuse.observation.level"
LF_INPUT = "langfuse.observation.input"
LF_OUTPUT = "langfuse.observation.output"


def _expected(name, tool):
    return {
        "fi.external.skill_read.evidence": "agent_read_unverified",
        "fi.external.skill_read.name": name,
        "fi.external.skill_read.tool": tool,
    }


MARKER = _expected("refund-policy", "Read")


def _marker(attributes):
    return {
        key: value
        for key, value in attributes.items()
        if key.startswith("fi.external.skill_read.")
    }


def _changed(attributes, changes):
    """``attributes`` with ``changes`` applied; a None value removes the key."""
    result = dict(attributes)
    for key, value in (changes or {}).items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = value
    return result


def _langfuse_attributes(changes=None):
    attributes = {
        LF_TYPE: "tool",
        LF_LEVEL: "DEFAULT",
        LF_INPUT: json.dumps({"file_path": SKILL_PATH}),
        LF_OUTPUT: json.dumps("# Refund policy"),
        "langfuse.trace.id": "trace-a",
    }
    return _changed(attributes, changes)


def _otel_attributes(changes=None):
    attributes = {
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "Read",
        "gen_ai.tool.call.id": "call-1",
        "gen_ai.tool.call.arguments": json.dumps({"file_path": SKILL_PATH}),
    }
    return _changed(attributes, changes)


def _span(name, status, attributes):
    return {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "name": name,
        "scope": {"name": "host-agent"},
        "project_name": "test",
        "project_type": "observe",
        "start_time": 1792024600000000000,
        "end_time": 1792024600000000000,
        "status": status,
        "attributes": dict(attributes),
    }


def _read_arguments(padding):
    return json.dumps({"file_path": SKILL_PATH, "padding": padding})


def _evidence_filter(value):
    return {
        "column_id": "skill.evidence",
        "filter_config": {
            "filter_type": "text",
            "filter_op": "in",
            "filter_value": [value],
        },
    }


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "path,name",
    [
        ("/h/u/.claude/skills/refund-policy/SKILL.md", "refund-policy"),
        (".agents/skills/refund/references/api.md", "refund"),
        ("./skills/refund/SKILL.md", "refund"),
        ("C:\\Users\\u\\.claude\\skills\\refund\\SKILL.md", "refund"),
        ("/a/skills/refund/assets/skills/x.md", "refund"),
    ],
)
def test_a_file_under_a_skill_directory_names_the_skill(path, name):
    expected = _expected(name, "Read")
    assert skill_reads.skill_name_from_path(path) == name
    assert skill_reads.unverified_skill_read("Read", {"file_path": path}) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "/repo/src/skills.py",
        "/repo/myskills/refund/SKILL.md",
        "/repo/skills-old/refund/SKILL.md",
        "/repo/Skills/refund/SKILL.md",
        "/repo/skills/README.md",
        "/repo/skills/refund/",
    ],
)
def test_a_path_outside_a_skill_directory_does_not_match(path):
    assert skill_reads.skill_name_from_path(path) is None
    assert skill_reads.unverified_skill_read("Read", {"file_path": path}) == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    "path",
    [
        "/h/.claude/skills/../../etc/passwd",
        "skills/refund/../../secret.md",
        "/h/.claude/skills/refund/../../../etc/passwd",
        "skills/%2e%2e/SKILL.md",
        "skills/..%2F..%2Fetc/SKILL.md",
        "C:\\x\\skills\\..\\y\\SKILL.md",
        "skills/Refund/SKILL.md",
        "skills/555-123-4567/SKILL.md",
        "skills/-refund/SKILL.md",
        "skills/refund--policy/SKILL.md",
        "skills/true/SKILL.md",
        "skills/1e5/SKILL.md",
        "skills/" + "a" * 65 + "/SKILL.md",
        "skills/refund\x00/SKILL.md",
        "skills/refund/SKILL.md\x00",
    ],
)
def test_traversal_and_names_outside_the_hub_grammar_do_not_match(path):
    assert skill_reads.skill_name_from_path(path) is None
    assert skill_reads.unverified_skill_read("Read", {"file_path": path}) == {}


@pytest.mark.unit
def test_name_and_path_bounds():
    name = "a" * skill_reads.MAX_SKILL_NAME
    assert skill_reads.skill_name_from_path(f"skills/{name}/f.md") == name
    head = "skills/refund/"
    longest = head + "x" * (skill_reads.MAX_PATH_BYTES - len(head))
    assert len(longest.encode("utf-8")) == 4096
    assert skill_reads.skill_name_from_path(longest) == "refund"
    assert skill_reads.skill_name_from_path(longest + "x") is None
    # The bound is in UTF-8 bytes: two-byte characters reach it sooner.
    assert skill_reads.skill_name_from_path(head + "é" * 2042) is None


@pytest.mark.unit
def test_name_grammar_and_length_match_the_hub():
    assert skill_reads._SKILL_NAME_RE.pattern == limits.NAME_RE
    assert skill_reads.MAX_SKILL_NAME == limits.MAX_NAME


# ---------------------------------------------------------------------------
# Tools and arguments
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "tool",
    ["Write", "Edit", "Bash", "read", "readFile", "skill", "skill_read", None],
)
def test_other_tools_on_a_skill_path_give_no_marker(tool):
    arguments = {
        "file_path": SKILL_PATH,
        "path": SKILL_PATH,
        "skill": "refund-policy",
        "name": "refund-policy",
        "command": f"cat {SKILL_PATH}",
    }
    assert skill_reads.unverified_skill_read(tool, arguments) == {}
    assert skill_reads.unverified_skill_read(tool, json.dumps(arguments)) == {}


@pytest.mark.unit
def test_read_takes_the_first_string_of_file_path_then_path():
    read = skill_reads.unverified_skill_read
    assert read("Read", {"file_path": None, "path": SKILL_PATH}) == MARKER
    assert read("Read", {"path": SKILL_PATH}) == MARKER
    assert read("Read", {"file_path": "/repo/README.md", "path": SKILL_PATH}) == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("Skill", {"skill": "refund"}),
        ("loadSkill", {"name": "refund"}),
        ("Skill", json.dumps({"skill": "refund"})),
        ("Skill", {"skill": 7, "name": "refund"}),
        ("loadSkill", {"name": ".claude/skills/refund/SKILL.md"}),
    ],
)
def test_skill_tools_name_the_skill(tool, arguments):
    expected = _expected("refund", tool)
    assert skill_reads.unverified_skill_read(tool, arguments) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("Skill", {"skill": "../refund"}),
        ("loadSkill", {"name": "refund/../../x"}),
        ("Skill", {"skill": "..\\refund"}),
        ("Skill", {"skill": "Refund"}),
        ("Skill", {"skill": "refund policy"}),
        ("Skill", {"skill": "plugin:refund"}),
        ("Skill", {"skill": "null"}),
        ("Skill", {"skill": 7}),
        ("Skill", {"command": "refund"}),
        ("loadSkill", {"name": "/repo/refund/SKILL.md"}),
    ],
)
def test_skill_arguments_that_are_not_a_skill_name_give_no_marker(tool, arguments):
    assert skill_reads.unverified_skill_read(tool, arguments) == {}


@pytest.mark.unit
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param('{"file_path": ', id="truncated"),
        pytest.param("[" * 60000, id="deeply-nested"),
        pytest.param(json.dumps([SKILL_PATH]), id="list"),
        pytest.param(json.dumps(SKILL_PATH), id="bare-string"),
        pytest.param("", id="empty"),
        pytest.param(None, id="none"),
        pytest.param(42, id="number"),
    ],
)
def test_malformed_arguments_give_no_marker(arguments):
    assert skill_reads.unverified_skill_read("Read", arguments) == {}


@pytest.mark.unit
def test_arguments_bound_is_64_kib():
    padding = skill_reads.MAX_ARGUMENTS_BYTES - len(_read_arguments(""))
    at_bound = _read_arguments("x" * padding)
    over = _read_arguments("x" * (padding + 1))
    assert len(at_bound.encode("utf-8")) == 65536
    assert skill_reads.unverified_skill_read("Read", at_bound) == MARKER
    assert skill_reads.unverified_skill_read("Read", over) == {}


# ---------------------------------------------------------------------------
# Langfuse adapter, through normalize_span_attributes
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_langfuse_read_tool_observation_is_marked_unverified():
    span = _span("Read", "UNSET", _langfuse_attributes())

    normalize_span_attributes([span])

    attrs = span["attributes"]
    assert span["name"] == "Read"
    assert _marker(attrs) == MARKER
    assert attrs["gen_ai.trace.source"] == "langfuse"
    assert attrs["gen_ai.span.kind"] == "TOOL"
    assert not [key for key in attrs if key.startswith(VERIFIED_PREFIXES)]
    assert not [key for key in attrs if key.startswith("langfuse.")]
    # Only the name is kept from the path.
    for value in _marker(attrs).values():
        assert "/" not in value
        assert "SKILL.md" not in value


@pytest.mark.unit
@pytest.mark.parametrize("tool,key", [("Skill", "skill"), ("loadSkill", "name")])
def test_langfuse_skill_tool_observation_is_marked_unverified(tool, key):
    attributes = _langfuse_attributes({LF_INPUT: json.dumps({key: "refund-policy"})})
    span = _span(tool, "OK", attributes)

    normalize_span_attributes([span])

    assert _marker(span["attributes"]) == _expected("refund-policy", tool)
    assert span["name"] == tool


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,status,changes",
    [
        pytest.param("Read", "UNSET", {LF_LEVEL: "ERROR"}, id="level-error"),
        pytest.param("Read", "ERROR", {}, id="status-error"),
        pytest.param("Read", "UNSET", {LF_OUTPUT: None}, id="no-output"),
        pytest.param("Read", "UNSET", {LF_OUTPUT: "null"}, id="null-output"),
        pytest.param("Read", "UNSET", {LF_TYPE: "span"}, id="not-a-tool"),
        pytest.param("Write", "UNSET", {}, id="write-tool"),
        pytest.param("Bash", "UNSET", {}, id="bash-tool"),
        pytest.param("skill.load", "UNSET", {}, id="skill-load-name"),
        pytest.param("Read", "UNSET", {LF_INPUT: OUTSIDE}, id="non-skills-path"),
        pytest.param("Read", "UNSET", {LF_INPUT: TRAVERSAL}, id="traversal"),
    ],
)
def test_langfuse_observation_that_is_not_a_successful_read_is_not_marked(
    name, status, changes
):
    span = _span(name, status, _langfuse_attributes(changes))

    normalize_span_attributes([span])

    assert _marker(span["attributes"]) == {}
    assert span["name"] == name


# ---------------------------------------------------------------------------
# OTel GenAI adapter, through normalize_span_attributes
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({}, id="execute-tool"),
        pytest.param(
            {"gen_ai.operation.name": None, "fi.span.kind": "TOOL"}, id="tool-kind"
        ),
    ],
)
def test_otel_genai_read_tool_execution_is_marked_unverified(changes):
    span = _span("execute_tool Read", "OK", _otel_attributes(changes))

    normalize_span_attributes([span])

    attrs = span["attributes"]
    assert span["name"] == "execute_tool Read"
    assert _marker(attrs) == MARKER
    assert attrs["gen_ai.trace.source"] == "traceai"
    assert not [key for key in attrs if key.startswith(VERIFIED_PREFIXES)]


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,status,changes",
    [
        pytest.param(
            "execute_tool Read",
            "UNSET",
            {"error.type": "FileNotFoundError"},
            id="error-type",
        ),
        pytest.param("execute_tool Read", "ERROR", {}, id="status-error"),
        pytest.param(
            "execute_tool Write",
            "UNSET",
            {"gen_ai.tool.name": "Write"},
            id="write-tool",
        ),
        pytest.param(
            "execute_tool Bash",
            "UNSET",
            {
                "gen_ai.tool.name": "Bash",
                "gen_ai.tool.call.arguments": json.dumps(
                    {"command": f"cat {SKILL_PATH}"}
                ),
            },
            id="bash-tool",
        ),
        pytest.param("chat", "UNSET", {"gen_ai.operation.name": "chat"}, id="chat"),
        pytest.param("skill.load", "UNSET", {}, id="skill-load-name"),
        pytest.param(
            "execute_tool Read",
            "UNSET",
            {"gen_ai.tool.call.arguments": OUTSIDE},
            id="non-skills-path",
        ),
        pytest.param(
            "execute_tool Read",
            "UNSET",
            {"gen_ai.tool.call.arguments": TRAVERSAL},
            id="traversal",
        ),
    ],
)
def test_otel_genai_span_that_is_not_a_successful_read_is_not_marked(
    name, status, changes
):
    span = _span(name, status, _otel_attributes(changes))

    normalize_span_attributes([span])

    assert _marker(span["attributes"]) == {}
    assert span["name"] == name


# ---------------------------------------------------------------------------
# Both adapters
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,attributes",
    [
        pytest.param("Write", _langfuse_attributes(), id="langfuse"),
        pytest.param(
            "execute_tool Write",
            _otel_attributes({"gen_ai.tool.name": "Write"}),
            id="otel-genai",
        ),
    ],
)
def test_a_marker_the_span_arrived_with_is_dropped(name, attributes):
    span = _span(name, "UNSET", {**attributes, **MARKER})

    normalize_span_attributes([span])

    assert _marker(span["attributes"]) == {}


@pytest.mark.unit
def test_only_the_langfuse_and_otel_genai_adapters_override_span_dispatch():
    default = BaseTraceAdapter.normalize_span_data
    overriding = set()
    for _, name, adapter in _ADAPTER_REGISTRY:
        if type(adapter).normalize_span_data is not default:
            overriding.add(name)
    assert overriding == {"langfuse", "otel_genai"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,attributes",
    [
        pytest.param("Read", _langfuse_attributes(), id="langfuse"),
        pytest.param("execute_tool Read", _otel_attributes(), id="otel-genai"),
    ],
)
def test_unverified_read_reaches_clickhouse_as_a_plain_span(name, attributes):
    span = _span(name, "UNSET", attributes)
    normalize_span_attributes([span])
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        row = _convert_single_span(
            span, {("test", "org", "observe"): project}, {}, "org"
        )["observation_span"]
    assert row["name"] == name

    ch = adapt(
        {
            "project_id": PROJECT_ID,
            "trace_id": row["trace_id"],
            "id": row["id"],
            "name": row["name"],
            "observation_type": row["observation_type"],
            "start_time": row["start_time"],
            "status": row["status"],
            "span_attributes": row["span_attributes"],
        }
    )
    assert ch.name == name
    assert ch.name != "skill.load"
    for key, value in MARKER.items():
        assert ch.attrs_string[key] == value
    for key in ("fi.skill.version_id", "fi.skill.id", "fi.skill.digest"):
        assert key not in ch.attrs_string
    assert not [key for key in ch.attrs_string if key.startswith(VERIFIED_PREFIXES)]


@pytest.mark.unit
def test_unverified_evidence_is_not_a_skill_evidence_filter_value():
    validate_skill_filter_item(_evidence_filter("agent_read"))
    with pytest.raises(ValueError):
        validate_skill_filter_item(_evidence_filter("agent_read_unverified"))
