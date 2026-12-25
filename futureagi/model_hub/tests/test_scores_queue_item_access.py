"""Tests queue membership, status, and archive checks on explicit queue_item_id."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    QueueItem,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemStatus,
)
from model_hub.views.scores import QueueItemAccessError, _resolve_queue_item
from tfc.constants.levels import Level
from tracer.models.project import Project


@pytest.mark.django_db
def test_resolve_queue_item_enforces_queue_role_status_and_archive():
    org = Organization.objects.create(name="Scores Queue Role Org")
    ws = Workspace.objects.create(name="WS", organization=org, is_default=True)
    project = Project.no_workspace_objects.create(
        name="Observe Proj",
        organization=org,
        workspace=ws,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    owner = User.objects.create_user(
        email="sq-owner@example.com",
        password="password123",
        name="Owner",
        organization=org,
    )
    member_out = User.objects.create_user(
        email="sq-out@example.com",
        password="password123",
        name="Member Out",
        organization=org,
    )
    member_in = User.objects.create_user(
        email="sq-in@example.com",
        password="password123",
        name="Member In",
        organization=org,
    )
    OrganizationMembership.objects.create(
        user=owner, organization=org, role="Owner", level=Level.OWNER, is_active=True
    )
    for u in (member_out, member_in):
        om = OrganizationMembership.objects.create(
            user=u, organization=org, role="Member", level=Level.MEMBER, is_active=True
        )
        WorkspaceMembership.objects.create(
            workspace=ws,
            user=u,
            role="Workspace Member",
            level=Level.MEMBER,
            is_active=True,
            organization_membership=om,
        )

    queue = AnnotationQueue.no_workspace_objects.create(
        name="Restricted Queue",
        organization=org,
        workspace=ws,
        project=project,
        created_by=owner,
        is_default=False,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=member_in,
        role=AnnotatorRole.ANNOTATOR.value,
    )
    trace_id = uuid.uuid4()
    source_obj = SimpleNamespace(pk=trace_id)
    item = QueueItem.objects.create(
        queue=queue,
        organization=org,
        project=project,
        source_type="trace",
        trace_id=trace_id,
        status=QueueItemStatus.PENDING.value,
    )

    # Non-member of the queue is refused with 403.
    with pytest.raises(QueueItemAccessError) as exc_info:
        _resolve_queue_item(item.id, "trace", source_obj, org, member_out)
    assert exc_info.value.status_code == 403

    # Assigned annotator and org owner are allowed.
    assert _resolve_queue_item(item.id, "trace", source_obj, org, member_in) == item
    assert _resolve_queue_item(item.id, "trace", source_obj, org, owner) == item

    # Paused queue returns 400.
    queue.status = AnnotationQueueStatusChoices.PAUSED.value
    queue.save(update_fields=["status"])
    with pytest.raises(QueueItemAccessError) as paused_exc:
        _resolve_queue_item(item.id, "trace", source_obj, org, member_in)
    assert paused_exc.value.status_code == 400

    # Archived queue returns 404.
    queue.status = AnnotationQueueStatusChoices.ACTIVE.value
    queue.deleted = True
    queue.save(update_fields=["status", "deleted"])
    with pytest.raises(QueueItemAccessError) as archived_exc:
        _resolve_queue_item(item.id, "trace", source_obj, org, member_in)
    assert archived_exc.value.status_code == 404

    # Default queue skips role check when active and not archived.
    default_q = AnnotationQueue.no_workspace_objects.create(
        name="Default Queue",
        organization=org,
        workspace=ws,
        project=project,
        created_by=owner,
        is_default=True,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )
    default_item = QueueItem.objects.create(
        queue=default_q,
        organization=org,
        project=project,
        source_type="trace",
        trace_id=trace_id,
        status=QueueItemStatus.PENDING.value,
    )
    with patch("model_hub.views.annotation_queues._has_queue_role") as role_mock:
        assert (
            _resolve_queue_item(default_item.id, "trace", source_obj, org, member_out)
            == default_item
        )
        role_mock.assert_not_called()
