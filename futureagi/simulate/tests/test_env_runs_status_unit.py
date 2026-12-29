"""Zero-DB unit tests for TH-16855, TH-16858 (A & B), and TH-16859 #6."""

from __future__ import annotations

import json
import uuid
import weakref
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.db.models import Sum
from django.db.models.signals import post_save
from rest_framework.renderers import JSONRenderer

from simulate.constants.hosted_harness import USER_CANCELED
from simulate.constants.run_unfinished import UnfinishedReason
from simulate.models import (
    CallExecution,
    EvidenceImport,
    EvidenceImportCase,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    TestExecution,
)
from simulate.serializers.harness_environment import (
    HarnessEnvironmentSerializer,
    HarnessRunSummarySerializer,
)
from simulate.serializers.response.run_test import (
    RunExecutionCostSummarySerializer,
    TestExecutionItemResponseSerializer,
)
from simulate.services import evidence_drafts
from simulate.services.harness_environment import (
    annotate_for_list,
    environment_rows,
    run_summaries,
)
from simulate.services.harness_provider import (
    _draft_row_is_in_draft,
    _effective_lifecycle_views,
    _narrow_by_lifecycle,
    _with_lifecycle,
)
from simulate.services.harness_scenario_lifecycle import (
    LifecycleView,
    must_pass_summary,
)
from simulate.services.harness_scenarios import ScenarioRows
from simulate.services.harness_versioning import drafts
from simulate.services.harness_versioning.drafts import _behavioural_member_content
from simulate.services.run_results_v3_expressions import _safe_json_float
from simulate.signals import _evidence_import_case_ws_notify
from simulate.utils.websocket_notifications import EnvironmentUpdateResource

# ---------------------------------------------------------------------------
# TH-16855: Runs list tokens & cost/credits
# ---------------------------------------------------------------------------


def _sample_execution_item(**overrides):
    base = {
        "id": str(uuid.uuid4()),
        "status": "Completed",
        "scenarios": "Refund flow",
        "start_time": "2026-04-01T10:00:00+00:00",
        "duration": 42,
        "error_reason": None,
        "success_rate": 100.0,
        "avg_response_time": 1.25,
        "calls": 2,
        "calls_attempted": 2,
        "connected_calls": 2,
        "agent_version": "v1",
        "agent_definition": "Support Agent",
        "calls_connected_percentage": 100.0,
        "total_chats": 2,
        "agent_type": "TEXT",
        "total_number_of_fagi_agent_turns": 6,
        "source_type": "AGENT",
        "scenario_keys": ["refund-flow"],
        "selected_scenarios": 1,
        "trials": 2,
        "total_calls": 2,
        "completed_calls": 2,
        "failed_calls": 0,
        "pending_calls": 0,
        "completed_at": "2026-04-01T10:01:00+00:00",
        "outcome_passed": 2,
        "outcome_failed": 0,
        "outcome_errored": 0,
        "outcome_skipped": 0,
        "outcome_cancelled": 0,
        "outcome_no_score": 0,
        "outcome_status": "passed",
        "pass_rate": 100,
        "scored": 2,
        "graded_pass_rate": 100.0,
        "graded_passed": 2,
        "graded_measured": 2,
        "trial_pass_rate": 100.0,
        "trials_passed": 2,
        "trials_evaluated": 2,
        "trials_inconclusive": 0,
        "trials_excluded_not_comparable": 0,
        "scenario_pass_rate": 100.0,
        "scenarios_passed": 1,
        "scenarios_flaky": 0,
        "scenarios_failed": 0,
        "scenarios_running": 0,
        "scenarios_not_scored": 0,
        "previous_run_id": None,
        "delta_scenario_pass_rate": None,
        "delta_flaky": None,
        "environment_version": None,
        "suite_version": None,
        "pinned_agent_version": None,
        "agent_differs": False,
        "stop": None,
        "split": None,
        "locked_version": None,
        "unfinished": None,
        "status_reason": None,
        "capacity_queue": None,
        "run_number": 1,
        "default_baseline": None,
        "total_tokens": 1069,
        "cost": {
            "credits": 0.05,
            "basis": "list_rate",
            "state": "final",
            "max_credits": Decimal("0.25"),
            "limit_reached_at": None,
            "stopped_by": None,
            "not_started": 0,
            "final_credits": 0.05,
            "cost_final_at": datetime(2026, 4, 1, 10, 1, tzinfo=UTC),
            "cost_adjusted_at": None,
            "late_usage_credits": None,
            "reason": None,
        },
    }
    base.update(overrides)
    return base


