"""Observe comment threads with @mentions on spans, traces and sessions.

Mention emails go through the annotation-queue discussion transport
(``model_hub.views.annotation_queues``: after-commit + ``email_helper`` with
the ``annotation_discussion_notification.html`` template); these tests patch
the same seams the queue discussion mention tests patch.
"""

import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.models import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.observe_comment import ObserveComment
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

LIST_URL = "/tracer/observe-comments/"
COUNTS_URL = "/tracer/observe-comments/counts/"
TARGET_TYPES = ["span", "trace", "session"]


def detail_url(comment_id):
    return f"/tracer/observe-comments/{comment_id}/"


def _result(response):
    body = response.json()
    assert body["status"] is True
    return body["result"]


def _member(organization, email, name, workspace=None):
    """An active org member; with ``workspace``, also an active member there."""
    user = User.objects.create_user(
        email=email,
        password="testpassword123",
        name=name,
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=workspace,
            defaults={"role": OrganizationRoles.WORKSPACE_MEMBER, "is_active": True},
        )
    return user


@contextmanager
def capture_mention_email():
    """Run after-commit callbacks inline and capture the queue mention email."""
    with (
        patch("model_hub.views.annotation_queues.transaction.on_commit") as on_commit,
        patch("model_hub.views.annotation_queues.email_helper") as email_helper,
    ):
        on_commit.side_effect = lambda callback: callback()
        yield email_helper


@pytest.fixture(autouse=True)
def target_exists(monkeypatch):
    """These tests use made-up target ids; the existence check has its own
    tests (``test_observe_comments_target_exists``) against seeded data."""
    monkeypatch.setattr(
        "tracer.views.observe_comment._target_exists", lambda *args: True
    )


@pytest.fixture
def comment_project(organization, workspace):
    return Project.objects.create(
        name="Comment Project",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )


@pytest.fixture
def teammate(organization, workspace):
    return _member(
        organization,
        f"teammate-{uuid.uuid4().hex[:8]}@futureagi.com",
        "Team Mate",
        workspace=workspace,
    )


