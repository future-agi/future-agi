"""Trace reads, relation fields and writes follow the caller's current access."""

import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.views import APIView

from accounts.authentication import _is_workspace_write_exempt_view
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.serializers.trace import TraceSerializer
from tracer.utils import request_authority
from tracer.utils.request_authority import project_queryset_for_request
from tracer.views import trace as trace_view
from tracer.views.trace import TraceView

pytestmark = [pytest.mark.django_db, pytest.mark.integration]

BULK_CREATE_URL = "/tracer/trace/bulk_create/"
EVAL_NAMES_URL = "/tracer/trace/get_eval_names/"
GRAPH_REFRESH_URL = "/tracer/trace/get_graph_methods/?refresh=true"
MEMBER_REMOVE_URL = "/accounts/organization/members/remove/"


@pytest.fixture
def selected(user, organization, workspace):
    return SimpleNamespace(user=user, organization=organization, workspace=workspace)


@pytest.fixture
def no_trace_mirror(monkeypatch):
    monkeypatch.setenv("CH25_TRACE_DUAL_WRITE", "false")


def _bulk_traces(project, *names):
    return {"traces": [{"project": str(project.id), "name": name} for name in names]}


@pytest.mark.parametrize(
    "state",
    [
        "missing_request",
        "no_org",
        "inactive_workspace",
        "inactive_user",
        "org_membership_removed",
    ],
)
def test_trace_reference_fields_need_current_scope(
    selected, project_version, trace_session, state
):
    references = {
        "project": project_version.project_id,
        "project_version": project_version.pk,
        "session": trace_session.pk,
    }
    context = {"request": selected}
    fields = TraceSerializer(context=context).fields
    for key, pk in references.items():
        assert fields[key].queryset.filter(pk=pk).exists()

    if state == "missing_request":
        context = {}
    elif state == "no_org":
        selected.organization = None
    elif state == "inactive_workspace":
        Workspace.no_workspace_objects.filter(pk=selected.workspace.pk).update(
            is_active=False,
        )
    elif state == "inactive_user":
        User.objects.filter(pk=selected.user.pk).update(is_active=False)
    else:
        OrganizationMembership.no_workspace_objects.filter(
            user=selected.user,
            organization=selected.organization,
        ).update(is_active=False)
    fields = TraceSerializer(context=context).fields
    assert all(not fields[key].queryset.exists() for key in references)


def test_only_current_default_workspace_includes_legacy_project(selected, project):
    Project.no_workspace_objects.filter(pk=project.pk).update(workspace=None)
    assert project_queryset_for_request(selected).filter(pk=project.pk).exists()
    other = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=selected.organization,
        created_by=selected.user,
    )
    default = selected.workspace
    selected.workspace = other
    assert not project_queryset_for_request(selected).filter(pk=project.pk).exists()

    Project.no_workspace_objects.filter(pk=project.pk).update(workspace=other)
    assert project_queryset_for_request(selected).filter(pk=project.pk).exists()
    selected.workspace = default
    assert not project_queryset_for_request(selected).filter(pk=project.pk).exists()


@pytest.mark.parametrize("role", ["owner", "member"])
def test_no_workspace_scope_reads_only_the_callers_own_workspaces(
    selected, organization, project, role
):
    """A request with no current workspace: an Owner reads every workspace of
    the request's organization, a Member none of them, and neither reads
    another organization's projects."""
    if role == "member":
        OrganizationMembership.no_workspace_objects.filter(
            user=selected.user, organization=organization
        ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
    other = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=organization,
        created_by=selected.user,
    )
    elsewhere = Project.no_workspace_objects.create(
        name="Second workspace project",
        organization=organization,
        workspace=other,
        model_type=project.model_type,
        trace_type="observe",
    )
    foreign = Project.no_workspace_objects.create(
        name="Other organization project",
        organization=Organization.objects.create(name="Other organization"),
        workspace=None,
        model_type=project.model_type,
        trace_type="observe",
    )
    selected.workspace = None

    visible = set(project_queryset_for_request(selected).values_list("id", flat=True))

    if role == "owner":
        assert {project.id, elsewhere.id} <= visible
    else:
        assert visible == set()
    assert foreign.id not in visible


def _requests_without_workspace(monkeypatch, organization):
    """Every later request names ``organization`` and no workspace, as
    authentication binds a session that has no workspace."""
    initial = APIView.initial

    def bound_initial(view, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        return initial(view, request, *args, **kwargs)

    monkeypatch.setattr(APIView, "initial", bound_initial)


def _client_for(person):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=person)
    return client