def test_runs_list_serializer_emits_total_tokens_and_decimal_cost():
    finalized = _sample_execution_item()
    billing_off = _sample_execution_item(
        total_tokens=0,
        cost={
            "credits": None,
            "basis": "list_rate",
            "state": "provisional",
            "max_credits": None,
            "limit_reached_at": None,
            "stopped_by": None,
            "not_started": 0,
            "final_credits": None,
            "cost_final_at": None,
            "cost_adjusted_at": None,
            "late_usage_credits": None,
            "reason": "billing_off",
        },
    )
    bare = _sample_execution_item(total_tokens=None, cost=None)

    serializer = TestExecutionItemResponseSerializer(
        [finalized, billing_off, bare], many=True
    )
    rendered = json.loads(JSONRenderer().render(serializer.data))

    assert rendered[0]["total_tokens"] == 1069
    assert rendered[0]["cost"]["credits"] == 0.05
    assert rendered[0]["cost"]["state"] == "final"
    assert rendered[0]["cost"]["max_credits"] == 0.25
    assert rendered[0]["cost"]["reason"] is None

    assert rendered[1]["total_tokens"] == 0
    assert rendered[1]["cost"]["credits"] is None
    assert rendered[1]["cost"]["reason"] == "billing_off"

    assert rendered[2]["total_tokens"] is None
    assert rendered[2]["cost"] is None


def test_run_execution_cost_serializer_preserves_fractional_max_credits():
    data = RunExecutionCostSummarySerializer(
        {
            "credits": 0.05,
            "basis": "list_rate",
            "state": "final",
            "max_credits": Decimal("0.25"),
            "limit_reached_at": None,
            "stopped_by": None,
            "not_started": 0,
            "final_credits": 0.05,
            "cost_final_at": None,
            "cost_adjusted_at": None,
            "late_usage_credits": None,
            "reason": None,
        }
    ).data
    rendered = json.loads(JSONRenderer().render(data))
    assert rendered["credits"] == 0.05
    assert rendered["max_credits"] == 0.25


def test_token_totals_query_compiles_as_grouped_aggregate_over_non_deleted_calls():
    exec_ids = [uuid.uuid4(), uuid.uuid4()]
    qs = (
        CallExecution.objects.filter(test_execution_id__in=exec_ids, deleted=False)
        .order_by()
        .values("test_execution_id")
        .annotate(
            total_tokens=Sum(
                _safe_json_float("conversation_metrics_data", "total_tokens")
            )
        )
    )
    sql, params = qs.query.sql_with_params()
    assert "GROUP BY" in sql
    assert "SUM(" in sql
    assert "conversation_metrics_data" in sql
    assert "total_tokens" in sql
    assert 'not "simulate_call_execution"."deleted"' in sql.lower()


