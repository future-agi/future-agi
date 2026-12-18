"""Unit tests for optimiser refresh short-lock handoff and narrow call projection."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.db.models import QuerySet

from simulate.models import AgentOptimiserRun
from simulate.utils import agent_optimiser
from simulate.utils.test_execution import calculate_aggregate_metrics


@pytest.mark.unit
def test_calculate_aggregate_metrics_uses_single_aggregate_query_and_matches_parity():
    qs = MagicMock()
    qs.aggregate.return_value = {
        "total_calls": 4,
        "completed_calls": 3,
        "pending_calls": 0,
        "queued_calls": 0,
        "failed_calls": 1,
        "connected_calls": 3,
        "avg_score": 7.5,
        "avg_response": 1249.6,
        "avg_agent_latency": 410.2,
        "avg_user_interruption_count": 1.25,
        "avg_talk_ratio": 1.5,
    }
    qs.__iter__.side_effect = AssertionError("must not hydrate CallExecution rows")

    with patch(
        "simulate.utils.test_execution.aggregate_eval_scores",
        return_value={("cfg-1", "Helpfulness"): [85.0]},
    ):
        result = calculate_aggregate_metrics(qs, live_evals={})

    qs.aggregate.assert_called_once()
    qs.count.assert_not_called()
    qs.filter.assert_not_called()
    assert result["total_calls"] == 4
    assert result["success_rate"] == 75.0
    assert result["calls_attempted"] == 4
    assert result["connected_calls"] == 3
    assert result["calls_connected_percentage"] == 75.0
    assert result["failed_calls"] == 1
    assert result["avg_score"] == 7.5
    assert result["avg_response"] == 1250
    assert result["avg_agent_latency"] == 410
    assert result["avg_user_interruption_count"] == 1.2
    assert result["agent_talk_percentage"] == 60.0
    assert result["customer_talk_percentage"] == 40.0
    assert result["avg_helpfulness"] == 85.0


@pytest.mark.unit
def test_prepare_simulation_analysis_input_projects_narrow_fields_and_streams_chunks():
    call_obj = SimpleNamespace(
        id=uuid.uuid4(),
        status="completed",
        call_metadata={"conversation_branch": "billing", "row_data": {}},
        simulation_call_type="chat",
        customer_latency_metrics={},
        customer_cost_breakdown={},
        customer_cost_cents=12,
        avg_agent_latency_ms=100,
        response_time_ms=200,
        ai_interruption_count=0,
        user_interruption_count=1,
        talk_ratio=1.0,
        overall_score=8.0,
        tool_outputs={},
        conversation_metrics_data={"avg_latency_ms": 150, "turn_count": 4},
        eval_outputs={},
    )

    projected_qs = MagicMock(spec=QuerySet)
    projected_qs.iterator.return_value = iter([call_obj])
    projected_qs.__iter__.side_effect = AssertionError(
        "construct_scenarios_from_calls must stream via iterator()"
    )

    chat_only_qs = MagicMock(spec=QuerySet)
    chat_only_qs.iterator.return_value = iter([call_obj])

    base_qs = MagicMock(spec=QuerySet)
    base_qs.count.return_value = 1

    def _only(*fields):
        if fields == ("simulation_call_type", "conversation_metrics_data"):
            return chat_only_qs
        assert fields == agent_optimiser._ANALYSIS_CALL_ONLY_FIELDS
        return projected_qs

    base_qs.only.side_effect = _only

    te = SimpleNamespace(
        id=uuid.uuid4(),
        run_test_id=uuid.uuid4(),
        run_test=SimpleNamespace(id=uuid.uuid4(), name="Run A"),
        eval_explanation_summary_status="pending",
    )

    with (
        patch.object(agent_optimiser.TestExecution.objects, "get", return_value=te),
        patch.object(
            agent_optimiser.CallExecution.objects, "filter", return_value=base_qs
        ),
        patch.object(agent_optimiser, "_get_eval_configs", return_value=[]),
        patch.object(agent_optimiser, "live_eval_specs", return_value={}),
        patch.object(
            agent_optimiser,
            "calculate_aggregate_metrics",
            return_value={"total_calls": 1},
        ),
    ):
        payload = agent_optimiser.prepare_simulation_analysis_input(str(te.id))

    assert payload is not None
    assert payload["metadata"]["call_count"] == 1
    assert payload["metadata"]["simulation_type"] == "text"
    assert payload["aggregate_metrics"]["chat"] == {
        "agg_avg_latency_ms": 150.0,
        "agg_turn_count": 4.0,
    }
    projected_qs.iterator.assert_called_once_with(
        chunk_size=agent_optimiser._ANALYSIS_CALL_CHUNK_SIZE
    )
    projected_qs.count.assert_not_called()
    chat_only_qs.iterator.assert_called_once_with(
        chunk_size=agent_optimiser._ANALYSIS_CALL_CHUNK_SIZE
    )


@pytest.mark.unit
def test_create_optimiser_run_prepare_input_false_skips_heavy_prepare():
    te = SimpleNamespace(id=uuid.uuid4())
    optimiser = SimpleNamespace(id=uuid.uuid4())
    created_run = SimpleNamespace(id=uuid.uuid4(), status="pending")

    with (
        patch(
            "tracer.services.simulation_investigation.debug_failures_refusal",
            return_value=None,
        ) as mock_refusal,
        patch.object(
            agent_optimiser, "prepare_simulation_analysis_input"
        ) as mock_prepare,
        patch.object(
            agent_optimiser.AgentOptimiserRun.objects,
            "create",
            return_value=created_run,
        ) as mock_create,
    ):
        run = agent_optimiser.create_optimiser_run_for_test_execution(
            te, optimiser, prepare_input=False
        )

    assert run is created_run
    mock_refusal.assert_called_once_with(te)
    mock_prepare.assert_not_called()
    mock_create.assert_called_once_with(
        agent_optimiser=optimiser,
        input_data={"test_execution_id": str(te.id), "cluster_dict_by_eval": None},
    )


@pytest.mark.unit
def test_populate_optimiser_run_input_distinguishes_empty_from_server_error():
    run = SimpleNamespace(id=uuid.uuid4(), input_data={})
    te_id = uuid.uuid4()

    # Case 1: No completed calls -> returns False and deletes pending placeholder
    with (
        patch.object(
            agent_optimiser, "prepare_simulation_analysis_input", return_value=None
        ),
        patch.object(agent_optimiser.AgentOptimiserRun.objects, "filter") as mock_flt,
    ):
        assert agent_optimiser.populate_optimiser_run_input(run, te_id) is False
        mock_flt.assert_called_once_with(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        )
        mock_flt.return_value.delete.assert_called_once()

    # Case 2: Unexpected DB/server error -> re-raises after deleting placeholder
    with (
        patch.object(
            agent_optimiser.TestExecution.objects,
            "get",
            side_effect=RuntimeError("db down"),
        ),
        patch.object(agent_optimiser.AgentOptimiserRun.objects, "filter") as mock_flt,
    ):
        with pytest.raises(RuntimeError, match="db down"):
            agent_optimiser.populate_optimiser_run_input(run, te_id)
        mock_flt.assert_called_once_with(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        )
        mock_flt.return_value.delete.assert_called_once()

    # ContextVar is always reset so direct calls still swallow exceptions as None
    assert agent_optimiser._RAISE_ON_PREPARE_ERROR.get() is False


@pytest.mark.unit
def test_refresh_view_releases_lock_before_heavy_prepare():
    from simulate.views import run_test as run_test_views

    events: list[str] = []
    te_id = uuid.uuid4()
    te = SimpleNamespace(id=te_id, pk=te_id)
    run = SimpleNamespace(id=uuid.uuid4(), status="pending")

    @contextmanager
    def _fake_atomic():
        events.append("lock_enter")
        yield
        events.append("lock_exit")

    def _fake_create(execution, optimiser, *, prepare_input=True):
        assert prepare_input is False
        events.append("create_pending")
        return run

    def _fake_populate(created_run, execution_id):
        events.append("populate_input")
        return True

    def _fake_dispatch(created_run, execution_id):
        events.append("dispatch")

    view = run_test_views.TestExecutionOptimiserAnalysisRefreshView()
    request = SimpleNamespace(
        organization=SimpleNamespace(id=uuid.uuid4()),
        user=SimpleNamespace(organization=None),
        data={},
        query_params={},
    )

    with (
        patch.object(run_test_views, "get_object_or_404", return_value=te),
        patch.object(run_test_views, "user_executions", return_value=MagicMock()),
        patch.object(
            run_test_views, "run_test_workspace_filter", return_value=MagicMock()
        ),
        patch.object(run_test_views.transaction, "atomic", side_effect=_fake_atomic),
        patch.object(
            run_test_views.TestExecution.all_objects, "select_for_update"
        ) as mock_sfu,
        patch.object(run_test_views, "current_optimiser", return_value=None),
        patch.object(run_test_views, "analysis_on_its_way", return_value=None),
        patch.object(
            run_test_views,
            "get_or_create_optimiser_for_test_execution",
            return_value=SimpleNamespace(id=uuid.uuid4()),
        ),
        patch.object(
            run_test_views,
            "create_optimiser_run_for_test_execution",
            side_effect=_fake_create,
        ),
        patch.object(
            run_test_views, "populate_optimiser_run_input", side_effect=_fake_populate
        ),
        patch.object(
            run_test_views, "dispatch_optimiser_run", side_effect=_fake_dispatch
        ),
    ):
        mock_sfu.return_value.get.return_value = te
        response = view.post.__wrapped__(view, request, te_id)

    assert response.status_code == 200
    assert events == [
        "lock_enter",
        "create_pending",
        "lock_exit",
        "populate_input",
        "dispatch",
    ]
