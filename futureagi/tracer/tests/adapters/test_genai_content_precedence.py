"""Which attribute fills a span's input and output columns.

Spans whose normalization profile opts in to content presence use presence;
every other span keeps the first non-empty value, as before.
"""

from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.utils import otel
from tracer.utils.content_attributes import content_attribute

PARSE = otel.AttributeDecoder.parse_nested_json
MESSAGES = '[{"role": "user", "content": "native"}]'
PRESENCE = {"fi.normalization.profile": "anthropic-csharp-native-12.56-13.3"}
NATIVE = {
    **PRESENCE,
    "gen_ai.input.messages": MESSAGES,
    "gen_ai.output.messages": MESSAGES,
}


def _as(direction, attributes):
    """The input-side ``attributes`` written for ``direction``."""
    return {key.replace("input", direction): v for key, v in attributes.items()}


DIRECTIONS = pytest.mark.parametrize("direction", ["input", "output"])


@DIRECTIONS
@pytest.mark.parametrize(
    "attributes, expected",
    [
        ({"fi.llm.input": "llm", "input.value": "value"}, "llm"),
        ({"fi.llm.input": "", "input.value": "value"}, "value"),
        ({"input.value": "", "raw.input": "raw"}, "raw"),
        ({"input.value": "[]", "raw.input": [{"role": "user"}]}, [{"role": "user"}]),
        ({"input.value": None, "raw.input": None}, None),
        ({"input.value": False}, None),
        ({}, None),
    ],
)
def test_ordinary_legacy_content_retains_existing_raw_fallback(
    direction, attributes, expected
):
    attributes = _as(direction, attributes)

    assert content_attribute(attributes, direction, PARSE) == expected


@pytest.mark.parametrize("profile", [None, "gemini-cli-tracer-v1", "unknown"])
def test_native_keys_without_content_presence_keep_the_fallback(profile):
    attributes = {
        "gen_ai.input.messages": MESSAGES,
        "gen_ai.system_instructions": "[]",
        "gen_ai.tool.call.arguments": "{}",
        "input.value": "",
        "raw.input": "raw",
    }
    if profile:
        attributes["fi.normalization.profile"] = profile

    assert content_attribute(attributes, "input", PARSE) == "raw"
    del attributes["raw.input"]
    native = [{"role": "user", "content": "native"}]
    assert content_attribute(attributes, "input", PARSE) == native
    attributes["gen_ai.input.messages"] = "[REDACTED]"
    assert content_attribute(attributes, "input", PARSE) == "[REDACTED]"


@DIRECTIONS
@pytest.mark.parametrize(
    "attributes, expected",
    [
        ({"input.value": ""}, None),
        ({"input.value": None, "raw.input": "raw"}, None),
        ({"input.value": False}, False),
        ({"input.value": 0}, 0),
        ({"input.value": "[]"}, []),
        ({"input.value": "value", "fi.llm.input": "llm"}, "value"),
        ({"fi.llm.input": "", "raw.input": "raw"}, None),
        ({"raw.input": "raw"}, "raw"),
    ],
)
def test_native_present_alias_wins_even_when_empty(direction, attributes, expected):
    attributes = {**NATIVE, **_as(direction, attributes)}

    assert content_attribute(attributes, direction, PARSE) == expected


@DIRECTIONS
@pytest.mark.parametrize(
    "messages, expected",
    [
        (MESSAGES, [{"role": "user", "content": "native"}]),
        ([{"role": "user"}], [{"role": "user"}]),
        ("[REDACTED]", None),
        ("", None),
        ("[{", None),
        ('{"role": "user"}', None),
        (None, None),
    ],
)
def test_native_without_alias_uses_only_message_lists(direction, messages, expected):
    attributes = {**PRESENCE, f"gen_ai.{direction}.messages": messages}

    assert content_attribute(attributes, direction, PARSE) == expected


@pytest.mark.parametrize(
    "key",
    ["gen_ai.system_instructions", "gen_ai.tool.call.arguments"],
)
def test_other_native_keys_do_not_fill_the_columns(key):
    attributes = {
        **PRESENCE,
        key: '[{"type": "text", "content": "native"}]',
        "raw.input": "",
    }

    assert content_attribute(attributes, "input", PARSE) is None
    assert content_attribute(attributes, "output", PARSE) is None


def test_precedence_is_decided_per_direction():
    attributes = {
        **PRESENCE,
        "gen_ai.output.messages": "[REDACTED]",
        "input.value": "kept",
    }

    assert content_attribute(attributes, "input", PARSE) == "kept"
    assert content_attribute(attributes, "output", PARSE) is None


def _stored(converter, attributes):
    """The observation span a converter builds for one span."""
    span = {
        "project_name": "proj",
        "project_type": "observe",
        "attributes": dict(attributes),
    }
    project = SimpleNamespace(id="project", trace_type="observe")
    with (
        mock.patch.object(otel, "calculate_cost", return_value=None),
        mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0),
        mock.patch.object(otel, "get_or_create_project", return_value=project),
        mock.patch.object(otel, "get_or_create_project_version", return_value=None),
    ):
        if converter == "single":
            converted = otel.convert_otel_span_to_observation_span(span, "org")
        else:
            projects = {("proj", "org", "observe"): project}
            converted = otel._convert_single_span(span, projects, {}, "org")
    return converted["observation_span"]


CONVERTERS = pytest.mark.parametrize("converter", ["single", "bulk"])


@CONVERTERS
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"gen_ai.input.messages": MESSAGES, "gen_ai.output.messages": "[REDACTED]"},
        {
            "fi.normalization.profile": "gemini-cli-tracer-v1",
            "gen_ai.input.messages": MESSAGES,
        },
    ],
    ids=["plain", "native-keys", "other-profile"],
)
def test_converters_keep_the_ordinary_fallback(converter, extra):
    stored = _stored(
        converter,
        {
            "fi.span.kind": "LLM",
            "input.value": "",
            "raw.input": "raw input",
            "output.value": None,
            "raw.output": "raw output",
            **extra,
        },
    )

    assert stored["input"] == "raw input"
    assert stored["output"] == "raw output"


@CONVERTERS
def test_converters_keep_a_present_empty_native_alias(converter):
    stored = _stored(
        converter,
        {
            **PRESENCE,
            "fi.span.kind": "LLM",
            "gen_ai.input.messages": MESSAGES,
            "input.value": "",
            "raw.input": "raw input",
            "gen_ai.output.messages": "[REDACTED]",
            "output.value": None,
            "raw.output": "raw output",
        },
    )

    assert stored["input"] is None
    assert stored["output"] is None


@CONVERTERS
def test_converters_read_native_message_lists(converter):
    stored = _stored(
        converter,
        {
            **PRESENCE,
            "fi.span.kind": "AGENT",
            "gen_ai.input.messages": MESSAGES,
            "gen_ai.output.messages": "[REDACTED]",
        },
    )

    assert stored["input"] == [{"role": "user", "content": "native"}]
    assert stored["output"] is None