def test_run_test_executions_view_attaches_batched_total_tokens_and_cost():
    from rest_framework.test import APIRequestFactory

    from simulate.views import run_test as run_test_views

    org = SimpleNamespace(id=uuid.uuid4())
    rt = RunTest(
        id=uuid.uuid4(),
        name="Support Suite",
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
    )
    exec_hosted = TestExecution(
        id=uuid.uuid4(),
        run_test_id=rt.id,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        trials=2,
        scenario_ids=[],
        execution_metadata={"selected_scenario_keys": ["case-1"]},
        started_at=datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
        completed_at=datetime(2026, 4, 1, 10, 1, tzinfo=UTC),
    )
    exec_hosted._duration_seconds = 30
    exec_hosted._total_calls = 2
    exec_hosted._completed_calls = 2
    exec_hosted._pending_calls = 0
    exec_hosted._failed_calls = 0
    exec_hosted._queued_calls = 0
    exec_hosted._connected_calls = 2
    exec_hosted._avg_response_time_ms = 500.0

    exec_bare = TestExecution(
        id=uuid.uuid4(),
        run_test_id=rt.id,
        status=TestExecution.ExecutionStatus.COMPLETED,
        total_scenarios=1,
        trials=1,
        scenario_ids=[],
        execution_metadata={},
        started_at=datetime(2026, 4, 1, 9, 0, tzinfo=UTC),
        completed_at=datetime(2026, 4, 1, 9, 1, tzinfo=UTC),
    )
    exec_bare._duration_seconds = 10
    exec_bare._total_calls = 1
    exec_bare._completed_calls = 1
    exec_bare._pending_calls = 0
    exec_bare._failed_calls = 0
    exec_bare._queued_calls = 0
    exec_bare._connected_calls = 1
    exec_bare._avg_response_time_ms = None

    hosted_job = HostedHarnessJob(
        id=uuid.uuid4(),
        test_execution_id=exec_hosted.id,
        state=HostedHarnessJob.State.COMPLETED,
        payload={},
    )
    page_list = [exec_hosted, exec_bare]

    mock_exec_qs = MagicMock()
    mock_exec_qs.filter.return_value = mock_exec_qs
    mock_exec_qs.select_related.return_value = mock_exec_qs
    mock_exec_qs.annotate.return_value = mock_exec_qs
    mock_exec_qs.order_by.return_value = mock_exec_qs

    mock_turns_qs = MagicMock()
    mock_turns_qs.values.return_value.annotate.return_value = []

    mock_duration_qs = MagicMock()
    mock_duration_qs.order_by.return_value = mock_duration_qs
    mock_duration_qs.values.return_value = mock_duration_qs
    mock_duration_qs.annotate.return_value = mock_duration_qs

    mock_tokens_qs = MagicMock()
    mock_tokens_qs.order_by.return_value.values.return_value.annotate.return_value = [
        {"test_execution_id": exec_hosted.id, "total_tokens": 1069.0},
        {"test_execution_id": exec_bare.id, "total_tokens": None},
    ]

    mock_jobs_qs = MagicMock()
    mock_jobs_qs.defer.return_value = [hosted_job]

    fake_trials = {
        e.id: {
            "trial_pass_rate": 100.0,
            "trials_passed": 1,
            "trials_evaluated": 1,
            "trials_inconclusive": 0,
            "trials_excluded_not_comparable": 0,
        }
        for e in page_list
    }
    fake_rollups = {
        e.id: {
            "scenario_pass_rate": 100.0,
            "scenarios_passed": 1,
            "scenarios_flaky": 0,
            "scenarios_failed": 0,
            "scenarios_running": 0,
            "scenarios_not_scored": 0,
            "previous_run_id": None,
            "delta_scenario_pass_rate": None,
            "delta_flaky": None,
        }
        for e in page_list
    }
    fake_graded = {
        e.id: {
            "graded_pass_rate": 100.0,
            "graded_passed": 1,
            "graded_measured": 1,
        }
        for e in page_list
    }
    fake_cost = {
        "credits": 0.05,
        "basis": "list_rate",
        "state": "final",
        "max_credits": Decimal("0.25"),
        "limit_reached_at": None,
        "stopped_by": None,
        "not_started": 0,
        "final_credits": 0.05,
        "cost_final_at": datetime(2026, 4, 1, 10, 1, tzinfo=UTC),
        "cost_adjusted_at": None,
        "late_usage_credits": None,
        "reason": None,
    }

    def fake_run_cost_summaries(executions):
        # Verify hosted_harness_job cache was pre-populated for every execution (zero N+1).
        assert getattr(executions[0], "hosted_harness_job", None) is hosted_job
        assert getattr(executions[1], "hosted_harness_job", None) is None
        return {exec_hosted.id: fake_cost, exec_bare.id: None}

    request = APIRequestFactory().get(f"/simulate/run-tests/{rt.id}/executions/")
    request.query_params = request.GET
    request.user = SimpleNamespace(is_authenticated=True)

    with (
        patch.object(run_test_views, "request_organization", return_value=org),
        patch.object(run_test_views, "run_test_workspace_filter", return_value=MagicMock()),
        patch.object(run_test_views, "get_object_or_404", return_value=rt),
        patch.object(run_test_views, "user_executions", return_value=mock_exec_qs),
        patch.object(
            run_test_views.ExtendedPageNumberPagination,
            "paginate_queryset",
            return_value=page_list,
        ),
        patch.object(
            run_test_views.ExtendedPageNumberPagination,
            "get_paginated_response",
            side_effect=lambda data: SimpleNamespace(data={"results": data, "count": len(data)}),
        ),
        patch.object(
            run_test_views, "hosted_receipt_outcomes", return_value={}
        ),
        patch.object(
            run_test_views, "run_version_labels", return_value={}
        ),
        patch.object(
            run_test_views, "default_baseline_candidates", return_value={}
        ),
        patch.object(
            run_test_views,
            "run_verdict_summaries",
            return_value=(
                fake_trials,
                fake_rollups,
                fake_graded,
                {exec_hosted.id: 2, exec_bare.id: 1},
            ),
        ),
        patch.object(run_test_views, "default_baselines", return_value={}),
        patch.object(
            run_test_views.ChatMessageModel.objects,
            "filter",
            return_value=mock_turns_qs,
        ),
        patch.object(
            run_test_views.CallExecution.objects,
            "filter",
            side_effect=[mock_duration_qs, mock_tokens_qs],
        ),
        patch.object(
            run_test_views,
            "Subquery",
            return_value=MagicMock(),
        ),
        patch.object(
            run_test_views.HostedHarnessJob.no_workspace_objects,
            "filter",
            return_value=mock_jobs_qs,
        ),
        patch.object(
            run_test_views,
            "run_cost_summaries",
            side_effect=fake_run_cost_summaries,
        ),
        patch.object(run_test_views, "stop_summaries", return_value={}),
        patch.object(
            run_test_views,
            "unfinished_and_status_reasons",
            return_value=({}, {}),
        ),
        patch.object(run_test_views, "_covered_scenario_count", return_value=1),
    ):
        response = run_test_views.RunTestExecutionsView().get(request, str(rt.id))

    rendered = json.loads(JSONRenderer().render(response.data))
    rows = {row["id"]: row for row in rendered["results"]}
    assert rows[str(exec_hosted.id)]["total_tokens"] == 1069
    assert rows[str(exec_hosted.id)]["cost"]["credits"] == 0.05
    assert rows[str(exec_hosted.id)]["cost"]["max_credits"] == 0.25
    assert rows[str(exec_bare.id)]["total_tokens"] is None
    assert rows[str(exec_bare.id)]["cost"] is None


