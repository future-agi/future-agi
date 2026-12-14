"""Real-user HTTP tests for queue item annotation history role and assignment scope.

Verifies ``GET /model-hub/annotation-queues/{queue_id}/items/{id}/annotations/``
enforces the same queue-membership, targeted-rework, assignment, and
non-reviewer visibility rules as ``annotate-detail``, and stays consistent with
the sibling ``discussion`` endpoint. All users, queues, and scores are
synthetic.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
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
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Dataset, Row
from model_hub.models.score import Score
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

PASSWORD = "testpassword123"
QUEUE_URL = "/model-hub/annotation-queues/"


def _annotations_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotations/"


def _annotate_detail_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/annotate-detail/"


def _discussion_url(queue_id, item_id):
    return f"{QUEUE_URL}{queue_id}/items/{item_id}/discussion/"


def _create_member(organization, workspace, *, name, org_role, org_level, ws_level):
    user = User.objects.create_user(
        email=f"ann-hist-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name=name,
        organization=organization,
        organization_role=org_role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": org_role, "level": org_level, "is_active": True},
    )
    ws_role = (
        OrganizationRoles.WORKSPACE_ADMIN
        if ws_level >= Level.WORKSPACE_ADMIN
        else OrganizationRoles.WORKSPACE_MEMBER
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "role": ws_role,
            "level": ws_level,
            "organization_membership": membership,
            "is_active": True,
        },
    )
    return user


def _signed_in_client(user, organization, workspace):
    """Sign in via /accounts/token/ with real JWT and org/workspace headers."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _get(client, path):
    try:
        return client.get(path)
    finally:
        clear_workspace_context()


def _add_queue_member(queue, user, role):
    AnnotationQueueAnnotator.objects.update_or_create(
        queue=queue,
        user=user,
        defaults={"role": role, "roles": [role], "deleted": False},
    )


