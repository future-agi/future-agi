"""Organization-scoped viewsets return nothing when no organization resolves.

``BaseModelViewSetMixinWithUserOrg`` (and the parent mixin) used to skip the
organization filter when neither ``request.organization`` nor an active
membership resolved, so the queryset spanned every organization. These tests
pin the fail-closed rule on real viewsets from several apps, including the
API-key viewset that keeps its own copy of the rule.

``force_authenticate`` style requests are used on purpose: they skip the
authentication class that normally sets ``request.organization``, which is
exactly the path where the membership fallback decides the scope.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import Http404
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from agentcc.models.api_key import AgentccAPIKey
from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.views.api_key import AgentccAPIKeyViewSet
from agentcc.views.email_alert import AgentccEmailAlertViewSet
from conftest import WorkspaceAwareAPIClient
from integrations.models.integration_connection import IntegrationConnection
from integrations.views.integration_connection import IntegrationConnectionViewSet
from model_hub.models.api_key import SecretModel
from model_hub.models.openai_tools import Tools
from model_hub.views.secrets import SecretViewSet
from model_hub.views.tools import ToolsViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

DETAIL_ACTIONS = ("retrieve", "update", "partial_update", "destroy")


def _suffix():
    return uuid.uuid4().hex[:8]


def _user(organization=None):
    return User.objects.create_user(
        email=f"failclosed-{_suffix()}@example.test",
        password="synthetic-password-1",
        name="Synthetic User",
        organization=organization,
        organization_role=OrganizationRoles.OWNER if organization else None,
    )


def _membership(user, organization, *, is_active=True):
    return OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=is_active,
    )


def _workspace(organization, user):
    return Workspace.objects.create(
        name=f"failclosed-ws-{_suffix()}",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )


def _email_alert(organization, workspace):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        name=f"alert-{_suffix()}",
        recipients=["alerts@example.test"],
        events=["budget.exceeded"],
    )


def _api_key(organization, workspace):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=organization,
        gateway_key_id=f"gw-{uuid.uuid4().hex}",
        name=f"key-{_suffix()}",
    )


def _secret(organization, workspace):
    return SecretModel.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=f"secret-{_suffix()}",
    )


def _tool(organization, workspace):
    return Tools.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name=f"tool-{_suffix()}",
        description="synthetic tool",
        config={"type": "function"},
    )


def _connection(organization, workspace):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        platform="langfuse",
        display_name=f"conn-{_suffix()}",
        host_url="https://integration.example.test",
        encrypted_credentials=b"synthetic",
        external_project_name="synthetic-project",
    )


VIEWSET_CASES = [
    pytest.param(AgentccEmailAlertViewSet, _email_alert, id="agentcc-email-alerts"),
    pytest.param(AgentccAPIKeyViewSet, _api_key, id="agentcc-api-keys"),
    pytest.param(SecretViewSet, _secret, id="model-hub-secrets"),
    pytest.param(ToolsViewSet, _tool, id="model-hub-tools"),
    pytest.param(
        IntegrationConnectionViewSet, _connection, id="integrations-connections"
    ),
]


def _view(view_cls, user, *, action="list", pk=None, organization=None):
    request = Request(APIRequestFactory().get("/"))
    request.user = user
    if organization is not None:
        request.organization = organization
    view = view_cls()
    view.request = request
    view.action = action
    view.args = ()
    view.kwargs = {} if pk is None else {"pk": str(pk)}
    view.format_kwarg = None
    return view


def _listed_ids(view_cls, user, **kwargs):
    view = _view(view_cls, user, **kwargs)
    return {str(row.pk) for row in view.get_queryset()}


def _assert_detail_404(view_cls, user, row, **kwargs):
    for action in DETAIL_ACTIONS:
        view = _view(view_cls, user, action=action, pk=row.pk, **kwargs)
        with pytest.raises(Http404):
            view.get_object()


@pytest.fixture
def scope(db):
    clear_workspace_context()
    org_a = Organization.objects.create(name=f"failclosed-a-{_suffix()}")
    org_b = Organization.objects.create(name=f"failclosed-b-{_suffix()}")
    member_a = _user(org_a)
    member_b = _user(org_b)
    _membership(member_a, org_a)
    _membership(member_b, org_b)
    yield SimpleNamespace(
        org_a=org_a,
        org_b=org_b,
        ws_a=_workspace(org_a, member_a),
        ws_b=_workspace(org_b, member_b),
        member_a=member_a,
    )
    clear_workspace_context()


def _rows(scope, make):
    return make(scope.org_a, scope.ws_a), make(scope.org_b, scope.ws_b)


@pytest.mark.django_db
@pytest.mark.parametrize(("view_cls", "make"), VIEWSET_CASES)
def test_user_without_organization_lists_nothing(scope, view_cls, make):
    row_a, row_b = _rows(scope, make)
    orgless = _user()

    assert _listed_ids(view_cls, orgless) == set()
    _assert_detail_404(view_cls, orgless, row_a)
    _assert_detail_404(view_cls, orgless, row_b)


@pytest.mark.django_db
@pytest.mark.parametrize(("view_cls", "make"), VIEWSET_CASES)
def test_member_sees_only_their_organization(scope, view_cls, make):
    row_a, row_b = _rows(scope, make)
    member = scope.member_a

    # Membership fallback (no request.organization) and the normal
    # authenticated path (request.organization set) agree.
    for kwargs in ({}, {"organization": scope.org_a}):
        assert _listed_ids(view_cls, member, **kwargs) == {str(row_a.pk)}
        for action in DETAIL_ACTIONS:
            view = _view(view_cls, member, action=action, pk=row_a.pk, **kwargs)
            assert view.get_object().pk == row_a.pk
        _assert_detail_404(view_cls, member, row_b, **kwargs)


@pytest.mark.django_db
@pytest.mark.parametrize(("view_cls", "make"), VIEWSET_CASES)
def test_deactivated_membership_sees_nothing(scope, view_cls, make):
    row_a, row_b = _rows(scope, make)
    # The legacy user.organization FK still points at org A; only the
    # membership row is deactivated, as happens when access is removed.
    former = _user(scope.org_a)
    membership = _membership(former, scope.org_a)
    OrganizationMembership.no_workspace_objects.filter(pk=membership.pk).update(
        is_active=False
    )

    assert _listed_ids(view_cls, former) == set()
    _assert_detail_404(view_cls, former, row_a)
    _assert_detail_404(view_cls, former, row_b)


@pytest.mark.django_db
@pytest.mark.parametrize(("view_cls", "make"), VIEWSET_CASES)
def test_anonymous_request_lists_nothing_but_keeps_model(scope, view_cls, make):
    """Schema generation builds views with an anonymous user; it only needs
    the queryset's model, which an empty queryset still carries."""
    row_a, _ = _rows(scope, make)
    queryset = _view(view_cls, AnonymousUser()).get_queryset()

    assert list(queryset) == []
    assert queryset.model is type(row_a)


