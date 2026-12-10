import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.tests.legacy_org_helpers import (
    key_headers,
    member_of_b_with_fk_a,
    org_with_workspace,
    user_key,
)
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueLabel,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotationTypeChoices,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.span_notes import SpanNotes
from tracer.models.trace import Trace


URL = "/tracer/bulk-annotation/"


@pytest.fixture
def star_label(db, organization, workspace, project):
    return AnnotationsLabels.objects.create(
        name="Bulk Quality",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )


@pytest.mark.django_db
class TestBulkAnnotationContracts:
    def test_accepts_canonical_payload(self, auth_client, observation_span, star_label):
        response = auth_client.post(
            URL,
            {
                "records": [
                    {
                        "observation_span_id": observation_span.id,
                        "annotations": [
                            {
                                "annotation_label_id": str(star_label.id),
                                "value_float": 4,
                            }
                        ],
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        assert Score.objects.filter(
            observation_span=observation_span,
            label=star_label,
            value={"rating": 4.0},
        ).exists()

    def test_rejects_legacy_nested_aliases(
        self, auth_client, observation_span, star_label
    ):
        response = auth_client.post(
            URL,
            {
                "records": [
                    {
                        "observation_span_id": observation_span.id,
                        "annotations": [
                            {
                                "annotationLabelId": str(star_label.id),
                                "value_float": 4,
                            }
                        ],
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "annotationLabelId" in str(response.data)

    def test_rejects_unknown_record_fields(
        self, auth_client, observation_span, star_label
    ):
        response = auth_client.post(
            URL,
            {
                "records": [
                    {
                        "observation_span_id": observation_span.id,
                        "spanId": observation_span.id,
                        "annotations": [
                            {
                                "annotation_label_id": str(star_label.id),
                                "value_float": 4,
                            }
                        ],
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "spanId" in str(response.data)


def _rate(client, span, label, rating):
    return client.post(
        URL,
        {
            "records": [
                {
                    "observation_span_id": span.id,
                    "annotations": [
                        {
                            "annotation_label_id": str(label.id),
                            "value_float": rating,
                        }
                    ],
                }
            ]
        },
        format="json",
    )


@pytest.mark.django_db
class TestBulkAnnotationValueHistory:
    def test_changed_rating_keeps_the_previous_value(
        self, auth_client, observation_span, star_label
    ):
        assert _rate(auth_client, observation_span, star_label, 2).status_code == 200
        score = Score.objects.get(observation_span=observation_span, label=star_label)
        first_at = score.updated_at
        assert score.value_history == []

        second = _rate(auth_client, observation_span, star_label, 5)
        assert second.status_code == status.HTTP_200_OK, second.data
        assert second.data["result"]["annotations_updated"] == 1
        third = _rate(auth_client, observation_span, star_label, 5)
        assert third.status_code == status.HTTP_200_OK, third.data

        score = Score.objects.get(pk=score.pk)
        assert score.value == {"rating": 5.0}
        assert len(score.value_history) == 1
        assert score.value_history[0]["value"] == {"rating": 2.0}
        assert score.value_history[0]["at"] == first_at.isoformat()


@pytest.mark.django_db
class TestBulkAnnotationQueueContext:
    def _queue(self, organization, workspace, project, user, label, name, default):
        queue = AnnotationQueue.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            project=project,
            created_by=user,
            is_default=default,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
        )
        AnnotationQueueLabel.objects.create(queue=queue, label=label)
        return queue

    def test_score_on_another_queue_is_not_overwritten(
        self,
        auth_client,
        organization,
        workspace,
        project,
        user,
        observation_span,
        star_label,
    ):
        default_queue = self._queue(
            organization, workspace, project, user, star_label, "Default", True
        )
        other_queue = self._queue(
            organization, workspace, project, user, star_label, "Other", False
        )
        other_item = QueueItem.objects.create(
            queue=other_queue,
            source_type="observation_span",
            observation_span=observation_span,
            organization=organization,
            workspace=workspace,
            project=project,
            status=QueueItemStatus.PENDING.value,
        )
        Score.objects.create(
            observation_span=observation_span,
            label=star_label,
            annotator=user,
            source_type="observation_span",
            value={"rating": 2.0},
            score_source="human",
            organization=organization,
            workspace=workspace,
            tracer_project_id=project.id,
            queue_item=other_item,
        )

        response = _rate(auth_client, observation_span, star_label, 5)

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["annotations_created"] == 1
        assert response.data["result"]["annotations_updated"] == 0
        default_item = QueueItem.objects.get(
            queue=default_queue, observation_span=observation_span
        )
        assert Score.objects.get(queue_item=other_item).value == {"rating": 2.0}
        assert Score.objects.get(queue_item=default_item).value == {"rating": 5.0}

        again = _rate(auth_client, observation_span, star_label, 4)

        assert again.status_code == status.HTTP_200_OK, again.data
        assert again.data["result"]["annotations_created"] == 0
        assert again.data["result"]["annotations_updated"] == 1
        assert Score.objects.get(queue_item=other_item).value == {"rating": 2.0}
        assert Score.objects.get(queue_item=default_item).value == {"rating": 4.0}


def _span_in(organization, workspace):
    project = Project.objects.create(
        name=f"Org B Project {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="experiment",
    )
    version = ProjectVersion.objects.create(
        project=project, name="Run", version="v1", metadata={}
    )
    trace = Trace.objects.create(
        project=project, project_version=version, name="Trace", metadata={}
    )
    span = ObservationSpan.objects.create(
        id=f"span_{uuid.uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Span",
        observation_type="llm",
        start_time=timezone.now() - timedelta(seconds=5),
        end_time=timezone.now(),
        status="OK",
    )
    label = AnnotationsLabels.objects.create(
        name="Org B Quality",
        type=AnnotationTypeChoices.STAR.value,
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=project,
    )
    return span, label


def _payload(span, label):
    return {
        "records": [
            {
                "observation_span_id": span.id,
                "annotations": [
                    {"annotation_label_id": str(label.id), "value_float": 4}
                ],
                "notes": [{"text": "Looks right"}],
            }
        ]
    }


@pytest.mark.django_db
class TestBulkAnnotationRequestOrganization:
    def _client(self, key):
        client = APIClient()
        client.credentials(**key_headers(key))
        return client

    def test_writer_whose_primary_organization_differs_can_write(self):
        org_a, ws_a = org_with_workspace("Primary Org")
        org_b, ws_b = org_with_workspace("Working Org")
        span, label = _span_in(org_b, ws_b)
        writer = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)
        key = user_key(writer, org_b, ws_b)

        try:
            response = self._client(key).post(URL, _payload(span, label), format="json")
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["errors_count"] == 0, response.data
        assert (
            Score.objects.filter(
                observation_span=span, label=label, annotator=writer
            ).count()
            == 1
        )
        assert SpanNotes.objects.filter(span=span).count() == 1

    def test_viewer_cannot_write(self):
        org_b, ws_b = org_with_workspace("Working Org")
        span, label = _span_in(org_b, ws_b)
        viewer = _make_workspace_user(
            org_b,
            ws_b,
            org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
            org_level=Level.VIEWER,
            ws_role=OrganizationRoles.WORKSPACE_VIEWER,
            ws_level=Level.WORKSPACE_VIEWER,
            prefix="viewer-b",
        )
        key = user_key(viewer, org_b, ws_b)

        try:
            response = self._client(key).post(URL, _payload(span, label), format="json")
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        assert not Score.objects.filter(observation_span=span).exists()
        assert not SpanNotes.objects.filter(span=span).exists()
