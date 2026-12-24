import uuid

import pytest
from django.utils import timezone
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

LABELS_URL = "/model-hub/annotations-labels/"


def _seed_workspace_and_project():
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


def test_restore_rejects_case_variant_active_duplicate():
    org, workspace, project, client = _seed_workspace_and_project()
    archived = AnnotationsLabels.all_objects.create(
        name="Quality",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
        deleted=True,
        deleted_at=timezone.now(),
    )
    AnnotationsLabels.objects.create(
        name="quality",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
    )

    resp = client.post(f"{LABELS_URL}{archived.id}/restore/", {}, format="json")
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert AnnotationsLabels.all_objects.get(pk=archived.pk).deleted is True


def test_restore_rejects_exact_name_active_duplicate_with_400():
    org, workspace, project, client = _seed_workspace_and_project()
    archived = AnnotationsLabels.all_objects.create(
        name="Accuracy",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
        deleted=True,
        deleted_at=timezone.now(),
    )
    AnnotationsLabels.objects.create(
        name="Accuracy",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
    )

    resp = client.post(f"{LABELS_URL}{archived.id}/restore/", {}, format="json")
    assert resp.status_code == status.HTTP_400_BAD_REQUEST
    assert AnnotationsLabels.all_objects.get(pk=archived.pk).deleted is True


def test_restore_succeeds_when_no_active_duplicate_exists():
    org, workspace, project, client = _seed_workspace_and_project()
    archived = AnnotationsLabels.all_objects.create(
        name="Relevance",
        type=AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        organization=org,
        workspace=workspace,
        project=project,
        settings={},
        deleted=True,
        deleted_at=timezone.now(),
    )

    resp = client.post(f"{LABELS_URL}{archived.id}/restore/", {}, format="json")
    assert resp.status_code == status.HTTP_200_OK
    assert AnnotationsLabels.all_objects.get(pk=archived.pk).deleted is False