@pytest.fixture
def http_client():
    clients = []

    def make(user):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.stop_workspace_injection()


@pytest.mark.django_db
def test_email_alert_api_without_organization(scope, http_client):
    row_a, row_b = _rows(scope, _email_alert)
    client = http_client(_user())

    listed = client.get("/agentcc/email-alerts/")
    assert listed.status_code == 200, listed.json()
    assert listed.json()["result"] == []

    for row in (row_a, row_b):
        url = f"/agentcc/email-alerts/{row.pk}/"
        assert client.get(url).status_code == 404
        # update/destroy wrap get_object() in a catch-all that answers 400.
        patched = client.patch(url, {"cooldown_minutes": 99}, format="json")
        assert patched.status_code in (400, 404)
        deleted = client.delete(url)
        assert deleted.status_code in (400, 404)
        row.refresh_from_db()
        assert row.deleted is False
        assert row.cooldown_minutes != 99


@pytest.mark.django_db
def test_email_alert_api_member_sees_only_their_organization(scope, http_client):
    row_a, row_b = _rows(scope, _email_alert)
    client = http_client(scope.member_a)

    listed = client.get("/agentcc/email-alerts/")
    assert listed.status_code == 200, listed.json()
    assert {item["id"] for item in listed.json()["result"]} == {str(row_a.pk)}
    assert client.get(f"/agentcc/email-alerts/{row_a.pk}/").status_code == 200
    assert client.get(f"/agentcc/email-alerts/{row_b.pk}/").status_code == 404
