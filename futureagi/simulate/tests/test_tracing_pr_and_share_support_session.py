"""Tracing pull requests and run share links refuse changes from support sessions."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.models import SimulationRunShareLink
from simulate.services.run_share import create_or_refresh_run_share_link
from simulate.tests.test_agent_tracing_pr import (
    _connect_github_installation,
    _create_code_agent,
    _create_project,
    _FakeGitHubRepo,
    _post_tracing_pr,
)
from simulate.tests.test_run_share import _create_classic_execution
from simulate.views import agent_tracing_pr as tracing_pr_view
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]


@pytest.fixture
def member(organization, workspace):
    """A person whose role allows every write under test."""
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="tracing-pr-and-share-member",
    )


@pytest.fixture
def code_agent(organization, workspace, user):
    """An agent that is ready for a tracing pull request."""
    project = _create_project(organization, workspace, user)
    _connect_github_installation(organization, workspace, user)
    return _create_code_agent(organization, workspace, production_project=project)


@pytest.fixture
def github_repo():
    return _FakeGitHubRepo(files={"requirements.txt": b"openai==1.50.0\n"})


@pytest.fixture
def finished_run(organization, workspace, settings):
    """A run that can be shared, with live view on."""
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    return _create_classic_execution(organization=organization, workspace=workspace)


@pytest.fixture
def share_link(finished_run, member):
    return create_or_refresh_run_share_link(test_execution=finished_run, user=member)


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _share_url(run):
    return f"/simulate/v3/test-executions/{run.pk}/share/"


def _share_links():
    """Every stored share link, active or not."""
    return list(SimulationRunShareLink.no_workspace_objects.order_by("pk").values())


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


# --- Tracing pull requests --------------------------------------------------


def test_support_session_cannot_open_a_tracing_pull_request(
    member, workspace, code_agent, github_repo
):
    support = _support_client(member, workspace)

    with patch.object(
        tracing_pr_view,
        "open_tracing_pull_request",
        wraps=tracing_pr_view.open_tracing_pull_request,
    ) as open_pull_request:
        response = _post_tracing_pr(support, code_agent.pk, github_repo)

    _assert_support_refused(response)
    open_pull_request.assert_not_called()
    assert github_repo.calls == []
    assert github_repo.pulls == []


def test_signed_in_member_can_open_a_tracing_pull_request(
    member, workspace, code_agent, github_repo
):
    client = sign_in(member, workspace=workspace)

    response = _post_tracing_pr(client, code_agent.pk, github_repo)

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert response.json()["created"] is True
    assert len(github_repo.pulls) == 1


# --- Run share links --------------------------------------------------------


@pytest.mark.parametrize("body", [{}, {"expires_in_days": 7}], ids=["open", "expiring"])
def test_support_session_cannot_create_a_share_link(
    member, workspace, finished_run, body
):
    support = _support_client(member, workspace)

    response = support.post(_share_url(finished_run), body, format="json")

    _assert_support_refused(response)
    assert _share_links() == []


@pytest.mark.parametrize("method", ["post", "delete"])
def test_support_session_leaves_an_existing_share_link_active(
    member, workspace, finished_run, share_link, method
):
    links = _share_links()
    support = _support_client(member, workspace)

    response = getattr(support, method)(_share_url(finished_run), {}, format="json")

    _assert_support_refused(response)
    assert _share_links() == links
    share_link.refresh_from_db()
    assert share_link.is_active is True


def test_support_session_can_read_a_share_link(
    member, workspace, finished_run, share_link
):
    support = _support_client(member, workspace)

    response = support.get(_share_url(finished_run))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["token"] == share_link.token


def test_signed_in_member_can_create_a_share_link(member, workspace, finished_run):
    client = sign_in(member, workspace=workspace)

    response = client.post(_share_url(finished_run), {}, format="json")

    assert response.status_code == status.HTTP_201_CREATED, response.content
    link = SimulationRunShareLink.no_workspace_objects.get(test_execution=finished_run)
    assert link.token == response.json()["token"]
    assert link.is_active is True
    assert link.created_by_id == member.pk


def test_signed_in_member_can_revoke_a_share_link(
    member, workspace, finished_run, share_link
):
    client = sign_in(member, workspace=workspace)

    response = client.delete(_share_url(finished_run))

    assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
    share_link.refresh_from_db()
    assert share_link.is_active is False
    assert share_link.revoked_by_id == member.pk
