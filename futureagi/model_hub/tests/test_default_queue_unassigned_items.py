"""Who may annotate the unassigned items of a default queue.

Default queue items are created unassigned, and people who join an existing
default queue get the annotator role only. They must still be able to work
through its items from the queue page. Workspace users without a queue role,
items assigned to somebody else and queues that are not default keep the manual
assignment rules.

Real Postgres test DB, real DRF client, EE gates bypassed. Synthetic data only.
"""

import importlib.util
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.annotation_queues import (
    AnnotationQueue,
    AnnotationQueueAnnotator,
    AnnotationQueueLabel,
    QueueItem,
    QueueItemAssignment,
)
from model_hub.models.choices import (
    AnnotationQueueStatusChoices,
    AnnotatorRole,
    QueueItemSourceType,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from model_hub.tests.annotation_queue_auth import create_workspace_member
from model_hub.views.annotation_queues import _manual_assignment_denial_reason

pytestmark = pytest.mark.django_db

QUEUE_URL = "/model-hub/annotation-queues/"
MUST_BE_ASSIGNED = "This item must be assigned before it can be annotated."
ASSIGNED_TO_ANOTHER = "This item is assigned to another annotator."


@pytest.fixture(autouse=True)
def allow_queue_entitlements():
    """Bypass EE feature + quota gates so tests focus on queue behavior."""
    with ExitStack() as stack:
        stack.enter_context(patch("tfc.ee_gating.check_ee_can_create"))
        stack.enter_context(patch("tfc.ee_gating.check_ee_feature"))
        try:
            entitlements_available = (
                importlib.util.find_spec("ee.usage.services.entitlements") is not None
            )
        except (ModuleNotFoundError, ValueError):
            # ValueError: OSS stub in root conftest has __spec__=None.
            entitlements_available = False
        if entitlements_available:
            for method in ("check_feature", "can_create"):
                stack.enter_context(
                    patch(
                        f"ee.usage.services.entitlements.Entitlements.{method}",
                        return_value=SimpleNamespace(allowed=True, reason=None),
                    )
                )
        yield


@pytest.fixture
def client_for(workspace):
    """Build authenticated clients for extra users; stopped at teardown."""
    clients = []

    def _make(member):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=member)
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.stop_workspace_injection()