def test_reverse_one_to_one_cache_avoids_db_lookup_for_hosted_harness_job():
    te_with_job = TestExecution(id=uuid.uuid4())
    te_without_job = TestExecution(id=uuid.uuid4())
    job = HostedHarnessJob(id=uuid.uuid4(), test_execution_id=te_with_job.id)

    TestExecution.hosted_harness_job.related.set_cached_value(te_with_job, job)
    TestExecution.hosted_harness_job.related.set_cached_value(te_without_job, None)

    assert getattr(te_with_job, "hosted_harness_job", None) is job
    assert getattr(te_without_job, "hosted_harness_job", None) is None


# ---------------------------------------------------------------------------
# TH-16858 A: Environments last_run stop/status_reason + last_completed_run
# ---------------------------------------------------------------------------


def test_annotate_for_list_adds_scalar_last_completed_execution_subquery():
    qs = annotate_for_list(HostedHarnessJob.no_workspace_objects.all())[:5]
    assert "last_execution_id" in qs.query.annotations
    assert "last_completed_execution_id" in qs.query.annotations
    sql, params = qs.query.sql_with_params()
    assert not qs.query.group_by
    assert TestExecution.ExecutionStatus.COMPLETED in params
    assert sql.count("LIMIT 1") >= 2


def test_run_summaries_populates_stop_and_status_reason_without_extra_job_queries():
    now = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
    rt = RunTest(id=uuid.uuid4(), name="Support Suite")
    exec_stopping = TestExecution(
        id=uuid.uuid4(),
        run_test=rt,
        run_test_id=rt.id,
        status=TestExecution.ExecutionStatus.CANCELLING,
        created_at=now,
        started_at=now,
    )
    exec_cancelled = TestExecution(
        id=uuid.uuid4(),
        run_test=rt,
        run_test_id=rt.id,
        status=TestExecution.ExecutionStatus.CANCELLED,
        created_at=now,
        started_at=now,
        completed_at=now,
    )
    exec_completed = TestExecution(
        id=uuid.uuid4(),
        run_test=rt,
        run_test_id=rt.id,
        status=TestExecution.ExecutionStatus.COMPLETED,
        created_at=now - timedelta(minutes=10),
        started_at=now - timedelta(minutes=10),
        completed_at=now - timedelta(minutes=5),
    )

    env = HostedHarnessJob(id=uuid.uuid4(), name="Support Env", payload={})
    job_stopping = HostedHarnessJob(
        id=uuid.uuid4(),
        environment=env,
        environment_id=env.id,
        test_execution_id=exec_stopping.id,
        payload={"source": {"kind": "github"}},
        cancel_requested_at=now,
        cancel_confirmed_at=None,
        cancel_confirmed_by="",
        cancel_reason=USER_CANCELED,
    )
    job_cancelled = HostedHarnessJob(
        id=uuid.uuid4(),
        environment=env,
        environment_id=env.id,
        test_execution_id=exec_cancelled.id,
        payload={"source": {"kind": "github"}},
        cancel_requested_at=now - timedelta(seconds=5),
        cancel_confirmed_at=now,
        cancel_confirmed_by=HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT,
        cancel_reason=USER_CANCELED,
    )
    job_completed = HostedHarnessJob(
        id=uuid.uuid4(),
        environment=env,
        environment_id=env.id,
        test_execution_id=exec_completed.id,
        payload={"source": {"kind": "github"}},
    )

    empty_trials = {
        e.id: {
            "trial_pass_rate": None,
            "trials_passed": 0,
            "trials_evaluated": 0,
            "trials_inconclusive": 0,
            "trials_excluded_not_comparable": 0,
        }
        for e in (exec_stopping, exec_cancelled, exec_completed)
    }
    empty_rollups = {
        e.id: {
            "scenario_pass_rate": None,
            "scenarios_passed": 0,
            "scenarios_flaky": 0,
            "scenarios_failed": 0,
            "scenarios_running": 0,
            "scenarios_not_scored": 0,
            "previous_run_id": None,
            "delta_scenario_pass_rate": None,
            "delta_flaky": None,
        }
        for e in (exec_stopping, exec_cancelled, exec_completed)
    }
    graded = {
        exec_stopping.id: {
            "graded_pass_rate": None,
            "graded_passed": 0,
            "graded_measured": 0,
        },
        exec_cancelled.id: {
            "graded_pass_rate": None,
            "graded_passed": 0,
            "graded_measured": 0,
        },
        exec_completed.id: {
            "graded_pass_rate": 75.0,
            "graded_passed": 3,
            "graded_measured": 4,
        },
    }
    run_numbers = {
        exec_completed.id: 1,
        exec_stopping.id: 2,
        exec_cancelled.id: 3,
    }
    reasons = {
        exec_completed.id: None,
        exec_stopping.id: None,
        exec_cancelled.id: UnfinishedReason.STOPPED,
    }

    mock_job_qs = MagicMock()
    mock_job_qs.select_related.return_value.defer.return_value = [
        job_stopping,
        job_cancelled,
        job_completed,
    ]
    with (
        patch.object(
            HostedHarnessJob.no_workspace_objects, "filter", return_value=mock_job_qs
        ),
        patch(
            "simulate.services.harness_environment.receipt_outcome_counts",
            return_value={},
        ),
        patch(
            "simulate.services.harness_environment._scenario_history",
            return_value={},
        ),
        patch(
            "simulate.services.harness_environment.run_verdict_summaries",
            return_value=(empty_trials, empty_rollups, graded, run_numbers),
        ),
        patch(
            "simulate.selectors.run_resume.status_reasons",
            return_value=reasons,
        ),
    ):
        result = run_summaries([exec_stopping, exec_cancelled, exec_completed])

    assert result[exec_stopping.id]["status"] == "cancelling"
    assert result[exec_stopping.id]["stop"]["status"] == "requested"
    assert result[exec_stopping.id]["status_reason"] is None
    assert result[exec_stopping.id]["graded_pass_rate"] is None

    assert result[exec_cancelled.id]["status"] == "cancelled"
    assert result[exec_cancelled.id]["stop"]["status"] == "confirmed"
    assert result[exec_cancelled.id]["status_reason"] == "stopped"
    assert type(result[exec_cancelled.id]["status_reason"]) is str

    assert result[exec_completed.id]["status"] == "completed"
    assert result[exec_completed.id]["stop"] is None
    assert result[exec_completed.id]["status_reason"] is None
    assert result[exec_completed.id]["graded_pass_rate"] == 75.0

    # Ensure HarnessRunSummarySerializer accepts the serialized dicts cleanly.
    for summary in result.values():
        serialized = HarnessRunSummarySerializer(summary).data
        assert serialized["status"] == summary["status"]
        assert serialized["status_reason"] == summary["status_reason"]


