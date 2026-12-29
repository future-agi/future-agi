"""The ``no_workspace_access`` mark in the workspace context.

Authentication binds the mark into the workspace context for a request it
marked: a caller below organization Admin with no usable workspace. While no
workspace is bound, ``objects`` and ``all_objects`` then return no row of a
model with a workspace field, and the scope helpers without a request match
no row. Only marked HTTP requests bind it: management commands, migrations,
Celery tasks, Temporal activities, the Django admin and every other request
read as before. All data here is synthetic.
"""

import uuid
from types import SimpleNamespace

import pytest
from django.contrib import admin
from django.db.models import Q
from django.http import HttpResponse
from django.test import RequestFactory
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.utils.workspace_scope import request_workspace_filter
from simulate.models.scenarios import Scenarios
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    WorkspaceContextMiddleware,
    clear_workspace_context,
    get_current_workspace,
    no_workspace_access_bound,
    restores_workspace_context,
    set_workspace_context,
    workspace_context,
)
from tfc.utils.base_viewset import no_workspace_q, withholds_workspace_rows

pytestmark = pytest.mark.django_db

SEATLESS = [
    pytest.param(Level.MEMBER, OrganizationRoles.MEMBER, id="member"),
    pytest.param(Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY, id="viewer"),
    pytest.param(Level.ADMIN, OrganizationRoles.WORKSPACE_ADMIN, id="sub_admin"),
]


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _org_user(organization, level, role, workspaces=()):
    user = User.objects.create_user(
        email=f"context-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="synthetic-pass-123",
        name="Synthetic Context User",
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


@pytest.fixture
def team(organization, user):
    return Workspace.no_workspace_objects.create(
        name=f"Synthetic team {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


@pytest.fixture
def scenario(organization, team):
    row = Scenarios.no_workspace_objects.create(
        name=f"Synthetic scenario {uuid.uuid4().hex[:6]}",
        source="synthetic",
        organization=organization,
        workspace=team,
    )
    clear_workspace_context()
    return row


def _visible(scenario):
    return Scenarios.objects.filter(id=scenario.id).exists()


def _authenticate(user, organization, workspace=None):
    """Run the real binding for a GET, as authentication does, on the
    workspace list: a route a member with no seat still reaches."""
    clear_workspace_context()
    headers = {"HTTP_X_ORGANIZATION_ID": str(organization.id)}
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    request = Request(APIRequestFactory().get("/accounts/workspace/list/", **headers))
    APIKeyAuthentication()._set_workspace_context(request, user)
    return request


def _bind_marked(organization):
    """What authentication binds for a marked request."""
    set_workspace_context(
        workspace=None, organization=organization, no_workspace_access=True
    )


@pytest.mark.parametrize("level, role", SEATLESS)
def test_a_marked_request_binds_the_mark_into_the_context(
    organization, scenario, level, role
):
    seatless = _org_user(organization, level, role)

    request = _authenticate(seatless, organization)

    assert request.workspace is None
    assert getattr(request, "no_workspace_access", False) is True
    assert no_workspace_access_bound()
    # Code reading the context workspace still sees None, never a stand-in.
    assert get_current_workspace() is None
    assert not _visible(scenario)


def test_other_requests_never_bind_the_mark(organization, user, team, scenario):
    seated = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,))
    _authenticate(seated, organization, team)
    assert not no_workspace_access_bound()
    assert get_current_workspace() == team
    assert _visible(scenario)

    # The Owner fixture has a seat in the default workspace.
    _authenticate(user, organization)
    assert not no_workspace_access_bound()

    # An Admin with no workspace at all: an organization-bound sign-in in an
    # organization with no default workspace resolves none, and is unmarked.
    bare = Organization.objects.create(name=f"Synthetic bare {uuid.uuid4().hex[:6]}")
    admin_user = _org_user(bare, Level.ADMIN, OrganizationRoles.ADMIN)
    clear_workspace_context()
    request = Request(APIRequestFactory().get("/model-hub/prompt-templates/"))
    request.auth_scope = SimpleNamespace(org_id=bare.id)
    APIKeyAuthentication()._set_workspace_context(request, admin_user)
    assert request.workspace is None
    assert not no_workspace_access_bound()


