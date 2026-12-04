"""Native GenAI content limits: redacted or broken messages, and ordinary spans."""

import copy
import json

import pytest

from tracer.utils.adapters.otel_genai import OtelGenAIAdapter
from tracer.utils.otel import SpanAttributes


PROFILE = "anthropic-csharp-native-12.56-13.3"


def _normalize(attributes, profile=PROFILE):
    attributes = copy.deepcopy(attributes)
    if profile:
        attributes["fi.normalization.profile"] = profile
    return OtelGenAIAdapter().normalize(attributes)


def _keys(attrs, prefix):
    return [key for key in attrs if key.startswith(prefix)]


SYSTEM = json.dumps([{"type": "text", "content": "synthetic system"}])
INDEXED = {
    "gen_ai.prompt.0.role": "user",
    "gen_ai.prompt.0.content": "synthetic indexed input",
    "gen_ai.completion.0.role": "assistant",
    "gen_ai.completion.0.content": "synthetic indexed output",
}
UNUSABLE = ["", "[REDACTED]", "[{", '{"role": "user"}', None]


@pytest.mark.parametrize("messages", UNUSABLE)
def test_redacted_native_messages_do_not_restore_system(messages):
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.input.messages": messages,
            "gen_ai.system_instructions": SYSTEM,
            **INDEXED,
        }
    )

    assert "input.value" not in attrs
    assert SpanAttributes.RAW_INPUT not in attrs
    assert "query" not in attrs
    assert _keys(attrs, "llm.input_messages.") == []
    # The output side is decided on its own.
    assert json.loads(attrs["output.value"])["content"] == "synthetic indexed output"


@pytest.mark.parametrize("messages", UNUSABLE)
def test_redacted_output_messages_suppress_indexed_output(messages):
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.output.messages": messages,
            **INDEXED,
        }
    )

    assert "output.value" not in attrs
    assert SpanAttributes.RAW_OUTPUT not in attrs
    assert "response" not in attrs
    assert _keys(attrs, "llm.output_messages.") == []
    assert json.loads(attrs["input.value"])[0]["content"] == "synthetic indexed input"


@pytest.mark.parametrize("messages", UNUSABLE)
def test_redacted_messages_block_tool_content_for_their_side_only(messages):
    attrs = _normalize(
        {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.input.messages": messages,
            "gen_ai.tool.call.arguments": '{"q": "synthetic"}',
            "gen_ai.tool.call.result": "synthetic result",
        }
    )

    assert "input.value" not in attrs
    assert attrs["output.value"] == "synthetic result"


def test_present_modern_messages_replace_indexed_messages():
    messages = [{"role": "user", "parts": [{"type": "text", "content": "modern"}]}]
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.input.messages": json.dumps(messages),
            **INDEXED,
        }
    )

    assert [m["content"][0]["text"] for m in json.loads(attrs["input.value"])] == [
        "modern"
    ]


def test_indexed_messages_are_not_given_system_instructions():
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.system_instructions": SYSTEM,
            **INDEXED,
        }
    )

    assert json.loads(attrs["input.value"]) == [
        {"role": "user", "content": "synthetic indexed input"}
    ]


@pytest.mark.parametrize("kind", ["AGENT", "chain"])
def test_non_llm_spans_get_no_message_io(kind):
    attrs = _normalize(
        {
            "fi.span.kind": kind,
            "gen_ai.input.messages": json.dumps([{"role": "user", "parts": []}]),
            "gen_ai.system_instructions": SYSTEM,
            "gen_ai.tool.call.arguments": '{"q": "synthetic"}',
        }
    )

    assert "input.value" not in attrs
    assert SpanAttributes.RAW_INPUT not in attrs


@pytest.mark.parametrize("native", [{}, {"gen_ai.output.messages": "[REDACTED]"}])
@pytest.mark.parametrize("profile", [None, "gemini-cli-tracer-v1"])
def test_ordinary_indexed_messages_survive_empty_legacy_aliases(profile, native):
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "input.value": "",
            "output.value": "[]",
            **INDEXED,
            **native,
        },
        profile=profile,
    )

    # Spans without content presence keep the indexed messages as before.
    assert json.loads(attrs["input.value"]) == [
        {"role": "user", "content": "synthetic indexed input"}
    ]
    assert json.loads(attrs["output.value"]) == {
        "role": "assistant",
        "content": "synthetic indexed output",
    }


@pytest.mark.parametrize("alias", ["input.value", "fi.llm.input", "raw.input"])
def test_empty_input_alias_blocks_indexed_input(alias):
    attrs = _normalize({"gen_ai.operation.name": "chat", alias: "", **INDEXED})

    assert attrs[alias] == ""
    assert attrs.get("input.value", "") == ""
    assert attrs.get(SpanAttributes.RAW_INPUT, "") == ""
    assert "query" not in attrs
    assert _keys(attrs, "llm.input_messages.") == []
    # The output side is decided on its own.
    assert json.loads(attrs["output.value"])["content"] == "synthetic indexed output"


@pytest.mark.parametrize("alias", ["output.value", "fi.llm.output", "raw.output"])
def test_empty_output_alias_blocks_indexed_output(alias):
    attrs = _normalize({"gen_ai.operation.name": "chat", alias: "", **INDEXED})

    assert attrs[alias] == ""
    assert attrs.get("output.value", "") == ""
    assert attrs.get(SpanAttributes.RAW_OUTPUT, "") == ""
    assert "response" not in attrs
    assert _keys(attrs, "llm.output_messages.") == []
    assert json.loads(attrs["input.value"])[0]["content"] == "synthetic indexed input"


def test_empty_aliases_without_profile_keep_indexed_messages():
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "input.value": "",
            "output.value": "",
            **INDEXED,
        },
        profile=None,
    )

    # Spans without content presence keep the indexed messages as before.
    assert json.loads(attrs["input.value"]) == [
        {"role": "user", "content": "synthetic indexed input"}
    ]
    assert json.loads(attrs["output.value"]) == {
        "role": "assistant",
        "content": "synthetic indexed output",
    }
    assert _keys(attrs, "llm.input_messages.") != []
    assert _keys(attrs, "llm.output_messages.") != []
