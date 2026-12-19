"""Unit tests ensuring optimiser analysis input includes terminal calls (not only completed)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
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


@pytest.mark.unit
def test_prepare_simulation_analysis_input_includes_failed_and_cancelled_terminal_calls() -> (
    None
):
    te_id = uuid.uuid4()
    te = SimpleNamespace(
        id=te_id,
        status="failed",
        run_test_id=uuid.uuid4(),
        run_test=SimpleNamespace(id=uuid.uuid4()),
    )
    failed_call = SimpleNamespace(
        id=uuid.uuid4(),
        status=CallExecution.CallStatus.FAILED,
        duration_seconds=35,
    )
    captured_filters: list[dict] = []

    def _fake_filter(**kwargs):
        captured_filters.append(kwargs)
        statuses = kwargs.get("status__in")
        if statuses and CallExecution.CallStatus.FAILED in statuses:
            return _FakeCallQuerySet([failed_call])
        return _FakeCallQuerySet([])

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
            SimpleNamespace(
                objects=call_qs,
                CallStatus=CallExecution.CallStatus,
            ),
        ),
        patch.object(agent_optimiser, "_get_eval_configs", return_value=[]),
        patch.object(
            agent_optimiser,
            "_build_fix_your_agent_eval_templates",
            return_value=([], set(), {}),
        ),
        patch.object(
            agent_optimiser,
            "construct_scenarios_from_calls",
            return_value=[{"scenario_id": "s1", "calls": [str(failed_call.id)]}],
        ),
        patch.object(agent_optimiser, "live_eval_specs", return_value=[]),
        patch.object(
            agent_optimiser,
            "calculate_aggregate_metrics",
            return_value={"total_calls": 1},
        ),
        patch.object(
            agent_optimiser,
            "_resolve_simulation_type",
            return_value="voice",
        ),
        patch.object(
            agent_optimiser,
            "construct_cluster_dict_by_eval",
            return_value={},
        ),
    ):
        payload = agent_optimiser.prepare_simulation_analysis_input(str(te_id))

    assert payload is not None
    assert payload["test_execution_id"] == str(te_id)
    assert len(captured_filters) == 1
    flt = captured_filters[0]
    assert flt["test_execution"] is te
    assert flt["deleted"] is False
    assert set(flt["status__in"]) == {
        CallExecution.CallStatus.COMPLETED,
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
    }


@pytest.mark.unit
def test_prepare_simulation_analysis_input_excludes_non_terminal_calls() -> None:
    statuses = set(agent_optimiser._ANALYSIS_TERMINAL_CALL_STATUSES)
    assert CallExecution.CallStatus.COMPLETED in statuses
    assert CallExecution.CallStatus.FAILED in statuses
    assert CallExecution.CallStatus.CANCELLED in statuses
    assert CallExecution.CallStatus.PENDING not in statuses
    assert CallExecution.CallStatus.ONGOING not in statuses
    assert CallExecution.CallStatus.ANALYZING not in statuses


@pytest.mark.unit
def test_prepare_simulation_analysis_input_returns_none_when_no_terminal_calls() -> (
    None
):
    te_id = uuid.uuid4()
    te = SimpleNamespace(id=te_id, status="failed", run_test_id=uuid.uuid4())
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
            SimpleNamespace(
                objects=call_qs,
                CallStatus=CallExecution.CallStatus,
            ),
        ),
    ):
        assert agent_optimiser.prepare_simulation_analysis_input(str(te_id)) is None
