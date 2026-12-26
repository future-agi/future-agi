import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.tests.annotation_queue_auth import (
    create_workspace_member,
    jwt_workspace_client,
)
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

QUEUES_URL = "/model-hub/annotation-queues/"
LABELS_URL = "/model-hub/annotations-labels/"


def _seed_workspace_and_client():
    clear_workspace_context()
    org = Organization.objects.create(name=f"org-{uuid.uuid4().hex[:8]}")
    creator = User.objects.create_user(
        email=f"owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Owner",
        organization=org,
    )
    workspace = Workspace.no_workspace_objects.create(
        name=f"ws-{uuid.uuid4().hex[:8]}",
        organization=org,
        created_by=creator,
        is_default=True,
    )
    member = create_workspace_member(org, workspace, email_prefix="member")
    project = Project.objects.create(
        name=f"proj-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    client = jwt_workspace_client(member, org, workspace)
    return org, workspace, project, client


def test_queue_list_omits_archived_labels_and_allows_duplicate():
    org, workspace, project, client = _seed_workspace_and_client()
    live_label = AnnotationsLabels.objects.create(
        name="Live Label",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
    )
    archived_label = AnnotationsLabels.objects.create(
        name="Archived Label",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
    )

    create_resp = client.post(
        QUEUES_URL,
        {
            "name": "Source Queue",
            "label_ids": [str(live_label.id), str(archived_label.id)],
        },
        format="json",
    )
    assert create_resp.status_code == status.HTTP_201_CREATED
    created_body = (
        create_resp.data["result"]
        if isinstance(create_resp.data, dict) and "result" in create_resp.data
        else create_resp.data
    )
    source_id = created_body["id"]

    archive_resp = client.delete(f"{LABELS_URL}{archived_label.id}/")
    assert archive_resp.status_code in (
        status.HTTP_200_OK,
        status.HTTP_204_NO_CONTENT,
    )

    list_resp = client.get(f"{QUEUES_URL}?include_counts=true")
    assert list_resp.status_code == status.HTTP_200_OK
    list_body = list_resp.data
    if isinstance(list_body, dict) and "result" in list_body:
        list_body = list_body["result"]
    rows = (
        list_body.get("results") or list_body.get("data") or []
        if isinstance(list_body, dict)
        else list_body
    )
    source_row = next(row for row in rows if str(row["id"]) == str(source_id))
    returned_label_ids = [str(lbl["label_id"]) for lbl in source_row["labels"]]
    assert returned_label_ids == [str(live_label.id)]
    assert source_row["label_count"] == 1

    dup_resp = client.post(
        QUEUES_URL,
        {
            "name": "Duplicated Queue",
            "label_ids": returned_label_ids,
        },
        format="json",
    )
    assert dup_resp.status_code == status.HTTP_201_CREATED
    dup_body = (
        dup_resp.data["result"]
        if isinstance(dup_resp.data, dict) and "result" in dup_resp.data
        else dup_resp.data
    )
    dup_labels = [str(lbl["label_id"]) for lbl in dup_body["labels"]]
    assert dup_labels == [str(live_label.id)]
