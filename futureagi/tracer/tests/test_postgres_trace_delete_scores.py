"""Tests that Postgres trace soft-delete retires dependent Score rows."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import Organization, User, Workspace
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.metric_pg_revision import MetricPgResponseRevision
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.services.derived_metrics.pg_response_hooks import (
    cooperative_pg_response_writer,
)
from tracer.services.trace_delete import SOURCE_OBSERVE_UI, delete_traces
from tracer.views.project_version import _soft_delete_project_version_tree
from tracer.views.trace import _soft_delete_trace_tree

pytestmark = [pytest.mark.django_db, pytest.mark.unit]


def _make_org_project(suffix: str):
    org = Organization.objects.create(name=f"Org {suffix}")
    ws = Workspace.objects.create(name=f"WS {suffix}", organization=org)
    user = User.objects.create(
        email=f"score-del-{suffix}-{uuid.uuid4().hex[:8]}@example.com",
        organization=org,
    )
    project = Project.objects.create(
        name=f"Project {suffix}",
        organization=org,
        workspace=ws,
        user=user,
        model_type="Numeric",
        trace_type="observe",
    )
    return org, ws, user, project


def _make_label(*, name: str, org, ws, project):
    return AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type="numeric",
        settings={"min": 0, "max": 5, "step_size": 1, "display_type": "slider"},
        organization=org,
        workspace=ws,
        project=project,
    )


def _make_score(
    *,
    org,
    ws,
    user,
    label,
    tracer_project_id=None,
    trace_id=None,
    observation_span_id=None,
):
    source_type = "observation_span" if observation_span_id else "trace"
    return Score.no_workspace_objects.create(
        source_type=source_type,
        trace_id=trace_id,
        observation_span_id=observation_span_id,
        tracer_project_id=tracer_project_id,
        label=label,
        value={"rating": 1.0},
        score_source="human",
        annotator=user,
        organization=org,
        workspace=ws,
    )


def test_postgres_trace_delete_retires_scores_with_subquery_and_preserves_controls():
    org_a, ws_a, user_a, project_a = _make_org_project("A")
    project_a2 = Project.objects.create(
        name="Project A2",
        organization=org_a,
        workspace=ws_a,
        user=user_a,
        model_type="Numeric",
        trace_type="observe",
    )
    org_b, ws_b, user_b, project_b = _make_org_project("B")
    shared_trace_id = uuid.uuid4()

    trace_a = Trace.no_workspace_objects.create(
        id=shared_trace_id,
        project=project_a,
        name="trace-a",
    )
    span_a = ObservationSpan.no_workspace_objects.create(
        id=f"span-a-{uuid.uuid4().hex[:8]}",
        trace=trace_a,
        project=project_a,
        name="span-a",
    )

    label_a = _make_label(name="label-a", org=org_a, ws=ws_a, project=project_a)
    label_a2 = _make_label(name="label-a2", org=org_a, ws=ws_a, project=project_a2)
    label_b = _make_label(name="label-b", org=org_b, ws=ws_b, project=project_b)

    trace_score = _make_score(
        org=org_a,
        ws=ws_a,
        user=user_a,
        label=label_a,
        tracer_project_id=project_a.id,
        trace_id=shared_trace_id,
    )
    span_score = _make_score(
        org=org_a,
        ws=ws_a,
        user=user_a,
        label=label_a,
        tracer_project_id=project_a.id,
        observation_span_id=span_a.id,
    )
    unstamped_trace_score = _make_score(
        org=org_a,
        ws=ws_a,
        user=user_a,
        label=label_a,
        tracer_project_id=None,
        trace_id=shared_trace_id,
    )
    unstamped_span_score = _make_score(
        org=org_a,
        ws=ws_a,
        user=user_a,
        label=label_a,
        tracer_project_id=None,
        observation_span_id=span_a.id,
    )
    other_project_score = _make_score(
        org=org_a,
        ws=ws_a,
        user=user_a,
        label=label_a2,
        tracer_project_id=project_a2.id,
        trace_id=shared_trace_id,
    )
    cross_org_score = _make_score(
        org=org_b,
        ws=ws_b,
        user=user_b,
        label=label_b,
        tracer_project_id=project_b.id,
        trace_id=shared_trace_id,
    )

    with CaptureQueriesContext(connection) as queries:
        with cooperative_pg_response_writer():
            _soft_delete_trace_tree([trace_a])

    score_updates = [
        q["sql"]
        for q in queries
        if "UPDATE" in q["sql"].upper() and "model_hub_score" in q["sql"].lower()
    ]
    assert len(score_updates) == 1
    assert "SELECT" in score_updates[0].upper()
    assert ObservationSpan._meta.db_table.lower() in score_updates[0].lower()

    for retired in (
        trace_score,
        span_score,
        unstamped_trace_score,
        unstamped_span_score,
    ):
        row = Score.all_objects.get(id=retired.id)
        assert row.deleted is True
        assert row.deleted_at is not None

    assert Score.all_objects.get(id=other_project_score.id).deleted is False
    assert Score.all_objects.get(id=cross_org_score.id).deleted is False


def test_delete_trace_endpoint_retires_scores(
    auth_client, organization, workspace, user
):
    project = Project.objects.create(
        name="Delete Endpoint Project",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="Numeric",
        trace_type="observe",
    )
    trace = Trace.no_workspace_objects.create(project=project, name="trace-del")
    span = ObservationSpan.no_workspace_objects.create(
        id=f"span-del-{uuid.uuid4().hex[:8]}",
        trace=trace,
        project=project,
        name="span-del",
    )
    label = _make_label(
        name="del-label", org=organization, ws=workspace, project=project
    )
    trace_score = _make_score(
        org=organization,
        ws=workspace,
        user=user,
        label=label,
        tracer_project_id=project.id,
        trace_id=trace.id,
    )
    span_score = _make_score(
        org=organization,
        ws=workspace,
        user=user,
        label=label,
        tracer_project_id=project.id,
        observation_span_id=span.id,
    )

    response = auth_client.delete(f"/tracer/trace/{trace.id}/")

    assert response.status_code in (200, 204), response.content
    assert Score.all_objects.get(id=trace_score.id).deleted is True
    assert Score.all_objects.get(id=span_score.id).deleted is True


def test_project_version_delete_retires_trace_and_span_scores():
    org, ws, user, project = _make_org_project("PV")
    version = ProjectVersion.no_workspace_objects.create(
        project=project,
        name="v1",
        version="v1",
    )
    trace = Trace.no_workspace_objects.create(
        project=project,
        project_version=version,
        name="pv-trace",
    )
    span = ObservationSpan.no_workspace_objects.create(
        id=f"pv-span-{uuid.uuid4().hex[:8]}",
        trace=trace,
        project=project,
        project_version=version,
        name="pv-span",
    )
    label = _make_label(name="pv-label", org=org, ws=ws, project=project)
    trace_score = _make_score(
        org=org,
        ws=ws,
        user=user,
        label=label,
        tracer_project_id=project.id,
        trace_id=trace.id,
    )
    span_score = _make_score(
        org=org,
        ws=ws,
        user=user,
        label=label,
        tracer_project_id=project.id,
        observation_span_id=span.id,
    )

    _soft_delete_project_version_tree([version])

    assert Score.all_objects.get(id=trace_score.id).deleted is True
    assert Score.all_objects.get(id=span_score.id).deleted is True


@override_settings(FI_SESSIONS_PG_REVISIONS_ENABLED=True)
def test_pg_revisions_enabled_bumps_revision_for_delete_traces_and_version_delete(
    monkeypatch,
):
    from tracer.services.clickhouse.v2 import collector_tombstones

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)

    org, ws, user, project = _make_org_project("Rev")
    label = _make_label(name="rev-label", org=org, ws=ws, project=project)
    trace1 = Trace.no_workspace_objects.create(project=project, name="rev-trace-1")
    score1 = _make_score(
        org=org,
        ws=ws,
        user=user,
        label=label,
        tracer_project_id=project.id,
        trace_id=trace1.id,
    )

    deleted, failed = delete_traces(
        project, [str(trace1.id)], actor=user, source=SOURCE_OBSERVE_UI
    )

    assert deleted == [str(trace1.id)]
    assert failed == []
    assert Score.all_objects.get(id=score1.id).deleted is True
    rev1 = MetricPgResponseRevision.objects.get(project_id=project.pk).revision
    assert rev1 >= 1

    version = ProjectVersion.no_workspace_objects.create(
        project=project,
        name="rev-v1",
        version="v1",
    )
    trace2 = Trace.no_workspace_objects.create(
        project=project,
        project_version=version,
        name="rev-trace-2",
    )
    score2 = _make_score(
        org=org,
        ws=ws,
        user=user,
        label=label,
        tracer_project_id=project.id,
        trace_id=trace2.id,
    )

    _soft_delete_project_version_tree([version])

    assert Score.all_objects.get(id=score2.id).deleted is True
    rev2 = MetricPgResponseRevision.objects.get(project_id=project.pk).revision
    assert rev2 > rev1


_GATE = "pg_advisory_xact_lock"


def _first(statements: list[str], *parts: str) -> int:
    return next(i for i, sql in enumerate(statements) if all(p in sql for p in parts))


def _assert_gate_before_project(queries) -> None:
    statements = [q["sql"] for q in queries]
    project_lock = _first(
        statements, f'FROM "{Project._meta.db_table}"', "FOR NO KEY UPDATE"
    )
    assert _first(statements, _GATE) < project_lock


@override_settings(FI_SESSIONS_PG_REVISIONS_ENABLED=True)
@pytest.mark.parametrize("route", ["view", "delete_traces", "version"])
def test_a_trace_delete_asks_clickhouse_then_takes_the_writer_then_the_project(
    monkeypatch, auth_client, organization, workspace, user, route
):
    """The writer is one gate for all score writes: no ClickHouse read is
    waited for inside it, and no row is locked before it."""
    from tracer.services import analysis_retention
    from tracer.services.clickhouse.v2 import collector_tombstones
    from tracer.views import project_version as project_version_views

    monkeypatch.setattr(collector_tombstones, "clickhouse_reads_enabled", lambda: False)
    project = Project.objects.create(
        name=f"Order {route}",
        organization=organization,
        workspace=workspace,
        user=user,
        model_type="Numeric",
        trace_type="observe",
    )
    version = ProjectVersion.no_workspace_objects.create(
        project=project, name="order-v1", version="v1"
    )
    session = TraceSession.no_workspace_objects.create(project=project, name="order")
    trace = Trace.no_workspace_objects.create(
        project=project, project_version=version, session=session, name="order-trace"
    )
    label = _make_label(
        name="order-label", org=organization, ws=workspace, project=project
    )
    score = _make_score(
        org=organization,
        ws=workspace,
        user=user,
        label=label,
        tracer_project_id=project.id,
        trace_id=trace.id,
    )
    inside_the_gate = []

    def read_aliases(session_ids):
        asked_after = queries.captured_queries
        inside_the_gate.append(any(_GATE in q["sql"] for q in asked_after))
        return {str(value): str(value) for value in session_ids}

    monkeypatch.setattr(analysis_retention, "read_session_aliases", read_aliases)
    monkeypatch.setattr(project_version_views, "read_session_aliases", read_aliases)

    with CaptureQueriesContext(connection) as queries:
        if route == "view":
            response = auth_client.delete(f"/tracer/trace/{trace.id}/")
            assert response.status_code in (200, 204), response.content
        elif route == "delete_traces":
            delete_traces(
                project, [str(trace.id)], actor=user, source=SOURCE_OBSERVE_UI
            )
        else:
            _soft_delete_project_version_tree([version])

    assert inside_the_gate == [False]
    _assert_gate_before_project(queries)
    assert Score.all_objects.get(id=score.id).deleted is True


@override_settings(FI_SESSIONS_PG_REVISIONS_ENABLED=True)
def test_a_collector_trace_delete_takes_the_writer_first_and_retires_a_score_once(
    monkeypatch,
):
    """A trace with no Postgres row: only scores that name the project and
    were made by the deletion go, and a retry leaves their time as it was."""
    from tracer.services import trace_delete

    # What needs ClickHouse comes after the scores, in a step of its own.
    monkeypatch.setattr(trace_delete, "finish_ch_only_cascade", lambda *a, **k: None)
    org, ws, user, project = _make_org_project("CH")
    label = _make_label(name="ch-label", org=org, ws=ws, project=project)
    trace_id, span_id = uuid.uuid4(), uuid.uuid4().hex[:16]

    def score(**source):
        return _make_score(org=org, ws=ws, user=user, label=label, **source)

    on_trace = score(tracer_project_id=project.id, trace_id=trace_id)
    on_span = score(tracer_project_id=project.id, observation_span_id=span_id)
    unstamped = score(trace_id=trace_id)
    cutoff = timezone.now()
    since = score(tracer_project_id=project.id, trace_id=trace_id)
    revisions = MetricPgResponseRevision.objects.filter(project_id=project.pk)
    before = revisions.get().revision

    def retire() -> list:
        trace_delete._retire_ch_only_dependents(
            project, [str(trace_id)], cutoff=cutoff, span_ids=[span_id]
        )
        rows = Score.all_objects.in_bulk([on_trace.id, on_span.id])
        assert all(row.deleted for row in rows.values())
        return [(row.deleted_at, row.updated_at) for row in rows.values()]

    with CaptureQueriesContext(connection) as queries:
        times = retire()

    _assert_gate_before_project(queries)
    assert all(updated >= cutoff for _, updated in times)
    after = revisions.get().revision
    assert after > before
    assert retire() == times
    assert revisions.get().revision == after
    for kept in (unstamped, since):
        assert Score.all_objects.get(id=kept.id).deleted is False
