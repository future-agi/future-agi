"""Regression tests for project-scoped annotators in Observe column configs."""

from __future__ import annotations

import uuid

import pytest

from accounts.models import User
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from tracer.models.project import Project
from tracer.utils.helper import update_span_column_config_based_on_annotations


def _make_project(organization, workspace, name: str) -> Project:
    return Project.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _make_user(organization, prefix: str, display_name: str) -> User:
    return User.objects.create(
        email=f"{prefix}-{uuid.uuid4().hex[:8]}@example.com",
        name=display_name,
        organization=organization,
    )


@pytest.mark.django_db
def test_org_level_label_annotators_are_scoped_to_requested_project(
    organization, workspace
):
    project_a = _make_project(organization, workspace, "ProjectA")
    project_b = _make_project(organization, workspace, "ProjectB")
    user_a = _make_user(organization, "ann-a", "Alice ProjectA")
    user_b = _make_user(organization, "ann-b", "Bob ProjectB")
    user_c = _make_user(organization, "ann-c", "Carol Dataset")

    org_label = AnnotationsLabels.objects.create(
        name=f"OrgQuality-{uuid.uuid4().hex[:6]}",
        project=None,
        organization=organization,
        type=AnnotationTypeChoices.NUMERIC.value,
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )

    # Collector-ingested trace score in Project A (no PG Trace row required).
    Score.objects.create(
        source_type="trace",
        trace_id=uuid.uuid4(),
        tracer_project_id=project_a.id,
        label=org_label,
        annotator=user_a,
        value={"value": 9.0},
        score_source="human",
        organization=organization,
    )
    # Trace score on the same org-level label in Project B.
    Score.objects.create(
        source_type="trace",
        trace_id=uuid.uuid4(),
        tracer_project_id=project_b.id,
        label=org_label,
        annotator=user_b,
        value={"value": 4.0},
        score_source="human",
        organization=organization,
    )
    # Dataset row score on the same org-level label (non-Observe source).
    dataset = Dataset.no_workspace_objects.create(
        name=f"DS-{uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )
    row = Row.no_workspace_objects.create(dataset=dataset, order=0)
    Score.objects.create(
        source_type="dataset_row",
        dataset_row=row,
        label=org_label,
        annotator=user_c,
        value={"value": 7.0},
        score_source="human",
        organization=organization,
    )

    config_a = update_span_column_config_based_on_annotations(
        [], [org_label], project_id=project_a.id
    )
    assert len(config_a) == 1
    assert config_a[0]["annotators"] == {
        str(user_a.id): {
            "user_id": str(user_a.id),
            "user_name": "Alice ProjectA",
        }
    }

    config_b = update_span_column_config_based_on_annotations(
        [], [org_label], project_id=project_b.id
    )
    assert len(config_b) == 1
    assert config_b[0]["annotators"] == {
        str(user_b.id): {
            "user_id": str(user_b.id),
            "user_name": "Bob ProjectB",
        }
    }

    config_org = update_span_column_config_based_on_annotations(
        [], [org_label], project_ids=[project_a.id, project_b.id]
    )
    assert set(config_org[0]["annotators"].keys()) == {str(user_a.id), str(user_b.id)}

    config_empty = update_span_column_config_based_on_annotations(
        [], [org_label], project_ids=[]
    )
    assert config_empty[0]["annotators"] is None


@pytest.mark.django_db
def test_project_label_includes_span_scores_and_excludes_session_and_null_annotators(
    organization, workspace
):
    project = _make_project(organization, workspace, "ProjectSpan")
    span_user = _make_user(organization, "span-u", "Span Reviewer")
    session_user = _make_user(organization, "sess-u", "Session Reviewer")

    label = AnnotationsLabels.objects.create(
        name=f"ProjLabel-{uuid.uuid4().hex[:6]}",
        project=project,
        organization=organization,
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        settings={},
    )

    # Collector-ingested span score (no PG ObservationSpan row required).
    Score.objects.create(
        source_type="observation_span",
        observation_span_id=f"span-{uuid.uuid4().hex[:12]}",
        tracer_project_id=project.id,
        label=label,
        annotator=span_user,
        value={"value": True},
        score_source="human",
        organization=organization,
    )
    # Session-only score in the same project must not pollute trace/span columns.
    Score.objects.create(
        source_type="trace_session",
        trace_session_id=uuid.uuid4(),
        tracer_project_id=project.id,
        label=label,
        annotator=session_user,
        value={"value": True},
        score_source="human",
        organization=organization,
    )
    # Null-annotator score must not emit a "None" annotator key.
    Score.objects.create(
        source_type="trace",
        trace_id=uuid.uuid4(),
        tracer_project_id=project.id,
        label=label,
        annotator=None,
        value={"value": False},
        score_source="llm",
        organization=organization,
    )

    config = update_span_column_config_based_on_annotations(
        [], [label], project_id=project.id
    )
    assert len(config) == 1
    assert config[0]["annotators"] == {
        str(span_user.id): {
            "user_id": str(span_user.id),
            "user_name": "Span Reviewer",
        }
    }
