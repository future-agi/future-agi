"""Creating Observe comments saves them and mails only the people mentioned."""

import uuid
from unittest import mock

import pytest
from django.core import mail
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from model_hub.models.ai_model import AIModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.utils import email_unsubscribe
from tracer.models.observe_comment import ObserveComment
from tracer.models.project import Project
from tracer.views import observe_comment as observe_comment_views

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _live_target():
    mail.outbox = []
    with mock.patch.object(observe_comment_views, "_target_exists", return_value=True):
        yield


def _member(organization, workspace, name: str) -> User:
    member = User.objects.create_user(
        email=f"{name.lower()}-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        name=name,
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    org_membership, _ = OrganizationMembership.no_workspace_objects.get_or_create(
        user=member,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    create_workspace_membership(
        workspace=workspace,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        level=Level.WORKSPACE_MEMBER,
        organization_membership=org_membership,
        is_active=True,
    )
    return member


def _project(organization, workspace) -> Project:
    return Project.objects.create(
        name=f"Project {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _create(project, author, mentioned_user_ids=()):
    return observe_comment_views.create_observe_comment(
        project=project,
        organization=project.organization,
        author=author,
        target_type="trace",
        target_id=str(uuid.uuid4()),
        body="hello",
        mentioned_user_ids=mentioned_user_ids,
    )


def test_comment_without_mentions_is_saved(observe_project, user):
    comment = _create(observe_project, user)

    assert ObserveComment.no_workspace_objects.filter(pk=comment.pk).exists()
    assert mail.outbox == []


def test_mention_mails_only_the_mentioned_member(
    observe_project, user, workspace, django_capture_on_commit_callbacks
):
    ada = _member(user.organization, workspace, "Ada")

    with django_capture_on_commit_callbacks(execute=True):
        comment = _create(observe_project, user, [ada.id, user.id])

    assert set(comment.mentioned_users.all()) == {ada, user}
    (message,) = mail.outbox
    assert message.to == [ada.email]
    assert observe_project.name in message.subject
    assert "List-Unsubscribe" in message.extra_headers
    html = message.alternatives[0][0]
    assert "annotation queue" not in html.lower()
    assert "hello" in html
    assert (
        observe_comment_views._target_url(observe_project, "trace", comment.target_id)
        in html
    )
    assert f"trace {str(comment.target_id)[:16]}" in html


def test_mention_of_member_without_workspace_access_is_refused(
    user, workspace, django_capture_on_commit_callbacks
):
    ada = _member(user.organization, workspace, "Ada")
    private = Workspace.objects.create(
        name=f"Private {uuid.uuid4().hex[:6]}",
        organization=user.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    project = _project(user.organization, private)

    with (
        pytest.raises(observe_comment_views.CommentMentionNotAllowed),
        django_capture_on_commit_callbacks(execute=True),
    ):
        _create(project, user, [ada.id])

    assert not ObserveComment.no_workspace_objects.filter(project=project).exists()
    assert mail.outbox == []


def test_project_without_workspace_mails_default_workspace_member(
    user, workspace, django_capture_on_commit_callbacks
):
    assert workspace.is_default
    ada = _member(user.organization, workspace, "Ada")
    project = _project(user.organization, None)

    with django_capture_on_commit_callbacks(execute=True):
        _create(project, user, [ada.id])

    assert [m.to for m in mail.outbox] == [[ada.email]]


def test_opted_out_member_gets_no_mail_and_others_get_one_each(
    observe_project, user, workspace, django_capture_on_commit_callbacks
):
    ada = _member(user.organization, workspace, "Ada")
    bob = _member(user.organization, workspace, "Bob")
    cy = _member(user.organization, workspace, "Cy")
    cy.config = {
        email_unsubscribe.USER_CONFIG_KEY: [email_unsubscribe.OBSERVE_COMMENT_MENTIONS]
    }
    cy.save(update_fields=["config"])

    with django_capture_on_commit_callbacks(execute=True):
        _create(observe_project, user, [ada.id, bob.id, cy.id])

    assert sorted(m.to[0] for m in mail.outbox) == sorted([ada.email, bob.email])
    assert all(len(m.to) == 1 and not m.cc for m in mail.outbox)


def test_session_route_creates_and_lists_the_comment(auth_client, observe_project):
    trace_id = str(uuid.uuid4())
    response = auth_client.post(
        "/tracer/observe-comments/",
        {
            "project_id": str(observe_project.id),
            "target_type": "trace",
            "target_id": trace_id,
            "body": "hello",
        },
        format="json",
    )
    assert response.status_code == 201, response.content

    listed = auth_client.get(
        "/tracer/observe-comments/",
        {
            "project_id": str(observe_project.id),
            "target_type": "trace",
            "target_id": trace_id,
        },
    )
    assert listed.status_code == 200
    assert [c["body"] for c in listed.json()["result"]["comments"]] == ["hello"]


def test_public_route_creates_the_comment(observe_project, user, workspace):
    raw_secret = f"secret_{uuid.uuid4().hex}"
    key = OrgApiKey.objects.create(
        organization=user.organization,
        user=user,
        workspace=workspace,
        api_key=f"pq_{uuid.uuid4().hex}",
        secret_key=raw_secret,
        name="comments-key",
        enabled=True,
        type="user",
        scope="full",
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=raw_secret)
    trace_id = str(uuid.uuid4())

    response = client.post(
        f"/tracer/public/v1/projects/{observe_project.id}/comments/",
        {"trace_id": trace_id, "body": "hi"},
        format="json",
    )

    assert response.status_code == 201, response.content
    assert ObserveComment.no_workspace_objects.filter(
        project=observe_project, target_id=trace_id, body="hi"
    ).exists()
