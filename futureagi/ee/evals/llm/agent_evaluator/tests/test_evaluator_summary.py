from unittest.mock import patch

import pytest

from ee.evals.llm.agent_evaluator.evaluator import (
    EXPLORE_TRACE_ACTIONS_MENU,
    AgentEvaluator,
    _summarize_root_data,
)


def test_summarize_root_data_converts_span_count_to_integer():
    result = _summarize_root_data({
        "span_count": "12",
        "error_count": "2",
        "total_latency_ms": 150.5,
    })

    assert result["span_count"] == 12
    assert isinstance(result["span_count"], int)
    assert result["error_count"] == 2


@pytest.mark.parametrize(
    "value",
    ["invalid", "12.5", None, -1, True],
)
def test_summarize_root_data_rejects_invalid_span_count(value):
    result = _summarize_root_data({
        "span_count": value,
    })

    assert "span_count" not in result


def test_dataset_summary_is_in_user_prompt_not_system_scaffolding():
    evaluator = AgentEvaluator(
        rule_prompt="Evaluate the trace. It contains {{trace.span_count}} spans.",
        model="turing_large",
        output_type="Pass/Fail",
        organization_id="org-1",
        workspace_id="ws-1",
    )
    trace_context = {
        "span_count": 12,
        "error_count": 2,
        "total_latency_ms": 150.5,
    }
    agent_result = {
        "content": '{"result": "Pass", "explanation": "ok"}',
        "tool_calls": [],
    }
    with (
        patch.object(evaluator, "_build_llm_override", return_value={}),
        patch.object(evaluator, "_run_agent", return_value=agent_result) as run_agent,
    ):
        evaluator.run(
            trace_context=trace_context,
            required_keys=[],
        )

    kwargs = run_agent.call_args.kwargs
    user_prompt = run_agent.call_args.args[0]
    system_scaffolding = kwargs["tool_scaffolding"]

    # Dataset statistics must be present in the user prompt as JSON.
    assert "Context Data (JSON)" in user_prompt
    assert '"span_count": 12' in user_prompt
    assert '"error_count": 2' in user_prompt
    assert '"total_latency_ms": 150.5' in user_prompt

    # Dataset statistics must not leak into system scaffolding.
    assert '"span_count": 12' not in system_scaffolding
    assert '"error_count": 2' not in system_scaffolding

    # Exploration instructions must remain in system scaffolding.
    assert "Context Reference" in system_scaffolding
    assert "How to Explore" in system_scaffolding
    assert EXPLORE_TRACE_ACTIONS_MENU in system_scaffolding
