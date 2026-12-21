"""Eval tasks run only their own project's configs and skip cross-project configs."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.observation_span import (
    EvalEntryStatus,
    EvalLogger,
    EvalTargetType,
    ObservationSpan,
)
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.eval_tasks.run_entry import (
    CONFIG_PROJECT_MISMATCH_SKIP,
    run_entry,
)
from tracer.tests._ch_seed import seed_ch_span, seed_ch_trace, seed_ch_trace_sessions


@pytest.fixture
def config_project(db, organization, workspace):
    """A sibling project that owns a cross-project eval config, but no targets."""
    return Project.objects.create(
        name="Config Author Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _config_for(project, eval_template, mapping, name="Project Eval"):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=eval_template,
        config={"threshold": 0.8},
        mapping=mapping,
        filters={},
    )


def _borrowed_config(config_project, eval_template, mapping):
    return _config_for(config_project, eval_template, mapping, name="Borrowed Eval")


def _task_with(project, config):
    task = EvalTask.objects.create(
        project=project,
        name="Cross-project Eval Task",
        filters={},
        sampling_rate=1.0,
        run_type=RunType.CONTINUOUS,
        status=EvalTaskStatus.PENDING,
        spans_limit=100,
    )
    task.evals.add(config)
    return task


def _make_entry(**kwargs):
    """Match materialization: CH-only targets bypass FK validation."""
    entry = EvalLogger(status=EvalEntryStatus.RUNNING, **kwargs)
    EvalLogger.objects.bulk_create([entry])
    return entry


def _ch_only_span(project, trace):
    span = ObservationSpan(
        id=f"xproj-{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        parent_span_id="",
        name="ch-span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=2),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "hi"}]},
        output={"choices": [{"message": {"content": "yo"}}]},
        status="OK",
    )
    seed_ch_span(span)
    return span


def _assert_completed(status, entry):
    entry.refresh_from_db()
    assert status == EvalEntryStatus.COMPLETED, (status, entry.error_message)
    assert entry.status == EvalEntryStatus.COMPLETED
    assert not entry.error


def _assert_skipped_mismatch(status, entry):
    entry.refresh_from_db()
    assert status == EvalEntryStatus.SKIPPED, (status, entry.error_message)
    assert entry.status == EvalEntryStatus.SKIPPED
    assert not entry.error
    assert entry.skipped_reason == CONFIG_PROJECT_MISMATCH_SKIP


@pytest.mark.integration
@pytest.mark.django_db
class TestRunEntryCrossProjectScoping:
    def test_span_target_skips_cross_project_config(
        self, project, config_project, eval_template, stub_run_eval, stub_cost_log
    ):
        config = _borrowed_config(
            config_project, eval_template, {"input": "input", "output": "output"}
        )
        task = _task_with(project, config)
        trace = Trace.objects.create(project=project, name="t")
        span = _ch_only_span(project, trace)
        entry = _make_entry(
            target_type=EvalTargetType.SPAN,
            observation_span_id=span.id,
            trace=trace,
            custom_eval_config=config,
            eval_task_id=str(task.id),
        )
        _assert_skipped_mismatch(run_entry(entry), entry)

    def test_trace_target_skips_cross_project_config(
        self, project, config_project, eval_template, stub_run_eval, stub_cost_log
    ):
        config = _borrowed_config(
            config_project, eval_template, {"input": "input", "output": "output"}
        )
        task = _task_with(project, config)
        trace = Trace(
            id=uuid.uuid4(),
            project=project,
            name="t",
            input={"q": "hello"},
            output={"a": "world"},
        )
        seed_ch_trace(trace)
        root = _ch_only_span(project, trace)
        entry = _make_entry(
            target_type=EvalTargetType.TRACE,
            observation_span_id=root.id,
            trace_id=str(trace.id),
            custom_eval_config=config,
            eval_task_id=str(task.id),
        )
        _assert_skipped_mismatch(run_entry(entry), entry)

    def test_every_span_load_in_run_entry_is_scoped_by_the_task_project(
        self, project, eval_template, stub_run_eval, stub_cost_log
    ):
        """Every CH span point-read under run_entry must carry the task's
        project_id. An unscoped read (`WHERE id = ...` alone) gets zero
        primary-key pruning on the prod `spans` table and rides the per-query
        memory limit — the 2026-08-20 incident where 3/10 task evals died with
        "Observation span not found" was `_execute_evaluation`'s inner refetch
        omitting project_id (CH code 241 masked as a missing span)."""
        from tracer.services.clickhouse.v2 import eval_loader

        config = _config_for(
            project, eval_template, {"input": "input", "output": "output"}
        )
        task = _task_with(project, config)
        trace = Trace.objects.create(project=project, name="t")
        span = _ch_only_span(project, trace)
        entry = _make_entry(
            target_type=EvalTargetType.SPAN,
            observation_span_id=span.id,
            trace=trace,
            custom_eval_config=config,
            eval_task_id=str(task.id),
        )

        real_get = eval_loader.get_observation_span
        seen_project_ids = []

        def recording_get(span_id, **kwargs):
            seen_project_ids.append(kwargs.get("project_id"))
            return real_get(span_id, **kwargs)

        eval_loader.get_observation_span = recording_get
        try:
            _assert_completed(run_entry(entry), entry)
        finally:
            eval_loader.get_observation_span = real_get

        assert seen_project_ids, "run_entry never loaded the span from CH"
        assert all(str(pid) == str(project.id) for pid in seen_project_ids), (
            f"unscoped span load(s) during run_entry: {seen_project_ids}"
        )

    def test_session_target_skips_cross_project_config(
        self,
        observe_project,
        config_project,
        eval_template,
        stub_run_eval,
        stub_cost_log,
    ):
        config = _borrowed_config(config_project, eval_template, {"input": "name"})
        task = _task_with(observe_project, config)
        session = TraceSession.objects.create(project=observe_project, name="sess")
        seed_ch_trace_sessions([session])
        entry = _make_entry(
            target_type=EvalTargetType.SESSION,
            trace_session=session,
            custom_eval_config=config,
            eval_task_id=str(task.id),
        )
        _assert_skipped_mismatch(run_entry(entry), entry)

    def test_same_project_trace_and_session_targets_complete(
        self,
        project,
        observe_project,
        eval_template,
        stub_run_eval,
        stub_cost_log,
    ):
        trace_config = _config_for(
            project,
            eval_template,
            {"input": "input", "output": "output"},
            name="Same Project Trace Eval",
        )
        trace_task = _task_with(project, trace_config)
        trace = Trace(
            id=uuid.uuid4(),
            project=project,
            name="t",
            input={"q": "hello"},
            output={"a": "world"},
        )
        seed_ch_trace(trace)
        root = _ch_only_span(project, trace)
        trace_entry = _make_entry(
            target_type=EvalTargetType.TRACE,
            observation_span_id=root.id,
            trace_id=str(trace.id),
            custom_eval_config=trace_config,
            eval_task_id=str(trace_task.id),
        )
        _assert_completed(run_entry(trace_entry), trace_entry)

        session_config = _config_for(
            observe_project,
            eval_template,
            {"input": "name"},
            name="Same Project Session Eval",
        )
        session_task = _task_with(observe_project, session_config)
        session = TraceSession.objects.create(project=observe_project, name="sess")
        seed_ch_trace_sessions([session])
        session_entry = _make_entry(
            target_type=EvalTargetType.SESSION,
            trace_session=session,
            custom_eval_config=session_config,
            eval_task_id=str(session_task.id),
        )
        _assert_completed(run_entry(session_entry), session_entry)
