"""Span evaluation paths require a span's trace to belong to its organization."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices, StatusType
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.trajectdb.eval_loader import get_observation_span
from tracer.tests._tdb_seed import seed_span
from tracer.utils import eval as eval_module

pytestmark = [pytest.mark.unit, pytest.mark.django_db]

RUN_PARAMS = {"input": "synthetic question", "output": "synthetic answer"}


@pytest.fixture(autouse=True)
def _no_workspace_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _make_span(project: Project, trace: Trace) -> ObservationSpan:
    """A span in Postgres and in TrajectDB, where the evaluation reads it: a
    refusal is then of its trace, not of a span nobody finds."""
    span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Span under evaluation",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        input={"messages": [{"role": "user", "content": "synthetic question"}]},
        output={"choices": [{"message": {"content": "synthetic answer"}}]},
        span_attributes={
            "input": "synthetic question",
            "output": "synthetic answer",
        },
        status="OK",
    )
    seed_span(span)
    return span


def _assert_no_eval_logger(span: ObservationSpan, trace: Trace) -> None:
    assert not EvalLogger.all_objects.filter(observation_span_id=span.id).exists()
    assert not EvalLogger.all_objects.filter(trace_id=trace.id).exists()


@pytest.fixture
def other_org_trace(db, project):
    other_org = Organization.objects.create(name="Other span trace organization")
    other_project = Project.objects.create(
        name="Other span trace project",
        organization=other_org,
        model_type=project.model_type,
        trace_type="observe",
    )
    return Trace.objects.create(project=other_project, name="other-org-trace")


@pytest.fixture
def crossed_span(db, project, other_org_trace):
    return _make_span(project, other_org_trace)


def test_execute_evaluation_rejects_cross_org_span_trace(
    project,
    other_org_trace,
    crossed_span,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    with pytest.raises(eval_module.CrossOrganizationSpanTraceError):
        eval_module._execute_evaluation(
            observation_span_id=crossed_span.id,
            custom_eval_config_id=custom_eval_config.id,
            eval_task_id="task-cross-org",
            type=eval_module.OBSERVE,
            run_params=dict(RUN_PARAMS),
            project_id=project.id,
        )

    assert stub_run_eval.requests == []
    _assert_no_eval_logger(crossed_span, other_org_trace)


def test_execute_composite_on_span_rejects_cross_org_span_trace(
    monkeypatch,
    organization,
    workspace,
    project,
    other_org_trace,
    crossed_span,
    eval_template,
):
    parent = EvalTemplate.no_workspace_objects.create(
        name="composite_span_trace_check",
        description="Composite parent",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        config={},
    )
    CompositeEvalChild.objects.create(
        parent=parent,
        child=eval_template,
        order=0,
        weight=1.0,
        config={},
    )
    composite_config = CustomEvalConfig.objects.create(
        name="Composite cross-org config",
        project=project,
        eval_template=parent,
        mapping={"input": "input", "output": "output"},
    )
    called = []
    monkeypatch.setattr(
        "model_hub.utils.composite_execution.execute_composite_children_sync",
        lambda **kwargs: called.append(kwargs),
    )

    with pytest.raises(eval_module.CrossOrganizationSpanTraceError):
        eval_module._execute_composite_on_span(
            observation_span_id=crossed_span.id,
            custom_eval_config_id=composite_config.id,
            eval_task_id="task-composite-cross-org",
            run_params=dict(RUN_PARAMS),
            project_id=project.id,
        )

    assert called == []
    _assert_no_eval_logger(crossed_span, other_org_trace)


@pytest.mark.parametrize("mode", ["experiment", "observe", "observe_task"])
def test_span_eval_entry_points_skip_cross_org_span_trace(
    monkeypatch,
    mode,
    project,
    other_org_trace,
    crossed_span,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    if mode == "experiment":
        result = eval_module.evaluate_observation_span._original_func(
            observation_span_id=crossed_span.id,
            custom_eval_config_id=custom_eval_config.id,
            project_id=project.id,
        )
    elif mode == "observe":
        result = eval_module.evaluate_observation_span_observe._original_func(
            observation_span_id=crossed_span.id,
            custom_eval_config_id=custom_eval_config.id,
            project_id=project.id,
        )
    else:
        monkeypatch.setattr(
            eval_module,
            "_redirect_retired_eval_task_activity",
            lambda _task_id: False,
        )
        result = eval_module.evaluate_observation_span_observe._original_func(
            observation_span_id=crossed_span.id,
            custom_eval_config_id=custom_eval_config.id,
            eval_task_id="task-cross-org",
            project_id=project.id,
        )

    assert result is False
    assert stub_run_eval.requests == []
    _assert_no_eval_logger(crossed_span, other_org_trace)


def test_error_and_composite_writers_do_not_persist_cross_org_span_trace(
    other_org_trace,
    crossed_span,
    custom_eval_config,
):
    eval_module._create_error_eval_logger(
        crossed_span,
        custom_eval_config,
        "task-err-cross-org",
        ValueError("missing input"),
    )
    eval_module._write_eval_logger(
        {"error": False, "output_str": "PASS"},
        crossed_span,
        custom_eval_config,
        "task-comp-cross-org",
        strict=False,
    )
    with pytest.raises(eval_module.CrossOrganizationSpanTraceError):
        eval_module._write_eval_logger(
            {"error": False, "output_str": "PASS"},
            crossed_span,
            custom_eval_config,
            "task-comp-cross-org",
            strict=True,
        )

    _assert_no_eval_logger(crossed_span, other_org_trace)


def test_eval_observation_span_runner_records_no_eval_logger_for_cross_org_trace(
    other_org_trace,
    crossed_span,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    tags = [
        {
            "type": "OBSERVATION_SPAN_TYPE",
            "value": "llm",
            "custom_eval_config_id": str(custom_eval_config.id),
        }
    ]

    eval_module.eval_observation_span_runner._original_func(crossed_span.id, tags)

    crossed_span.refresh_from_db()
    assert crossed_span.eval_status == StatusType.FAILED.value
    assert stub_run_eval.requests == []
    _assert_no_eval_logger(crossed_span, other_org_trace)


def test_same_org_trace_moved_to_another_project_still_records_eval_logger(
    user,
    organization,
    workspace,
    project,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    sibling_workspace = Workspace.objects.create(
        name="Sibling Span Trace Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    second_project = Project.objects.create(
        name="Second Org Project",
        organization=organization,
        workspace=sibling_workspace,
        model_type=project.model_type,
        trace_type="observe",
    )
    moved_trace = Trace.objects.create(project=second_project, name="same-org-moved")
    moved_span = _make_span(project, moved_trace)

    set_workspace_context(workspace=workspace, organization=organization)
    eval_module._execute_evaluation(
        observation_span_id=moved_span.id,
        custom_eval_config_id=custom_eval_config.id,
        eval_task_id=None,
        type=eval_module.OBSERVE,
        run_params=dict(RUN_PARAMS),
        project_id=project.id,
    )

    row = EvalLogger.objects.get(
        observation_span_id=moved_span.id,
        custom_eval_config=custom_eval_config,
    )
    assert row.trace_id == moved_trace.id

    # Uncached span.project must also resolve via Project.with_simulation when
    # an active workspace context hides the span's own project.
    set_workspace_context(workspace=sibling_workspace, organization=organization)
    uncached_span = ObservationSpan.objects.get(id=moved_span.id)
    assert "project" not in uncached_span._state.fields_cache
    assert eval_module._span_trace_belongs_to_span_org(uncached_span) is True


def test_a_trace_only_the_collector_wrote_is_the_spans_own(project):
    """Such a trace has no row in Postgres: it is known by its spans alone."""
    span_id, trace_id = f"span_{uuid.uuid4().hex[:16]}", str(uuid.uuid4())
    seed_span(
        {
            "id": span_id,
            "trace_id": trace_id,
            "project_id": str(project.id),
            "start_time": timezone.now(),
        }
    )
    span = get_observation_span(span_id, project_id=str(project.id))

    assert not Trace._base_manager.filter(id=trace_id).exists()
    assert eval_module._span_trace_belongs_to_span_org(span) is True


def test_same_project_span_trace_succeeds_in_observe_eval(
    project,
    custom_eval_config,
    stub_run_eval,
    stub_cost_log,
):
    own_trace = Trace.objects.create(project=project, name="own-project-trace")
    own_span = _make_span(project, own_trace)

    result = eval_module.evaluate_observation_span_observe._original_func(
        observation_span_id=own_span.id,
        custom_eval_config_id=custom_eval_config.id,
        project_id=project.id,
    )

    assert result is True
    row = EvalLogger.objects.get(
        observation_span_id=own_span.id,
        custom_eval_config=custom_eval_config,
    )
    assert row.trace_id == own_trace.id
