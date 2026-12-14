"""Unverified skill reads recognised from host tool calls.

A successful Read, Skill or loadSkill tool call on a file under
``skills/<name>/`` gets three flat ``fi.external.skill_read.*`` strings. It is
never a skill.load and never carries a fi.skill.*, fi.skills.* or fi.context.*
key, so no reader of verified loads counts it.
"""

import json
from pathlib import Path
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
from tracer.utils.skill_attributes import (
    LANGFUSE_SKILLS,
    NATIVE_AVAILABILITY,
    READ_NAME,
)
from tracer.utils.trace_ingestion import _serialize_json_field_value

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


def _row(span, project=None, org="org"):
    if project is None:
        project = SimpleNamespace(id="project", trace_type="observe")
    with patch("tracer.utils.otel.calculate_cost_from_tokens", return_value=0):
        converted = _convert_single_span(
            span, {("test", org, "observe"): project}, {}, org
        )
    return converted["observation_span"]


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
        (".agents/skills/refund/references/skills/rates/table.md", "refund"),
        (".claude/skills/refund/references/skills/rates/table.md", "refund"),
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
        "/repo/skills/refund/references/",
        "/repo/skills/refund/references/.",
        "/repo/skills/refund/references/skills/rates/table.md",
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
        ("Skill", {"skill": "123-456-7890"}),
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
        pytest.param("ordinary", {"fi.span.kind": "CHAIN"}, id="fi-native"),
        pytest.param("ordinary", {"other.attribute": "value"}, id="unmatched"),
        pytest.param("Write", _langfuse_attributes(), id="langfuse"),
        pytest.param(
            "execute_tool Write",
            _otel_attributes({"gen_ai.tool.name": "Write"}),
            id="otel-genai",
        ),
    ],
)
def test_a_marker_the_span_arrived_with_is_dropped(name, attributes):
    incoming = {**attributes, **MARKER, "fi.external.skill_\x00read.extra": "value"}
    span = _span(name, "UNSET", incoming)
    normalize_span_attributes([span])
    stored = _serialize_json_field_value(_row(span)["span_attributes"])
    assert _marker(json.loads(stored)) == {}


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
    row = _row(span)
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


@pytest.mark.unit
def test_read_markers_match_collector_vectors():
    fixture = (
        Path(__file__).resolve().parents[4]
        / "fi-collector/exporter/clickhouse25exporter/testdata/skill_reads.json"
    )
    for case in json.loads(fixture.read_text(encoding="utf-8")):
        span = _span(case["name"], case["status"], case["attributes"])
        normalize_span_attributes([span])
        expected = _expected(case["skill"], case["tool"]) if "skill" in case else {}
        row = _row(span)
        assert row["name"] == case["name"]
        assert _marker(row["span_attributes"]) == expected, case["name"]


@pytest.mark.unit
@pytest.mark.parametrize("name", ["true", "null", "1e5"])
def test_read_name_is_a_string_in_storage(name):
    args = {"file_path": f"skills/{name}/SKILL.md"}
    span = _span("Read", "OK", _langfuse_attributes({LF_INPUT: json.dumps(args)}))
    normalize_span_attributes([span])
    assert _row(span)["span_attributes"][READ_NAME] == name


@pytest.mark.unit
@pytest.mark.parametrize("with_availability", [True, False])
def test_otel_read_with_optional_langfuse_availability(with_availability):
    native = '[{"name": "true"}]'
    changes = {NATIVE_AVAILABILITY: native} if with_availability else {}
    span = _span("execute_tool Read", "OK", _otel_attributes(changes))
    normalize_span_attributes([span])
    attrs = _row(span)["span_attributes"]
    assert _marker(attrs) == MARKER
    if with_availability:
        assert attrs[LANGFUSE_SKILLS][NATIVE_AVAILABILITY] == native


@pytest.mark.unit
def test_deep_langfuse_input_does_not_interrupt_batch_normalization():
    bad = _span("Read", "OK", _langfuse_attributes({LF_INPUT: "[" * 60000}))
    good = _span("Read", "OK", _langfuse_attributes())
    normalize_span_attributes([bad, good])
    assert not _marker(bad["attributes"])
    assert _marker(good["attributes"]) == MARKER


