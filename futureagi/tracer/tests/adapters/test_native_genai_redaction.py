"""Content the GenAI adapter derives is scrubbed with the rest of the span.

The ingestion task normalizes a batch before it scrubs it, so the tool input
and system message the adapter adds must be scrubbed too.
"""

import json
from types import SimpleNamespace
from unittest import mock

from tracer.utils import otel
from tracer.utils.adapters import normalize_span_attributes
from tracer.utils.pii_scrubber import scrub_pii_in_span_batch

EMAIL = "jane.doe@example.com"
TEXT = f"Escalations go to {EMAIL}"
SCRUBBED = "Escalations go to <EMAIL_ADDRESS>"


def _span(attributes):
    """A span from a producer whose profile opts in to content presence."""
    return {
        "project_name": "proj",
        "project_type": "observe",
        "scope": {"name": "com.anthropic.sdk.csharp", "version": "13.3.0"},
        "attributes": attributes,
    }


def test_derived_tool_input_and_system_message_are_scrubbed():
    user = [{"role": "user", "parts": [{"type": "text", "content": "hello"}]}]
    spans = [
        _span(
            {
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.call.arguments": json.dumps({"to": EMAIL}),
            }
        ),
        _span(
            {
                "gen_ai.operation.name": "chat",
                "gen_ai.system_instructions": json.dumps(
                    [{"type": "text", "content": TEXT}]
                ),
                "gen_ai.input.messages": json.dumps(user),
            }
        ),
    ]
    # The ingestion task's order: parse, normalize, scrub, convert.
    normalize_span_attributes(spans)
    assert json.loads(spans[0]["attributes"]["input.value"]) == {"to": EMAIL}
    assert json.loads(spans[1]["attributes"]["input.value"])[0]["role"] == "system"

    scrub_pii_in_span_batch(spans, {"proj": True})

    assert EMAIL not in json.dumps(spans, default=str)
    tool, chat = (span["attributes"] for span in spans)
    assert json.loads(tool["input.value"]) == {"to": "<EMAIL_ADDRESS>"}
    system = json.loads(chat["input.value"])[0]
    part = {"type": "text", "content": SCRUBBED, "text": SCRUBBED}
    assert system == {"role": "system", "content": [part]}
    assert chat["raw.input"][0]["content"][0]["text"] == SCRUBBED

    project = SimpleNamespace(id="project", trace_type="observe")
    projects = {("proj", "org", "observe"): project}
    with mock.patch.object(otel, "calculate_cost_from_tokens", return_value=0):
        stored = [
            otel._convert_single_span(span, projects, {}, "org")["observation_span"]
            for span in spans
        ]
    assert stored[0]["input"] == {"to": "<EMAIL_ADDRESS>"}
    assert stored[1]["input"][0]["content"][0]["text"] == SCRUBBED
    assert EMAIL not in json.dumps(stored, default=str)
