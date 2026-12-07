"""The model managers and a request with an organization but no workspace.

Authentication records, in the request context, whether such a request is
below organization Admin. Then ``objects`` and ``all_objects`` return no row
of a model with a workspace field. Code outside a request never records it,
so management commands, migrations, Celery tasks, Temporal activities and the
Django admin read as before.
"""

import contextvars
import uuid

import pytest
from django.contrib import admin
from django.http import HttpResponse
from django.test import RequestFactory

from accounts.models.organization import Organization
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.models.scenarios import Scenarios
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    WorkspaceContextMiddleware,
    clear_workspace_context,
    close_request_scope,
    get_current_organization_level,
    get_workspace_reads_closed,
    open_request_scope,
    set_workspace_context,
    workspace_context,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture
def creator():
    """Creates the workspaces here. The account belongs to another
    organization, so no reader here gains a membership through it."""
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
    return Workspace.no_workspace_objects.create(
        name=f"Team {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


@pytest.fixture
def scenario(organization, team):
    return Scenarios.no_workspace_objects.create(
        name="Synthetic scenario",
        source="synthetic",
        organization=organization,
        workspace=team,
    )


def _visible(scenario):
    return Scenarios.objects.filter(id=scenario.id).exists()


def _bind_closed_request(organization):
    """What authentication binds for a Member with no workspace."""
    set_workspace_context(
        workspace=None,
        organization=organization,
        organization_level=Level.MEMBER,
        reads_closed=True,
    )


def test_a_closed_request_reads_no_workspace_row(organization, scenario):
    _bind_closed_request(organization)

    assert not _visible(scenario)
    assert not Scenarios.all_objects.filter(id=scenario.id).exists()
    # The explicit unscoped manager is unchanged.
    assert Scenarios.no_workspace_objects.filter(id=scenario.id).exists()


def test_a_closed_request_still_reads_inside_a_bound_workspace(
    organization, team, scenario
):
    _bind_closed_request(organization)

    with workspace_context(team, organization=organization):
        assert _visible(scenario)

    # The block keeps the request's flag after it ends.
    assert get_workspace_reads_closed()
    assert get_current_organization_level() == Level.MEMBER


def test_dropping_the_workspace_for_a_moment_keeps_an_open_request_open(
    organization, team, scenario, creator
):
    """A Member with a workspace may drop it to read organization-wide keys."""
    other = Workspace.no_workspace_objects.create(
        name=f"Other {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_active=True,
        created_by=creator,
    )
    set_workspace_context(
        workspace=other,
        organization=organization,
        organization_level=Level.MEMBER,
        reads_closed=False,
    )
    assert not _visible(scenario)

    set_workspace_context(workspace=None)

    assert _visible(scenario)


def test_a_management_command_or_migration_reads_as_before(scenario):
    # No request context at all.
    assert not get_workspace_reads_closed()
    assert _visible(scenario)


def test_a_celery_task_reads_as_before(organization, scenario):
    with workspace_context(None, organization=organization):
        assert _visible(scenario)


def test_a_temporal_activity_reads_as_before(organization, scenario):
    # The binding activities use (tracer/utils/eval.py).
    set_workspace_context(workspace=None, organization=organization)

    assert _visible(scenario)


def test_the_django_admin_reads_as_before(organization, team):
    member = _make_workspace_user(
        organization,
        team,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="admin-list",
    )
    request = RequestFactory().get("/admin/accounts/workspacemembership/")
    # The admin signs in with a session; no API authentication runs.
    WorkspaceContextMiddleware(lambda r: HttpResponse()).process_request(request)

    model_admin = admin.site._registry[WorkspaceMembership]

    assert model_admin.get_queryset(request).filter(user=member).exists()


def test_request_end_clears_the_flag_for_the_next_request_on_the_thread(
    organization, scenario
):
    middleware = WorkspaceContextMiddleware(lambda r: HttpResponse())
    request = RequestFactory().get("/simulate/scenarios/")

    _bind_closed_request(organization)
    middleware.process_response(request, HttpResponse())
    assert not get_workspace_reads_closed()
    assert get_current_organization_level() is None

    _bind_closed_request(organization)
    middleware.process_exception(request, RuntimeError("synthetic"))
    assert not get_workspace_reads_closed()

    # A request that starts on a thread a cancelled request left bound.
    _bind_closed_request(organization)
    middleware.process_request(request)
    assert not get_workspace_reads_closed()
    assert _visible(scenario)


def test_the_request_scope_token_is_reset_at_request_end(organization, scenario):
    middleware = WorkspaceContextMiddleware(lambda r: HttpResponse())
    request = RequestFactory().get("/simulate/scenarios/")

    middleware.process_request(request)
    tokens = request._workspace_scope_tokens
    assert len(tokens) == 2
    _bind_closed_request(organization)  # what authentication binds
    assert not _visible(scenario)

    middleware.process_exception(request, RuntimeError("synthetic"))
    # The response after an exception resets the same, already used, tokens.
    middleware.process_response(request, HttpResponse())

    assert not get_workspace_reads_closed()
    assert get_current_organization_level() is None
    assert _visible(scenario)
    # The clear alone leaves the same values, so check the tokens: each one
    # was reset at request end, and a token can be reset only once.
    for token in tokens:
        with pytest.raises(RuntimeError):
            token.var.reset(token)


def test_close_request_scope_ignores_tokens_from_another_context(organization):
    tokens = contextvars.copy_context().run(open_request_scope)
    _bind_closed_request(organization)

    close_request_scope(tokens)

    assert not get_workspace_reads_closed()


def test_a_mid_request_workspace_drop_stays_closed_for_a_closed_request(
    organization, team, scenario
):
    """The flag, not the live workspace, decides: dropping or rebinding the
    workspace mid-request never opens a closed request."""
    _bind_closed_request(organization)
    with workspace_context(team, organization=organization):
        set_workspace_context(workspace=None)
        assert not _visible(scenario)
    assert not _visible(scenario)