def test_environment_rows_deduplicates_last_and_last_completed_execution_ids():
    exec_done_id = uuid.uuid4()
    exec_stopping_id = uuid.uuid4()
    job_a = HostedHarnessJob(id=uuid.uuid4(), name="Env A", payload={})
    job_a.last_execution_id = exec_stopping_id
    job_a.last_completed_execution_id = exec_done_id
    job_a.registered_scenarios = 2
    job_a.scenarios_ever_registered = True
    job_a.simulation_run_count = 2
    job_a.epoch_pickable = False
    job_a.listed_version_contract = {
        "one_liner": None,
        "modality": "chat",
        "tools": None,
        "empty": False,
    }
    job_a.row_outputs = []

    job_b = HostedHarnessJob(id=uuid.uuid4(), name="Env B", payload={})
    job_b.last_execution_id = exec_done_id
    job_b.last_completed_execution_id = exec_done_id
    job_b.registered_scenarios = 1
    job_b.scenarios_ever_registered = True
    job_b.simulation_run_count = 1
    job_b.epoch_pickable = False
    job_b.listed_version_contract = {
        "one_liner": None,
        "modality": "chat",
        "tools": None,
        "empty": False,
    }
    job_b.row_outputs = []

    captured_ids: list = []

    def fake_filter(**kwargs):
        captured_ids.extend(kwargs["id__in"])
        qs = MagicMock()
        qs.select_related.return_value = [
            TestExecution(id=exec_stopping_id),
            TestExecution(id=exec_done_id),
        ]
        return qs

    fake_summaries = {
        exec_stopping_id: {
            "test_execution_id": str(exec_stopping_id),
            "run_number": 2,
            "status": "cancelling",
            "graded_pass_rate": None,
            "stop": {"status": "requested"},
            "status_reason": None,
        },
        exec_done_id: {
            "test_execution_id": str(exec_done_id),
            "run_number": 1,
            "status": "completed",
            "graded_pass_rate": 80.0,
            "stop": None,
            "status_reason": None,
        },
    }

    with (
        patch.object(
            TestExecution.no_workspace_objects, "filter", side_effect=fake_filter
        ),
        patch(
            "simulate.services.harness_environment.run_summaries",
            return_value=fake_summaries,
        ),
        patch(
            "simulate.services.harness_environment._agents_by_run_test",
            return_value={},
        ),
        patch(
            "simulate.services.harness_environment._agents_by_version",
            return_value={},
        ),
        patch(
            "simulate.services.harness_environment._agents_by_metadata_definition",
            return_value={},
        ),
        patch(
            "simulate.services.hosted_harness.environment_agent_versions",
            return_value={},
        ),
        patch(
            "simulate.services.harness_environment._active_source_reviews_by_job",
            return_value={},
        ),
        patch(
            "simulate.services.public_benchmarks.superseded_latest_environment_ids",
            return_value=set(),
        ),
        patch(
            "simulate.services.harness_environment.environment_row",
            side_effect=lambda job, **kw: {"id": str(job.id), "name": job.name},
        ),
    ):
        rows = environment_rows([job_a, job_b])

    # Deduplicated: only the 2 distinct execution IDs were requested.
    assert captured_ids == [exec_stopping_id, exec_done_id]
    assert rows[0]["last_run"]["run_number"] == 2
    assert rows[0]["last_run"]["status"] == "cancelling"
    assert rows[0]["last_completed_run"]["run_number"] == 1
    assert rows[0]["last_completed_run"]["graded_pass_rate"] == 80.0
    assert rows[1]["last_run"]["test_execution_id"] == str(exec_done_id)
    assert rows[1]["last_completed_run"]["test_execution_id"] == str(exec_done_id)
    assert "last_completed_run" in HarnessEnvironmentSerializer().fields