def _create_score(organization, workspace, row, label, item, annotator, value, notes):
    return Score.no_workspace_objects.create(
        source_type=QueueItemSourceType.DATASET_ROW.value,
        dataset_row=row,
        label=label,
        annotator=annotator,
        value={"value": value},
        notes=notes,
        score_source="human",
        queue_item=item,
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def queue_history_env(monkeypatch):
    """Workspace with owner, manager, reviewer, two annotators, and an outsider."""
    clear_workspace_context()
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)

    org = Organization.objects.create(
        name=f"Ann History Org {uuid.uuid4().hex[:8]}",
        ws_enabled=True,
    )
    owner = User.objects.create_user(
        email=f"ann-owner-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Synthetic Owner",
        organization=org,
        organization_role=OrganizationRoles.OWNER,
    )
    owner_membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=owner,
        organization=org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Annotation History Workspace",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=owner,
        workspace=workspace,
        defaults={
            "role": OrganizationRoles.WORKSPACE_ADMIN,
            "level": Level.WORKSPACE_ADMIN,
            "organization_membership": owner_membership,
            "is_active": True,
        },
    )

    manager = _create_member(
        org,
        workspace,
        name="Queue Manager",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    reviewer = _create_member(
        org,
        workspace,
        name="Queue Reviewer",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    annotator_a = _create_member(
        org,
        workspace,
        name="Annotator A",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    annotator_b = _create_member(
        org,
        workspace,
        name="Annotator B",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    outsider = _create_member(
        org,
        workspace,
        name="Workspace Outsider",
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )

    dataset = Dataset.no_workspace_objects.create(
        name=f"ann-history-ds-{uuid.uuid4().hex[:8]}",
        organization=org,
        workspace=workspace,
        user=owner,
        column_order=[],
        column_config={},
    )
    row = Row.no_workspace_objects.create(
        dataset=dataset,
        order=0,
        metadata={"input": "synthetic item content"},
    )
    label = AnnotationsLabels.no_workspace_objects.create(
        name=f"Sentiment-{uuid.uuid4().hex[:8]}",
        type="categorical",
        organization=org,
        workspace=workspace,
        settings={
            "options": [{"label": "Positive"}, {"label": "Negative"}],
            "multi_choice": False,
            "rule_prompt": "",
            "auto_annotate": False,
            "strategy": None,
        },
    )

    def make_queue(*, auto_assign=False, annotations_required=1, requires_review=False):
        queue = AnnotationQueue.no_workspace_objects.create(
            name=f"History Queue {uuid.uuid4().hex[:8]}",
            organization=org,
            workspace=workspace,
            status=AnnotationQueueStatusChoices.ACTIVE.value,
            auto_assign=auto_assign,
            annotations_required=annotations_required,
            requires_review=requires_review,
            created_by=owner,
        )
        AnnotationQueueLabel.objects.create(
            queue=queue,
            label=label,
            required=True,
            order=0,
        )
        _add_queue_member(queue, manager, AnnotatorRole.MANAGER.value)
        _add_queue_member(queue, reviewer, AnnotatorRole.REVIEWER.value)
        _add_queue_member(queue, annotator_a, AnnotatorRole.ANNOTATOR.value)
        _add_queue_member(queue, annotator_b, AnnotatorRole.ANNOTATOR.value)
        return queue

    def make_item(queue, *, assignees=()):
        primary_assignee = assignees[0] if assignees else None
        item = QueueItem.no_workspace_objects.create(
            queue=queue,
            source_type=QueueItemSourceType.DATASET_ROW.value,
            dataset_row=row,
            organization=org,
            workspace=workspace,
            assigned_to=primary_assignee,
            order=0,
        )
        for assignee in assignees:
            QueueItemAssignment.objects.create(queue_item=item, user=assignee)
        return item

    env = SimpleNamespace(
        org=org,
        workspace=workspace,
        owner=owner,
        manager=manager,
        reviewer=reviewer,
        annotator_a=annotator_a,
        annotator_b=annotator_b,
        outsider=outsider,
        dataset=dataset,
        row=row,
        label=label,
        make_queue=make_queue,
        make_item=make_item,
    )
    yield env
    clear_workspace_context()


@pytest.mark.parametrize("auto_assign", [False, True], ids=["manual", "auto_assign"])
def test_unassigned_annotator_forbidden_on_assigned_item_history(
    queue_history_env, auto_assign
):
    """Unassigned annotator receives 403 on annotations, annotate-detail, discussion."""
    env = queue_history_env
    queue = env.make_queue(auto_assign=auto_assign)
    item = env.make_item(queue, assignees=[env.annotator_a])
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_a,
        "Positive",
        "annotator-a-private-note",
    )

    client_b = _signed_in_client(env.annotator_b, env.org, env.workspace)
    detail_resp = _get(client_b, _annotate_detail_url(queue.id, item.id))
    history_resp = _get(client_b, _annotations_url(queue.id, item.id))
    discussion_resp = _get(client_b, _discussion_url(queue.id, item.id))

    assert detail_resp.status_code == status.HTTP_403_FORBIDDEN
    assert history_resp.status_code == status.HTTP_403_FORBIDDEN
    assert discussion_resp.status_code == status.HTTP_403_FORBIDDEN
    assert "assigned to another annotator" in str(history_resp.data).lower()
    assert "annotator-a-private-note" not in str(history_resp.data)


def test_unassigned_annotator_forbidden_on_unassigned_item_in_manual_queue(
    queue_history_env,
):
    """Manual queue blocks annotators from viewing history of unassigned items."""
    env = queue_history_env
    queue = env.make_queue(auto_assign=False)
    item = env.make_item(queue, assignees=[])
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.manager,
        "Negative",
        "manager-baseline-note",
    )

    client_b = _signed_in_client(env.annotator_b, env.org, env.workspace)
    detail_resp = _get(client_b, _annotate_detail_url(queue.id, item.id))
    history_resp = _get(client_b, _annotations_url(queue.id, item.id))

    assert detail_resp.status_code == status.HTTP_403_FORBIDDEN
    assert history_resp.status_code == status.HTTP_403_FORBIDDEN
    assert "must be assigned" in str(history_resp.data).lower()
    assert "manager-baseline-note" not in str(history_resp.data)


def test_assigned_annotator_sees_only_own_annotations_not_colleague_scores(
    queue_history_env,
):
    """Assigned annotator sees only their own scores on multi-annotator items."""
    env = queue_history_env
    queue = env.make_queue(auto_assign=False, annotations_required=2)
    item = env.make_item(queue, assignees=[env.annotator_a, env.annotator_b])
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_a,
        "Positive",
        "colleague-a-score",
    )
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_b,
        "Negative",
        "self-b-score",
    )

    client_b = _signed_in_client(env.annotator_b, env.org, env.workspace)
    resp_b = _get(client_b, _annotations_url(queue.id, item.id))
    assert resp_b.status_code == status.HTTP_200_OK, resp_b.data
    rows_b = resp_b.data["result"]
    assert len(rows_b) == 1
    assert rows_b[0]["notes"] == "self-b-score"
    assert rows_b[0]["annotator_email"] == env.annotator_b.email

    client_a = _signed_in_client(env.annotator_a, env.org, env.workspace)
    resp_a = _get(client_a, _annotations_url(queue.id, item.id))
    assert resp_a.status_code == status.HTTP_200_OK, resp_a.data
    rows_a = resp_a.data["result"]
    assert len(rows_a) == 1
    assert rows_a[0]["notes"] == "colleague-a-score"
    assert rows_a[0]["annotator_email"] == env.annotator_a.email


