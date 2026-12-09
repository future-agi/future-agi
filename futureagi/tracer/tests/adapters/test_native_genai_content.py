"""Native OTel GenAI content: modern messages, system instructions and tool IO,
for spans whose normalization profile opts in to content presence."""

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


def _text(value):
    return {"type": "text", "content": value, "text": value}


USER = [{"role": "user", "parts": [{"type": "text", "content": "synthetic input"}]}]
ASSISTANT = [
    {
        "role": "assistant",
        "parts": [{"type": "text", "content": "synthetic output"}],
        "finish_reason": "stop",
    }
]
SYSTEM = [{"type": "text", "content": "synthetic system"}]
CHAT = {
    "gen_ai.operation.name": "chat",
    "gen_ai.request.model": "synthetic-model",
    "gen_ai.input.messages": json.dumps(USER),
    "gen_ai.output.messages": json.dumps(ASSISTANT),
}
TOOL = {
    "gen_ai.operation.name": "execute_tool",
    "gen_ai.tool.name": "lookup",
    "gen_ai.tool.call.arguments": json.dumps({"q": "synthetic"}),
    "gen_ai.tool.call.result": json.dumps({"rows": 1}),
}


def test_modern_messages_become_input_and_output_messages():
    attrs = _normalize(CHAT)

    expected_input = [{"role": "user", "content": [_text("synthetic input")]}]
    expected_output = {
        "role": "assistant",
        "finish_reason": "stop",
        "content": [_text("synthetic output")],
    }
    assert attrs[SpanAttributes.SPAN_KIND] == "LLM"
    assert json.loads(attrs["input.value"]) == expected_input
    assert attrs["input.mime_type"] == "application/json"
    assert json.loads(attrs["output.value"]) == expected_output
    assert attrs[SpanAttributes.RAW_INPUT] == expected_input
    assert attrs[SpanAttributes.RAW_OUTPUT] == expected_output
    prefix = "llm.input_messages.0.message"
    assert attrs[f"{prefix}.role"] == "user"
    assert attrs[f"{prefix}.contents.0.message_content.text"] == "synthetic input"
    assert attrs["llm.output_messages.0.message.role"] == "assistant"
    assert json.loads(attrs["query"]) == [_text("synthetic input")]
    # The native keys are kept as sent.
    assert attrs["gen_ai.input.messages"] == CHAT["gen_ai.input.messages"]
    assert attrs["gen_ai.output.messages"] == CHAT["gen_ai.output.messages"]


def test_every_output_message_is_kept_in_order():
    second = {"role": "assistant", "parts": [{"type": "text", "content": "more"}]}
    attrs = _normalize(
        {**CHAT, "gen_ai.output.messages": json.dumps([*ASSISTANT, second])}
    )

    output = json.loads(attrs["output.value"])
    assert [message["content"][0]["text"] for message in output] == [
        "synthetic output",
        "more",
    ]


@pytest.mark.parametrize(
    "part",
    [
        {"type": "tool_call", "id": "c1", "name": "lookup", "arguments": {}},
        {
            "type": "tool_call_response",
            "id": "c1",
            "response": [{"type": "text", "text": "synthetic result"}],
        },
        {"type": "blob", "modality": "image", "mime_type": "image/png", "content": ""},
        {"type": "anthropic_image"},
        {"type": "text", "content": "kept", "text": "explicit"},
    ],
    ids=["tool_call", "tool_call_response", "blob", "vendor", "text-with-text"],
)
def test_non_text_parts_are_kept_intact(part):
    message = {"role": "user", "parts": [part]}
    attrs = _normalize({**CHAT, "gen_ai.input.messages": json.dumps([message])})

    assert json.loads(attrs["input.value"]) == [{"role": "user", "content": [part]}]


def test_messages_without_parts_are_kept():
    messages = [{"role": "user", "content": "synthetic input"}]
    attrs = _normalize({**CHAT, "gen_ai.input.messages": json.dumps(messages)})

    assert json.loads(attrs["input.value"]) == messages
    assert attrs["query"] == "synthetic input"


def test_system_instructions_are_prepended_as_a_system_message():
    attrs = _normalize({**CHAT, "gen_ai.system_instructions": json.dumps(SYSTEM)})

    assert json.loads(attrs["input.value"]) == [
        {"role": "system", "content": [_text("synthetic system")]},
        {"role": "user", "content": [_text("synthetic input")]},
    ]
    assert attrs["llm.input_messages.0.message.role"] == "system"
    assert attrs["llm.input_messages.1.message.role"] == "user"
    assert json.loads(attrs["query"]) == [_text("synthetic input")]


def test_system_instructions_alone_become_the_input():
    attrs = _normalize(
        {
            "gen_ai.operation.name": "chat",
            "gen_ai.system_instructions": json.dumps(SYSTEM),
        }
    )

    assert json.loads(attrs["input.value"]) == [
        {"role": "system", "content": [_text("synthetic system")]}
    ]


@pytest.mark.parametrize(
    "instructions",
    ["synthetic system", "[REDACTED]", "[]", '{"type": "text"}', "[{", None],
)
def test_system_instructions_that_are_not_a_part_list_are_ignored(instructions):
    attrs = _normalize({**CHAT, "gen_ai.system_instructions": instructions})

    assert [m["role"] for m in json.loads(attrs["input.value"])] == ["user"]


