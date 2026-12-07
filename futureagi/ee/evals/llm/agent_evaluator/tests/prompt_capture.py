"""The full prompt AgentEvaluator sends its judge for given inputs, stopped before any model call, and the
non-hosted cases whose prompts golden/non_hosted_prompts.json holds as captured from dev."""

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


def prompt_sent(evaluator_kwargs, inputs, loaded=None):
    """``loaded``, when given, receives each root's object as the explorer store holds it during the run."""
    seen = {}

    async def fake_run(self, *args, **kwargs):
        seen.update(kwargs)
        if loaded is not None:
            from ai_tools.tools.web.trace_explorer import _context_store

            eval_id = evaluator._current_eval_id
            loaded.update(
                {
                    root: data
                    for (eid, root), data in _context_store.items()
                    if eid == eval_id
                }
            )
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
