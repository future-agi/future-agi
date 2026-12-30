"""Span list annotation columns show only the listed project's scores.

The same trace/span id can be held by several projects (replays, re-imports).
A score stamped with another project's id must not appear on this project's
row; a score stamped with this project's id must.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import AnnotationTypeChoices, QueueItemSourceType
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.views import observation_span as span_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _org_label(organization, workspace) -> AnnotationsLabels:
    return AnnotationsLabels.objects.create(
        name=f"Label {uuid.uuid4().hex[:8]}",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=None,
    )


def _project(organization, workspace, trace_type: str) -> Project:
    return Project.objects.create(
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=trace_type,
    )


def _span_score(
    *,
    label,
    trace_id,
    span_id: str,
    stamp,
    rating: float,
    organization,
    workspace,
    user,
) -> Score:
    return Score.no_workspace_objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        trace_id=trace_id,
        observation_span_id=span_id,
        label=label,
        value={"rating": rating},
        score_source="HUMAN",
        annotator=user,
        organization=organization,
        workspace=workspace,
        tracer_project_id=stamp,
        deleted=False,
    )


def _other_stamp(kind: str, organization, user):
    if kind == "other_workspace":
        other_workspace = Workspace.objects.create(
            name=f"ws-{uuid.uuid4().hex[:6]}",
            organization=organization,
            created_by=user,
        )
        return _project(organization, other_workspace, "observe").id
    # A project id this organization does not own.
    return uuid.uuid4()


# --- Observe list (ClickHouse-backed) -----------------------------------------


def _observe_rows(auth_client, organization, workspace, project) -> dict[str, dict]:
    response = auth_client.post(
        "/tracer/observation-span/list_spans_observe/",
        {"project_id": str(project.id), "page_number": 0, "page_size": 50},
        format="json",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    return {row["span_id"]: row for row in result["table"]}


def _seed_observe_page(organization, workspace, user):
    from tracer.tests._tdb_seed import seed_score, seed_spans

    project = _project(organization, workspace, "observe")
    label = _org_label(organization, workspace)
    trace = Trace.objects.create(project=project, name="shared-trace")
    now = datetime.now(UTC)
    spans = [
        ObservationSpan.objects.create(
            id=f"sp-{name}-{uuid.uuid4().hex[:10]}",
            project=project,
            trace=trace,
            name=name,
            observation_type="llm",
            start_time=now - timedelta(seconds=5),
            end_time=now,
        )
        for name in ("own", "shared")
    ]
    seed_spans(spans)
    own_span, shared_span = spans
    # An own score on another span makes the label a column of this project.
    seed_score(
        _span_score(
            label=label,
            trace_id=trace.id,
            span_id=own_span.id,
            stamp=project.id,
            rating=3,
            organization=organization,
            workspace=workspace,
            user=user,
        )
    )
    return project, label, trace, own_span, shared_span


@pytest.mark.parametrize("other_kind", ["other_workspace", "other_tenant"])
def test_observe_list_hides_other_project_score_on_shared_span(
    auth_client, organization, workspace, user, other_kind
):
    from tracer.tests._tdb_seed import seed_score

    project, label, trace, own_span, shared_span = _seed_observe_page(
        organization, workspace, user
    )
    seed_score(
        _span_score(
            label=label,
            trace_id=trace.id,
            span_id=shared_span.id,
            stamp=_other_stamp(other_kind, organization, user),
            rating=5,
            organization=organization,
            workspace=workspace,
            user=user,
        )
    )

    rows = _observe_rows(auth_client, organization, workspace, project)

    assert rows[own_span.id][str(label.id)] == 3
    assert str(label.id) not in rows[shared_span.id]


def test_observe_list_shows_own_score_next_to_other_project_score(
    auth_client, organization, workspace, user
):
    from tracer.tests._tdb_seed import seed_scores

    project, label, trace, _own_span, shared_span = _seed_observe_page(
        organization, workspace, user
    )
    seed_scores(
        [
            _span_score(
                label=label,
                trace_id=trace.id,
                span_id=shared_span.id,
                stamp=stamp,
                rating=rating,
                organization=organization,
                workspace=workspace,
                user=user,
            )
            for stamp, rating in ((project.id, 4), (uuid.uuid4(), 1))
        ]
    )

    rows = _observe_rows(auth_client, organization, workspace, project)

    assert rows[shared_span.id][str(label.id)] == 4


def test_observe_list_shows_unstamped_legacy_score(
    auth_client, organization, workspace, user
):
    from tracer.tests._tdb_seed import seed_score

    project, label, trace, _own_span, shared_span = _seed_observe_page(
        organization, workspace, user
    )
    score = _span_score(
        label=label,
        trace_id=trace.id,
        span_id=shared_span.id,
        stamp=None,
        rating=2,
        organization=organization,
        workspace=workspace,
        user=user,
    )
    seed_score(score)

    rows = _observe_rows(auth_client, organization, workspace, project)

    assert rows[shared_span.id][str(label.id)] == 2


def _detail_ratings(
    auth_client, organization, workspace, project, trace, label_id: str
) -> dict[str, float | None]:
    response = auth_client.get(
        f"/tracer/trace/{trace.id}/",
        {"project_id": str(project.id)},
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    ratings: dict[str, float | None] = {}
    pending = list(response.json()["result"]["observation_spans"])
    while pending:
        entry = pending.pop()
        pending.extend(entry.get("children") or [])
        assert not entry.get("annotation_unavailable")
        values = [
            a["value"]["rating"]
            for a in entry.get("annotations") or []
            if a["label_id"] == label_id
        ]
        assert len(values) <= 1
        ratings[entry["observation_span"]["id"]] = values[0] if values else None
    return ratings


def test_observe_list_and_trace_detail_agree_on_shared_span_scores(
    auth_client, organization, workspace, user
):
    from tracer.tests._tdb_seed import seed_score

    project, label, trace, own_span, shared_span = _seed_observe_page(
        organization, workspace, user
    )
    seed_score(
        _span_score(
            label=label,
            trace_id=trace.id,
            span_id=shared_span.id,
            stamp=_other_stamp("other_tenant", organization, user),
            rating=5,
            organization=organization,
            workspace=workspace,
            user=user,
        )
    )
    label_id = str(label.id)

    rows = _observe_rows(auth_client, organization, workspace, project)
    detail = _detail_ratings(
        auth_client, organization, workspace, project, trace, label_id
    )

    listed = {sid: rows[sid].get(label_id) for sid in (own_span.id, shared_span.id)}
    assert listed == {sid: detail[sid] for sid in listed}
    assert listed == {own_span.id: 3, shared_span.id: None}


# --- Task / prompt-version list (list_spans) ----------------------------------


def _task_list_rows(monkeypatch, auth_client, organization, workspace, user, stamp_of):
    """The listed row of a stored span with one score, and the score's label."""
    from tracer.tests._tdb_seed import seed_score, seed_span

    project = _project(organization, workspace, "experiment")
    version = ProjectVersion.objects.create(project=project, name="Run 1", version="v1")
    label = _org_label(organization, workspace)
    trace = Trace.objects.create(
        project=project, project_version=version, name="shared-trace"
    )
    span = ObservationSpan.objects.create(
        id=f"span-shared-{uuid.uuid4().hex[:10]}",
        project=project,
        project_version=version,
        trace=trace,
        name="llm-step",
        observation_type="llm",
        status="OK",
        start_time=datetime.now(UTC) - timedelta(seconds=5),
        end_time=datetime.now(UTC),
        input={"q": "hi"},
        output={"a": "ok"},
    )
    seed_span(span)
    seed_score(
        _span_score(
            label=label,
            trace_id=trace.id,
            span_id=span.id,
            stamp=stamp_of(project),
            rating=5,
            organization=organization,
            workspace=workspace,
            user=user,
        )
    )
    # The label is shown whether or not a score of this project names it.
    monkeypatch.setattr(
        span_views, "get_annotation_labels_for_project", lambda _project_id: [label]
    )

    response = auth_client.post(
        "/tracer/observation-span/list_spans/",
        {"project_version_id": str(version.id), "page_number": 0, "page_size": 30},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    row = {r["span_id"]: r for r in response.data["result"]["table"]}[span.id]
    return row, str(label.id)


def test_task_list_hides_other_project_score_on_shared_span(
    monkeypatch, auth_client, organization, workspace, user
):
    row, label_id = _task_list_rows(
        monkeypatch, auth_client, organization, workspace, user, lambda _p: uuid.uuid4()
    )

    assert label_id not in row


def test_task_list_shows_own_project_score(
    monkeypatch, auth_client, organization, workspace, user
):
    row, label_id = _task_list_rows(
        monkeypatch, auth_client, organization, workspace, user, lambda p: p.id
    )

    assert row[label_id] == 5