def test_a_marked_context_reads_no_workspace_row(organization, scenario):
    template = PromptTemplate.no_workspace_objects.create(
        name=f"Synthetic template {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=scenario.workspace,
    )
    version = PromptVersion.no_workspace_objects.create(
        original_template=template, template_version="v1"
    )
    _bind_marked(organization)

    assert not _visible(scenario)
    assert not Scenarios.all_objects.filter(id=scenario.id).exists()
    # The explicit unscoped manager is unchanged.
    assert Scenarios.no_workspace_objects.filter(id=scenario.id).exists()
    # A model with no workspace field is not narrowed by the context.
    assert PromptVersion.objects.filter(id=version.id).exists()
    # Scope helpers without a request match no row either.
    assert withholds_workspace_rows()
    assert no_workspace_q(None) == Q(pk__isnull=True)
    assert not PromptTemplate.no_workspace_objects.filter(
        request_workspace_filter(), id=template.id
    ).exists()


def test_a_workspace_bound_on_top_still_reads_it(organization, team, scenario):
    _bind_marked(organization)

    with workspace_context(team, organization=organization):
        assert _visible(scenario)
        # Dropping the workspace inside the block never opens the request.
        set_workspace_context(workspace=None)
        assert not _visible(scenario)

    # The block keeps the request's mark after it ends.
    assert no_workspace_access_bound()
    assert not _visible(scenario)


def test_dropping_the_workspace_keeps_an_unmarked_request_open(
    organization, team, scenario, user
):
    """A seated caller may drop the workspace to read organization-wide keys."""
    other = Workspace.no_workspace_objects.create(
        name=f"Synthetic other {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    set_workspace_context(
        workspace=other, organization=organization, no_workspace_access=False
    )
    assert not _visible(scenario)

    set_workspace_context(workspace=None)

    assert _visible(scenario)


def test_commands_tasks_and_activities_read_as_before(organization, scenario):
    # A management command or migration: no context at all.
    assert not no_workspace_access_bound()
    assert _visible(scenario)
    assert request_workspace_filter() == Q()

    # A Celery task.
    with workspace_context(None, organization=organization):
        assert not no_workspace_access_bound()
        assert _visible(scenario)

    # A Temporal activity (the binding tracer/utils/eval.py uses).
    set_workspace_context(workspace=None, organization=organization)
    assert not no_workspace_access_bound()
    assert _visible(scenario)


def test_the_django_admin_reads_as_before(organization, team):
    member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,))
    request = RequestFactory().get("/admin/accounts/workspacemembership/")
    # The admin signs in with a session; no API authentication runs.
    WorkspaceContextMiddleware(lambda r: HttpResponse()).process_request(request)

    model_admin = admin.site._registry[WorkspaceMembership]

    assert not no_workspace_access_bound()
    assert model_admin.get_queryset(request).filter(user=member).exists()


def test_request_end_clears_the_mark_for_the_next_request(organization, scenario):
    middleware = WorkspaceContextMiddleware(lambda r: HttpResponse())
    request = RequestFactory().get("/simulate/scenarios/")

    _bind_marked(organization)
    middleware.process_response(request, HttpResponse())
    assert not no_workspace_access_bound()

    _bind_marked(organization)
    middleware.process_exception(request, RuntimeError("synthetic"))
    assert not no_workspace_access_bound()

    # A request that starts where an interrupted request left the mark bound.
    _bind_marked(organization)
    middleware.process_request(request)
    assert not no_workspace_access_bound()
    assert _visible(scenario)


def test_restoring_the_callers_context_restores_the_mark(organization):
    @restores_workspace_context
    def binds_its_own():
        clear_workspace_context()
        assert not no_workspace_access_bound()

    _bind_marked(organization)
    binds_its_own()
    assert no_workspace_access_bound()

    clear_workspace_context()

    @restores_workspace_context
    def marks():
        _bind_marked(organization)

    marks()
    assert not no_workspace_access_bound()
