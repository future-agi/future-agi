"""Delete and deactivate act only on people ranked below the actor.

The same rule as ``MemberRemoveAPIView``: an Admin acts on members below
Admin; an Owner acts on Admins, members and other Owners, and the last-owner
guard still applies. Refusals use the existing permission envelope. The
native remove and deactivate tools follow the same rule.
"""

from unittest.mock import patch

import pytest
from django.core.cache import cache

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.base import ToolContext
from tfc.constants.levels import Level
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.tenant_scope import acts_in_organization

pytestmark = pytest.mark.django_db
ROUTES = ["delete", "deactivate"]
TOOLS = ["remove_user", "deactivate_user"]


@pytest.fixture(autouse=True)
def local_only(settings):
    settings.CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}
    }
    cache.clear()
    # Revocation delivery is external; keep the real DB revocation logic.
    with (
        patch("accounts.api_key_revocation.publish_key_revocation"),
        patch("agentcc.services.auth_bridge.revoke_key"),
        patch("accounts.services.service_grants.publish_grant_revocation"),
    ):
        yield
    cache.clear()


def act_as(user, organization, level):
    role = Level.LEVEL_TO_ORG_STRING[level]
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(level=level, role=role)
    user.organization_role = role
    user.save(update_fields=["organization_role"])


def person(organization, workspace, level, name, ws_level=None):
    role = Level.LEVEL_TO_ORG_STRING[level]
    member = User.objects.create_user(
        email=f"rank-{name}@futureagi.com",
        password="synthetic-test-password",
        name=f"Rank {name}",
        organization=organization,
        organization_role=role,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=member, organization=organization, role=role, level=level
    )
    ws_level = ws_level or min(level, Level.WORKSPACE_ADMIN)
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        organization_membership=membership,
        role=Level.to_ws_role(ws_level),
        level=ws_level,
    )
    return member


def offboard(client, route, member):
    body = {"user_id": str(member.pk)}
    if route == "deactivate":
        return client.post("/accounts/user/deactivate/", body, format="json")
    # The organization path; this route reads the ambient workspace.
    with patch(
        "accounts.views.workspace_management.get_current_workspace",
        return_value=None,
    ):
        return client.post("/accounts/user/delete/", body, format="json")


def assert_refused(response):
    expected = GeneralMethods().forbidden_response(
        get_error_message("UNAUTHORIZED_ACCESS")
    )
    assert response.status_code == 403, response.data
    assert response.data == expected.data


@pytest.mark.parametrize("route", ROUTES)
def test_admin_is_refused_on_an_owner(
    auth_client, user, organization, workspace, route
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "owner")
    # A second Owner keeps the last-owner guard aside: only rank refuses here.
    person(organization, workspace, Level.OWNER, "second-owner")
    assert_refused(offboard(auth_client, route, target))
    assert acts_in_organization(target, organization)


@pytest.mark.parametrize("route", ROUTES)
def test_admin_is_refused_on_a_peer_admin(
    auth_client, user, organization, workspace, route
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "peer-admin")
    assert_refused(offboard(auth_client, route, target))
    assert acts_in_organization(target, organization)


def test_admin_is_refused_on_a_peer_admin_in_the_workspace(
    auth_client, user, organization, workspace
):
    # The workspace path of delete: an org Admin holding a member workspace row.
    act_as(user, organization, Level.ADMIN)
    target = person(
        organization, workspace, Level.ADMIN, "ws-admin", Level.WORKSPACE_MEMBER
    )
    response = auth_client.post(
        "/accounts/user/delete/", {"user_id": str(target.pk)}, format="json"
    )
    assert_refused(response)
    assert acts_in_organization(target, organization)
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=target, workspace=workspace, is_active=True
    ).exists()


@pytest.mark.parametrize("route", ROUTES)
def test_owner_may_offboard_an_admin(auth_client, organization, workspace, route):
    target = person(organization, workspace, Level.ADMIN, "admin")
    response = offboard(auth_client, route, target)
    assert response.status_code == 200, response.data
    assert not acts_in_organization(target, organization)


@pytest.mark.parametrize("route", ROUTES)
def test_owner_may_offboard_another_owner(auth_client, organization, workspace, route):
    target = person(organization, workspace, Level.OWNER, "co-owner")
    response = offboard(auth_client, route, target)
    assert response.status_code == 200, response.data
    assert not acts_in_organization(target, organization)


@pytest.mark.parametrize("route", ROUTES)
def test_admin_may_offboard_a_member(auth_client, user, organization, workspace, route):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "member")
    response = offboard(auth_client, route, target)
    assert response.status_code == 200, response.data
    assert not acts_in_organization(target, organization)


def run_tool(tool_name, actor, organization, workspace, member):
    from ai_tools.tools.users.deactivate_user import (
        DeactivateUserInput,
        DeactivateUserTool,
    )
    from ai_tools.tools.users.remove_user import RemoveUserInput, RemoveUserTool

    tool, model = (
        (RemoveUserTool, RemoveUserInput)
        if tool_name == "remove_user"
        else (DeactivateUserTool, DeactivateUserInput)
    )
    return tool().execute(
        model(user_id=member.pk), ToolContext(actor, organization, workspace)
    )


@pytest.mark.parametrize("tool_name", TOOLS)
def test_admin_tool_is_refused_on_a_peer_admin(
    user, organization, workspace, tool_name
):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.ADMIN, "tool-peer-admin")
    result = run_tool(tool_name, user, organization, workspace, target)
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert acts_in_organization(target, organization)


@pytest.mark.parametrize("tool_name", TOOLS)
def test_admin_tool_is_refused_on_an_owner(user, organization, workspace, tool_name):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.OWNER, "tool-owner")
    person(organization, workspace, Level.OWNER, "tool-second-owner")
    result = run_tool(tool_name, user, organization, workspace, target)
    assert result.is_error and result.error_code == "PERMISSION_DENIED"
    assert acts_in_organization(target, organization)


@pytest.mark.parametrize("tool_name", TOOLS)
def test_owner_tool_may_offboard_an_admin(user, organization, workspace, tool_name):
    target = person(organization, workspace, Level.ADMIN, "tool-admin")
    result = run_tool(tool_name, user, organization, workspace, target)
    assert not result.is_error, result.content
    assert not acts_in_organization(target, organization)


@pytest.mark.parametrize("tool_name", TOOLS)
def test_admin_tool_may_offboard_a_member(user, organization, workspace, tool_name):
    act_as(user, organization, Level.ADMIN)
    target = person(organization, workspace, Level.MEMBER, "tool-member")
    result = run_tool(tool_name, user, organization, workspace, target)
    assert not result.is_error, result.content
    assert not acts_in_organization(target, organization)
