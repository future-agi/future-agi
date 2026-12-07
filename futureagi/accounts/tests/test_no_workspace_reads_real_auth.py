"""Reads by a signed-in caller that authentication gave no workspace.

Every request here goes through the real middleware and the real bearer
authentication with an SSO (SAML) sign-in, which never creates a default
workspace. A Member or Viewer with no workspace membership reads nothing that
belongs to a workspace; an organization Admin with no workspace reads the
organization; a Member with a workspace reads as before.
"""

import json
import uuid

import pytest
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APIClient

from accounts.authentication import APIKeyAuthentication, generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.tests.test_no_workspace_requests import _assert_refused_without_data
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.models.prompt_base_template import PromptBaseTemplate
from model_hub.models.run_prompt import PromptTemplate
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution, TestExecution
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware import workspace_context as request_scope
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization_level,
    get_current_workspace,
    get_workspace_reads_closed,
)
from tracer.models.project import Project
from tracer.models.shared_link import SharedLink
from tracer.views.feed._permissions import get_accessible_project_ids

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_context(monkeypatch, settings):
    # Dataset optimisation and the error feed are licence-gated; the gate is
    # not what these tests check.
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)
    # The test settings leave the workspace context middleware out; these
    # requests run with it, in the same place as production (after the
    # authentication middleware).
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "tfc.middleware.workspace_context.WorkspaceContextMiddleware",
    ]
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def creator():
    """Creates the workspaces here. The account belongs to another
    organization, so no caller gains a membership through it."""
    elsewhere = Organization.objects.create(name=f"Creator {uuid.uuid4().hex[:6]}")
    return User.objects.create_user(
        email=f"creator-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-pass-123",
        name="creator",
        organization=elsewhere,
        organization_role=OrganizationRoles.OWNER,
    )