# ---------------------------------------------------------------------------
# TH-16858 B: EvidenceImportCase WS signal + bulk transition notifications
# ---------------------------------------------------------------------------


def test_evidence_import_case_signal_is_connected():
    receivers = [
        ref() if isinstance(ref, weakref.ReferenceType) else ref
        for _key, ref, _async in post_save.receivers
    ]
    assert _evidence_import_case_ws_notify in receivers


def test_evidence_import_case_signal_filters_noise_and_emits_on_state_transitions():
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    env_id = uuid.uuid4()
    imp_id = uuid.uuid4()

    evidence_import = EvidenceImport(
        id=imp_id,
        organization_id=org_id,
        workspace_id=ws_id,
        environment_id=env_id,
    )
    case = EvidenceImportCase(
        id=uuid.uuid4(),
        evidence_import=evidence_import,
        position=0,
        source_id="src-1",
        status=EvidenceImportCase.Status.PENDING,
    )

    with patch("simulate.signals.schedule_environment_update") as schedule:
        # 1. raw=True -> skipped
        _evidence_import_case_ws_notify(
            EvidenceImportCase, case, created=False, raw=True
        )
        # 2. created=True with PENDING -> skipped (import creation does not spam WS)
        _evidence_import_case_ws_notify(
            EvidenceImportCase, case, created=True, raw=False
        )
        # 3. non-status update_fields -> skipped
        _evidence_import_case_ws_notify(
            EvidenceImportCase,
            case,
            created=False,
            update_fields=["draft_notes", "updated_at"],
        )
        _evidence_import_case_ws_notify(
            EvidenceImportCase,
            case,
            created=False,
            update_fields=["duplicate_of", "updated_at"],
        )
        assert schedule.call_count == 0

        # 4. status -> DRAFTED -> emits EVIDENCE_IMPORT with cached parent (0 DB queries)
        case.status = EvidenceImportCase.Status.DRAFTED
        _evidence_import_case_ws_notify(
            EvidenceImportCase,
            case,
            created=False,
            update_fields=["status", "updated_at"],
        )
        # 5. reproduction update -> emits EVIDENCE_IMPORT
        _evidence_import_case_ws_notify(
            EvidenceImportCase,
            case,
            created=False,
            update_fields=["reproduction", "updated_at"],
        )
        # 6. created=True with non-PENDING status -> emits EVIDENCE_IMPORT
        _evidence_import_case_ws_notify(
            EvidenceImportCase,
            case,
            created=True,
            update_fields=None,
        )

    assert schedule.call_count == 3
    for call in schedule.call_args_list:
        assert call.kwargs == {
            "organization_id": org_id,
            "workspace_id": ws_id,
            "resource": EnvironmentUpdateResource.EVIDENCE_IMPORT,
            "environment_id": env_id,
            "import_id": imp_id,
            "state": EvidenceImportCase.Status.DRAFTED,
        }


def test_evidence_import_case_signal_fetches_import_metadata_when_uncached():
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    env_id = uuid.uuid4()
    imp_id = uuid.uuid4()
    case = EvidenceImportCase(
        id=uuid.uuid4(),
        evidence_import_id=imp_id,
        position=0,
        source_id="src-2",
        status=EvidenceImportCase.Status.BLOCKED,
    )
    assert "evidence_import" not in case._state.fields_cache

    mock_qs = MagicMock()
    mock_qs.values.return_value.first.return_value = {
        "organization_id": org_id,
        "workspace_id": ws_id,
        "environment_id": env_id,
    }
    with (
        patch.object(
            EvidenceImport._base_manager, "filter", return_value=mock_qs
        ) as filter_mock,
        patch("simulate.signals.schedule_environment_update") as schedule,
    ):
        _evidence_import_case_ws_notify(
            EvidenceImportCase,
            case,
            created=False,
            update_fields=["status", "reason", "reason_code", "updated_at"],
        )

    filter_mock.assert_called_once_with(id=imp_id)
    schedule.assert_called_once_with(
        organization_id=org_id,
        workspace_id=ws_id,
        resource=EnvironmentUpdateResource.EVIDENCE_IMPORT,
        environment_id=env_id,
        import_id=imp_id,
        state=EvidenceImportCase.Status.BLOCKED,
    )


def test_evidence_drafts_schedule_import_update_emits_evidence_import_event():
    imp = EvidenceImport(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        environment_id=uuid.uuid4(),
    )
    with patch(
        "simulate.utils.websocket_notifications.schedule_environment_update"
    ) as schedule:
        evidence_drafts._schedule_import_update(
            imp, state=EvidenceImportCase.Status.PENDING
        )

    schedule.assert_called_once_with(
        organization_id=imp.organization_id,
        workspace_id=imp.workspace_id,
        resource=EnvironmentUpdateResource.EVIDENCE_IMPORT,
        environment_id=imp.environment_id,
        import_id=imp.id,
        state=EvidenceImportCase.Status.PENDING,
    )


