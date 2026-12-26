"""A trace delete takes everything of its own project and nothing of another.

A trace id is chosen by the client and a collector writes no Postgres trace, so
another organization can hold results and annotations under the same id.
"""

import uuid

import pytest

from accounts.models.organization import Organization
from model_hub.models.develop_annotations import AnnotationsLabels
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_annotation import TraceAnnotation
from tracer.models.trace_error_analysis import (
    ClusterSource,
    ErrorClusterTraces,
    TraceErrorGroup,
)
from tracer.services import trace_delete
from tracer.views.trace import _soft_delete_trace_tree

pytestmark = pytest.mark.django_db


@pytest.fixture
def other_project(project):
    """A project of another organization."""
    return Project.objects.create(
        name="Other organization project",
        organization=Organization.objects.create(name="Other trace delete org"),
        model_type=project.model_type,
        trace_type="observe",
    )


def _span(project, trace):
    return ObservationSpan.objects.create(
        id=uuid.uuid4().hex[:16],
        project=project,
        trace=trace,
        name="Span",
        observation_type="llm",
    )


def _task(project):
    return EvalTask.objects.create(
        project=project,
        name="Task",
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.COMPLETED,
    )


def _result(trace, **fields):
    """A result under the trace's id. Its span is a collector's, known only to
    ClickHouse, unless one is given."""
    values = {"observation_span_id": uuid.uuid4().hex[:16], "output_float": 0.2}
    return EvalLogger.objects.create(trace_id=trace.id, **{**values, **fields})


def _member(project, result):
    """The result's place in an Error Feed issue of the project."""
    issue = TraceErrorGroup.objects.create(
        project=project,
        cluster_id=f"eval-{result.id.hex[:8]}",
        error_type="eval",
        source=ClusterSource.EVAL,
        eval_target_type="span",
        error_count=1,
        total_events=1,
        unique_traces=1,
    )
    return ErrorClusterTraces.objects.create(
        cluster=issue, trace_id=result.trace_id, eval_logger=result
    )


def _annotation(trace, project, *, shared):
    label = AnnotationsLabels.no_workspace_objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=None if shared else project,
        name="quality",
        type="numeric",
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )
    return TraceAnnotation.objects.create(
        trace_id=trace.id, annotation_label=label, annotation_value_float=0.7
    )


def _deleted(row):
    row.refresh_from_db()
    return row.deleted


@pytest.mark.parametrize(
    "named_by", ["task", "deleted_task", "config", "span", "span_blank_task"]
)
def test_every_result_of_the_project_goes(
    project, trace, eval_task, custom_eval_config, named_by
):
    """Whatever ties a result to the project is enough: its task, also one an
    ended Ask run left deleted, its config or, with neither, its span."""
    if named_by in ("task", "deleted_task"):
        fields = {"eval_task_id": str(eval_task.id)}
    elif named_by == "config":
        fields = {"custom_eval_config": custom_eval_config}
    else:
        fields = {"observation_span_id": _span(project, trace).id}
        if named_by == "span_blank_task":
            fields["eval_task_id"] = ""
    if named_by == "deleted_task":
        EvalTask._base_manager.filter(pk=eval_task.pk).update(deleted=True)
    result = _result(trace, **fields)
    member = _member(project, result)

    _soft_delete_trace_tree([trace])

    assert [_deleted(row) for row in (trace, result, member)] == [True] * 3


@pytest.mark.parametrize("named_by", ["task", "config", "span"])
def test_results_of_another_organization_stay(
    trace, other_project, eval_template, named_by
):
    if named_by == "task":
        fields = {"eval_task_id": str(_task(other_project).id)}
    elif named_by == "config":
        fields = {
            "custom_eval_config": CustomEvalConfig.objects.create(
                name="Other config", project=other_project, eval_template=eval_template
            )
        }
    else:
        fields = {"observation_span_id": _span(other_project, trace).id}
    result = _result(trace, **fields)
    member = _member(other_project, result)

    _soft_delete_trace_tree([trace])

    assert _deleted(trace)
    assert [_deleted(row) for row in (result, member, member.cluster)] == [False] * 3


@pytest.mark.parametrize("shared", [False, True], ids=["project", "organization"])
def test_annotations_go_with_the_organization_of_their_label(
    project, trace, other_project, shared
):
    """A label belongs to one project or to the whole organization."""
    own = _annotation(trace, project, shared=shared)
    other = _annotation(trace, other_project, shared=shared)

    _soft_delete_trace_tree([trace])

    assert _deleted(own)
    assert not _deleted(other)


def test_only_the_spans_of_the_project_go(project, trace, other_project):
    own, other = _span(project, trace), _span(other_project, trace)

    _soft_delete_trace_tree([trace])

    assert _deleted(own)
    assert not _deleted(other)


def test_only_the_spans_of_the_project_count_towards_the_limit(
    project, trace, other_project, settings
):
    """Those of another project under the same trace id are not deleted, so
    they don't make a public delete too large either."""
    settings.PUBLIC_TRACE_DELETE_MAX_SPANS = 1
    own, other = _span(project, trace), _span(other_project, trace)

    def delete():
        return trace_delete.delete_traces(
            project,
            [str(trace.id)],
            actor=None,
            source=trace_delete.SOURCE_PUBLIC_API,
        )

    second = _span(project, trace)
    with pytest.raises(trace_delete.DeleteTooLarge):
        delete()
    ObservationSpan.objects.filter(pk=second.pk).update(deleted=True)

    assert delete() == ([str(trace.id)], [])
    assert _deleted(own)
    assert not _deleted(other)


def test_a_delete_over_two_projects_keeps_each_to_its_own_traces(
    trace, observe_project, eval_task
):
    second = Trace.objects.create(project=observe_project, name="Second trace")
    task_id, second_task_id = str(eval_task.id), str(_task(observe_project).id)
    own = [
        _result(trace, eval_task_id=task_id),
        _result(second, eval_task_id=second_task_id),
    ]
    crossed = [
        _result(trace, eval_task_id=second_task_id),
        _result(second, eval_task_id=task_id),
    ]

    _soft_delete_trace_tree([trace, second])

    assert [_deleted(row) for row in (trace, second, *own)] == [True] * 4
    assert [_deleted(row) for row in crossed] == [False] * 2
