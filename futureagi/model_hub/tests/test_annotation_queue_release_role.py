"""Tests that releasing a queue item reservation requires a queue role."""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotatorRole,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    QueueItemSourceType,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


def _make_user(org, ws, *, org_role, org_level, ws_role, ws_level, prefix):
    u = User.objects.create_user(
        email=f"{prefix}-{uuid.uuid4().hex[:6]}@example.com",
        password="testpassword123",
        name=prefix.title(),
        organization=org,
        organization_role=org_role,
        is_active=True,
    )
    om, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=u,
        organization=org,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=u,
        workspace=ws,
        defaults={
            "role": ws_role,
            "level": ws_level,
            "organization_membership": om,
            "is_active": True,
        },
    )
    return u


def _client_for(user, ws) -> WorkspaceAwareAPIClient:
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return client


def test_release_requires_queue_role_for_non_member_viewer_and_allows_queue_annotator():
    org = Organization.objects.create(name=f"RelRoleOrg-{uuid.uuid4().hex[:6]}")
    ws = Workspace.objects.create(name="Default", organization=org, is_default=True)
    owner = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.OWNER,
        org_level=Level.OWNER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="owner",
    )
    viewer = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="viewer",
    )
    annotator = _make_user(
        org,
        ws,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="annotator",
    )

    queue = AnnotationQueue.objects.create(
        name="Release Role Queue",
        organization=org,
        workspace=ws,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        is_default=False,
        created_by=owner,
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=annotator,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )
    item = QueueItem.objects.create(
        queue=queue,
        organization=org,
        workspace=ws,
        source_type=QueueItemSourceType.TRACE.value,
        source_a={
            "source_type": QueueItemSourceType.TRACE.value,
            "source_id": str(uuid.uuid4()),
        },
    )

    release_url = f"/model-hub/annotation-queues/{queue.id}/items/{item.id}/release/"

    viewer_client = _client_for(viewer, ws)
    try:
        viewer_resp = viewer_client.post(release_url, {}, format="json")
        assert viewer_resp.status_code == status.HTTP_403_FORBIDDEN, viewer_resp.content
    finally:
        viewer_client.stop_workspace_injection()

    annotator_client = _client_for(annotator, ws)
    try:
        annotator_resp = annotator_client.post(release_url, {}, format="json")
        assert annotator_resp.status_code == status.HTTP_200_OK, annotator_resp.content
        assert annotator_resp.json()["result"]["released"] is True
    finally:
        annotator_client.stop_workspace_injection()
