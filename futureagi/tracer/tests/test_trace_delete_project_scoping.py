"""Tests that Postgres trace soft-delete scopes dependents to the trace's project."""

from __future__ import annotations

import uuid

import pytest

from accounts.models import Organization, User, Workspace
from model_hub.models.develop_annotations import AnnotationsLabels
from tracer.models.eval_task import EvalTask
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_annotation import TraceAnnotation
from tracer.views.trace import _soft_delete_trace_tree

pytestmark = [pytest.mark.django_db, pytest.mark.unit]


def _make_org_project(suffix: str):
    org = Organization.objects.create(name=f"Org {suffix}")
    ws = Workspace.objects.create(name=f"WS {suffix}", organization=org)
    user = User.objects.create(
        email=f"user-{suffix}-{uuid.uuid4().hex[:8]}@example.com",
        organization=org,
    )
    project = Project.objects.create(
        name=f"Project {suffix}",
        organization=org,
        workspace=ws,
        created_by=user,
    )
    return org, ws, user, project


def test_soft_delete_trace_tree_preserves_other_org_evals_and_annotations_sharing_id():
    org_a, ws_a, _user_a, project_a = _make_org_project("A")
    org_b, ws_b, _user_b, project_b = _make_org_project("B")
    shared_trace_id = uuid.uuid4()

    # Org A has a Postgres Trace row with shared_trace_id; Org B has collector-only
    # dependents referencing the same client-chosen trace_id without a PG Trace row.
    trace_a = Trace.no_workspace_objects.create(
        id=shared_trace_id,
        project=project_a,
        workspace=ws_a,
        name="trace-a",
    )
    span_a = ObservationSpan.no_workspace_objects.create(
        trace=trace_a,
        project=project_a,
        workspace=ws_a,
        name="span-a",
    )

    task_a = EvalTask.no_workspace_objects.create(
        name="task-a", project=project_a, workspace=ws_a
    )
    task_b = EvalTask.no_workspace_objects.create(
        name="task-b", project=project_b, workspace=ws_b
    )

    eval_a = EvalLogger.no_workspace_objects.create(
        trace_id=shared_trace_id,
        observation_span=span_a,
        eval_task_id=str(task_a.id),
        eval_type_id="Contains",
        workspace=ws_a,
    )
    eval_b = EvalLogger.no_workspace_objects.create(
        trace_id=shared_trace_id,
        eval_task_id=str(task_b.id),
        eval_type_id="Contains",
        workspace=ws_b,
    )

    label_a = AnnotationsLabels.no_workspace_objects.create(
        name="label-a",
        type="text",
        organization=org_a,
        workspace=ws_a,
        project=project_a,
    )
    label_b = AnnotationsLabels.no_workspace_objects.create(
        name="label-b",
        type="text",
        organization=org_b,
        workspace=ws_b,
        project=project_b,
    )
    label_b_org_wide = AnnotationsLabels.no_workspace_objects.create(
        name="label-b-org",
        type="text",
        organization=org_b,
        workspace=ws_b,
        project=None,
    )

    ann_a = TraceAnnotation.no_workspace_objects.create(
        trace_id=shared_trace_id,
        annotation_label=label_a,
        annotation_value="a-val",
        workspace=ws_a,
    )
    ann_b = TraceAnnotation.no_workspace_objects.create(
        trace_id=shared_trace_id,
        annotation_label=label_b,
        annotation_value="b-val",
        workspace=ws_b,
    )
    ann_b_org = TraceAnnotation.no_workspace_objects.create(
        trace_id=shared_trace_id,
        annotation_label=label_b_org_wide,
        annotation_value="b-org-val",
        workspace=ws_b,
    )

    _soft_delete_trace_tree([trace_a])

    # Org A's trace, span, eval result, and annotation are soft-deleted.
    assert Trace.all_objects.get(id=shared_trace_id).deleted is True
    assert ObservationSpan.all_objects.get(id=span_a.id).deleted is True
    assert EvalLogger.all_objects.get(id=eval_a.id).deleted is True
    assert TraceAnnotation.all_objects.get(id=ann_a.id).deleted is True

    # Org B's eval result and annotations sharing the same trace_id stay untouched.
    assert EvalLogger.all_objects.get(id=eval_b.id).deleted is False
    assert TraceAnnotation.all_objects.get(id=ann_b.id).deleted is False
    assert TraceAnnotation.all_objects.get(id=ann_b_org.id).deleted is False