def _create_queue(organization, workspace, creator, *, is_default):
    """A dataset queue with one label and two unassigned items."""
    suffix = uuid.uuid4().hex[:8]
    label = AnnotationsLabels.objects.create(
        name=f"Unassigned Label {suffix}",
        type="categorical",
        organization=organization,
        workspace=workspace,
        settings={
            "options": [{"label": "Positive"}, {"label": "Negative"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )
    dataset = Dataset.objects.create(
        name=f"Unassigned DS {suffix}",
        organization=organization,
        workspace=workspace,
    )
    queue = AnnotationQueue.objects.create(
        name=f"Unassigned Queue {suffix}",
        dataset=dataset,
        is_default=is_default,
        status=AnnotationQueueStatusChoices.ACTIVE.value,
        organization=organization,
        workspace=workspace,
        created_by=creator,
    )
    AnnotationQueueLabel.objects.create(
        queue=queue, label=label, order=0, required=False
    )
    older, newer = (
        QueueItem.objects.create(
            queue=queue,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=Row.objects.create(
                dataset=dataset, order=order, metadata={"input": "hello"}
            ),
            organization=organization,
            workspace=workspace,
        )
        for order in (1, 2)
    )
    return SimpleNamespace(
        queue=queue,
        dataset=dataset,
        label=label,
        older=older,
        newer=newer,
        items_url=f"{QUEUE_URL}{queue.pk}/items/",
    )


def _join_default_queue(client, setup, member):
    """Join the way the source page does; it grants the annotator role only."""
    resp = client.post(
        f"{QUEUE_URL}get-or-create-default/",
        {"dataset_id": str(setup.dataset.pk)},
        format="json",
    )
    assert resp.status_code == status.HTTP_200_OK, resp.data
    assert resp.data["result"]["action"] == "fetched"
    assert resp.data["result"]["queue"]["id"] == str(setup.queue.pk)
    membership = AnnotationQueueAnnotator.objects.get(
        queue=setup.queue, user=member, deleted=False
    )
    assert membership.normalized_roles == [AnnotatorRole.ANNOTATOR.value]


def _next_item_id(client, setup, **params):
    resp = client.get(f"{setup.items_url}next-item/", params)
    assert resp.status_code == status.HTTP_200_OK, resp.data
    item = resp.data["result"]["item"]
    return item["id"] if item else None


def _detail(client, setup, item):
    return client.get(f"{setup.items_url}{item.pk}/annotate-detail/")


def _submit(client, setup, item):
    return client.post(
        f"{setup.items_url}{item.pk}/annotations/submit/",
        {"annotations": [{"label_id": str(setup.label.pk), "value": "Positive"}]},
        format="json",
    )


def _assign(item, assignee):
    QueueItemAssignment.objects.create(queue_item=item, user=assignee)
    item.assigned_to = assignee
    item.save(update_fields=["assigned_to"])


def test_member_who_joined_can_work_through_unassigned_default_items(
    user, organization, workspace, client_for
):
    setup = _create_queue(organization, workspace, user, is_default=True)
    member = create_workspace_member(organization, workspace, email_prefix="dq-joined")
    client = client_for(member)
    _join_default_queue(client, setup, member)

    # Work order is newest first, in both directions.
    assert _next_item_id(client, setup) == str(setup.newer.pk)
    assert _next_item_id(client, setup, exclude=str(setup.newer.pk)) == str(
        setup.older.pk
    )
    assert _next_item_id(client, setup, before=str(setup.older.pk)) == str(
        setup.newer.pk
    )

    detail = _detail(client, setup, setup.newer)
    assert detail.status_code == status.HTTP_200_OK, detail.data
    result = detail.data["result"]
    assert result["next_item_id"] == str(setup.older.pk)
    assert result["prev_item_id"] is None
    assert result["progress"]["total"] == 2
    assert result["progress"]["current_position"] == 1
    assert result["progress"]["user_progress"]["total"] == 0

    resp = _submit(client, setup, setup.newer)
    assert resp.status_code == status.HTTP_200_OK, resp.data
    score = Score.objects.get(queue_item=setup.newer, deleted=False)
    assert score.annotator_id == member.pk


def test_workspace_member_without_queue_role_gets_no_default_items(
    user, organization, workspace, client_for
):
    setup = _create_queue(organization, workspace, user, is_default=True)
    outsider = create_workspace_member(
        organization, workspace, email_prefix="dq-outsider"
    )
    client = client_for(outsider)

    assert _next_item_id(client, setup) is None
    assert _next_item_id(client, setup, before=str(setup.older.pk)) is None

    detail = _detail(client, setup, setup.newer)
    assert detail.status_code == status.HTTP_403_FORBIDDEN, detail.data
    assert MUST_BE_ASSIGNED in str(detail.data)

    resp = _submit(client, setup, setup.newer)
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert not Score.objects.filter(queue_item=setup.newer).exists()


def test_former_workspace_member_loses_unassigned_default_items(
    user, organization, workspace
):
    setup = _create_queue(organization, workspace, user, is_default=True)
    member = create_workspace_member(organization, workspace, email_prefix="dq-former")
    AnnotationQueueAnnotator.objects.create(
        queue=setup.queue,
        user=member,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )
    assert _manual_assignment_denial_reason(setup.queue, setup.newer, member) is None

    # Leaving the workspace keeps the queue row, which must not be enough.
    WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=workspace
    ).update(is_active=False)
    member = User.objects.get(pk=member.pk)

    assert (
        _manual_assignment_denial_reason(setup.queue, setup.newer, member)
        == MUST_BE_ASSIGNED
    )


def test_default_item_assigned_to_somebody_else_stays_closed(
    user, organization, workspace, client_for
):
    setup = _create_queue(organization, workspace, user, is_default=True)
    member = create_workspace_member(organization, workspace, email_prefix="dq-other")
    client = client_for(member)
    _join_default_queue(client, setup, member)
    _assign(setup.newer, user)

    # One assignment in the queue does not close the items nobody holds.
    assert _next_item_id(client, setup) == str(setup.older.pk)
    assert _next_item_id(client, setup, before=str(setup.older.pk)) is None

    detail = _detail(client, setup, setup.older)
    assert detail.status_code == status.HTTP_200_OK, detail.data
    assert detail.data["result"]["next_item_id"] is None
    assert detail.data["result"]["prev_item_id"] is None

    detail = _detail(client, setup, setup.newer)
    assert detail.status_code == status.HTTP_403_FORBIDDEN, detail.data
    assert ASSIGNED_TO_ANOTHER in str(detail.data)
    resp = _submit(client, setup, setup.newer)
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
    assert ASSIGNED_TO_ANOTHER in str(resp.data)


def test_manual_queue_that_is_not_default_still_needs_an_assignment(
    user, organization, workspace, client_for
):
    setup = _create_queue(organization, workspace, user, is_default=False)
    member = create_workspace_member(organization, workspace, email_prefix="mq-member")
    AnnotationQueueAnnotator.objects.create(
        queue=setup.queue,
        user=member,
        role=AnnotatorRole.ANNOTATOR.value,
        roles=[AnnotatorRole.ANNOTATOR.value],
    )
    client = client_for(member)

    assert _next_item_id(client, setup) is None
    assert _next_item_id(client, setup, before=str(setup.older.pk)) is None
    for resp in (
        _detail(client, setup, setup.older),
        _submit(client, setup, setup.older),
    ):
        assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.data
        assert MUST_BE_ASSIGNED in str(resp.data)

    _assign(setup.older, member)
    assert _next_item_id(client, setup) == str(setup.older.pk)
    detail = _detail(client, setup, setup.older)
    assert detail.status_code == status.HTTP_200_OK, detail.data
    assert detail.data["result"]["progress"]["total"] == 1
    assert detail.data["result"]["prev_item_id"] is None
