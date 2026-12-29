"""Organization-scoped lists and detail lookups use the same set of rows."""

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
from model_hub.models.api_key import SecretModel
from model_hub.models.openai_tools import Tools
from model_hub.views.secrets import SecretViewSet
from model_hub.views.tools import ToolsViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _owner(user, organization):
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": OrganizationRoles.OWNER, "level": Level.OWNER},
    )


@pytest.fixture
def workspaces(db):
    alder = Organization.objects.create(name="Alder")
    birch = Organization.objects.create(name="Birch")
    user = User.objects.create_user(email="alder@example.test", organization=alder)
    _owner(user, alder)
    return (
        Workspace.objects.create(name="North", organization=alder, created_by=user),
        Workspace.objects.create(name="South", organization=birch, created_by=user),
    )


def _alert(ws):
    return AgentccEmailAlert.no_workspace_objects.create(
        name="Notice", organization=ws.organization, recipients=["ops@example.test"]
    )


def _key(ws):
    return AgentccAPIKey.no_workspace_objects.create(
        name="Example", organization=ws.organization, gateway_key_id=ws.name
    )


def _secret(ws):
    return SecretModel.no_workspace_objects.create(
        name="Setting", organization=ws.organization, workspace=ws
    )


def _tool(ws):
    return Tools.no_workspace_objects.create(
        name="Example",
        description="Example tool",
        config={"type": "function"},
        organization=ws.organization,
        workspace=ws,
    )


@pytest.fixture(
    params=[
        (AgentccEmailAlertViewSet, _alert),
        (AgentccAPIKeyViewSet, _key),
        (SecretViewSet, _secret),
        (ToolsViewSet, _tool),
    ],
    ids=["alerts", "keys", "settings", "tools"],
)
def view_rows(request, workspaces):
    view_class, make_row = request.param
    return view_class, tuple(make_row(ws) for ws in workspaces)


def _view(view_class, user, *, workspace=None, organization=None):
    view = view_class()
    view.request = Request(APIRequestFactory().get("/"))
    view.request.user = user
    view.request.workspace = workspace
    if organization is not None:
        view.request.organization = organization
    view.action = "list"
    view.args = ()
    view.kwargs = {}
    view.format_kwarg = None
    return view


def _assert_rows(view, visible, hidden):
    assert set(view.get_queryset().values_list("pk", flat=True)) == {
        row.pk for row in visible
    }
    for action in ("retrieve", "update", "partial_update", "destroy"):
        view.action = action
        for row in visible:
            view.kwargs = {"pk": str(row.pk)}
            assert view.get_object().pk == row.pk
        for row in hidden:
            view.kwargs = {"pk": str(row.pk)}
            with pytest.raises(Http404):
                view.get_object()


def test_member_rows_before_and_after_deactivation(workspaces, view_rows):
    first, second = workspaces
    user = first.created_by
    view_class, (own, other) = view_rows
    _assert_rows(_view(view_class, user), [own], [other])
    _assert_rows(_view(view_class, user, workspace=first), [own], [other])

    _owner(user, second.organization)
    for organization, visible, hidden in (
        (first.organization, own, other),
        (second.organization, other, own),
    ):
        view = _view(view_class, user, organization=organization)
        _assert_rows(view, [visible], [hidden])

    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        is_active=False
    )
    assert user.organization_id == first.organization_id
    for workspace in (None, first):
        _assert_rows(_view(view_class, user, workspace=workspace), [], [own, other])


def test_user_without_membership_reads_no_rows(workspaces, view_rows):
    first, _ = workspaces
    user = User.objects.create_user(email="no-org@example.test")
    view_class, rows = view_rows
    _assert_rows(_view(view_class, user, workspace=first), [], rows)


def test_a_missing_organization_does_not_match_unassigned_tools(workspaces):
    workspace, _ = workspaces
    row = Tools.no_workspace_objects.create(
        name="Unassigned",
        workspace=workspace,
        organization=None,
        description="Example tool",
        config={"type": "function"},
    )
    row.refresh_from_db()
    assert row.organization_id is None
    reader = User.objects.create_user(email="tool-reader@example.test")
    view = _view(ToolsViewSet, reader, workspace=workspace)
    _assert_rows(view, [], [row])


def test_anonymous_queryset_is_empty_and_retains_its_model(
    workspaces, view_rows, django_assert_num_queries
):
    first, _ = workspaces
    view_class, (row, _) = view_rows
    view = _view(view_class, AnonymousUser(), workspace=first)
    with django_assert_num_queries(0):
        queryset = view.get_queryset()
        assert list(queryset) == []
        assert queryset.model is type(row)


def test_email_alert_actions_without_an_organization(api_client, workspaces):
    first, second = workspaces
    own, other = _alert(first), _alert(second)
    url = "/agentcc/email-alerts/"
    reader = User.objects.create_user(email="new@example.test")
    api_client.force_authenticate(user=reader)
    listed = api_client.get(url)
    assert listed.status_code == 200
    assert listed.json()["result"] == []
    for row in (own, other):
        detail = f"{url}{row.pk}/"
        assert api_client.get(detail).status_code == 404
        response = api_client.patch(detail, {"cooldown_minutes": 99}, format="json")
        assert response.status_code in (400, 403, 404)
        assert api_client.delete(detail).status_code in (400, 403, 404)
        row.refresh_from_db()
        assert row.cooldown_minutes == 5
        assert not row.deleted

    api_client.force_authenticate(user=first.created_by)
    listed = api_client.get(url)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["result"]] == [str(own.pk)]
    assert api_client.get(f"{url}{own.pk}/").status_code == 200
    assert api_client.get(f"{url}{other.pk}/").status_code == 404
