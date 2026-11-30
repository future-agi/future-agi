from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueueLabel
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.observation_span import ObservationSpan
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.tests._ch_seed import seed_ch_span

QUEUE_URL = "/model-hub/annotation-queues/"
MISSING_LABEL = "One or more labels are missing or not accessible from this workspace."

pytestmark = pytest.mark.django_db


def create_rating_label(organization, name, *, workspace=None):
    return AnnotationsLabels.all_objects.create(
        name=name,
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def active_label(organization, workspace):
    return create_rating_label(organization, "Active rating", workspace=workspace)


@pytest.fixture
def queue_url(auth_client, active_label):
    response = auth_client.post(
        QUEUE_URL,
        {"name": "Review queue", "label_ids": [str(active_label.pk)]},
        format="json",
    )
    assert response.status_code == status.HTTP_201_CREATED, response.data
    return f"{QUEUE_URL}{response.data['id']}/"


@pytest.fixture
def archived_membership(queue_url, active_label, organization, workspace):
    queue_id = AnnotationQueueLabel.objects.get(label=active_label).queue_id
    label = create_rating_label(organization, "Archived rating", workspace=workspace)
    membership = AnnotationQueueLabel.objects.create(
        queue_id=queue_id, label=label, required=True, order=7
    )
    label.delete()
    return membership


def patch_labels(client, url, *labels):
    return client.patch(
        url,
        {"description": "Updated description", "label_ids": list(map(str, labels))},
        format="json",
    )


def assert_missing_label(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.data
    assert response.data["detail"] == MISSING_LABEL


def test_patch_keeps_attached_archived_label(
    auth_client, queue_url, active_label, archived_membership
):
    response = patch_labels(
        auth_client, queue_url, active_label.pk, archived_membership.label_id
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["description"] == "Updated description"
    assert [str(label["label_id"]) for label in response.data["labels"]] == [
        str(active_label.pk)
    ]
    archived_membership.refresh_from_db()
    assert not archived_membership.deleted
    assert archived_membership.required is True
    assert archived_membership.order == 7


def test_patch_rejects_unknown_label(auth_client, queue_url, active_label):
    assert_missing_label(patch_labels(auth_client, queue_url, active_label.pk, uuid4()))


def test_patch_rejects_label_from_another_organization(
    auth_client, queue_url, active_label
):
    other_organization = Organization.objects.create(name="Another organization")
    label = create_rating_label(other_organization, "Other rating")

    assert_missing_label(
        patch_labels(auth_client, queue_url, active_label.pk, label.pk)
    )


def test_patch_rejects_unattached_archived_label(
    auth_client, queue_url, active_label, organization, workspace
):
    label = create_rating_label(organization, "Unattached rating", workspace=workspace)
    label.delete()

    assert_missing_label(
        patch_labels(auth_client, queue_url, active_label.pk, label.pk)
    )


def test_create_rejects_archived_label(auth_client, active_label, archived_membership):
    response = auth_client.post(
        QUEUE_URL,
        {
            "name": "Another queue",
            "label_ids": [str(active_label.pk), str(archived_membership.label_id)],
        },
        format="json",
    )

    assert_missing_label(response)


def test_patch_preserves_archived_membership_when_label_is_omitted(
    auth_client, queue_url, active_label, archived_membership
):
    response = patch_labels(auth_client, queue_url, active_label.pk)

    assert response.status_code == status.HTTP_200_OK, response.data
    archived_membership.refresh_from_db()
    assert not archived_membership.deleted
    assert archived_membership.required is True
    assert archived_membership.order == 7


def test_bulk_score_save_skips_archived_and_reports_unknown_labels(
    auth_client, organization, workspace, active_label, archived_membership
):
    project = Project.objects.create(
        name="Review project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    trace = Trace.objects.create(project=project, name="Review trace")
    now = timezone.now()
    span = ObservationSpan.objects.create(
        id=f"span_{uuid4().hex[:16]}",
        project=project,
        trace=trace,
        name="Review span",
        observation_type="llm",
        start_time=now,
        end_time=now,
        status="OK",
    )
    seed_ch_span(span)
    unknown = str(uuid4())
    response = auth_client.post(
        "/model-hub/scores/bulk/",
        {
            "source_type": "observation_span",
            "source_id": span.pk,
            "scores": [
                {
                    "label_id": str(archived_membership.label_id),
                    "value": {"rating": 1},
                },
                {"label_id": unknown, "value": {"rating": 2}},
                {"label_id": str(active_label.pk), "value": {"rating": 4}},
            ],
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    result = response.data["result"]
    assert result["errors"] == [f"Label not found: {unknown}"]
    assert [score["label_id"] for score in result["scores"]] == [str(active_label.pk)]
    assert Score.objects.get(label=active_label).value == {"rating": 4}
    assert not Score.objects.filter(label_id=archived_membership.label_id).exists()