def _organization_member(organization):
    """A Member of ``organization`` who belongs to no workspace."""
    member = User.objects.create_user(
        email=f"trace-reader-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Trace Reader",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    return member


def _graph_body(project):
    return {
        "project_id": str(project.id),
        "filters": [],
        "interval": "day",
        "req_data_config": {"type": "SYSTEM_METRIC", "id": "latency"},
    }


def test_trace_reads_without_a_workspace_follow_the_callers_organization_role(
    user, organization, project, monkeypatch
):
    """With no workspace selected, an organization Owner reads a project of
    any workspace of the organization, a Member of the organization is
    refused, and neither can write traces."""
    other = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=organization,
        created_by=user,
    )
    elsewhere = Project.no_workspace_objects.create(
        name="Second workspace project",
        organization=organization,
        workspace=other,
        model_type=project.model_type,
        trace_type="observe",
    )
    member = _organization_member(organization)
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", Mock)
    _requests_without_workspace(monkeypatch, organization)
    owner_client = _client_for(user)
    member_client = _client_for(member)
    names_query = {"project_id": str(elsewhere.id)}
    name = f"bulk trace {uuid.uuid4().hex[:8]}"

    owner_read = owner_client.get(EVAL_NAMES_URL, names_query)
    member_read = member_client.get(EVAL_NAMES_URL, names_query)
    writes = [
        client.post(BULK_CREATE_URL, _bulk_traces(elsewhere, name), format="json")
        for client in (owner_client, member_client)
    ]

    assert owner_read.status_code == status.HTTP_200_OK, owner_read.json()
    assert member_read.status_code == status.HTTP_403_FORBIDDEN
    assert [write.status_code for write in writes] == [
        status.HTTP_403_FORBIDDEN,
        status.HTTP_403_FORBIDDEN,
    ]
    assert not Trace._base_manager.filter(name=name).exists()


def test_a_graph_read_without_a_workspace_schedules_no_exact_refresh(
    auth_client, user, organization, workspace, observe_project, monkeypatch
):
    """With a workspace, a refresh hands the graph reader the organization it
    schedules the exact refresh under. With no workspace, the Owner's read
    hands it no organization and no refresh: it schedules none and the graph
    is read on the request."""
    handed = []

    def graph_reader(**kwargs):
        handed.append(kwargs)
        return {
            "metric_name": "latency",
            "data": [],
            "query_complete": True,
            "query_status": "complete",
            "query_sampled": False,
        }

    monkeypatch.setattr(trace_view, "fetch_system_metric_graph_ch", graph_reader)
    monkeypatch.setattr(trace_view, "V2AnalyticsQueryService", Mock)
    monkeypatch.setattr(trace_view, "graph_execution_filters", lambda filters: filters)
    monkeypatch.setattr(trace_view, "graph_query_evidence", lambda **_kwargs: {})
    body = _graph_body(observe_project)

    scoped = auth_client.post(GRAPH_REFRESH_URL, body, format="json")
    _requests_without_workspace(monkeypatch, organization)
    unscoped = _client_for(user).post(GRAPH_REFRESH_URL, body, format="json")

    assert scoped.status_code == status.HTTP_200_OK, scoped.json()
    assert unscoped.status_code == status.HTTP_200_OK, unscoped.json()
    assert len(handed) == 2
    assert handed[0]["refresh"] is True
    assert handed[0]["organization_id"] == str(organization.id)
    assert handed[0]["workspace_id"] == str(workspace.id)
    assert handed[1]["refresh"] is False
    assert handed[1]["organization_id"] is None
    assert handed[1]["workspace_id"] is None


@pytest.mark.parametrize("method", ["patch", "delete"])
def test_existing_trace_requires_live_project(auth_client, trace, method):
    Project.no_workspace_objects.filter(pk=trace.project_id).update(deleted=True)
    previous_tags = trace.tags
    path = f"/tracer/trace/{trace.pk}/"
    if method == "patch":
        response = auth_client.patch(path, {"tags": ["reviewed"]}, format="json")
    else:
        response = auth_client.delete(path)
    assert response.status_code == 404
    trace.refresh_from_db()
    assert not trace.deleted
    assert trace.tags == previous_tags


@pytest.mark.parametrize("change", ["workspace_disabled", "org_membership_removed"])
def test_voice_detail_checks_current_authority_before_data_read(
    auth_client, selected, trace, monkeypatch, change
):
    if change == "workspace_disabled":
        Workspace.no_workspace_objects.filter(pk=selected.workspace.pk).update(
            is_active=False,
        )
    else:
        OrganizationMembership.no_workspace_objects.filter(
            user=selected.user,
            organization=selected.organization,
        ).update(is_active=False)
    reader = Mock()
    monkeypatch.setattr("tracer.views.trace.read_trace_detail", reader)
    response = auth_client.get(
        "/tracer/trace/voice_call_detail/", {"trace_id": str(trace.pk)}
    )
    assert response.status_code == 403
    reader.assert_not_called()
    assert not project_queryset_for_request(selected).exists()
    assert auth_client.get("/tracer/trace/get_properties/").status_code == 200