@pytest.mark.parametrize("actor_attr", ["manager", "reviewer", "owner"])
def test_manager_reviewer_and_owner_see_all_annotators_history(
    queue_history_env, actor_attr
):
    """Managers, reviewers, and org owners see every annotator's score history."""
    env = queue_history_env
    queue = env.make_queue(auto_assign=False, annotations_required=2)
    item = env.make_item(queue, assignees=[env.annotator_a, env.annotator_b])
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_a,
        "Positive",
        "colleague-a-score",
    )
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_b,
        "Negative",
        "colleague-b-score",
    )

    actor = getattr(env, actor_attr)
    client = _signed_in_client(actor, env.org, env.workspace)
    resp = _get(client, _annotations_url(queue.id, item.id))

    assert resp.status_code == status.HTTP_200_OK, resp.data
    notes = {entry["notes"] for entry in resp.data["result"]}
    assert notes == {"colleague-a-score", "colleague-b-score"}


@pytest.mark.parametrize("auto_assign", [False, True], ids=["manual", "auto_assign"])
def test_non_member_forbidden_even_on_unassigned_auto_assign_item(
    queue_history_env, auto_assign
):
    """Workspace member outside the queue cannot read item annotation history."""
    env = queue_history_env
    queue = env.make_queue(auto_assign=auto_assign)
    item = env.make_item(queue, assignees=[])
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_a,
        "Positive",
        "internal-queue-score",
    )

    outsider_client = _signed_in_client(env.outsider, env.org, env.workspace)
    resp = _get(outsider_client, _annotations_url(queue.id, item.id))

    assert resp.status_code == status.HTTP_403_FORBIDDEN
    assert "only queue members" in str(resp.data).lower()
    assert "internal-queue-score" not in str(resp.data)


def test_targeted_rework_denies_other_co_assigned_annotator_on_history(
    queue_history_env,
):
    """Targeted rework for annotator A blocks co-assigned annotator B with 403."""
    env = queue_history_env
    queue = env.make_queue(
        auto_assign=False,
        annotations_required=2,
        requires_review=True,
    )
    item = env.make_item(queue, assignees=[env.annotator_a, env.annotator_b])
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_a,
        "Positive",
        "rework-a-score",
    )
    _create_score(
        env.org,
        env.workspace,
        env.row,
        env.label,
        item,
        env.annotator_b,
        "Negative",
        "rework-b-score",
    )
    QueueItemReviewThread.no_workspace_objects.create(
        queue_item=item,
        created_by=env.reviewer,
        label=env.label,
        target_annotator=env.annotator_a,
        action=QueueItemReviewThread.ACTION_REQUEST_CHANGES,
        scope=QueueItemReviewThread.SCOPE_SCORE,
        status=QueueItemReviewThread.STATUS_OPEN,
        blocking=True,
        organization=env.org,
        workspace=env.workspace,
    )

    client_b = _signed_in_client(env.annotator_b, env.org, env.workspace)
    resp_b = _get(client_b, _annotations_url(queue.id, item.id))
    assert resp_b.status_code == status.HTTP_403_FORBIDDEN
    assert "sent back to a different annotator" in str(resp_b.data).lower()

    client_a = _signed_in_client(env.annotator_a, env.org, env.workspace)
    resp_a = _get(client_a, _annotations_url(queue.id, item.id))
    assert resp_a.status_code == status.HTTP_200_OK, resp_a.data
    assert [entry["notes"] for entry in resp_a.data["result"]] == ["rework-a-score"]

    reviewer_client = _signed_in_client(env.reviewer, env.org, env.workspace)
    resp_rev = _get(reviewer_client, _annotations_url(queue.id, item.id))
    assert resp_rev.status_code == status.HTTP_200_OK, resp_rev.data
    assert {entry["notes"] for entry in resp_rev.data["result"]} == {
        "rework-a-score",
        "rework-b-score",
    }


def test_deleted_queue_returns_not_found_on_annotations_history(queue_history_env):
    """Soft-deleted parent queue returns 404 even for queue managers."""
    env = queue_history_env
    queue = env.make_queue(auto_assign=False)
    item = env.make_item(queue, assignees=[env.annotator_a])
    AnnotationQueue.no_workspace_objects.filter(pk=queue.pk).update(deleted=True)

    manager_client = _signed_in_client(env.manager, env.org, env.workspace)
    resp = _get(manager_client, _annotations_url(queue.id, item.id))
    assert resp.status_code == status.HTTP_404_NOT_FOUND
