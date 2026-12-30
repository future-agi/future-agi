"""The public complete route needs current access to the item, not only a score."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from accounts.models.user import User
from accounts.models.workspace import Workspace
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemAssignment,
    QueueItemReviewThread,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
    QueueItemStatus,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tfc.constants.roles import OrganizationRoles
from tracer.tests.test_observe_api_gaps import (
    _api_key_client,
    _make_tenant,
    _mint_api_key,
)
from tracer.views import public_annotation_queues as public_queues

pytestmark = pytest.mark.django_db

ITEM_STATE = (
    "status",
    "review_status",
    "reserved_by_id",
    "reserved_at",
    "reservation_expires_at",
)


@pytest.fixture
def scored():
    """An open item in an active queue, scored by the key's person.

    That person is an organization Member and a queue annotator, so nothing
    but the queue row gives them a role on the queue.
    """
    org, ws, user, project = _make_tenant("qdone", role=OrganizationRoles.MEMBER)
    other_user = User.objects.create_user(
        email=f"qdone-other-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=org,
    )
    # No created_by: saving a queue with one makes its creator a manager.
    queue = AnnotationQueue.no_workspace_objects.create(
        name="qdone-queue",
        organization=org,
        workspace=ws,
        project=project,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
    )
    AnnotationQueueAnnotator.objects.create(
        queue=queue,
        user=user,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        organization=org,
        workspace=ws,
        project=project,
        name="quality",
        type="numeric",
        settings={"min": 0, "max": 1, "step_size": 0.1, "display_type": "slider"},
    )
    AnnotationQueueLabel.objects.create(queue=queue, label=label, required=True)
    item = QueueItem.no_workspace_objects.create(
        queue=queue,
        source_type=QueueItemSourceType.TRACE.value,
        trace_id=uuid.uuid4(),
        status=QueueItemStatus.IN_PROGRESS.value,
        organization=org,
        workspace=ws,
        project=project,
    )
    Score.no_workspace_objects.create(
        source_type=QueueItemSourceType.TRACE.value,
        trace_id=item.trace_id,
        label=label,
        value={"value": 0.7},
        annotator=user,
        queue_item=item,
        organization=org,
        workspace=ws,
        tracer_project_id=project.id,
    )
    return SimpleNamespace(
        client=_api_key_client(*_mint_api_key(org, user, scope="full", workspace=ws)),
        org=org,
        user=user,
        other_user=other_user,
        queue=queue,
        item=item,
        url=(
            f"/tracer/public/v1/projects/{project.id}"
            f"/annotation-queues/{queue.id}/items/{item.id}/complete/"
        ),
    )


def _set_queue(s, **fields):
    AnnotationQueue.no_workspace_objects.filter(pk=s.queue.pk).update(**fields)


def _set_item(s, **fields):
    QueueItem.no_workspace_objects.filter(pk=s.item.pk).update(**fields)


def _assign(s, user):
    QueueItemAssignment.objects.create(queue_item=s.item, user=user)


def _reserve(s, holder, expires_in=timedelta(minutes=30)):
    now = timezone.now()
    _set_item(
        s,
        reserved_by=holder,
        reserved_at=now,
        reservation_expires_at=None if expires_in is None else now + expires_in,
    )


def _state(s):
    return (
        QueueItem.no_workspace_objects.values(*ITEM_STATE).get(pk=s.item.pk),
        AnnotationQueue.no_workspace_objects.values("status").get(pk=s.queue.pk),
    )


def _complete(s):
    return s.client.post(s.url, {}, format="json")


def _assert_denied(s, expected_status, message):
    before = _state(s)
    resp = _complete(s)
    assert resp.status_code == expected_status, resp.content
    assert message in resp.content.decode()
    assert _state(s) == before
    return resp


def _assert_completed(s):
    resp = _complete(s)
    assert resp.status_code == status.HTTP_200_OK, resp.content
    assert resp.json() == {
        "id": str(s.item.id),
        "status": QueueItemStatus.COMPLETED.value,
        "review_status": None,
    }
    item_state, _queue_state = _state(s)
    assert item_state == {
        "status": QueueItemStatus.COMPLETED.value,
        "review_status": None,
        "reserved_by_id": None,
        "reserved_at": None,
        "reservation_expires_at": None,
    }


def test_annotator_completes_an_unassigned_item_under_a_row_lock(scored):
    _reserve(scored, scored.user)

    with CaptureQueriesContext(connection) as queries:
        _assert_completed(scored)

    table = f'"{QueueItem._meta.db_table}"'
    assert any(
        "FOR UPDATE" in query["sql"] and table in query["sql"]
        for query in queries.captured_queries
    )
    # It was the queue's only item, so the queue closes with it.
    _item_state, queue_state = _state(scored)
    assert queue_state["status"] == AnnotationQueueStatusChoices.COMPLETED.value


def test_removed_queue_member_is_denied(scored):
    AnnotationQueueAnnotator.objects.filter(queue=scored.queue).update(
        deleted=True, deleted_at=timezone.now()
    )

    _assert_denied(
        scored, status.HTTP_403_FORBIDDEN, "Only queue annotators or managers"
    )


def test_member_outside_the_queue_workspace_is_denied(scored):
    """The key's workspace is not enough when the queue is in another one."""
    other_workspace = Workspace.no_workspace_objects.create(
        name="qdone-other-ws", organization=scored.org, is_default=False
    )
    _set_queue(scored, workspace=other_workspace)

    _assert_denied(
        scored, status.HTTP_403_FORBIDDEN, "Only queue annotators or managers"
    )