@pytest.mark.parametrize(
    ("action", "route", "read"),
    [
        ("get_graph_methods", "get_graph_methods/", True),
        ("compare_traces", "compare_traces/", True),
        ("list_traces", "list_traces/", True),
        ("bulk_create", "bulk_create/", False),
        ("create", "", False),
    ],
)
def test_viewer_access_by_resolved_post_action(selected, action, route, read):
    OrganizationMembership.no_workspace_objects.filter(
        user=selected.user,
        organization=selected.organization,
    ).update(level=Level.MEMBER, role=OrganizationRoles.MEMBER)
    membership = WorkspaceMembership.no_workspace_objects.filter(
        user=selected.user,
        workspace=selected.workspace,
    )
    membership.update(
        level=Level.WORKSPACE_VIEWER,
        role=OrganizationRoles.WORKSPACE_VIEWER,
    )
    selected.method = "POST"
    selected.resolver_match = resolve(f"/tracer/trace/{route}")
    assert _is_workspace_write_exempt_view(selected) is read
    view = TraceView()
    view.action = action
    if read:
        view.check_permissions(selected)
    else:
        with pytest.raises(PermissionDenied):
            view.check_permissions(selected)

    membership.update(is_active=False)
    with pytest.raises(PermissionDenied):
        view.check_permissions(selected)


def test_bulk_create_resolves_the_workspace_a_fixed_number_of_times(
    auth_client, project, no_trace_mirror, monkeypatch
):
    lookup = request_authority.current_request_workspace
    resolutions = []

    def counting_resolve(request):
        resolutions.append(request)
        return lookup(request)

    monkeypatch.setattr(
        request_authority, "current_request_workspace", counting_resolve
    )

    def lookups(size):
        resolutions.clear()
        names = [f"bulk trace {size}-{index}" for index in range(size)]
        with CaptureQueriesContext(connection) as queries:
            response = auth_client.post(
                BULK_CREATE_URL, _bulk_traces(project, *names), format="json"
            )
        assert response.status_code == 200, response.json()
        workspace_reads = sum(
            'FROM "accounts_workspace"' in query["sql"]
            for query in queries.captured_queries
        )
        return len(resolutions), workspace_reads

    # The first request pays any one-time lookups; compare two later ones.
    lookups(1)
    single = lookups(1)
    # Admission resolves the workspace once, and the write reads it once more
    # under the membership locks; neither grows with the number of traces.
    assert single[0] == 2
    assert single[1] > 0
    assert lookups(3) == single


@pytest.mark.parametrize("change", ["org_membership_removed", "workspace_disabled"])
def test_bulk_create_refuses_a_writer_whose_access_ends_before_the_write(
    auth_client, selected, project, no_trace_mirror, monkeypatch, change
):
    """Admission let the writer in; their access ends while the request is
    still checking its traces. The write reads access again under the
    membership locks, so no trace is created."""
    check_relations = trace_view._relation_id_key_error

    def access_ends_meanwhile(*args, **kwargs):
        if change == "org_membership_removed":
            OrganizationMembership.no_workspace_objects.filter(
                user=selected.user,
                organization=selected.organization,
            ).update(is_active=False)
        else:
            Workspace.no_workspace_objects.filter(pk=selected.workspace.pk).update(
                is_active=False,
            )
        return check_relations(*args, **kwargs)

    monkeypatch.setattr(trace_view, "_relation_id_key_error", access_ends_meanwhile)
    name = f"bulk trace {uuid.uuid4().hex[:8]}"

    response = auth_client.post(
        BULK_CREATE_URL, _bulk_traces(project, name), format="json"
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()
    assert not Trace._base_manager.filter(name=name).exists()


def test_bulk_create_reads_write_access_under_membership_share_locks(
    auth_client, project, no_trace_mirror
):
    name = f"bulk trace {uuid.uuid4().hex[:8]}"

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.post(
            BULK_CREATE_URL, _bulk_traces(project, name), format="json"
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert Trace._base_manager.filter(name=name).exists()
    share_locks = [
        query["sql"]
        for query in queries.captured_queries
        if "FOR SHARE" in query["sql"]
    ]
    assert any("accounts_organization_membership" in sql for sql in share_locks)
    assert any("accounts_workspacemembership" in sql for sql in share_locks)


def test_member_removal_locks_the_membership_row_for_update(
    auth_client, organization, workspace
):
    """Removing a member locks their organization membership row FOR UPDATE,
    the row a trace write reads FOR SHARE, so the two take turns."""
    member = User.objects.create_user(
        email=f"trace-member-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Trace Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=member,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        is_active=True,
        organization_membership=membership,
    )

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.delete(
            MEMBER_REMOVE_URL, {"user_id": str(member.id)}, format="json"
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert any(
        'FROM "accounts_organization_membership"' in query["sql"]
        and "FOR UPDATE" in query["sql"]
        for query in queries.captured_queries
    )
    membership.refresh_from_db()
    assert membership.is_active is False
