"""Tests for bounded tool-evaluation context, call caps, and incremental persistence."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import AgentDefinition, CallExecution
from simulate.services.test_executor import (
    MAX_TOOL_CALLS_PER_EVALUATION,
    MAX_TOOL_EVAL_CONTEXT_CHARS,
    MAX_TOOL_EVAL_NEIGHBOR_CALLS,
    TestExecutor,
    _bound_all_tool_calls,
    _bound_tool_eval_context,
)


def test_bound_tool_eval_context_caps_long_strings_and_lists() -> None:
    short = "hello world"
    assert _bound_tool_eval_context(short) == short

    long_text = "A" * 10_000 + "MIDDLE" + "Z" * 10_000
    bounded = _bound_tool_eval_context(long_text, max_chars=1_000)
    assert len(bounded) <= 1_000
    assert bounded.startswith("AAA")
    assert bounded.endswith("ZZZ")
    assert "..." in bounded

    long_msgs = [
        {"role": "user", "content": f"msg-{i} " + "x" * 400} for i in range(40)
    ]
    bounded_msgs = _bound_tool_eval_context(long_msgs, max_chars=2_000)
    assert isinstance(bounded_msgs, list)
    assert len(bounded_msgs) < len(long_msgs)
    assert bounded_msgs[-1] == long_msgs[-1]


def test_bound_all_tool_calls_windows_around_current_index() -> None:
    calls = [{"tool_name": "lookup", "tool_call_id": f"tc-{i}"} for i in range(25)]
    window = _bound_all_tool_calls(calls, current_idx=12, window=10)
    assert len(window) == 10
    assert calls[12] in window
    assert window[0]["tool_call_id"] == "tc-7"
    assert window[-1]["tool_call_id"] == "tc-16"

    small = calls[:4]
    assert _bound_all_tool_calls(small, current_idx=2, window=10) == small


def _make_tool_eval_fixtures(num_calls: int, context_len: int = 30_000):
    tool_calls = [
        {"tool_name": "search", "tool_call_id": f"call_{i}"} for i in range(num_calls)
    ]
    call_data = {
        "conversation_context": "START-" + ("x" * context_len) + "-END",
    }
    test_execution = SimpleNamespace(
        id=uuid.uuid4(),
        execution_metadata={"column_order": []},
        agent_version=None,
        run_test=SimpleNamespace(
            id=uuid.uuid4(),
            enable_tool_evaluation=True,
            agent_definition=SimpleNamespace(
                latest_version=None,
                agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            ),
            organization=SimpleNamespace(id=uuid.uuid4()),
            workspace=SimpleNamespace(id=uuid.uuid4()),
        ),
        save=MagicMock(),
    )
    call_execution = SimpleNamespace(
        id=uuid.uuid4(),
        call_type="chat",
        simulation_call_type=CallExecution.SimulationCallType.TEXT,
        service_provider_call_id=None,
        call_metadata={},
        tool_outputs={},
        evaluation_data={},
        save=MagicMock(),
    )
    return tool_calls, call_data, test_execution, call_execution


@pytest.mark.parametrize(
    ("total_calls", "limit", "evaluated"),
    [
        pytest.param(60, MAX_TOOL_CALLS_PER_EVALUATION, 60, id="long-conversation"),
        pytest.param(13, 8, 8, id="past-the-limit"),
    ],
)
def test_run_tool_evaluation_covers_each_tool_call_up_to_the_limit(
    total_calls: int, limit: int, evaluated: int
) -> None:
    tool_calls, call_data, test_execution, call_execution = _make_tool_eval_fixtures(
        total_calls
    )
    seen_contexts: list[str] = []
    seen_all_tool_calls_lens: list[int] = []

    def _fake_eval(*, tool_call, conversation_context, all_tool_calls):
        seen_contexts.append(conversation_context)
        seen_all_tool_calls_lens.append(len(all_tool_calls))
        return {"result": True, "summary": f"ok {tool_call['tool_call_id']}"}

    fake_agent = SimpleNamespace(
        llm=SimpleNamespace(model_name="gpt-4o-mini", cost={"total_cost": 0.0}),
        _get_chat_data_from_database=lambda _call: call_data,
        _extract_tool_calls=lambda _data: tool_calls,
        _evaluate_single_tool_call=_fake_eval,
    )
    api_row = SimpleNamespace(status="processing")

    executor = TestExecutor(initialize_voice_service=False)
    with (
        patch("simulate.services.test_executor.ToolEvalAgent", return_value=fake_agent),
        patch(
            "simulate.services.test_executor.eval_source",
            return_value="simulate_tool_evaluation",
        ),
        patch(
            "simulate.services.test_executor.append_tool_columns_to_execution_metadata"
        ),
        patch(
            "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
            return_value=api_row,
        ),
        patch("simulate.services.scoring_status.mark_eval_progress"),
        patch("simulate.services.test_executor.MAX_TOOL_CALLS_PER_EVALUATION", limit),
    ):
        executor._run_tool_evaluation(call_execution, test_execution)

    assert len(seen_contexts) == evaluated
    assert all(len(c) <= MAX_TOOL_EVAL_CONTEXT_CHARS for c in seen_contexts)
    assert all(n <= MAX_TOOL_EVAL_NEIGHBOR_CALLS for n in seen_all_tool_calls_lens)
    statuses = [v["status"] for v in call_execution.tool_outputs.values()]
    assert statuses.count("completed") == evaluated
    assert statuses.count("skipped") == total_calls - evaluated
    assert "running" not in statuses
    # A call that was not checked carries no verdict and says why.
    assert all(
        v["value"] == "Skipped" and v["reason"]
        for v in call_execution.tool_outputs.values()
        if v["status"] == "skipped"
    )


def test_run_tool_evaluation_persists_tool_outputs_incrementally_per_call() -> None:
    tool_calls, call_data, test_execution, call_execution = _make_tool_eval_fixtures(
        3, context_len=500
    )
    snapshots: list[dict[str, str]] = []

    def _record_save(*_args, **kwargs) -> None:
        if "tool_outputs" in (kwargs.get("update_fields") or []):
            snapshots.append(
                {k: v["status"] for k, v in call_execution.tool_outputs.items()}
            )

    call_execution.save.side_effect = _record_save
    fake_agent = SimpleNamespace(
        llm=SimpleNamespace(model_name="gpt-4o-mini", cost={"total_cost": 0.0}),
        _get_chat_data_from_database=lambda _call: call_data,
        _extract_tool_calls=lambda _data: tool_calls,
        _evaluate_single_tool_call=lambda **_kw: {"result": True, "summary": "ok"},
    )
    api_row = SimpleNamespace(status="processing")

    executor = TestExecutor(initialize_voice_service=False)
    with (
        patch("simulate.services.test_executor.ToolEvalAgent", return_value=fake_agent),
        patch(
            "simulate.services.test_executor.eval_source",
            return_value="simulate_tool_evaluation",
        ),
        patch(
            "simulate.services.test_executor.append_tool_columns_to_execution_metadata"
        ),
        patch(
            "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
            return_value=api_row,
        ),
        patch("simulate.services.scoring_status.mark_eval_progress"),
    ):
        executor._run_tool_evaluation(call_execution, test_execution)

    completed_counts = [list(s.values()).count("completed") for s in snapshots]
    assert 1 in completed_counts
    assert 2 in completed_counts
    assert 3 in completed_counts


def test_run_tool_evaluation_marks_running_placeholders_failed_on_mid_loop_abort() -> (
    None
):
    tool_calls, call_data, test_execution, call_execution = _make_tool_eval_fixtures(
        3, context_len=500
    )
    fake_agent = SimpleNamespace(
        llm=SimpleNamespace(model_name="gpt-4o-mini", cost={"total_cost": 0.0}),
        _get_chat_data_from_database=lambda _call: call_data,
        _extract_tool_calls=lambda _data: tool_calls,
        _evaluate_single_tool_call=lambda **_kw: {
            "result": True,
            "summary": "first passed",
        },
    )
    api_row = SimpleNamespace(status="processing")

    executor = TestExecutor(initialize_voice_service=False)
    with (
        patch("simulate.services.test_executor.ToolEvalAgent", return_value=fake_agent),
        patch(
            "simulate.services.test_executor.eval_source",
            return_value="simulate_tool_evaluation",
        ),
        patch(
            "simulate.services.test_executor.append_tool_columns_to_execution_metadata"
        ),
        patch(
            "simulate.services.test_executor.log_and_deduct_cost_for_api_request",
            return_value=api_row,
        ),
        patch(
            "simulate.services.scoring_status.mark_eval_progress",
            side_effect=[None, RuntimeError("mid-loop abort")],
        ),
    ):
        executor._run_tool_evaluation(call_execution, test_execution)

    statuses = [v["status"] for v in call_execution.tool_outputs.values()]
    assert statuses.count("completed") == 1
    assert statuses.count("failed") == 2
    assert "running" not in statuses
