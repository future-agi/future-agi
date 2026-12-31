"""Support sessions may read span annotations, not write them for the person."""

import json
from types import SimpleNamespace

import pytest
from django.urls import reverse
from rest_framework import status

from accounts.authentication import WORKSPACE_WRITE_DENIED, bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.legacy_org_helpers import key_headers, user_key
from model_hub.models.annotation_queues import QueueItem
from model_hub.models.choices import (
    AnnotationTypeChoices,
    QueueItemSourceType,
    ScoreSource,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import create_workspace_viewer
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.span_notes import SpanNotes

pytestmark = [pytest.mark.django_db, pytest.mark.api]

URL = "/tracer/bulk-annotation/"
FIRST_ANSWER = {"value": {"rating": 1.0}, "at": "2026-01-02T03:04:05+00:00"}


@pytest.fixture
def scene(organization, workspace, user, project, observation_span):
    """A span the owner rated twice, and a second label with no answer yet."""
    star, thumbs = (
        AnnotationsLabels.objects.create(
            name=name,
            type=kind.value,
            settings=settings,
            organization=organization,
            workspace=workspace,
            project=project,
        )
        for name, kind, settings in (
            ("Quality", AnnotationTypeChoices.STAR, {"no_of_stars": 5}),
            ("Useful", AnnotationTypeChoices.THUMBS_UP_DOWN, {}),
        )
    )
    score = Score.objects.create(
        source_type=QueueItemSourceType.OBSERVATION_SPAN.value,
        observation_span=observation_span,
        label=star,
        annotator=user,
        value={"rating": 2.0},
        value_history=[FIRST_ANSWER],
        score_source=ScoreSource.HUMAN.value,
        organization=organization,
        workspace=workspace,
        tracer_project_id=project.id,
    )
    return SimpleNamespace(
        project=project, span=observation_span, star=star, thumbs=thumbs, score=score
    )


@pytest.fixture
def viewer(scene, organization, workspace):
    return create_workspace_viewer(
        organization, workspace, email_prefix="bulk-annotation-viewer"
    )


def _own_sign_in(user, workspace):
    return sign_in(user, workspace=workspace)


def _support_session(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _user_key(user, workspace):
    client = SignedInClient()
    client.credentials(**key_headers(user_key(user, workspace.organization, workspace)))
    return client


def _annotate(client, scene):
    """Change the stored rating, answer the second label and add a note."""
    record = {
        "observation_span_id": scene.span.id,
        "annotations": [
            {"annotation_label_id": str(scene.star.id), "value_float": 5},
            {"annotation_label_id": str(scene.thumbs.id), "value_bool": True},
        ],
        "notes": [{"text": "Checked again"}],
    }
    return client.post(URL, {"records": [record]}, format="json")


def _saved_rows(scene):
    """Every score, note and queue item of the span, soft-deleted ones included."""
    span_id = scene.span.id
    querysets = [
        Score._base_manager.filter(observation_span_id=span_id),
        SpanNotes._base_manager.filter(span_id=span_id),
        QueueItem._base_manager.filter(observation_span_id=span_id),
    ]
    return [list(queryset.order_by("pk").values()) for queryset in querysets]


def test_the_url_is_the_bulk_annotation_route():
    assert reverse("bulk-annotations") == URL


def test_support_session_cannot_annotate(user, workspace, scene):
    saved = _saved_rows(scene)

    response = _annotate(_support_session(user, workspace), scene)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "support_session"
    assert payload["detail"] == RefusesSupportSession.message
    assert _saved_rows(scene) == saved
    score = Score._base_manager.get(pk=scene.score.pk)
    assert score.value == {"rating": 2.0}
    assert score.value_history == [FIRST_ANSWER]


def test_support_session_is_refused_before_the_body_is_checked(user, workspace, scene):
    client = _support_session(user, workspace)

    response = client.post(URL, {"unknown": True}, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


def test_support_session_reads_annotations(user, workspace, scene):
    client = _support_session(user, workspace)

    labels = client.get(
        "/tracer/get-annotation-labels/", {"project_id": str(scene.project.id)}
    )
    values = client.get(
        "/tracer/trace-annotation/get_annotation_values/",
        {
            "observation_span_id": scene.span.id,
            "annotators": json.dumps([str(user.id)]),
        },
    )

    assert labels.status_code == status.HTTP_200_OK, labels.content
    names = {label["name"] for label in labels.json()["result"]}
    assert names == {"Quality", "Useful"}
    assert values.status_code == status.HTTP_200_OK, values.content
    answers = values.json()["result"]["annotations"]
    assert [answer["id"] for answer in answers] == [str(scene.score.id)]
    assert answers[0]["annotation_value"] == 2.0


@pytest.mark.parametrize("client_for", [_own_sign_in, _user_key])
def test_own_sign_in_and_api_key_annotate(user, workspace, scene, client_for):
    response = _annotate(client_for(user, workspace), scene)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["errors"] is None
    assert result["annotations_updated"] == 1
    assert result["annotations_created"] == 1
    assert result["notes_created"] == 1
    score = Score._base_manager.get(pk=scene.score.pk)
    assert score.value == {"rating": 5.0}
    history = [entry["value"] for entry in score.value_history]
    assert history == [{"rating": 1.0}, {"rating": 2.0}]
    added = Score._base_manager.get(
        observation_span_id=scene.span.id, label=scene.thumbs
    )
    assert added.value == {"value": "up"}
    assert added.annotator_id == user.id
    note = SpanNotes._base_manager.get(span_id=scene.span.id)
    assert note.notes == "Checked again"
    assert note.created_by_user_id == user.id


@pytest.mark.parametrize("client_for", [_own_sign_in, _support_session])
def test_viewer_keeps_the_workspace_refusal(viewer, workspace, scene, client_for):
    saved = _saved_rows(scene)

    response = _annotate(client_for(viewer, workspace), scene)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "permission_denied"
    assert payload["detail"] == WORKSPACE_WRITE_DENIED
    assert _saved_rows(scene) == saved


def test_unauthenticated_request_is_401(scene):
    saved = _saved_rows(scene)

    response = _annotate(SignedInClient(), scene)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
    assert _saved_rows(scene) == saved