@pytest.fixture
def other_org_setup(db):
    other_org = Organization.objects.create(name="Other Organization")
    other_user = User.objects.create_user(
        email=f"other-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Other User",
        organization=other_org,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.get_or_create(
        user=other_user,
        organization=other_org,
        defaults={
            "role": OrganizationRoles.OWNER,
            "level": Level.OWNER,
            "is_active": True,
        },
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name="Other Workspace",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=other_user,
    )
    other_project = Project.no_workspace_objects.create(
        name="Other Project",
        organization=other_org,
        workspace=other_workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    return other_org, other_user, other_workspace, other_project


def _create(
    client, project, target_type="trace", target_id="t-1", body="Hello", mentions=None
):
    return client.post(
        LIST_URL,
        {
            "project_id": str(project.id),
            "target_type": target_type,
            "target_id": target_id,
            "body": body,
            "mentioned_user_ids": [str(u.id) for u in (mentions or [])],
        },
        format="json",
    )


def _list(client, project, target_type="trace", target_id="t-1"):
    return client.get(
        LIST_URL,
        {
            "project_id": str(project.id),
            "target_type": target_type,
            "target_id": target_id,
        },
    )


@pytest.mark.parametrize("target_type", TARGET_TYPES)
def test_create_list_delete_for_each_target_type(
    auth_client, user, comment_project, target_type
):
    target_id = f"{target_type}-abc"
    first = _create(
        auth_client, comment_project, target_type, target_id, body="First **note**"
    )
    second = _create(
        auth_client, comment_project, target_type, target_id, body="Second"
    )
    _create(
        auth_client, comment_project, target_type, "unrelated-target", body="Elsewhere"
    )

    assert first.status_code == status.HTTP_201_CREATED
    created = _result(first)
    assert created["target_type"] == target_type
    assert created["target_id"] == target_id
    assert created["body"] == "First **note**"
    assert created["author"] == {
        "id": str(user.id),
        "name": user.name,
        "email": user.email,
    }
    assert created["mentioned_users"] == []
    assert created["can_delete"] is True
    assert created["created_at"]

    listing = _list(auth_client, comment_project, target_type, target_id)
    assert listing.status_code == status.HTTP_200_OK
    result = _result(listing)
    assert result["count"] == 2
    assert [c["id"] for c in result["comments"]] == [
        created["id"],
        _result(second)["id"],
    ]

    deleted = auth_client.delete(detail_url(created["id"]))
    assert deleted.status_code == status.HTTP_200_OK
    assert _result(deleted) == {"id": created["id"], "deleted": True}

    row = ObserveComment._base_manager.get(id=created["id"])
    assert row.deleted is True
    assert row.deleted_at is not None

    after = _result(_list(auth_client, comment_project, target_type, target_id))
    assert after["count"] == 1
    assert [c["id"] for c in after["comments"]] == [_result(second)["id"]]


def test_list_is_scoped_to_target_type(auth_client, comment_project):
    _create(auth_client, comment_project, "trace", "same-id")
    assert _result(_list(auth_client, comment_project, "span", "same-id"))["count"] == 0
    assert (
        _result(_list(auth_client, comment_project, "trace", "same-id"))["count"] == 1
    )


def test_counts_endpoint_excludes_deleted(auth_client, comment_project):
    _create(auth_client, comment_project, "span", "s-1")
    _create(auth_client, comment_project, "span", "s-1")
    doomed = _result(_create(auth_client, comment_project, "span", "s-2"))
    _create(auth_client, comment_project, "trace", "s-1")
    assert (
        auth_client.delete(detail_url(doomed["id"])).status_code == status.HTTP_200_OK
    )

    response = auth_client.get(
        COUNTS_URL,
        {
            "project_id": str(comment_project.id),
            "target_type": "span",
            "target_ids": "s-1,s-2,s-3",
        },
    )

    assert response.status_code == status.HTTP_200_OK
    assert _result(response) == {"counts": {"s-1": 2, "s-2": 0, "s-3": 0}}


def test_cross_org_project_is_not_found(auth_client, other_org_setup):
    *_, other_project = other_org_setup

    assert _create(auth_client, other_project).status_code == status.HTTP_404_NOT_FOUND
    assert _list(auth_client, other_project).status_code == status.HTTP_404_NOT_FOUND
    counts = auth_client.get(
        COUNTS_URL,
        {
            "project_id": str(other_project.id),
            "target_type": "trace",
            "target_ids": "t-1",
        },
    )
    assert counts.status_code == status.HTTP_404_NOT_FOUND
    assert not ObserveComment._base_manager.filter(project=other_project).exists()


def test_unknown_project_is_not_found(auth_client):
    response = auth_client.post(
        LIST_URL,
        {
            "project_id": str(uuid.uuid4()),
            "target_type": "trace",
            "target_id": "t",
            "body": "x",
        },
        format="json",
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_cross_org_comment_delete_is_not_found(auth_client, other_org_setup):
    other_org, other_user, other_workspace, other_project = other_org_setup
    foreign = ObserveComment.no_workspace_objects.create(
        organization=other_org,
        workspace=other_workspace,
        project=other_project,
        target_type="trace",
        target_id="t-1",
        author=other_user,
        body="Not yours",
    )

    response = auth_client.delete(detail_url(foreign.id))

    assert response.status_code == status.HTTP_404_NOT_FOUND
    foreign.refresh_from_db()
    assert foreign.deleted is False


def test_unknown_comment_delete_is_not_found(auth_client):
    response = auth_client.delete(detail_url(uuid.uuid4()))
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_non_author_delete_is_forbidden(
    auth_client, organization, workspace, comment_project, teammate
):
    theirs = ObserveComment.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=comment_project,
        target_type="span",
        target_id="s-1",
        author=teammate,
        body="Teammate comment",
    )

    listing = _result(_list(auth_client, comment_project, "span", "s-1"))
    assert listing["comments"][0]["can_delete"] is False

    response = auth_client.delete(detail_url(theirs.id))

    assert response.status_code == status.HTTP_403_FORBIDDEN
    theirs.refresh_from_db()
    assert theirs.deleted is False


def test_deleted_comment_cannot_be_deleted_again(auth_client, comment_project):
    created = _result(_create(auth_client, comment_project))
    assert (
        auth_client.delete(detail_url(created["id"])).status_code == status.HTTP_200_OK
    )
    assert (
        auth_client.delete(detail_url(created["id"])).status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.parametrize("body", ["", "   ", "\n\t "])
def test_blank_body_is_rejected(auth_client, comment_project, body):
    response = _create(auth_client, comment_project, body=body)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_body_over_limit_is_rejected(auth_client, comment_project):
    response = _create(auth_client, comment_project, body="x" * 10001)
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_invalid_target_type_is_rejected(auth_client, comment_project):
    response = _create(auth_client, comment_project, target_type="dataset")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    listing = _list(auth_client, comment_project, target_type="dataset")
    assert listing.status_code == status.HTTP_400_BAD_REQUEST


def test_mention_of_org_member_emails_through_queue_mention_path(
    auth_client, user, comment_project, teammate
):
    with capture_mention_email() as email_helper:
        response = _create(
            auth_client,
            comment_project,
            "trace",
            "trace-42",
            body="Can you look at this?",
            mentions=[teammate],
        )

    assert response.status_code == status.HTTP_201_CREATED
    created = _result(response)
    assert created["mentioned_users"] == [
        {"id": str(teammate.id), "name": teammate.name, "email": teammate.email}
    ]
    comment = ObserveComment.no_workspace_objects.get(id=created["id"])
    assert list(comment.mentioned_users.values_list("id", flat=True)) == [teammate.id]

    email_helper.assert_called_once()
    subject, template, context, recipients = email_helper.call_args.args
    assert template == "annotation_discussion_notification.html"
    assert recipients == [teammate.email]
    assert user.name in subject
    assert comment_project.name in subject
    assert context["comment"] == "Can you look at this?"
    assert context["item_url"].endswith(
        f"/dashboard/observe/{comment_project.id}/trace/trace-42"
    )


def test_mention_of_non_member_is_rejected(
    auth_client, comment_project, other_org_setup
):
    _, other_user, *_ = other_org_setup

    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[other_user])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_mention_of_unknown_user_is_rejected(auth_client, comment_project):
    response = auth_client.post(
        LIST_URL,
        {
            "project_id": str(comment_project.id),
            "target_type": "trace",
            "target_id": "t-1",
            "body": "hi",
            "mentioned_user_ids": [str(uuid.uuid4())],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_self_mention_is_not_notified(auth_client, user, comment_project):
    with capture_mention_email() as email_helper:
        response = _create(
            auth_client, comment_project, body="Note to self", mentions=[user]
        )

    assert response.status_code == status.HTTP_201_CREATED
    assert [u["id"] for u in _result(response)["mentioned_users"]] == [str(user.id)]
    email_helper.assert_not_called()


def test_self_and_teammate_mention_notifies_only_teammate(
    auth_client, user, comment_project, teammate
):
    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[user, teammate])

    assert response.status_code == status.HTTP_201_CREATED
    email_helper.assert_called_once()
    *_, recipients = email_helper.call_args.args
    assert recipients == [teammate.email]
