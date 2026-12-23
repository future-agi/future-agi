"""Tests for assignment and reservation enforcement on queue item skip."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from conftest import WorkspaceAwareAPIClient
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    QueueItem,
    QueueItemAssignment,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_dataset import Dataset, Row
from tfc.middleware.workspace_context import set_workspace_context

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"


def _add_member_rows(member, organization, workspace):
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import WorkspaceMembership
    from tfc.constants.levels import Level
    from tfc.constants.roles import OrganizationRoles

    org_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=member,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_membership,
            "is_active": True,
        },
    )
    return member


@pytest.fixture
def second_user(organization, workspace):
    """Second user for assignment tests."""
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email="annotator2@futureagi.com",
        password="testpassword123",
        name="Annotator Two",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    return _add_member_rows(member, organization, workspace)


@pytest.fixture
def third_user(organization, workspace):
    """Third user for assignment tests."""
    from accounts.models.user import User
    from tfc.constants.roles import OrganizationRoles

    member = User.objects.create_user(
        email="annotator3@futureagi.com",
        password="testpassword123",
        name="Annotator Three",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    return _add_member_rows(member, organization, workspace)


def _skip_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/skip/"


def _detail_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotate-detail/"


def _client_for(member, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(workspace)
    return client


def _make_queue_and_item(
    *,
    organization,
    workspace,
    owner,
    annotators,
    auto_assign=True,
    reviewer=None,
):
    set_workspace_context(workspace=workspace, organization=organization)
    queue = AnnotationQueue.objects.create(
        name="Skip Scope Queue",
        organization=organization,
        workspace=workspace,
        created_by=owner,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        annotations_required=1,
        auto_assign=auto_assign,
    )
    for member in annotators:
        AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=member,
            role=AnnotatorRole.ANNOTATOR.value,
            roles=[AnnotatorRole.ANNOTATOR.value],
        )
    if reviewer is not None:
        AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=reviewer,
            role=AnnotatorRole.REVIEWER.value,
            roles=[AnnotatorRole.REVIEWER.value],
        )
    ds = Dataset.objects.create(
        name="Skip Scope DS",
        organization=organization,
        workspace=workspace,
    )
    row = Row.objects.create(dataset=ds, order=0)
    item = QueueItem.objects.create(
        queue=queue,
        organization=organization,
        workspace=workspace,
        source_type=QueueItemSourceType.DATASET_ROW.value,
        source_id=str(row.id),
        status=QueueItemStatus.PENDING.value,
    )
    return queue, item


def test_skip_refuses_item_reserved_by_another_annotator_and_keeps_lock(
    organization, workspace, user, second_user, third_user
):
    queue, item = _make_queue_and_item(
        organization=organization,
        workspace=workspace,
        owner=user,
        annotators=(user, second_user, third_user),
        auto_assign=True,
    )

    client_b = _client_for(second_user, workspace)
    try:
        reserve_resp = client_b.get(f"{_detail_url(queue.id, item.id)}?reserve=true")
    finally:
        client_b.stop_workspace_injection()
    assert reserve_resp.status_code == status.HTTP_200_OK

    client_a = _client_for(user, workspace)
    try:
        skip_resp = client_a.post(_skip_url(queue.id, item.id), {}, format="json")
    finally:
        client_a.stop_workspace_injection()
    assert skip_resp.status_code == status.HTTP_409_CONFLICT
    assert skip_resp.data.get("code") == "item_reserved"

    item.refresh_from_db()
    assert item.status == QueueItemStatus.PENDING.value
    assert item.reserved_by_id == second_user.id

    client_c = _client_for(third_user, workspace)
    try:
        conflict_resp = client_c.get(f"{_detail_url(queue.id, item.id)}?reserve=true")
    finally:
        client_c.stop_workspace_injection()
    assert conflict_resp.status_code == status.HTTP_409_CONFLICT


def test_skip_allows_owner_of_active_reservation(
    organization, workspace, user, second_user
):
    queue, item = _make_queue_and_item(
        organization=organization,
        workspace=workspace,
        owner=user,
        annotators=(user, second_user),
        auto_assign=True,
    )

    client_b = _client_for(second_user, workspace)
    try:
        reserve_resp = client_b.get(f"{_detail_url(queue.id, item.id)}?reserve=true")
        assert reserve_resp.status_code == status.HTTP_200_OK
        skip_resp = client_b.post(_skip_url(queue.id, item.id), {}, format="json")
    finally:
        client_b.stop_workspace_injection()
    assert skip_resp.status_code == status.HTTP_200_OK

    item.refresh_from_db()
    assert item.status == QueueItemStatus.SKIPPED.value
    assert item.reserved_by_id is None


def test_skip_allows_item_with_expired_reservation_by_another_annotator(
    organization, workspace, user, second_user
):
    queue, item = _make_queue_and_item(
        organization=organization,
        workspace=workspace,
        owner=user,
        annotators=(user, second_user),
        auto_assign=True,
    )
    item.reserved_by = second_user
    item.reserved_at = timezone.now() - timedelta(hours=2)
    item.reservation_expires_at = timezone.now() - timedelta(minutes=5)
    item.save(
        update_fields=[
            "reserved_by",
            "reserved_at",
            "reservation_expires_at",
            "updated_at",
        ]
    )

    client_a = _client_for(user, workspace)
    try:
        skip_resp = client_a.post(_skip_url(queue.id, item.id), {}, format="json")
    finally:
        client_a.stop_workspace_injection()
    assert skip_resp.status_code == status.HTTP_200_OK

    item.refresh_from_db()
    assert item.status == QueueItemStatus.SKIPPED.value
    assert item.reserved_by_id is None


def test_skip_refuses_item_assigned_to_another_annotator(
    organization, workspace, user, second_user, third_user
):
    queue, item = _make_queue_and_item(
        organization=organization,
        workspace=workspace,
        owner=user,
        annotators=(user, second_user),
        reviewer=third_user,
        auto_assign=False,
    )
    QueueItemAssignment.objects.create(
        queue_item=item,
        annotator=second_user,
        assigned_by=user,
    )

    client_a = _client_for(user, workspace)
    try:
        skip_a = client_a.post(_skip_url(queue.id, item.id), {}, format="json")
    finally:
        client_a.stop_workspace_injection()
    assert skip_a.status_code == status.HTTP_403_FORBIDDEN

    client_rev = _client_for(third_user, workspace)
    try:
        skip_rev = client_rev.post(_skip_url(queue.id, item.id), {}, format="json")
    finally:
        client_rev.stop_workspace_injection()
    assert skip_rev.status_code == status.HTTP_403_FORBIDDEN

    item.refresh_from_db()
    assert item.status == QueueItemStatus.PENDING.value

    client_b = _client_for(second_user, workspace)
    try:
        skip_b = client_b.post(_skip_url(queue.id, item.id), {}, format="json")
    finally:
        client_b.stop_workspace_injection()
    assert skip_b.status_code == status.HTTP_200_OK
    item.refresh_from_db()
    assert item.status == QueueItemStatus.SKIPPED.value
