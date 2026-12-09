# ruff: noqa: F811  (pytest fixtures imported from the sibling module)
"""Observe comments: workspace-scoped mentions, safe links, throttle, list cap
and the refusals the first round left untested."""

import uuid
from unittest.mock import patch

import pytest
from django.core.cache.backends.locmem import LocMemCache
from rest_framework import status
from rest_framework.throttling import UserRateThrottle

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from tracer.models.observe_comment import ObserveComment
from tracer.models.project import Project
from tracer.serializers.observe_comment import MAX_MENTIONS_PER_COMMENT
from tracer.tests.test_observe_comments import (  # noqa: F401  (fixtures)
    LIST_URL,
    _create,
    _list,
    _member,
    _result,
    capture_mention_email,
    comment_project,
    other_org_setup,
    target_exists,
    teammate,
)
from tracer.views import observe_comment as views

pytestmark = pytest.mark.django_db


def _email(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}@futureagi.com"


@pytest.fixture
def other_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


# --- 1. mentions need access to the project's workspace -------------------


def test_mention_of_org_member_outside_workspace_is_rejected(
    auth_client, organization, comment_project, other_workspace
):
    outsider = _member(
        organization, _email("outsider"), "Out Sider", workspace=other_workspace
    )

    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[outsider])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_mention_of_inactive_workspace_membership_is_rejected(
    auth_client, organization, workspace, comment_project
):
    member = _member(organization, _email("lapsed"), "Lap Sed", workspace=workspace)
    WorkspaceMembership.no_workspace_objects.filter(user=member).update(is_active=False)

    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[member])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_mention_of_workspace_member_is_accepted(
    auth_client, comment_project, teammate
):
    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[teammate])

    assert response.status_code == status.HTTP_201_CREATED
    email_helper.assert_called_once()


# --- 2. the email link quotes the target id --------------------------------


def test_mention_link_quotes_target_id(auth_client, comment_project, teammate):
    with capture_mention_email() as email_helper:
        response = _create(
            auth_client,
            comment_project,
            target_type="trace",
            target_id="../../settings",
            mentions=[teammate],
        )

    assert response.status_code == status.HTTP_201_CREATED
    _, _, context, _ = email_helper.call_args.args
    assert context["item_url"].endswith(
        f"/dashboard/observe/{comment_project.id}/trace/..%2F..%2Fsettings"
    )
    assert "/../" not in context["item_url"]


def test_target_url_quotes_every_reserved_character(comment_project):
    url = views._target_url(comment_project, "trace", "a/b?c#d e")
    assert url.endswith(
        f"/dashboard/observe/{comment_project.id}/trace/a%2Fb%3Fc%23d%20e"
    )


# --- 3. per-user throttle on create ----------------------------------------


def test_create_is_throttled_per_user():
    throttles = views.ObserveCommentListView.throttle_classes
    assert views.ObserveCommentCreateThrottle in throttles
    throttle = views.ObserveCommentCreateThrottle
    assert issubclass(throttle, UserRateThrottle)
    assert throttle.scope == "observe_comment_create"
    assert throttle.rate == "30/min"


def test_create_beyond_rate_gets_429_and_list_is_not_throttled(
    auth_client, comment_project
):
    cache = LocMemCache(f"observe-throttle-{uuid.uuid4().hex}", {})
    with (
        patch.object(views.ObserveCommentCreateThrottle, "rate", "2/min"),
        patch.object(views.ObserveCommentCreateThrottle, "cache", cache),
    ):
        assert _create(auth_client, comment_project).status_code == 201
        assert _create(auth_client, comment_project).status_code == 201
        third = _create(auth_client, comment_project)
        assert third.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        for _ in range(3):
            assert _list(auth_client, comment_project).status_code == 200

    assert ObserveComment._base_manager.filter(project=comment_project).count() == 2


# --- 4. the list returns the newest 200 with has_more ----------------------


