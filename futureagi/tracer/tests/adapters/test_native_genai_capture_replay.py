"""Published Anthropic C# OTLP captures, parsed, normalized and converted the
way the ingestion task does it (without the database write)."""

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from tracer.utils import otel
from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.parsers import deserialize_trace_payload
from tracer.utils.trace_ingestion import _parse_otel_request

CAPTURES = Path(__file__).resolve().parents[1] / "fixtures" / "anthropic_csharp"
VERSIONS = pytest.mark.parametrize("version", ["12.56.0", "13.3.0"])
PROFILE = "anthropic-csharp-native-12.56-13.3"


def _text(value):
    return {"type": "text", "content": value, "text": value}


def _converted(capture):
    """(operation, observation span) for each GenAI span in the capture."""
    payload = (CAPTURES / f"{capture}.pb").read_bytes()
    spans = _parse_otel_request(deserialize_trace_payload(payload, "protobuf"))
    normalize_span_attributes(spans)
    project = SimpleNamespace(id="project", trace_type="observe")
    projects = {("anthropic-csharp-contract", "org", "observe"): project}
    converted = []
    with (
        mock.patch.object(otel, "calculate_cost", return_value=None),
        mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0),
    ):
        for span in spans:
            operation = span["attributes"].get("gen_ai.operation.name")
            if operation:
                # The scope and version select the content-presence profile.
                assert span["attributes"]["fi.normalization.profile"] == PROFILE
                result = otel._convert_single_span(span, projects, {}, "org")
                converted.append((operation, result["observation_span"]))
    return converted


@VERSIONS
@pytest.mark.parametrize("capture", ["content", "binary-content"])
def test_chat_capture_stores_system_input_and_output(version, capture):
    [(operation, chat)] = _converted(f"{version}-{capture}")

    user = [_text("PROMPT_SENTINEL")]
    if capture == "binary-content":
        user.append({"type": "anthropic_image"})
    assert operation == "chat"
    assert chat["observation_type"] == "llm"
    assert chat["input"] == [
        {"role": "system", "content": [_text("SYSTEM_SENTINEL")]},
        {"role": "user", "content": user},
    ]
    assert chat["output"] == {
        "role": "assistant",
        "content": [_text("RESPONSE_SENTINEL")],
    }


@VERSIONS
def test_tool_capture_stores_tool_io_and_native_parts(version):
    converted = _converted(f"{version}-tool-content")
    chats = [span for operation, span in converted if operation == "chat"]
    [tool] = [span for operation, span in converted if operation == "execute_tool"]
    [runner] = [span for operation, span in converted if operation == "invoke_agent"]

    result = [{"type": "text", "text": "TOOL_RESULT_SENTINEL"}]
    assert tool["observation_type"] == "tool"
    assert tool["input"] == {}
    assert tool["output"] == result
    prompt = {"role": "user", "content": [_text("PROMPT_SENTINEL")]}
    assert chats[0]["input"] == [prompt]
    call = {"type": "tool_call", "id": "tool_contract", "name": "lookup"}
    assert chats[0]["output"] == {
        "role": "assistant",
        "content": [{**call, "arguments": {}}],
    }
    response = {"type": "tool_call_response", "id": "tool_contract"}
    assert chats[-1]["input"][-1] == {
        "role": "user",
        "content": [{**response, "response": result}],
    }
    assert chats[-1]["output"]["content"] == [_text("RESPONSE_SENTINEL")]
    assert runner["observation_type"] == "agent"
    assert runner["input"] is None
    assert runner["output"] is None
