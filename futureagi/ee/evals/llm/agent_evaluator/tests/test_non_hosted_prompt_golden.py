"""Evals that are not hosted harness calls get exactly the prompt they got before hosted call guidance existed.

The expected prompts in golden/non_hosted_prompts.json were captured from dev before the change. A deliberate
change to the shared prompt updates that file in the same PR."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
from ee.falcon_ai.agent import AgentLoop

GOLDEN = json.loads(
    (Path(__file__).parent / "golden" / "non_hosted_prompts.json").read_text()
)

SPANS = [
    {
        "id": "s1",
        "name": "llm-call",
        "observation_type": "llm",
        "status": "OK",
        "input": "hello",
        "output": "hi",
    },
    {
        "id": "s2",
        "name": "tool",
        "observation_type": "tool",
        "status": "ERROR",
        "input": {"q": "x"},
        "output": None,
    },
]
TRACE = {
    "trace_id": "t1",
    "span_count": 2,
    "error_count": 1,
    "total_latency_ms": 1020,
    "spans": SPANS,
}
SESSION = {
    "session_id": "ss1",
    "trace_count": 2,
    "total_spans": 4,
    "traces": [{"trace_id": "t1", "spans": SPANS}],
}
ROW = {"question": "What is 2+2?", "answer": "4"}
NATIVE_CALL = {
    "id": "c1",
    "status": "completed",
    "simulation_call_type": "voice",
    "call_summary": "asked about an order",
    "ended_reason": "customer-ended-call",
    "transcript": [{"speaker": "agent", "content": "Hello"}],
}

CASES = {
    "variables_only": (
        {"rule_prompt": "Is {{output}} a good answer to {{input}}?"},
        {"input": "What is 2+2?", "output": "4", "required_keys": ["input", "output"]},
    ),
    "auto_trace": (
        {"rule_prompt": "Judge the trace {{trace}}"},
        {"trace_context": TRACE, "required_keys": []},
    ),
    "auto_row": (
        {"rule_prompt": "Judge row {{row.answer}}"},
        {"row_context": ROW, "required_keys": []},
    ),
    "auto_call_native": (
        {"rule_prompt": "Judge the call {{call}}"},
        {"call_context": NATIVE_CALL, "required_keys": []},
    ),
    "explicit_session": (
        {
            "rule_prompt": "Judge {{output}}",
            "data_injection": {"session_context": True},
        },
        {"output": "4", "session_context": SESSION, "required_keys": ["output"]},
    ),
    "explicit_call_native": (
        {"rule_prompt": "Judge {{output}}", "data_injection": {"call_context": True}},
        {"output": "4", "call_context": NATIVE_CALL, "required_keys": ["output"]},
    ),
    "explicit_call_and_trace": (
        {
            "rule_prompt": "Judge {{output}}",
            "data_injection": {"call_context": True, "trace_context": True},
        },
        {
            "output": "4",
            "call_context": NATIVE_CALL,
            "trace_context": TRACE,
            "required_keys": ["output"],
        },
    ),
}


class _Seen(Exception):
    pass


def _built(evaluator_kwargs, inputs):
    seen = {}

    async def fake_run(self, *args, **kwargs):
        seen.update(kwargs)
        raise _Seen

    evaluator = AgentEvaluator(
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
        **evaluator_kwargs,
    )
    tool_context = SimpleNamespace(organization=None, workspace=None, user=None)
    with (
        patch.object(AgentLoop, "run", fake_run),
        patch.object(AgentEvaluator, "_build_tool_context", return_value=tool_context),
        # The evaluator reports the stopped loop as its user-facing ValueError.
        pytest.raises(ValueError),
    ):
        evaluator._evaluate(False, **inputs)

    def norm(text):
        text = text.replace(evaluator._current_eval_id, "<EVAL_ID>")
        return re.sub(r"Today is \d{4}-\d{2}-\d{2}", "Today is <DATE>", text)

    return {
        "system_prompt": norm(seen["system_prompt_override"]),
        "user_message": norm(seen["user_message"]),
    }


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_prompt_is_byte_for_byte_the_stored_one(name):
    evaluator_kwargs, inputs = CASES[name]

    assert _built(dict(evaluator_kwargs), inputs) == GOLDEN[name]
