"""Unit tests for optimiser analysis terminal call filtering and scenario payload shaping."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from simulate.models import CallExecution
from simulate.utils import agent_optimiser


class _FakeCallQuerySet:
    def __init__(self, items: list) -> None:
        self._items = items

    def __iter__(self):
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def count(self) -> int:
        return len(self._items)

    def only(self, *_fields):
        return self


def _make_call(
    *,
    status: Any,
    overall_score: float | None = None,
    avg_agent_latency_ms: int | None = None,
    response_time_ms: int | None = None,
    talk_ratio: float | None = None,
    customer_cost_cents: int | None = None,
    ai_interruption_count: int | None = None,
    user_interruption_count: int | None = None,
    error_message: str | None = None,
    ended_reason: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        error_message=error_message,
        ended_reason=ended_reason,
        simulation_call_type="voice",
        call_metadata={
            "conversation_branch": "billing",
            "row_data": {
                "conversation_branch": "billing",
                "branch_category": "support",
                "outcome": "",
                "situation": "",
            },
        },
        customer_latency_metrics={},
        customer_cost_breakdown={},
        customer_cost_cents=customer_cost_cents,
        avg_agent_latency_ms=avg_agent_latency_ms,
        response_time_ms=response_time_ms,
        ai_interruption_count=ai_interruption_count,
        user_interruption_count=user_interruption_count,
        talk_ratio=talk_ratio,
        overall_score=overall_score,
        tool_outputs={},
        conversation_metrics_data=None,
        eval_outputs={},
    )


@pytest.mark.unit
def test_analysis_readable_call_filter_requires_connected_for_cancelled_calls() -> None:
    """Readable filter includes completed/failed plus connected cancelled calls only."""
    from simulate.selectors.debug_failures import CONNECTED

    q_filter = agent_optimiser._analysis_readable_call_filter()
    assert q_filter.connector == "OR"
    assert len(q_filter.children) == 2
    terminal_branch, cancelled_branch = q_filter.children
    assert terminal_branch == (
        "status__in",
        (CallExecution.CallStatus.COMPLETED, CallExecution.CallStatus.FAILED),
    )
    assert cancelled_branch.connector == "AND"
    assert ("status", CallExecution.CallStatus.CANCELLED) in cancelled_branch.children
    assert CONNECTED in cancelled_branch.children
    rendered = str(q_filter).lower()
    assert "pending" not in rendered
    assert "registered" not in rendered
    assert "in_progress" not in rendered


@pytest.mark.unit
def test_prepare_simulation_analysis_input_includes_failed_call_status_and_null_metrics() -> (
    None
):
    """Failed terminal calls enter analysis with status/error info and None for NULL metrics."""
    te_id = uuid.uuid4()
    te = SimpleNamespace(
        id=te_id,
        status="failed",
        run_test_id=uuid.uuid4(),
        run_test=SimpleNamespace(id=uuid.uuid4(), name="Run A"),
        eval_explanation_summary_status="pending",
    )
    failed_call = _make_call(
        status=CallExecution.CallStatus.FAILED,
        error_message="Agent returned HTTP 500",
        ended_reason="provider_error",
    )
    captured_calls: list[tuple[tuple, dict]] = []

    def _fake_filter(*args, **kwargs):
        captured_calls.append((args, kwargs))
        return _FakeCallQuerySet([failed_call])

    te_qs = MagicMock()
    te_qs.get.return_value = te
    call_qs = MagicMock()
    call_qs.filter.side_effect = _fake_filter

    with (
        patch(
            "simulate.utils.agent_optimiser.TestExecution",
            SimpleNamespace(objects=te_qs),
        ),
        patch(
            "simulate.utils.agent_optimiser.CallExecution",
            SimpleNamespace(objects=call_qs, CallStatus=CallExecution.CallStatus),
        ),
        patch.object(agent_optimiser, "_get_eval_configs", return_value=[]),
        patch.object(agent_optimiser, "live_eval_specs", return_value={}),
        patch.object(
            agent_optimiser,
            "calculate_aggregate_metrics",
            return_value={"total_calls": 1},
        ),
    ):
        payload = agent_optimiser.prepare_simulation_analysis_input(str(te_id))

    assert payload is not None
    assert len(captured_calls) == 1
    pos_args, kw_args = captured_calls[0]
    assert len(pos_args) == 1
    assert str(pos_args[0]) == str(agent_optimiser._analysis_readable_call_filter())
    assert kw_args == {"test_execution": te}

    assert len(payload["scenarios"]) == 1
    scenario = payload["scenarios"][0]
    assert scenario["call_execution_id"] == str(failed_call.id)
    assert scenario["status"] == CallExecution.CallStatus.FAILED
    assert scenario["error_message"] == "Agent returned HTTP 500"
    assert scenario["ended_reason"] == "provider_error"
    assert scenario["metrics"]["csat"] is None
    assert scenario["metrics"]["avg_agent_latency_ms"] is None
    assert scenario["metrics"]["response_time_ms"] is None
    assert scenario["metrics"]["talk_ratio"] is None
    assert scenario["metrics"]["customer_cost_cents"] is None


@pytest.mark.unit
def test_construct_scenarios_from_calls_preserves_explicit_zero_metrics() -> None:
    """Explicit 0/0.0 metrics stay numeric while None stays None."""
    completed_call = _make_call(
        status=CallExecution.CallStatus.COMPLETED,
        overall_score=0.0,
        avg_agent_latency_ms=0,
        response_time_ms=0,
        talk_ratio=0.0,
        customer_cost_cents=0,
        ai_interruption_count=0,
        user_interruption_count=0,
    )
    scenarios = agent_optimiser.construct_scenarios_from_calls(
        _FakeCallQuerySet([completed_call])
    )
    assert len(scenarios) == 1
    scenario = scenarios[0]
    assert scenario["status"] == CallExecution.CallStatus.COMPLETED
    assert "error_message" not in scenario
    assert "ended_reason" not in scenario
    assert scenario["metrics"]["csat"] == 0.0
    assert scenario["metrics"]["avg_agent_latency_ms"] == 0
    assert scenario["metrics"]["response_time_ms"] == 0
    assert scenario["metrics"]["talk_ratio"] == 0.0
    assert scenario["metrics"]["customer_cost_cents"] == 0


@pytest.mark.unit
def test_prepare_simulation_analysis_input_returns_none_when_no_readable_calls() -> (
    None
):
    te_id = uuid.uuid4()
    te = SimpleNamespace(
        id=te_id,
        status="cancelled",
        run_test_id=uuid.uuid4(),
        run_test=SimpleNamespace(id=uuid.uuid4(), name="Run Empty"),
    )
    te_qs = MagicMock()
    te_qs.get.return_value = te
    call_qs = MagicMock()
    call_qs.filter.return_value = _FakeCallQuerySet([])

    with (
        patch(
            "simulate.utils.agent_optimiser.TestExecution",
            SimpleNamespace(objects=te_qs),
        ),
        patch(
            "simulate.utils.agent_optimiser.CallExecution",
            SimpleNamespace(objects=call_qs, CallStatus=CallExecution.CallStatus),
        ),
    ):
        assert agent_optimiser.prepare_simulation_analysis_input(str(te_id)) is None


def test_analysis_call_only_fields_exist_on_call_execution_model():
    """Every field in _ANALYSIS_CALL_ONLY_FIELDS must be a real CallExecution field."""
    import ast
    from pathlib import Path

    from simulate.utils import agent_optimiser

    model_src = (
        Path(__file__).resolve().parents[1] / "models" / "test_execution.py"
    ).read_text()
    tree = ast.parse(model_src)
    model_fields: set[str] = {"created_at", "updated_at", "deleted"}
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "CallExecution":
            for item in node.body:
                if isinstance(item, ast.Assign):
                    for target in item.targets:
                        if isinstance(target, ast.Name):
                            model_fields.add(target.id)
                elif isinstance(item, ast.AnnAssign) and isinstance(
                    item.target, ast.Name
                ):
                    model_fields.add(item.target.id)

    missing = [
        field
        for field in agent_optimiser._ANALYSIS_CALL_ONLY_FIELDS
        if field.split("__")[0] not in model_fields
    ]
    assert missing == []
