"""Tests that AnnotationQueue create and update convert uniqueness conflicts
and database IntegrityError races into HTTP 400 responses instead of 500."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.db import IntegrityError
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import AnnotationQueue
from model_hub.models.develop_annotations import AnnotationsLabels
from tfc.constants.levels import Level


def _setup_org_user_and_workspaces():
    org = Organization.objects.create(name="Queue Integrity Org")
    ws_a = Workspace.objects.create(name="WS A", organization=org, is_default=True)
    ws_b = Workspace.objects.create(name="WS B", organization=org, is_default=False)
    owner = User.objects.create_user(
        email="queue-integrity-owner@example.com",
        password="password123",
        name="Owner",
        organization=org,
    )
    org_mem = OrganizationMembership.objects.create(
        user=owner,
        organization=org,
        role="Owner",
        level=Level.OWNER,
        is_active=True,
    )
    for ws in (ws_a, ws_b):
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=owner,
            role="Workspace Admin",
            level=Level.WORKSPACE_ADMIN,
            is_active=True,
            organization_membership=org_mem,
        )
    return org, ws_a, ws_b, owner


def _make_label(org, ws, name="Queue Integrity Label") -> AnnotationsLabels:
    return AnnotationsLabels.no_workspace_objects.create(
        name=name,
        type="categorical",
        organization=org,
        workspace=ws,
        settings={
            "options": [{"label": "A"}, {"label": "B"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )


def _client_for(user, workspace) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    client.credentials(HTTP_X_WORKSPACE_ID=str(workspace.id))
    return client


@pytest.mark.django_db
def test_create_and_patch_duplicate_queue_name_across_workspaces_returns_400():
    org, ws_a, ws_b, owner = _setup_org_user_and_workspaces()
    AnnotationQueue.no_workspace_objects.create(
        name="Shared Queue Name",
        organization=org,
        workspace=ws_a,
        created_by=owner,
    )
    existing_b = AnnotationQueue.no_workspace_objects.create(
        name="Other Queue",
        organization=org,
        workspace=ws_b,
        created_by=owner,
    )

    client_b = _client_for(owner, ws_b)
    label_b = _make_label(org, ws_b, name="WS B Label")

    create_resp = client_b.post(
        "/model-hub/annotation-queues/",
        {"name": "Shared Queue Name", "label_ids": [str(label_b.id)]},
        format="json",
    )
    assert create_resp.status_code == 400

    patch_resp = client_b.patch(
        f"/model-hub/annotation-queues/{existing_b.id}/",
        {"name": "Shared Queue Name"},
        format="json",
    )
    assert patch_resp.status_code == 400


@pytest.mark.django_db
def test_create_and_patch_integrity_error_race_returns_400():
    org, ws_a, _ws_b, owner = _setup_org_user_and_workspaces()
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Initial Queue",
        organization=org,
        workspace=ws_a,
        created_by=owner,
    )
    client = _client_for(owner, ws_a)
    label = _make_label(org, ws_a, name="Race Label")

    with patch(
        "model_hub.views.annotation_queues.AnnotationQueueViewSet.perform_create",
        side_effect=IntegrityError("unique_active_queue_name_org"),
    ):
        create_resp = client.post(
            "/model-hub/annotation-queues/",
            {"name": "Race Queue", "label_ids": [str(label.id)]},
            format="json",
        )
    assert create_resp.status_code == 400

    with patch(
        "model_hub.views.annotation_queues.AnnotationQueueViewSet.perform_update",
        side_effect=IntegrityError("unique_default_queue_per_project"),
    ):
        patch_resp = client.patch(
            f"/model-hub/annotation-queues/{queue.id}/",
            {"name": "Renamed Race Queue"},
            format="json",
        )
    assert patch_resp.status_code == 400


@pytest.mark.django_db
def test_create_and_patch_reraises_non_unique_integrity_error():
    org, ws_a, _ws_b, owner = _setup_org_user_and_workspaces()
    queue = AnnotationQueue.no_workspace_objects.create(
        name="Non Unique Queue",
        organization=org,
        workspace=ws_a,
        created_by=owner,
    )
    client = _client_for(owner, ws_a)
    label = _make_label(org, ws_a, name="Non Unique Label")

    with patch(
        "model_hub.views.annotation_queues.AnnotationQueueViewSet.perform_create",
        side_effect=IntegrityError("null value in column violates not-null"),
    ):
        with pytest.raises(IntegrityError):
            client.post(
                "/model-hub/annotation-queues/",
                {"name": "Null Race Queue", "label_ids": [str(label.id)]},
                format="json",
            )

    with patch(
        "model_hub.views.annotation_queues.AnnotationQueueViewSet.perform_update",
        side_effect=IntegrityError("violates foreign key constraint"),
    ):
        with pytest.raises(IntegrityError):
            client.patch(
                f"/model-hub/annotation-queues/{queue.id}/",
                {"name": "FK Race Queue"},
                format="json",
            )