@pytest.mark.unit
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("as_json", [True, False])
def test_availability_redaction_and_types_on_the_stored_row(enabled, as_json):
    from tracer.utils import pii_scrubber

    email = "demo@example.test"
    entries = [{"name": "true", "version": "1", "contact": email}]
    native = json.dumps(entries, indent=2) if as_json else entries
    span = _span("Read", "OK", _langfuse_attributes({NATIVE_AVAILABILITY: native}))
    normalize_span_attributes([span])

    def scrub(text, *, strict):
        assert strict
        return text.replace(email, "<EMAIL_ADDRESS>")

    with (
        patch.object(pii_scrubber, "_ensure_engines", return_value=True),
        patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scrub),
    ):
        pii_scrubber.scrub_pii_in_span_batch([span], {"test": enabled})
    row = _row(span)
    if enabled:
        assert email not in json.dumps(row, default=str)
    for column in ("span_attributes", "eval_attributes"):
        retained = row[column][LANGFUSE_SKILLS]
        assert retained["langfuse.trace.id"] == "trace-a"
        value = retained[NATIVE_AVAILABILITY]
        if not enabled:
            assert value == native
        decoded = json.loads(value) if as_json else value
        assert decoded == [
            {
                "name": "true",
                "version": "1",
                "contact": "<EMAIL_ADDRESS>" if enabled else email,
            }
        ]


@pytest.mark.unit
def test_retained_skill_metadata_is_scrubbed_whole_except_source_ids():
    from tracer.utils import pii_scrubber

    email = "jane@example.com"
    token = "<EMAIL_ADDRESS>"

    def scrub(text: str, *, strict: bool) -> str:
        return text.replace(email, token)

    retained = {
        "langfuse.project.id": f"project-{email}",
        "langfuse.trace.id": "trace-a",
        "langfuse.observation.id": "span-a",
        NATIVE_AVAILABILITY: f"availability {email}",
        "loaded_skills": [{"owner": email}],
        "detail": {"content": f"text {email}", "note": f"note {email}"},
        f"fi.skill.owner.{email}": "kept value",
    }
    with patch.object(pii_scrubber, "scrub_pii_in_string", side_effect=scrub):
        scrubbed = pii_scrubber._scrub_attributes(
            {LANGFUSE_SKILLS: retained}, True, None
        )
    assert scrubbed == {
        LANGFUSE_SKILLS: {
            "langfuse.project.id": f"project-{email}",
            "langfuse.trace.id": "trace-a",
            "langfuse.observation.id": "span-a",
            NATIVE_AVAILABILITY: f"availability {token}",
            "loaded_skills": [{"owner": token}],
            "detail": {"content": f"text {token}", "note": f"note {token}"},
            f"fi.skill.owner.{token}": "kept value",
        }
    }


@pytest.mark.unit
def test_oversized_native_availability_does_not_evict_source_ids():
    ids = {
        "langfuse.project.id": "project-a",
        "langfuse.trace.id": "trace-a",
        "langfuse.observation.id": "span-a",
    }
    plain = _span("Read", "OK", _langfuse_attributes(ids))
    large_attrs = {**plain["attributes"], NATIVE_AVAILABILITY: "x" * 65536}
    large = _span("Read", "OK", large_attrs)
    normalize_span_attributes([plain, large])
    assert _row(plain)["span_attributes"][LANGFUSE_SKILLS] == ids
    attrs = _row(large)["span_attributes"]
    assert attrs[LANGFUSE_SKILLS] == ids
    assert attrs["fi.external.langfuse.skills_status"] == "too_large"


