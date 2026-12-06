"""The organization rule the org-scoped viewsets rely on, over real credentials.

``APIKeyAuthentication._set_workspace_context`` refuses a request whose
organization does not resolve unless its path is under ``/accounts/``, and
refuses one whose organization resolves to an organization the user holds no
membership level in. These tests sign in through ``/accounts/token/`` (or send
an organization API key) so that authentication class runs; ``force_authenticate``
would skip it. The scoped view is the agentcc email-alerts list.
"""

from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from accounts.authentication import NO_ORGANIZATION_WRITE_DENIED
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.views.email_alert import AgentccEmailAlertViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

PASSWORD = "testpassword123"  # the password _make_workspace_user sets
ALERTS = "/agentcc/email-alerts/"
NOT_A_MEMBER = "You're not a member of this organization."


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _member(organization, workspace, prefix):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix=prefix,
    )


def _join(user, organization):
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )


def _leave(user, organization, **fields):
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False, **fields)


def _signed_in(user, **headers):
    """Log in through /accounts/token/ and send the access token as a bearer."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == 200, login.data
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}", **headers)
    return client


def _alert(organization, name):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        name=name,
        recipients=["alerts@example.invalid"],
        events=["budget.exceeded"],
    )


def _other_organization():
    organization = Organization.objects.create(name="Synthetic Org B")
    _alert(organization, "org-b-alert")
    return organization


def _list_alerts(client):
    """GET the alerts list, recording whether the view's queryset was built."""
    with patch.object(
        AgentccEmailAlertViewSet,
        "get_queryset",
        autospec=True,
        side_effect=AgentccEmailAlertViewSet.get_queryset,
    ) as get_queryset:
        response = client.get(ALERTS)
    return response, get_queryset


def _rows(response):
    return response.json()["result"]


def test_an_active_member_lists_only_their_organizations_alerts(
    organization, workspace
):
    # Positive control: the route and the spy work, so the 403s below come
    # from the organization rule and not from the route.
    _alert(organization, "org-a-alert")
    _other_organization()
    user = _member(organization, workspace, "org-rule-member")
    client = _signed_in(
        user,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    response, get_queryset = _list_alerts(client)

    assert response.status_code == 200, response.content
    get_queryset.assert_called()
    assert [row["name"] for row in _rows(response)] == ["org-a-alert"]


def test_a_signed_in_user_with_no_active_membership_is_refused(organization, workspace):
    _alert(organization, "org-a-alert")
    user = _member(organization, workspace, "org-rule-orgless")
    client = _signed_in(user)
    _leave(user, organization)

    response, get_queryset = _list_alerts(client)

    assert response.status_code == 403, response.content
    assert response.data["detail"] == NO_ORGANIZATION_WRITE_DENIED
    get_queryset.assert_not_called()


def test_a_signed_in_user_with_no_active_membership_still_reads_accounts(
    organization, workspace
):
    user = _member(organization, workspace, "org-rule-accounts")
    client = _signed_in(user)
    _leave(user, organization)

    response = client.get("/accounts/user-info/")

    assert response.status_code == 200, response.content
    assert response.data["requires_org_setup"] is True


def test_a_deactivated_member_naming_their_old_organization_is_refused(
    organization, workspace
):
    _alert(organization, "org-a-alert")
    user = _member(organization, workspace, "org-rule-deactivated")
    client = _signed_in(
        user,
        HTTP_X_ORGANIZATION_ID=str(organization.id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    _leave(user, organization)

    response, get_queryset = _list_alerts(client)

    assert response.status_code == 403, response.content
    assert response.data["detail"] == NO_ORGANIZATION_WRITE_DENIED
    get_queryset.assert_not_called()


def test_a_deleted_membership_does_not_fall_back_to_the_legacy_organization(
    organization, workspace
):
    # With no undeleted membership row left, the user's legacy organization
    # link resolves the organization; the membership level check refuses it.
    _alert(organization, "org-a-alert")
    user = _member(organization, workspace, "org-rule-deleted")
    assert user.organization_id == organization.id
    client = _signed_in(user, HTTP_X_ORGANIZATION_ID=str(organization.id))
    _leave(user, organization, deleted=True)

    response, get_queryset = _list_alerts(client)

    assert response.status_code == 403, response.content
    assert response.data["detail"] == NOT_A_MEMBER
    get_queryset.assert_not_called()


@pytest.mark.parametrize("held_b", [False, True], ids=["never-b", "left-b"])
def test_naming_another_organization_never_returns_its_rows(
    organization, workspace, held_b
):
    # The header for an organization the user is not an active member of is
    # ignored, not refused: the user's own organization resolves instead.
    _alert(organization, "org-a-alert")
    org_b = _other_organization()
    user = _member(organization, workspace, "org-rule-cross")
    if held_b:
        _join(user, org_b)
    client = _signed_in(user, HTTP_X_ORGANIZATION_ID=str(org_b.id))
    if held_b:
        _leave(user, org_b)

    response, _ = _list_alerts(client)

    assert response.status_code == 200, response.content
    rows = _rows(response)
    assert [row["name"] for row in rows] == ["org-a-alert"]
    assert {row["organization"] for row in rows} == {str(organization.id)}


def test_naming_another_organization_with_no_active_membership_is_refused(
    organization, workspace
):
    org_b = _other_organization()
    user = _member(organization, workspace, "org-rule-cross-orgless")
    client = _signed_in(user, HTTP_X_ORGANIZATION_ID=str(org_b.id))
    _leave(user, organization)

    response, get_queryset = _list_alerts(client)

    assert response.status_code == 403, response.content
    assert response.data["detail"] == NO_ORGANIZATION_WRITE_DENIED
    get_queryset.assert_not_called()


def test_a_removed_members_key_cannot_be_pointed_at_another_organization(
    organization, workspace
):
    # An organization API key always resolves its own organization, so the
    # no-organization branch cannot fire for it; the membership level check
    # does. The header names an organization the user is still active in.
    _alert(organization, "org-a-alert")
    org_b = _other_organization()
    user = _member(organization, workspace, "org-rule-key")
    _join(user, org_b)
    key = OrgApiKey.no_workspace_objects.create(
        name="Synthetic removed member key",
        organization=organization,
        type="user",
        user=user,
    )
    _leave(user, organization)
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(org_b.id),
    )

    response, get_queryset = _list_alerts(client)

    assert response.status_code == 403, response.content
    assert response.data["detail"] == NOT_A_MEMBER
    get_queryset.assert_not_called()
