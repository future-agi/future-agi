"""Run-test lookups by id answer within the caller's workspace.

The ALK start-execution route, the run-test PATCH and the run-test components
PATCH find a run test by its id within the caller's organization and the
workspace bound on the request (``run_test_workspace_filter``). A member whose
request has workspace W1 bound gets not-found for a run test of workspace W2 in
the same organization, and the request changes nothing. The same request for a
run test of W1 is answered as usual.

The model managers also narrow reads to the workspace bound in the request
context. ``_call`` leaves that context unbound, so each answer depends on the
lookup's own workspace filter.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from simulate.models import RunTest
from simulate.models.test_execution import TestExecution as SimTestExecution
from simulate.views.alk_simulate_ingestion import ALKSimulateIngestionViewSet
from simulate.views.run_test import RunTestComponentsUpdateView, RunTestDetailView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

_ALK_START = ALKSimulateIngestionViewSet.as_view({"post": "start_test_execution"})
_RUN_TEST_DETAIL = RunTestDetailView.as_view()
_RUN_TEST_COMPONENTS = RunTestComponentsUpdateView.as_view()


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Lookup scope {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


def _member(organization, workspace):
    """A synthetic organization Member seated in ``workspace`` only."""
    user = User.objects.create_user(
        email=f"lookup-scope-{uuid.uuid4().hex[:8]}@example.invalid",
        password="Synthetic-scope-password-1",
        name="Synthetic Lookup Scope Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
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


def _run_test(organization, workspace, label):
    return RunTest.no_workspace_objects.create(
        name=f"Lookup scope run test {label}",
        organization=organization,
        workspace=workspace,
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
        enable_tool_evaluation=True,
    )


@pytest.fixture
def scope(organization, user):
    """Workspaces W1 and W2 of one organization, a run test in each, and a
    member seated in W1."""
    w1 = _workspace(organization, user, "W1")
    w2 = _workspace(organization, user, "W2")
    return SimpleNamespace(
        organization=organization,
        w1=w1,
        member=_member(organization, w1),
        own=_run_test(organization, w1, "W1"),
        other=_run_test(organization, w2, "W2"),
    )


def _call(view, method, scope, data, **kwargs):
    """``method`` on ``view`` from the W1 member, with the organization and W1
    bound on the request as authentication binds them.

    The workspace context the model managers read is left unbound, so the
    run-test lookup is narrowed by the view's own workspace filter alone.
    """
    request = getattr(APIRequestFactory(), method)("/simulate/", data, format="json")
    request.organization = scope.organization
    request.workspace = scope.w1
    force_authenticate(request, user=scope.member)
    clear_workspace_context()
    try:
        return view(request, **kwargs)
    finally:
        clear_workspace_context()


def _state(run_test):
    """What these requests could change on ``run_test``, as stored."""
    run_test.refresh_from_db()
    return (
        run_test.name,
        run_test.enable_tool_evaluation,
        run_test.updated_at,
        SimTestExecution.no_workspace_objects.filter(run_test=run_test).count(),
    )


def _alk_start_body():
    # A simulator agent that does not exist: once the run test is found, the
    # request is refused before a test execution is created.
    return {"simulator_agent_id": str(uuid.uuid4())}


# ---------------------------------------------------------------------------
# ALK start test execution
# ---------------------------------------------------------------------------


def test_alk_start_answers_not_found_for_a_run_test_of_another_workspace(scope):
    before = _state(scope.other)

    response = _call(
        _ALK_START, "post", scope, _alk_start_body(), run_test_id=str(scope.other.id)
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert _state(scope.other) == before


def test_alk_start_finds_a_run_test_of_the_callers_workspace(scope):
    response = _call(
        _ALK_START, "post", scope, _alk_start_body(), run_test_id=str(scope.own.id)
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "Simulator agent" in str(response.data)
    assert not SimTestExecution.no_workspace_objects.filter(run_test=scope.own).exists()


# ---------------------------------------------------------------------------
# Run-test PATCH
# ---------------------------------------------------------------------------


def test_run_test_patch_answers_not_found_for_a_run_test_of_another_workspace(scope):
    before = _state(scope.other)

    response = _call(
        _RUN_TEST_DETAIL,
        "patch",
        scope,
        {"name": "Renamed"},
        run_test_id=scope.other.id,
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert _state(scope.other) == before
    assert scope.other.name == "Lookup scope run test W2"


def test_run_test_patch_updates_a_run_test_of_the_callers_workspace(scope):
    response = _call(
        _RUN_TEST_DETAIL, "patch", scope, {"name": "Renamed"}, run_test_id=scope.own.id
    )

    assert response.status_code == status.HTTP_200_OK
    scope.own.refresh_from_db()
    assert scope.own.name == "Renamed"


# ---------------------------------------------------------------------------
# Run-test components PATCH
# ---------------------------------------------------------------------------


def test_components_patch_answers_not_found_for_a_run_test_of_another_workspace(scope):
    before = _state(scope.other)

    response = _call(
        _RUN_TEST_COMPONENTS,
        "patch",
        scope,
        {"enable_tool_evaluation": False},
        run_test_id=scope.other.id,
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert _state(scope.other) == before
    assert scope.other.enable_tool_evaluation is True


def test_components_patch_updates_a_run_test_of_the_callers_workspace(scope):
    response = _call(
        _RUN_TEST_COMPONENTS,
        "patch",
        scope,
        {"enable_tool_evaluation": False},
        run_test_id=scope.own.id,
    )

    assert response.status_code == status.HTTP_200_OK
    scope.own.refresh_from_db()
    assert scope.own.enable_tool_evaluation is False