@pytest.fixture
def team(organization, creator):
    # The organization has no default workspace, so an SSO Admin with no
    # membership also resolves no workspace.
    return Workspace.no_workspace_objects.create(
        name=f"Team {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


@pytest.fixture
def identity_provider(organization):
    from saml2_auth.models import SAMLMetadataModel

    return SAMLMetadataModel.objects.create(
        id=str(uuid.uuid4()),
        organization=organization,
        is_enabled=True,
        identity_type=SAMLMetadataModel.IDENTITY_OKTA,
        relay_state=str(uuid.uuid4()),
    )


@pytest.fixture
def rows(organization, team):
    """One synthetic row of each read surface, all in ``team``."""
    agent = AgentDefinition.objects.create(
        agent_name="Synthetic agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+10000000000",
        inbound=True,
        description="Synthetic",
        organization=organization,
        workspace=team,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name="Synthetic scenario",
        source="synthetic",
        organization=organization,
        workspace=team,
    )
    run_test = RunTest.objects.create(
        name="Synthetic run",
        organization=organization,
        workspace=team,
        agent_definition=agent,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
    )
    prompt = PromptTemplate.no_workspace_objects.create(
        name="Synthetic prompt",
        organization=organization,
        workspace=team,
    )
    base_template = PromptBaseTemplate.no_workspace_objects.create(
        name="Synthetic base template",
        organization=organization,
        workspace=team,
        is_sample=False,
    )
    dataset = Dataset.no_workspace_objects.create(
        name="Synthetic dataset",
        organization=organization,
        workspace=team,
    )
    column = Column.no_workspace_objects.create(
        name="Synthetic output",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    optimization = OptimizeDataset.no_workspace_objects.create(
        name="Synthetic optimisation",
        column=column,
        organization=organization,
        workspace=team,
        optimizer_algorithm=OptimizeDataset.OptimizerAlgorithm.RANDOM_SEARCH,
        optimizer_config={"num_variations": 1},
        status=OptimizeDataset.StatusType.PENDING,
        optimize_type=OptimizeDataset.OptimizeType.TEMPLATE,
        environment=OptimizeDataset.EnvTypes.TRAINING,
        version="1.0",
    )
    project = Project.no_workspace_objects.create(
        name="Synthetic observe project",
        organization=organization,
        workspace=team,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    link_owner = _org_only_user(organization, Level.OWNER, OrganizationRoles.OWNER)
    shared_link = SharedLink.no_workspace_objects.create(
        resource_type="trace",
        resource_id=str(uuid.uuid4()),
        created_by=link_owner,
        organization=organization,
        workspace=team,
    )
    return {
        "shared_link": shared_link,
        "agent": agent,
        "scenario": scenario,
        "run_test": run_test,
        "execution": execution,
        "call": call,
        "prompt": prompt,
        "base_template": base_template,
        "optimization": optimization,
        "project": project,
    }


def _org_only_user(organization, level, role):
    user = User.objects.create_user(
        email=f"no-ws-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-pass-123",
        name="no-workspace",
        organization=organization,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    return user


def _sso_bearer(user, identity_provider):
    """An access token in the shape the SAML sign-in stores."""
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
        auth_origin=AuthTokenOrigin.SAML,
        scoped_organization=user.organization,
        origin_idp=identity_provider,
        # A new identity provider starts at generation 1.
        origin_idp_generation=1,
    )
    return generate_encrypted_message({"user_id": str(user.id), "id": str(row.id)})


def _client(user, identity_provider):
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {_sso_bearer(user, identity_provider)}",
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
    )
    return client


def _authenticated_request(user, identity_provider, path="/tracer/feed/issues/"):
    """A request the real bearer authentication has resolved."""
    django_request = RequestFactory().get(
        path,
        HTTP_AUTHORIZATION=f"Bearer {_sso_bearer(user, identity_provider)}",
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
    )
    request = Request(django_request, authenticators=[APIKeyAuthentication()])
    assert request.user == user
    return request


def _caller(kind, organization, team):
    if kind == "admin_no_workspace":
        return _org_only_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    if kind == "member_with_workspace":
        return _make_workspace_user(
            organization,
            team,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="with-workspace",
        )
    if kind == "viewer_no_workspace":
        return _org_only_user(
            organization, Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY
        )
    return _org_only_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)


def _list_reads(rows):
    """(path, row) pairs: each list read and the row it would show."""
    return [
        ("/simulate/scenarios/", rows["scenario"]),
        ("/simulate/run-tests/", rows["run_test"]),
        ("/simulate/agent-definitions/", rows["agent"]),
        ("/model-hub/prompt-templates/", rows["prompt"]),
        ("/model-hub/prompt-executions/?send_all=true", rows["prompt"]),
        ("/model-hub/prompt-base-templates/", rows["base_template"]),
        ("/model-hub/dataset-optimization/", rows["optimization"]),
        ("/tracer/shared-links/", rows["shared_link"]),
    ]


@pytest.mark.parametrize("kind", ["member_no_workspace", "viewer_no_workspace"])
def test_below_admin_with_no_workspace_reads_nothing(
    kind, organization, team, identity_provider, rows
):
    caller = _caller(kind, organization, team)
    client = _client(caller, identity_provider)

    # Requests below organization Admin without a workspace are refused: the
    # exact 403, its fixed message and code, and no row in the body.
    for path, _row in _list_reads(rows):
        _assert_refused_without_data(client.get(path), rows, path)

    scenario_id = rows["scenario"].id
    detail_paths = [
        f"/simulate/scenarios/{scenario_id}/",
        f"/simulate/run-tests/{rows['run_test'].id}/",
        f"/simulate/agent-definitions/{rows['agent'].id}/",
    ]
    for path in detail_paths:
        _assert_refused_without_data(client.get(path), rows, path)

    columns = client.get(
        "/simulate/scenarios/get-columns/",
        {"scenarios": json.dumps([str(scenario_id)])},
    )
    _assert_refused_without_data(columns, rows, "/simulate/scenarios/get-columns/")

    execution_id = rows["execution"].id
    call_id = rows["call"].id
    sdk_paths = [
        f"/sdk/api/v1/simulation/runs/?execution_id={execution_id}",
        f"/sdk/api/v1/simulation/runs/?call_execution_id={call_id}",
        f"/sdk/api/v1/simulation/metrics/?execution_id={execution_id}",
        f"/sdk/api/v1/simulation/metrics/?call_execution_id={call_id}",
        f"/sdk/api/v1/simulation/analytics/?execution_id={execution_id}",
        "/sdk/api/v1/simulation/runs/?run_test_name=Synthetic+run",
    ]
    for path in sdk_paths:
        _assert_refused_without_data(client.get(path), rows, path)


@pytest.mark.parametrize("kind", ["admin_no_workspace", "member_with_workspace"])
def test_admin_and_workspace_member_read_as_before(
    kind, organization, team, identity_provider, rows
):
    caller = _caller(kind, organization, team)
    client = _client(caller, identity_provider)

    for path, row in _list_reads(rows):
        response = client.get(path)
        assert response.status_code == 200, (path, response.content)
        assert str(row.id) in response.content.decode(), path

    for path in [
        f"/simulate/scenarios/{rows['scenario'].id}/",
        f"/simulate/run-tests/{rows['run_test'].id}/",
    ]:
        assert client.get(path).status_code == 200, path

    call_id = rows["call"].id
    metrics = client.get(f"/sdk/api/v1/simulation/metrics/?call_execution_id={call_id}")
    assert metrics.status_code == 200, metrics.content


@pytest.mark.parametrize(
    "kind, closed, level",
    [
        ("member_no_workspace", True, Level.MEMBER),
        ("admin_no_workspace", False, Level.ADMIN),
    ],
)
def test_the_middleware_clears_the_request_scope_at_request_end(
    kind, closed, level, organization, team, identity_provider, rows, monkeypatch
):
    """The middleware opens a scope for each request; authentication binds the
    flag and the level inside it, and both are reset when the response leaves."""
    seen = []
    close = request_scope.close_request_scope

    def recording_close(tokens):
        seen.append((get_workspace_reads_closed(), get_current_organization_level()))
        close(tokens)

    monkeypatch.setattr(request_scope, "close_request_scope", recording_close)
    caller = _caller(kind, organization, team)

    # An account path: below Admin, a request without a workspace is refused
    # anywhere else before the scope is bound.
    response = _client(caller, identity_provider).get("/accounts/user-info/")

    assert response.status_code < 500, response.content
    assert response.wsgi_request._workspace_scope_tokens
    # Bound inside the request, and seen by the middleware at its end ...
    assert seen == [(closed, level)]
    # ... then cleared, so nothing reaches the next request on this thread.
    assert not get_workspace_reads_closed()
    assert get_current_organization_level() is None
    assert get_current_workspace() is None


def test_error_feed_projects_follow_the_same_rule(
    organization, team, identity_provider, rows
):
    project_id = str(rows["project"].id)

    member = _caller("member_no_workspace", organization, team)
    # Refused on the feed itself; an account path still reads no project.
    request = _authenticated_request(member, identity_provider, "/accounts/user-info/")
    assert request.workspace is None
    assert get_accessible_project_ids(request) == []
    clear_workspace_context()

    admin = _caller("admin_no_workspace", organization, team)
    request = _authenticated_request(admin, identity_provider)
    assert request.workspace is None
    assert project_id in get_accessible_project_ids(request)
    clear_workspace_context()

    in_team = _caller("member_with_workspace", organization, team)
    request = _authenticated_request(in_team, identity_provider)
    assert request.workspace == team
    assert project_id in get_accessible_project_ids(request)


@pytest.mark.parametrize("kind", ["member_no_workspace", "member_elsewhere"])
def test_a_run_the_caller_may_not_read_refuses_the_trace_detail(
    kind, organization, team, identity_provider, rows, monkeypatch, creator
):
    """A denied run never falls back to the caller's own projects."""
    if kind == "member_elsewhere":
        elsewhere = Workspace.no_workspace_objects.create(
            name=f"Elsewhere {uuid.uuid4().hex[:6]}",
            organization=organization,
            is_active=True,
            created_by=creator,
        )
        caller = _caller("member_with_workspace", organization, elsewhere)
    else:
        caller = _caller(kind, organization, team)
    reads = []
    monkeypatch.setattr(
        "tracer.views.trace.read_trace_detail",
        lambda **kwargs: reads.append(kwargs["project_ids"]),
    )

    response = _client(caller, identity_provider).get(
        "/tracer/trace/voice_call_detail/",
        {
            "trace_id": str(uuid.uuid4()),
            "test_execution_id": str(rows["execution"].id),
        },
    )

    if kind == "member_no_workspace":
        # Below Admin without a workspace the request is refused outright.
        _assert_refused_without_data(response, rows, "/tracer/trace/voice_call_detail/")
    else:
        # A member of another workspace: the view's own answer.
        assert response.status_code == 404, response.content
    assert reads == []


def test_run_read_denied_tells_a_denied_run_from_a_readable_one(
    organization, team, identity_provider, rows
):
    from tracer.services.simulation_project import run_read_denied

    execution_id = rows["execution"].id
    call_id = rows["call"].id

    member = _caller("member_no_workspace", organization, team)
    request = _authenticated_request(member, identity_provider, "/accounts/user-info/")
    assert run_read_denied(request, test_execution_id=execution_id)
    assert run_read_denied(request, call_execution_id=call_id)
    clear_workspace_context()

    in_team = _caller("member_with_workspace", organization, team)
    request = _authenticated_request(in_team, identity_provider)
    assert not run_read_denied(request, test_execution_id=execution_id)
    assert not run_read_denied(request, call_execution_id=call_id)
    # No run named: nothing is denied.
    assert not run_read_denied(request)


def test_the_run_policy_does_not_fall_back_to_the_default_workspace(
    organization, identity_provider, creator
):
    Workspace.no_workspace_objects.create(
        name="Declined default",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=creator,
    )
    member = _caller("member_no_workspace", organization, None)

    response = _client(member, identity_provider).get("/simulate/api/run-policy/")

    _assert_refused_without_data(response, {}, "/simulate/api/run-policy/")


def test_the_workspace_user_list_does_not_fall_back_to_the_default_workspace(
    organization, identity_provider, creator
):
    Workspace.no_workspace_objects.create(
        name="Declined default",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=creator,
    )
    member = _caller("member_no_workspace", organization, None)

    response = _client(member, identity_provider).get("/accounts/user/list/")

    _assert_refused_without_data(response, {}, "/accounts/user/list/")
    assert member.email not in response.content.decode()