@pytest.mark.parametrize(
    ("queue_status", "item_status"),
    [
        (AnnotationQueueStatusChoices.DRAFT, QueueItemStatus.IN_PROGRESS),
        (AnnotationQueueStatusChoices.PAUSED, QueueItemStatus.IN_PROGRESS),
        (AnnotationQueueStatusChoices.PAUSED, QueueItemStatus.COMPLETED),
        (AnnotationQueueStatusChoices.COMPLETED, QueueItemStatus.IN_PROGRESS),
    ],
)
def test_item_of_an_inactive_queue_is_denied(scored, queue_status, item_status):
    _set_queue(scored, status=queue_status.value)
    _set_item(scored, status=item_status.value)
    _reserve(scored, scored.user)

    _assert_denied(scored, status.HTTP_400_BAD_REQUEST, "when the queue is active")


def test_completed_item_of_a_completed_queue_can_be_completed_again(scored):
    _set_queue(scored, status=AnnotationQueueStatusChoices.COMPLETED.value)
    _set_item(scored, status=QueueItemStatus.COMPLETED.value)

    _assert_completed(scored)


@pytest.mark.parametrize("auto_assign", [False, True])
@pytest.mark.parametrize("legacy_assignment", [False, True])
def test_item_assigned_to_another_annotator_is_denied(
    scored, auto_assign, legacy_assignment
):
    _set_queue(scored, auto_assign=auto_assign)
    if legacy_assignment:
        _set_item(scored, assigned_to=scored.other_user)
    else:
        _assign(scored, scored.other_user)
    _reserve(scored, scored.other_user)

    _assert_denied(scored, status.HTTP_403_FORBIDDEN, "assigned to another annotator")


def test_assigned_annotator_completes(scored):
    _assign(scored, scored.other_user)
    _assign(scored, scored.user)

    _assert_completed(scored)


def test_queue_manager_completes_an_item_assigned_to_someone_else(scored):
    AnnotationQueueAnnotator.objects.filter(queue=scored.queue).update(
        role=AnnotatorRole.MANAGER.value, roles=[AnnotatorRole.MANAGER.value]
    )
    _assign(scored, scored.other_user)

    _assert_completed(scored)


@pytest.mark.parametrize("target", ["caller", "everyone", "other"])
def test_rework_on_an_item_assigned_to_another_annotator(scored, target):
    """Only rework addressed to the caller lets them complete the item."""
    _set_queue(scored, requires_review=True)
    _set_item(scored, review_status="rejected")
    _assign(scored, scored.other_user)
    thread = QueueItemReviewThread.no_workspace_objects.create(
        queue_item=scored.item,
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        scope=QueueItemReviewThread.SCOPE_ITEM,
        target_annotator={
            "caller": scored.user,
            "everyone": None,
            "other": scored.other_user,
        }[target],
        blocking=True,
        status=QueueItemReviewThread.STATUS_OPEN,
        organization=scored.org,
        workspace=scored.queue.workspace,
    )

    if target == "caller":
        resp = _complete(scored)
        assert resp.status_code == status.HTTP_200_OK, resp.content
        assert resp.json()["review_status"] == "pending_review"
        expected = QueueItemReviewThread.STATUS_ADDRESSED
    else:
        _assert_denied(scored, status.HTTP_403_FORBIDDEN, "annotator")
        expected = QueueItemReviewThread.STATUS_OPEN

    stored = QueueItemReviewThread.no_workspace_objects.get(pk=thread.pk)
    assert stored.status == expected


@pytest.mark.parametrize("expires_in", [timedelta(minutes=30), None])
def test_item_reserved_by_another_user_is_denied(scored, expires_in):
    _assign(scored, scored.user)
    _reserve(scored, scored.other_user, expires_in)

    resp = _assert_denied(scored, status.HTTP_409_CONFLICT, "reserved by another")

    assert resp.json()["code"] == "item_reserved"


def test_reservation_taken_after_the_item_was_read_is_kept(scored, monkeypatch):
    complete_item_state = public_queues._fallback_complete_item_state

    def reserve_then_complete(item_viewset, request, item):
        assert item.reserved_by_id is None
        _reserve(scored, scored.other_user)
        return complete_item_state(item_viewset, request, item)

    monkeypatch.setattr(
        public_queues, "_fallback_complete_item_state", reserve_then_complete
    )

    resp = _complete(scored)

    assert resp.status_code == status.HTTP_409_CONFLICT, resp.content
    item_state, _queue_state = _state(scored)
    assert item_state["status"] == QueueItemStatus.IN_PROGRESS.value
    assert item_state["reserved_by_id"] == scored.other_user.pk


def test_expired_reservation_does_not_block(scored):
    _reserve(scored, scored.other_user, timedelta(minutes=-1))

    _assert_completed(scored)


def test_caller_without_a_score_is_still_refused(scored):
    Score.no_workspace_objects.filter(queue_item=scored.item).update(
        annotator=scored.other_user
    )
    _assign(scored, scored.user)

    _assert_denied(scored, status.HTTP_400_BAD_REQUEST, "must submit annotations")