@pytest.mark.django_db
def test_invalid_availability_does_not_discard_valid_sibling(observe_project):
    from tracer.models.observation_span import ObservationSpan
    from tracer.utils.trace_ingestion import _bulk_insert_observation_spans

    spans = []
    for i, native in enumerate((r'[{"name":"\ud800"}]', r'{"\udfff":1}', '["true"]')):
        span = _span("Read", "OK", _langfuse_attributes({NATIVE_AVAILABILITY: native}))
        span["span_id"] = f"{i + 1:016x}"
        spans.append(span)
    normalize_span_attributes(spans)
    org = observe_project.organization_id
    rows = [_row(span, observe_project, org) for span in spans]
    _bulk_insert_observation_spans([ObservationSpan(**row) for row in rows])
    for span in spans[:2]:
        attrs = ObservationSpan.objects.get(pk=span["span_id"]).span_attributes
        assert attrs["fi.external.langfuse.skills_status"] == "invalid"
        assert attrs[LANGFUSE_SKILLS] == {"langfuse.trace.id": "trace-a"}
    attrs = ObservationSpan.objects.get(pk=spans[2]["span_id"]).span_attributes
    assert attrs[LANGFUSE_SKILLS][NATIVE_AVAILABILITY] == '["true"]'
    assert _marker(attrs) == MARKER


@pytest.mark.unit
@pytest.mark.parametrize("as_map", [False, True])
@pytest.mark.parametrize(
    "tool,key", [("Read", "file_path"), ("Skill", "skill"), ("loadSkill", "name")]
)
def test_wire_tool_arguments_classified_in_both_encodings(tool, key, as_map):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    from tracer.utils.parsers import deserialize_trace_payload
    from tracer.utils.trace_ingestion import _parse_otel_request

    request = ExportTraceServiceRequest()
    span = request.resource_spans.add().scope_spans.add().spans.add()
    span.name = "execute_tool " + tool
    span.attributes.add(key="gen_ai.operation.name").value.string_value = "execute_tool"
    span.attributes.add(key="gen_ai.tool.name").value.string_value = tool
    args = span.attributes.add(key="gen_ai.tool.call.arguments").value
    value = SKILL_PATH if tool == "Read" else "refund-policy"
    if as_map:
        args.kvlist_value.values.add(key=key).value.string_value = value
    else:
        args.string_value = json.dumps({key: value})
    raw = deserialize_trace_payload(request.SerializeToString(), "protobuf")
    parsed = _parse_otel_request(raw)
    normalize_span_attributes(parsed)
    assert _marker(parsed[0]["attributes"]) == _expected("refund-policy", tool)


@pytest.mark.unit
@pytest.mark.parametrize(
    "tool,first,second",
    [
        ("Read", "file_path", "path"),
        ("Skill", "skill", "name"),
        ("loadSkill", "skill", "name"),
    ],
)
def test_wire_tool_arguments_keep_bytes_entry_out_of_the_string_choice(
    tool, first, second
):
    """A bytes entry in the argument map is not a string, so the tool call is
    read from the next argument. Only the tool-argument pass of
    ``_convert_span_attributes`` keeps it as such; the generic conversion gives
    its base64 text, which the classifier would take as the first string."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    from tracer.utils.parsers import deserialize_trace_payload
    from tracer.utils.trace_ingestion import _parse_otel_request

    request = ExportTraceServiceRequest()
    span = request.resource_spans.add().scope_spans.add().spans.add()
    span.name = "execute_tool " + tool
    span.attributes.add(key="gen_ai.operation.name").value.string_value = "execute_tool"
    span.attributes.add(key="gen_ai.tool.name").value.string_value = tool
    args = span.attributes.add(key="gen_ai.tool.call.arguments").value
    args.kvlist_value.values.add(key=first).value.bytes_value = b"opaque"
    value = SKILL_PATH if tool == "Read" else "refund-policy"
    args.kvlist_value.values.add(key=second).value.string_value = value
    raw = deserialize_trace_payload(request.SerializeToString(), "protobuf")
    parsed = _parse_otel_request(raw)
    arguments = parsed[0]["attributes"]["gen_ai.tool.call.arguments"]
    assert isinstance(arguments[first], dict)
    assert arguments[second] == value
    normalize_span_attributes(parsed)
    assert _marker(parsed[0]["attributes"]) == _expected("refund-policy", tool)