def _bulk_comments(project, user, organization, n, target_id="t-1"):
    ObserveComment.no_workspace_objects.bulk_create(
        [
            ObserveComment(
                organization=organization,
                workspace_id=project.workspace_id,
                project=project,
                target_type="trace",
                target_id=target_id,
                author=user,
                body=f"comment {i}",
            )
            for i in range(n)
        ]
    )


def test_list_is_capped_at_newest_200_with_has_more(
    auth_client, user, organization, comment_project
):
    _bulk_comments(comment_project, user, organization, 205)
    newest = _result(_create(auth_client, comment_project, body="newest"))

    result = _result(_list(auth_client, comment_project))

    assert views.OBSERVE_COMMENT_LIST_LIMIT == 200
    assert result["has_more"] is True
    assert result["count"] == 200
    assert len(result["comments"]) == 200
    # Oldest first within the window, and the newest comment is the last one.
    assert result["comments"][-1]["id"] == newest["id"]
    stamps = [c["created_at"] for c in result["comments"]]
    assert stamps == sorted(stamps)


def test_list_under_limit_has_no_more(auth_client, comment_project):
    _create(auth_client, comment_project)
    result = _result(_list(auth_client, comment_project))
    assert result["has_more"] is False
    assert result["count"] == 1


# --- 5. refusals ------------------------------------------------------------


def test_mention_of_inactive_user_is_rejected(
    auth_client, organization, workspace, comment_project
):
    member = _member(organization, _email("inactive"), "In Active", workspace=workspace)
    member.is_active = False
    member.save(update_fields=["is_active"])

    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[member])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_mention_of_inactive_org_membership_is_rejected(
    auth_client, organization, workspace, comment_project
):
    member = _member(organization, _email("removed"), "Re Moved", workspace=workspace)
    OrganizationMembership.no_workspace_objects.filter(
        user=member, organization=organization
    ).update(is_active=False)

    with capture_mention_email() as email_helper:
        response = _create(auth_client, comment_project, mentions=[member])

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    email_helper.assert_not_called()
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_more_than_max_mentions_is_rejected(auth_client, comment_project):
    assert MAX_MENTIONS_PER_COMMENT == 50
    response = auth_client.post(
        LIST_URL,
        {
            "project_id": str(comment_project.id),
            "target_type": "trace",
            "target_id": "t-1",
            "body": "hi all",
            "mentioned_user_ids": [str(uuid.uuid4()) for _ in range(51)],
        },
        format="json",
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not ObserveComment._base_manager.filter(project=comment_project).exists()


def test_same_org_other_workspace_project_is_not_found(
    auth_client, organization, other_workspace
):
    hidden = Project.no_workspace_objects.create(
        name="Other Workspace Project",
        organization=organization,
        workspace=other_workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )

    created = _create(auth_client, hidden)
    listed = _list(auth_client, hidden)
    counts = auth_client.get(
        f"{LIST_URL}counts/",
        {"project_id": str(hidden.id), "target_type": "trace", "target_ids": "t-1"},
    )

    assert created.status_code == status.HTTP_404_NOT_FOUND
    assert listed.status_code == status.HTTP_404_NOT_FOUND
    assert counts.status_code == status.HTTP_404_NOT_FOUND
    assert not ObserveComment._base_manager.filter(project=hidden).exists()


def test_mention_email_is_sent_only_after_commit(
    auth_client, comment_project, teammate, django_capture_on_commit_callbacks
):
    with patch("model_hub.views.annotation_queues.email_helper") as email_helper:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            response = _create(auth_client, comment_project, mentions=[teammate])

        assert response.status_code == status.HTTP_201_CREATED
        # Nothing is mailed while the transaction is open.
        email_helper.assert_not_called()
        assert callbacks

        for callback in callbacks:
            callback()

    email_helper.assert_called_once()
    *_, recipients = email_helper.call_args.args
    assert recipients == [teammate.email]