def test_tool_span_io_comes_from_call_arguments_and_result():
    attrs = _normalize(TOOL)

    assert attrs[SpanAttributes.SPAN_KIND] == "TOOL"
    assert attrs["input.value"] == TOOL["gen_ai.tool.call.arguments"]
    assert attrs["input.mime_type"] == "application/json"
    assert attrs["output.value"] == TOOL["gen_ai.tool.call.result"]
    assert attrs["output.mime_type"] == "application/json"
    # Tool spans get no LLM aliases.
    assert SpanAttributes.RAW_INPUT not in attrs
    assert SpanAttributes.LLM_MODEL_NAME not in attrs


@pytest.mark.parametrize(
    "value, encoded",
    [
        (False, "false"),
        (0, "0"),
        (1.5, "1.5"),
        ({"rows": 1}, '{"rows": 1}'),
        ([1, 2], "[1, 2]"),
    ],
)
def test_tool_scalars_are_json_encoded(value, encoded):
    attrs = _normalize(
        {
            **TOOL,
            "gen_ai.tool.call.arguments": value,
            "gen_ai.tool.call.result": value,
        }
    )

    for side in ("input", "output"):
        assert attrs[f"{side}.value"] == encoded
        assert json.loads(attrs[f"{side}.value"]) == value


def test_plain_text_tool_result_is_text():
    attrs = _normalize({**TOOL, "gen_ai.tool.call.result": "synthetic result"})

    assert attrs["output.value"] == "synthetic result"
    assert attrs["output.mime_type"] == "text/plain"


def test_tool_result_falls_back_to_the_vendor_result():
    content = json.dumps([{"type": "text", "text": "synthetic result"}])
    attrs = {k: v for k, v in TOOL.items() if k != "gen_ai.tool.call.result"}
    attrs = _normalize({**attrs, "anthropic.tool_result.content": content})

    assert attrs["output.value"] == content


def test_explicit_null_tool_result_does_not_fall_back():
    content = json.dumps([{"type": "text", "text": "synthetic result"}])
    attrs = _normalize(
        {
            **TOOL,
            "gen_ai.tool.call.result": None,
            "anthropic.tool_result.content": content,
        }
    )

    assert "output.value" not in attrs
    assert attrs["input.value"] == TOOL["gen_ai.tool.call.arguments"]


@pytest.mark.parametrize("alias", ["input.value", "fi.llm.input", "raw.input"])
@pytest.mark.parametrize("value", ["explicit", "", "[]", None, False, 0])
@pytest.mark.parametrize("span", ["chat", "tool"])
def test_explicit_legacy_io_wins_over_native_content(span, alias, value):
    source = {**CHAT, "gen_ai.system_instructions": json.dumps(SYSTEM)}
    if span == "tool":
        source = dict(TOOL)
    output_alias = alias.replace("input", "output")
    attrs = _normalize({**source, alias: value, output_alias: value})

    assert attrs[alias] == value
    assert attrs[output_alias] == value
    if alias != "input.value":
        assert "input.value" not in attrs
        assert "output.value" not in attrs
    assert not any(key.startswith("llm.input_messages.") for key in attrs)
    assert not any(key.startswith("llm.output_messages.") for key in attrs)
    assert "query" not in attrs


@pytest.mark.parametrize(
    "source",
    [
        CHAT,
        {**CHAT, "gen_ai.system_instructions": json.dumps(SYSTEM)},
        {"gen_ai.operation.name": "chat", "gen_ai.system_instructions": "[{"},
        TOOL,
        {**TOOL, "gen_ai.tool.call.result": False},
    ],
    ids=["chat", "chat-system", "chat-broken-system", "tool", "tool-scalar"],
)
def test_native_normalization_is_idempotent(source):
    once = _normalize(source)
    twice = _normalize(once)

    assert twice == once


@pytest.mark.parametrize("profile", [None, "gemini-cli-tracer-v1", "unknown"])
@pytest.mark.parametrize(
    "source",
    [
        {**CHAT, "gen_ai.system_instructions": json.dumps(SYSTEM)},
        TOOL,
        {**TOOL, "gen_ai.tool.call.result": None, "anthropic.tool_result.content": ""},
    ],
    ids=["chat", "tool", "tool-vendor"],
)
def test_spans_without_content_presence_keep_todays_adapter_output(profile, source):
    attrs = _normalize(source, profile=profile)

    for key in ("input.value", "output.value", "query", "response"):
        assert key not in attrs
    assert SpanAttributes.RAW_INPUT not in attrs
    assert SpanAttributes.RAW_OUTPUT not in attrs
    assert not any(key.startswith("llm.input_messages.") for key in attrs)
    assert not any(key.startswith("llm.output_messages.") for key in attrs)
    for key, value in source.items():
        assert attrs[key] == value


def test_indexed_messages_without_content_presence_ignore_native_keys():
    attrs = _normalize(
        {
            **CHAT,
            "gen_ai.system_instructions": json.dumps(SYSTEM),
            "input.value": "",
            "gen_ai.prompt.0.role": "user",
            "gen_ai.prompt.0.content": "synthetic indexed input",
        },
        profile=None,
    )

    # Today's behaviour: the indexed messages replace the empty alias.
    assert json.loads(attrs["input.value"]) == [
        {"role": "user", "content": "synthetic indexed input"}
    ]