# ---------------------------------------------------------------------------
# TH-16859 #6: Non-behavioural draft edits (must_pass) preserve proved view
# ---------------------------------------------------------------------------


def _active_view(must_pass: bool = False) -> LifecycleView:
    return {
        "state": "active",
        "reason": None,
        "held_by": None,
        "reason_text": None,
        "warning": None,
        "warning_text": None,
        "legacy": False,
        "proof": None,
        "sources": [{"kind": "rule", "ref": "r1", "quote": "Rule 1", "resolved": True}],
        "source_changed": [],
        "source_changed_version": None,
        "source_changed_version_id": None,
        "must_pass": must_pass,
        "negative_controls": [],
    }


def _unproved_view(must_pass: bool = False) -> LifecycleView:
    return {
        "state": "draft",
        "reason": "no_negative_control",
        "held_by": "proof_failed",
        "reason_text": "No wrong-way example.",
        "warning": None,
        "warning_text": None,
        "legacy": False,
        "proof": None,
        "sources": [],
        "source_changed": [],
        "source_changed_version": None,
        "source_changed_version_id": None,
        "must_pass": must_pass,
        "negative_controls": [],
    }


def test_behavioural_member_content_ignores_only_non_behavioural_fields():
    base = {
        "name": "Refund order",
        "instruction": "Ask for a refund",
        "tests": "Issues one refund",
        "max_turns": 6,
        "sources": [{"kind": "rule", "ref": "r1", "quote": "q1"}],
        "must_pass": False,
    }
    # Toggling must_pass, renaming, or changing sources does not alter behavioural content.
    toggled = {**base, "must_pass": True, "name": "Renamed", "sources": []}
    assert _behavioural_member_content(base) == _behavioural_member_content(toggled)

    # Behavioural / re-proof fields DO alter behavioural content.
    for field, value in (
        ("tests", "Different expectation"),
        ("max_turns", 10),
        ("keywords", ["escalate"]),
        ("negative_controls", [{"name": "bad", "why": "skips check"}]),
        ("faults", [{"tool": "refund", "mode": "error"}]),
    ):
        edited = {**base, field: value}
        assert _behavioural_member_content(base) != _behavioural_member_content(edited)


def test_draft_rows_distinguishes_non_behavioural_and_behavioural_draft_changes():
    env = HostedHarnessJob(
        id=uuid.uuid4(),
        suite_version_id=uuid.uuid4(),
        environment_version_id=uuid.uuid4(),
    )
    row_mp_id = uuid.uuid4()
    row_behav_id = uuid.uuid4()
    row_unchanged_id = uuid.uuid4()

    saved_mp = {
        "name": "Case MP",
        "instruction": "Ask for refund",
        "tests": "Refund once",
        "sources": [{"kind": "rule", "ref": "r1", "quote": "q1"}],
    }
    saved_behav = {
        "name": "Case Behav",
        "instruction": "Cancel subscription",
        "tests": "Cancel once",
    }

    draft_obj = SimpleNamespace(
        id=uuid.uuid4(),
        revision=2,
        documents={
            "scenarios": [
                {
                    **saved_mp,
                    "scenario_key": "case-mp",
                    "must_pass": True,
                },
                {
                    **saved_behav,
                    "scenario_key": "case-behav",
                    "tests": "Changed expectation",
                    "must_pass": True,
                },
                {
                    "name": "Case Unchanged",
                    "scenario_key": "case-unchanged",
                    "instruction": "Check balance",
                    "tests": "Returns balance",
                },
                {
                    "name": "Case Added",
                    "scenario_key": "case-added",
                    "instruction": "New case",
                    "tests": "New check",
                    "must_pass": True,
                },
            ],
            "pairs": [
                {
                    "key": "case-mp",
                    "doc_key": "case-mp",
                    "number": 1,
                    "row_id": str(row_mp_id),
                    "change": "changed",
                },
                {
                    "key": "case-behav",
                    "doc_key": "case-behav",
                    "number": 2,
                    "row_id": str(row_behav_id),
                    "change": "changed",
                },
                {
                    "key": "case-unchanged",
                    "doc_key": "case-unchanged",
                    "number": 3,
                    "row_id": str(row_unchanged_id),
                    "change": "unchanged",
                },
                {
                    "key": "case-added",
                    "doc_key": "case-added",
                    "number": 4,
                    "row_id": None,
                    "change": "added",
                },
            ],
        },
    )

    existing_rows = [
        HostedHarnessScenario(id=row_mp_id, job_id=env.id, scenario_key="case-mp"),
        HostedHarnessScenario(
            id=row_behav_id, job_id=env.id, scenario_key="case-behav"
        ),
        HostedHarnessScenario(
            id=row_unchanged_id, job_id=env.id, scenario_key="case-unchanged"
        ),
    ]
    mock_rows_qs = MagicMock()
    mock_rows_qs.select_related.return_value = existing_rows

    mock_members_qs = MagicMock()
    mock_members_qs.values_list.return_value = [
        (row_mp_id, saved_mp),
        (row_behav_id, saved_behav),
    ]

    with (
        patch.object(drafts, "drafts_apply", return_value=True),
        patch.object(drafts, "environment_head", return_value=env),
        patch.object(drafts, "fresh_draft", return_value=draft_obj),
        patch.object(
            HostedHarnessScenario.all_objects, "filter", return_value=mock_rows_qs
        ),
        patch.object(
            drafts.HarnessSuiteMember.no_workspace_objects,
            "filter",
            return_value=mock_members_qs,
        ),
    ):
        shown = drafts.draft_rows(env)

    by_key = {row.scenario_key: row for row in shown}
    assert by_key["case-mp"].draft_change == "changed"
    assert by_key["case-mp"].draft_behavioural_change is False
    assert by_key["case-mp"].draft_sources_changed is False
    assert by_key["case-mp"].draft_must_pass is True

    assert by_key["case-behav"].draft_change == "changed"
    assert by_key["case-behav"].draft_behavioural_change is True

    assert by_key["case-unchanged"].draft_change == "unchanged"
    assert by_key["case-unchanged"].draft_behavioural_change is False

    assert by_key["case-added"].draft_change == "added"
    assert by_key["case-added"].draft_behavioural_change is True


