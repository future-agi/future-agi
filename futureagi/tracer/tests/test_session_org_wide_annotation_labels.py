"""Tests for org-wide annotation labels on project session surfaces."""

from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from rest_framework import serializers

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.services.bulk_selection import _session_score_label_ids
from tracer.models.project import Project
from tracer.models.trace_session import TraceSession
from tracer.serializers.bulk_export import get_export_columns, validate_export_fields
from tracer.services.annotation_label_source import AnnotationLabelScoresProjectPG
from tracer.utils.helper import get_session_annotation_labels_for_project
from tracer.views.trace_session import TraceSessionView

pytestmark = pytest.mark.django_db


def _make_org_and_projects():
    org = Organization.objects.create(name=f"Org {uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="WS", organization=org)
    proj_p = Project.objects.create(
        name=f"ProjP {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    proj_q = Project.objects.create(
        name=f"ProjQ {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=ws,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    return org, ws, proj_p, proj_q


def _make_label(org, ws, *, name, project=None):
    return AnnotationsLabels.objects.create(
        name=name,
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=org,
        workspace=ws,
        project=project,
    )


def test_label_ids_for_project_sessions_scopes_to_live_session_scores():
    org, ws, proj_p, proj_q = _make_org_and_projects()
    sess_p = TraceSession.objects.create(project=proj_p, name="SessP")
    sess_q = TraceSession.objects.create(project=proj_q, name="SessQ")

    lbl_sess_p = _make_label(org, ws, name="OrgSessP")
    lbl_trace_p = _make_label(org, ws, name="OrgTraceP")
    lbl_sess_q = _make_label(org, ws, name="OrgSessQ")
    lbl_deleted = _make_label(org, ws, name="OrgDeleted")

    Score.objects.create(
        source_type="trace_session",
        label=lbl_sess_p,
        trace_session_id=sess_p.id,
        tracer_project_id=proj_p.id,
        value={"rating": 4},
        organization=org,
    )
    Score.objects.create(
        source_type="trace",
        label=lbl_trace_p,
        trace_id=uuid.uuid4(),
        tracer_project_id=proj_p.id,
        value={"rating": 5},
        organization=org,
    )
    Score.objects.create(
        source_type="trace_session",
        label=lbl_sess_q,
        trace_session_id=sess_q.id,
        tracer_project_id=proj_q.id,
        value={"rating": 3},
        organization=org,
    )
    Score.objects.create(
        source_type="trace_session",
        label=lbl_deleted,
        trace_session_id=sess_p.id,
        tracer_project_id=proj_p.id,
        value={"rating": 2},
        organization=org,
        deleted=True,
    )

    source = AnnotationLabelScoresProjectPG()
    got = set(source.label_ids_for_project_sessions(proj_p.id))
    assert got == {str(lbl_sess_p.id)}


def test_get_session_annotation_labels_includes_project_and_org_session_labels():
    org, ws, proj_p, proj_q = _make_org_and_projects()
    sess_p = TraceSession.objects.create(project=proj_p, name="SessP")
    sess_q = TraceSession.objects.create(project=proj_q, name="SessQ")

    lbl_proj_fk = _make_label(org, ws, name="ProjFK", project=proj_p)
    lbl_org_sess_p = _make_label(org, ws, name="OrgSessP")
    lbl_org_trace_p = _make_label(org, ws, name="OrgTraceP")
    lbl_org_sess_q = _make_label(org, ws, name="OrgSessQ")

    Score.objects.create(
        source_type="trace_session",
        label=lbl_org_sess_p,
        trace_session_id=sess_p.id,
        tracer_project_id=proj_p.id,
        value={"rating": 5},
        organization=org,
    )
    Score.objects.create(
        source_type="trace",
        label=lbl_org_trace_p,
        trace_id=uuid.uuid4(),
        tracer_project_id=proj_p.id,
        value={"rating": 5},
        organization=org,
    )
    Score.objects.create(
        source_type="trace_session",
        label=lbl_org_sess_q,
        trace_session_id=sess_q.id,
        tracer_project_id=proj_q.id,
        value={"rating": 5},
        organization=org,
    )

    got_ids = {
        str(lbl.id) for lbl in get_session_annotation_labels_for_project(proj_p.id)
    }
    assert got_ids == {str(lbl_proj_fk.id), str(lbl_org_sess_p.id)}
    assert _session_score_label_ids(proj_p.id) == got_ids


def test_build_score_column_config_scopes_org_wide_annotators_to_project():
    org, ws, proj_p, proj_q = _make_org_and_projects()
    sess_p = TraceSession.objects.create(project=proj_p, name="SessP")
    sess_q = TraceSession.objects.create(project=proj_q, name="SessQ")

    User = get_user_model()
    user_a = User.objects.create_user(
        email=f"annot-a-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
    )
    user_b = User.objects.create_user(
        email=f"annot-b-{uuid.uuid4().hex[:6]}@example.com",
        password="test-password-123!",
        organization=org,
    )

    org_label = _make_label(org, ws, name="SharedLabel")
    Score.objects.create(
        source_type="trace_session",
        label=org_label,
        trace_session_id=sess_p.id,
        tracer_project_id=proj_p.id,
        annotator=user_a,
        value={"rating": 4},
        organization=org,
    )
    Score.objects.create(
        source_type="trace_session",
        label=org_label,
        trace_session_id=sess_q.id,
        tracer_project_id=proj_q.id,
        annotator=user_b,
        value={"rating": 2},
        organization=org,
    )

    configs = TraceSessionView._build_score_column_config(
        [org_label], project_id=proj_p.id
    )
    assert len(configs) == 1
    assert configs[0]["id"] == str(org_label.id)
    assert configs[0]["group_by"] == "Annotation Metrics"
    annotator_ids = {a["id"] for a in configs[0]["annotators"]}
    assert annotator_ids == {str(user_a.id)}


def test_bulk_export_session_columns_include_project_scoped_org_wide_labels():
    org, ws, proj_p, proj_q = _make_org_and_projects()
    sess_p = TraceSession.objects.create(project=proj_p, name="SessP")
    sess_q = TraceSession.objects.create(project=proj_q, name="SessQ")

    lbl_p = _make_label(org, ws, name="ExportOrgSessP")
    lbl_q = _make_label(org, ws, name="ExportOrgSessQ")

    Score.objects.create(
        source_type="trace_session",
        label=lbl_p,
        trace_session_id=sess_p.id,
        tracer_project_id=proj_p.id,
        value={"rating": 5},
        organization=org,
    )
    Score.objects.create(
        source_type="trace_session",
        label=lbl_q,
        trace_session_id=sess_q.id,
        tracer_project_id=proj_q.id,
        value={"rating": 3},
        organization=org,
    )

    col_ids = {col["id"] for col in get_export_columns("sessions", proj_p.id)}
    assert str(lbl_p.id) in col_ids
    assert str(lbl_q.id) not in col_ids
    assert validate_export_fields([str(lbl_p.id)], "sessions", proj_p.id) == [
        str(lbl_p.id)
    ]
    with pytest.raises(serializers.ValidationError):
        validate_export_fields([str(lbl_q.id)], "sessions", proj_p.id)
