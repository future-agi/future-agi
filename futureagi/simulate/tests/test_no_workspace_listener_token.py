"""Live call listener tokens for a request that resolved an organization but
no workspace.

A token is issued only for a call of a run of the requester's organization
and, when the request has a workspace, of that workspace. Without a workspace
a member gets 404; organization Admins and Owners get tokens for calls of
every workspace of their organization.

The voice plan gate and the LiveKit SDK are replaced by stand-ins, so these
tests do not need the voice extra.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, CallExecution, RunTest, Scenarios
from simulate.models import TestExecution as SimulationTestExecution
from simulate.views.livekit_api import LiveCallListenerTokenView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

LISTENER_JWT = "synthetic-listener-jwt"


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Synthetic {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with access to ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"listener-scope-{uuid.uuid4().hex[:8]}@example.invalid",
        password="Synthetic-scope-password-1",
        name="Synthetic Scope User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for workspace in workspaces:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _ongoing_call(organization, workspace, label):
    """An ongoing call of a run of ``workspace``."""
    agent = AgentDefinition.objects.create(
        agent_name=f"Synthetic listener agent {label}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Synthetic agent for listener token reads",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name=f"Synthetic listener scenario {label}",
        description="Synthetic scenario for listener token reads",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name=f"Synthetic listener run {label}",
        description="Synthetic run for listener token reads",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    execution = SimulationTestExecution.objects.create(
        run_test=run_test,
        status=SimulationTestExecution.ExecutionStatus.RUNNING,
        total_scenarios=1,
        total_calls=1,
        completed_calls=0,
        failed_calls=0,
        agent_definition=agent,
    )
    return CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        phone_number="+15550000000",
        status=CallExecution.CallStatus.ONGOING,
        provider_call_data={"livekit": {"room_name": f"synthetic-room-{label}"}},
    )


def _update_call_run(call, **changes):
    run_id = call.test_execution.run_test_id
    updated = RunTest.no_workspace_objects.filter(pk=run_id).update(**changes)
    assert updated == 1


@pytest.fixture(autouse=True)
def livekit_stand_ins(monkeypatch, settings):
    """Voice plan gate open and a stand-in LiveKit SDK that signs nothing."""
    settings.LIVEKIT_API_KEY = "synthetic-livekit-key"
    settings.LIVEKIT_API_SECRET = "synthetic-livekit-secret"
    settings.LIVEKIT_URL = "wss://livekit.example.invalid"
    token = MagicMock()
    token.to_jwt.return_value = LISTENER_JWT
    sdk = SimpleNamespace(
        AccessToken=MagicMock(return_value=token),
        VideoGrants=MagicMock(),
    )
    monkeypatch.setattr(
        "tfc.ee_gates.voice_sim_gate_response", lambda _organization: None
    )
    monkeypatch.setattr("tfc.utils.lazy_extras.load_extra", lambda _module, _extra: sdk)
    return sdk


def _token(user, organization, workspace, call):
    """GET a listener token as authentication leaves a request: this
    organization and workspace on the request and in the request context."""
    clear_workspace_context()
    request = APIRequestFactory().get(
        f"/simulate/api/livekit/listener-token/{call.id}/"
    )
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        return LiveCallListenerTokenView.as_view()(request, call_id=str(call.id))
    finally:
        clear_workspace_context()


@pytest.fixture
def scope(organization, user):
    """Two workspaces of one organization, an ongoing call in each, and three
    users of the organization."""
    workspace_a = _workspace(organization, user, "Listener A")
    workspace_b = _workspace(organization, user, "Listener B")
    return SimpleNamespace(
        org=organization,
        b=workspace_b,
        call_a=_ongoing_call(organization, workspace_a, "a"),
        call_b=_ongoing_call(organization, workspace_b, "b"),
        member=_org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER),
        member_of_b=_org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (workspace_b,),
        ),
        admin=_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN),
    )


def test_member_without_workspace_gets_no_listener_token(scope, livekit_stand_ins):
    for call in (scope.call_a, scope.call_b):
        response = _token(scope.member, scope.org, None, call)

        assert response.status_code == status.HTTP_404_NOT_FOUND
    livekit_stand_ins.AccessToken.assert_not_called()


def test_admin_without_workspace_gets_tokens_for_every_workspace(scope):
    for call, room in ((scope.call_a, "a"), (scope.call_b, "b")):
        response = _token(scope.admin, scope.org, None, call)

        assert response.status_code == status.HTTP_200_OK
        assert response.data["result"]["token"] == LISTENER_JWT
        assert response.data["result"]["room_name"] == f"synthetic-room-{room}"


def test_admin_gets_no_token_for_a_call_of_another_organization(
    scope, livekit_stand_ins
):
    other_org = Organization.objects.create(name="Synthetic Other Organization")
    other_admin = _org_user(other_org, Level.ADMIN, OrganizationRoles.ADMIN)
    other_workspace = _workspace(other_org, other_admin, "Listener other")
    other_call = _ongoing_call(other_org, other_workspace, "other")

    # Keep the agent and workspace of call_a in the caller's organization.
    _update_call_run(scope.call_a, organization=other_org)

    for call in (other_call, scope.call_a):
        response = _token(scope.admin, scope.org, None, call)
        assert response.status_code == status.HTTP_404_NOT_FOUND
    livekit_stand_ins.AccessToken.assert_not_called()


def test_member_with_workspace_gets_tokens_for_that_workspace_only(scope):
    member = scope.member_of_b

    own = _token(member, scope.org, scope.b, scope.call_b)
    other = _token(member, scope.org, scope.b, scope.call_a)

    assert own.status_code == status.HTTP_200_OK
    assert own.data["result"]["token"] == LISTENER_JWT
    assert other.status_code == status.HTTP_404_NOT_FOUND


def test_admin_gets_no_token_when_the_run_agent_belongs_to_another_organization(scope):
    other_org = Organization.objects.create(name="Synthetic Agent Organization")
    other_admin = _org_user(other_org, Level.ADMIN, OrganizationRoles.ADMIN)
    other_workspace = _workspace(other_org, other_admin, "Listener agent org")
    foreign_call = _ongoing_call(other_org, other_workspace, "foreign")
    foreign_agent = foreign_call.test_execution.run_test.agent_definition
    _update_call_run(scope.call_a, agent_definition=foreign_agent)

    response = _token(scope.admin, scope.org, None, scope.call_a)

    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_admin_gets_no_token_for_a_run_without_an_agent(scope):
    _update_call_run(scope.call_a, agent_definition=None)

    response = _token(scope.admin, scope.org, None, scope.call_a)

    assert response.status_code == status.HTTP_404_NOT_FOUND