def test_lifecycle_overlay_filtering_and_must_pass_summary_for_non_behavioural_draft():
    active_mp = _active_view(must_pass=False)
    active_behav = _active_view(must_pass=False)
    unproved_mp = _unproved_view(must_pass=False)
    resolve_mock = MagicMock(return_value={})
    lifecycle = {
        "wanted": "",
        "views": {
            "case-mp": active_mp,
            "case-behav": active_behav,
            "case-unproved": unproved_mp,
        },
        "archived_views": {},
        "resolve_sources": resolve_mock,
    }

    rows = ScenarioRows(
        [
            SimpleNamespace(
                scenario_key="case-mp",
                draft_change="changed",
                draft_behavioural_change=False,
                draft_must_pass=True,
            ),
            SimpleNamespace(
                scenario_key="case-behav",
                draft_change="changed",
                draft_behavioural_change=True,
                draft_must_pass=True,
            ),
            SimpleNamespace(
                scenario_key="case-unproved",
                draft_change="changed",
                draft_behavioural_change=False,
                draft_must_pass=True,
            ),
            SimpleNamespace(
                scenario_key="case-new",
                draft_change="added",
                draft_behavioural_change=False,
                draft_must_pass=True,
            ),
        ]
    )
    rows.draft = {"id": str(uuid.uuid4()), "revision": 1}

    effective = _effective_lifecycle_views(lifecycle, rows)
    assert effective["case-mp"]["state"] == "active"
    assert effective["case-mp"]["must_pass"] is True
    assert active_mp["must_pass"] is False  # saved view never mutated
    assert effective["case-behav"]["state"] == "draft"
    assert effective["case-behav"]["reason"] == "in_draft"
    assert effective["case-unproved"]["state"] == "draft"
    assert effective["case-unproved"]["reason"] == "no_negative_control"
    assert effective["case-new"]["state"] == "draft"
    assert effective["case-new"]["reason"] == "in_draft"

    summary = must_pass_summary(effective, {})
    # 4 must-pass scenarios total; only case-mp is proved -> 3 not_proved.
    assert summary["total"] == 4
    assert summary["not_proved"] == 3

    # _with_lifecycle preserves active view without re-resolving unchanged sources.
    row_mp = _with_lifecycle(
        {"scenario_key": "case-mp", "draft_change": "changed"},
        lifecycle,
        draft_sources=None,
        draft_must_pass=True,
        draft_behavioural_change=False,
    )
    assert row_mp["lifecycle"]["state"] == "active"
    assert row_mp["lifecycle"]["must_pass"] is True
    assert row_mp["lifecycle"]["sources"] == active_mp["sources"]
    resolve_mock.assert_not_called()

    # Backwards-compatible default: omitted draft_behavioural_change treats changed as draft.
    legacy_changed = _with_lifecycle(
        {"scenario_key": "case-mp", "draft_change": "changed"},
        lifecycle,
    )
    assert legacy_changed["lifecycle"]["state"] == "draft"
    assert legacy_changed["lifecycle"]["reason"] == "in_draft"
    assert _draft_row_is_in_draft("added", behavioural_change=False) is True
    assert _draft_row_is_in_draft("changed", behavioural_change=False) is False
    assert _draft_row_is_in_draft("changed", behavioural_change=True) is True
    assert _draft_row_is_in_draft("unchanged", behavioural_change=True) is False

    # _narrow_by_lifecycle respects non-behavioural active state for ?lifecycle=active/draft.
    active_filtered, _ = _narrow_by_lifecycle(
        None, rows, rows, {**lifecycle, "wanted": "active"}, {}
    )
    assert [r.scenario_key for r in active_filtered] == ["case-mp"]

    draft_filtered, _ = _narrow_by_lifecycle(
        None, rows, rows, {**lifecycle, "wanted": "draft"}, {}
    )
    assert [r.scenario_key for r in draft_filtered] == [
        "case-behav",
        "case-unproved",
        "case-new",
    ]
