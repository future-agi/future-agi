"""Route by route reads for an organization member with no workspace seat.

Authentication marks a request by a caller below organization Admin who has
no seat in a workspace of the organization. Every data route here answers that
caller 403 with the code ``no_workspace_access`` before its view runs; only
the routes on the allowlist in accounts.no_workspace_access answer, each as
before. The mark is also bound into the workspace context, and a marked
request reads no row of any workspace through the model managers, the
request-bound filters or a project scope helper, which the scope tests below
check with a marked request on an allowlisted route. A member seated in a
workspace still reads that workspace, an organization Admin or Owner with no
workspace still reads every workspace, and reads with no request, as in
tasks, are unchanged. All data here is synthetic.

Routes whose rows come from ClickHouse are checked at the PostgreSQL project
scope they hand to ClickHouse: the read itself is replaced by a stand-in that
records that scope.
"""

import json
import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from model_hub.models.ai_model import AIModel
from model_hub.models.annotation_queues import AnnotationQueue
from model_hub.models.choices import (
    AnnotationTypeChoices,
    DataTypeChoices,
    SourceChoices,
)
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.develop_dataset import Column, Dataset, KnowledgeBaseFile
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.views.annotation_queues import AnnotationQueueViewSet
from model_hub.views.develop_dataset import (
    GetColumnDetailView,
    GetDatasetsNamesView,
    GetDatasetsView,
    GetDatasetTableView,
    ListKnowledgeBaseDetailsView,
)
from model_hub.views.prompt_labels import PromptLabelViewSet
from model_hub.views.prompt_metrics import (
    FetchPromptMetricsSpanView,
    FetchPromptObserveMetricsView,
)
from model_hub.views.prompt_template import PromptTemplateViewSet
from simulate.models.agent_definition import AgentDefinition
from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.views.scenarios import ScenariosListView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.project import Project
from tracer.models.shared_link import (
    AccessType,
    ResourceType,
    SharedLink,
    SharedLinkAccess,
)
from tracer.models.trace_session import TraceSession
from tracer.selectors.eval_tasks.scope import eval_tasks_in_scope
from tracer.utils.workspace_scope import project_queryset_for_request
from tracer.views import annotation as annotation_views
from tracer.views import dataset as tracer_dataset_views
from tracer.views import observation_span as span_views
from tracer.views import project_version as version_views
from tracer.views import span_attributes as attribute_views
from tracer.views import trace as trace_views
from tracer.views import trace_session as session_views
from tracer.views.annotation import GetAnnotationLabelsView
from tracer.views.eval_task import EvalTaskView
from tracer.views.feed._permissions import get_accessible_project_ids
from tracer.views.monitor import UserAlertMonitorView
from tracer.views.project import ProjectView
from tracer.views.trace import TraceView, UsersView

pytestmark = pytest.mark.django_db

PASSWORD = "testpassword123"

SEATLESS = [
    pytest.param(Level.MEMBER, OrganizationRoles.MEMBER, id="member"),
    pytest.param(Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY, id="viewer"),
    # The older stored organization row ("workspace_admin", 8), which reads
    # as Member: below organization Admin.
    pytest.param(Level.ADMIN, OrganizationRoles.WORKSPACE_ADMIN, id="sub_admin"),
]
SEATLESS_LEVELS = [param.values for param in SEATLESS]
READERS = ["admin", "owner"]


@pytest.fixture(autouse=True)
def _ungated(monkeypatch):
    # Licence gates are not what these tests check.
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


def _marker(label):
    return f"Synthetic {label} {uuid.uuid4().hex[:12]}"


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with seats in ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"route-seat-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Synthetic Seat User",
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


def _workspace_rows(organization, owner, label):
    """One synthetic row of each surface read here, in a new workspace."""
    workspace = Workspace.no_workspace_objects.create(
        name=_marker(f"workspace {label}"),
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=owner,
    )
    row = SimpleNamespace(workspace=workspace)
    row.project = Project.no_workspace_objects.create(
        name=_marker(f"project {label}"),
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    row.session = TraceSession.objects.create(
        project=row.project, name=_marker(f"session {label}"), bookmarked=False
    )
    row.eval_task = EvalTask.no_workspace_objects.create(
        project=row.project,
        name=_marker(f"eval task {label}"),
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        status=EvalTaskStatus.PENDING,
    )
    row.dataset = Dataset.no_workspace_objects.create(
        name=_marker(f"dataset {label}"),
        organization=organization,
        workspace=workspace,
        user=owner,
    )
    row.column = Column.no_workspace_objects.create(
        name=_marker(f"column {label}"),
        dataset=row.dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    Dataset.no_workspace_objects.filter(pk=row.dataset.pk).update(
        column_order=[str(row.column.id)]
    )
    row.knowledge_base = KnowledgeBaseFile.no_workspace_objects.create(
        name=_marker(f"knowledge base {label}"),
        organization=organization,
        workspace=workspace,
    )
    row.scenario = Scenarios.no_workspace_objects.create(
        name=_marker(f"scenario {label}"),
        source="synthetic",
        organization=organization,
        workspace=workspace,
    )
    row.template = PromptTemplate.no_workspace_objects.create(
        name=_marker(f"template {label}"),
        organization=organization,
        workspace=workspace,
        created_by=owner,
    )
    row.config_marker = _marker(f"prompt config {label}")
    row.version = PromptVersion.no_workspace_objects.create(
        original_template=row.template,
        template_version=f"v-{uuid.uuid4().hex[:12]}",
        prompt_config_snapshot={"marker": row.config_marker},
    )
    row.queue = AnnotationQueue.no_workspace_objects.create(
        name=_marker(f"queue {label}"),
        organization=organization,
        workspace=workspace,
    )
    # Archived: soft-deleted, read only through ``all_objects``.
    AnnotationQueue.no_workspace_objects.filter(pk=row.queue.pk).update(deleted=True)
    row.label = AnnotationsLabels.no_workspace_objects.create(
        name=_marker(f"label {label}"),
        type=AnnotationTypeChoices.TEXT.value,
        organization=organization,
        workspace=workspace,
    )
    return row


def _shared_rows(organization, owner, default):
    """A tracer project, a dataset and a prompt template in the organization's
    default workspace and with no workspace, by name: rows a caller reading
    the default workspace would see."""
    shared = SimpleNamespace(projects=[], datasets=[], templates=[])
    for label, workspace in (("default", default), ("unassigned", None)):
        clear_workspace_context()
        shared.projects.append(
            Project.no_workspace_objects.create(
                name=_marker(f"project {label}"),
                organization=organization,
                workspace=workspace,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            ).name
        )
        shared.datasets.append(
            Dataset.no_workspace_objects.create(
                name=_marker(f"dataset {label}"),
                organization=organization,
                workspace=workspace,
                user=owner,
            ).name
        )
        shared.templates.append(
            PromptTemplate.no_workspace_objects.create(
                name=_marker(f"template {label}"),
                organization=organization,
                workspace=workspace,
                created_by=owner,
            ).name
        )
    return shared


@pytest.fixture
def rows(organization, user, workspace):
    """Two workspaces of one organization with every surface's rows, an
    organization Admin with no seat, and a Member seated in workspace ``a``.
    ``user`` (the Owner) has a seat in the default workspace only, and
    ``shared`` names rows in the default workspace and with no workspace."""
    clear_workspace_context()
    scope = SimpleNamespace(org=organization, owner=user, default=workspace)
    scope.admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    scope.a = _workspace_rows(organization, user, "a")
    scope.b = _workspace_rows(organization, user, "b")
    scope.shared = _shared_rows(organization, user, workspace)
    scope.seated = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (scope.a.workspace,)
    )
    clear_workspace_context()
    yield scope
    clear_workspace_context()


def _signed_in_client(user, organization, workspace=None):
    """Sign in through /accounts/token/ and send the organization, and the
    workspace when one is given."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _seatless_client(rows, level, role):
    return _signed_in_client(_org_user(rows.org, level, role), rows.org)


def _get(client, path, data=None):
    """GET through the real authentication. The context it binds is cleared
    afterwards, as the request-end middleware does."""
    try:
        return client.get(path, data or {})
    finally:
        clear_workspace_context()


def _unmarked_get(view, path, user, organization, data=None, **view_kwargs):
    """GET ``view`` the way an Admin or Owner with no workspace reaches it:
    the organization resolved, no workspace and no mark."""
    clear_workspace_context()
    request = APIRequestFactory().get(path, data or {})
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    try:
        return view(request, **view_kwargs)
    finally:
        clear_workspace_context()


def _signed_in_request(user, organization, workspace=None):
    """A GET as authentication leaves it, with its context bound.

    It goes to the workspace list, a route a member with no seat still
    reaches, so a marked request gets through and the scope it binds is what
    the test reads."""
    path = "/accounts/workspace/list/"
    clear_workspace_context()
    headers = {"HTTP_X_ORGANIZATION_ID": str(organization.id)}
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    request = Request(APIRequestFactory().get(path, **headers))
    APIKeyAuthentication()._set_workspace_context(request, user)
    request.user = user
    return request


def _no_workspace_request(user, organization):
    """A request that resolved the organization and no workspace, unmarked."""
    clear_workspace_context()
    return SimpleNamespace(user=user, organization=organization, workspace=None)


def _text(response):
    if getattr(response, "streaming", False):
        return b"".join(response.streaming_content).decode()
    if hasattr(response, "data") and not getattr(response, "is_rendered", True):
        return json.dumps(response.data, default=str)
    return response.content.decode()


def _shows(response, *markers):
    body = _text(response)
    return all(str(marker) in body for marker in markers)


def _shows_none(response, *markers):
    body = _text(response)
    return not any(str(marker) in body for marker in markers)


def _refused(response, *markers):
    """Whether ``response`` is the ``no_workspace_access`` 403 and names none
    of ``markers``."""
    return (
        response.status_code == status.HTTP_403_FORBIDDEN
        and response.json().get("code") == NO_WORKSPACE_ACCESS_CODE
        and _shows_none(response, *markers)
    )


def _ids(queryset):
    return {str(row_id) for row_id in queryset.values_list("id", flat=True)}


def _shared_projects(rows):
    """The seeded projects in the default workspace and in no workspace."""
    default, unassigned = (
        Project.no_workspace_objects.get(name=name) for name in rows.shared.projects
    )
    return default, unassigned


def _default_member_request(rows):
    """A request by a member seated only in the default workspace, there."""
    member = _org_user(
        rows.org, Level.MEMBER, OrganizationRoles.MEMBER, (rows.default,)
    )
    return _signed_in_request(member, rows.org, rows.default)


# --- user-info ------------------------------------------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_user_info_names_no_workspace_for_a_seatless_caller(rows, level, role):
    client = _seatless_client(rows, level, role)

    response = _get(client, "/accounts/user-info/")

    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    assert body["organization"]["id"] == str(rows.org.id)
    assert body["default_workspace_id"] is None
    assert body["default_workspace_name"] is None
    assert body["default_workspace_role"] is None
    assert body["ws_level"] is None


def test_user_info_still_names_a_seated_members_workspace(rows):
    client = _signed_in_client(rows.seated, rows.org, rows.a.workspace)

    response = _get(client, "/accounts/user-info/")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["default_workspace_id"] == str(rows.a.workspace.id)


# --- tracer projects ------------------------------------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_tracer_projects(rows, level, role):
    client = _seatless_client(rows, level, role)
    names = (rows.a.project.name, rows.b.project.name, *rows.shared.projects)

    listed = _get(client, "/tracer/project/")
    project_ids = _get(client, "/tracer/project/list_project_ids/")
    detail = _get(client, f"/tracer/project/{rows.a.project.id}/")

    assert _refused(listed, *names), listed.content
    assert _refused(project_ids, *names), project_ids.content
    assert _refused(detail, *names), detail.content


def test_a_seated_member_reads_their_workspaces_tracer_projects(rows):
    client = _signed_in_client(rows.seated, rows.org, rows.a.workspace)

    listed = _get(client, "/tracer/project/")
    detail = _get(client, f"/tracer/project/{rows.a.project.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert _shows(listed, rows.a.project.name)
    assert _shows_none(listed, rows.b.project.name)
    assert detail.status_code == status.HTTP_200_OK, detail.content


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_a_users_code_example(rows, level, role):
    client = _seatless_client(rows, level, role)

    response = _get(
        client,
        "/tracer/users/get_code_example/",
        {"project_id": str(rows.a.project.id)},
    )

    assert _refused(response, rows.a.project.name), response.content


def test_a_seated_member_gets_the_users_code_example(rows):
    client = _signed_in_client(rows.seated, rows.org, rows.a.workspace)

    response = _get(
        client,
        "/tracer/users/get_code_example/",
        {"project_id": str(rows.a.project.id)},
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _shows(response, rows.a.project.name)


@pytest.mark.parametrize("reader", READERS)
def test_admin_and_owner_without_a_workspace_read_every_tracer_project(rows, reader):
    user = getattr(rows, reader)
    names = (rows.a.project.name, rows.b.project.name)

    listed = _unmarked_get(
        ProjectView.as_view({"get": "list"}), "/tracer/project/", user, rows.org
    )
    project_ids = _unmarked_get(
        ProjectView.as_view({"get": "list_project_ids"}),
        "/tracer/project/list_project_ids/",
        user,
        rows.org,
    )

    assert listed.status_code == status.HTTP_200_OK, listed.data
    assert _shows(listed, *names)
    assert project_ids.status_code == status.HTTP_200_OK, project_ids.data
    assert _shows(project_ids, *names)


# --- tracer reads that go on to ClickHouse ----------------------------------


def _record_trace_scope(monkeypatch):
    """Replace the ClickHouse trace read; record the projects it was given."""
    seen = []

    def read(self, request, project_id, validated_data, analytics, **kwargs):
        seen.append({str(pid) for pid in kwargs.get("org_project_ids") or ()})
        return Response({"status": True, "result": {"table": []}})

    monkeypatch.setattr(TraceView, "_list_traces_of_session_clickhouse", read)
    monkeypatch.setattr(trace_views, "V2AnalyticsQueryService", lambda *a, **k: None)
    return seen


def _record_user_scope(monkeypatch):
    """Replace the Users list reader; record the projects it was given."""
    seen = []

    class Manager:
        def __init__(self, *, allowed_project_ids, **kwargs):
            self.scoped_project_ids = [str(pid) for pid in allowed_project_ids]
            self.search = kwargs.get("search")
            self.filters = kwargs.get("filters", [])
            self.sort_params = kwargs.get("sort_params", [])
            seen.append(set(self.scoped_project_ids))

        def list_payload(self, **kwargs):
            return {"table": [], "total_count": 0}

        def list_cursor_payload(self, **kwargs):
            return SimpleNamespace(payload={}, has_more=False)

        def iter_export_csv(self, **kwargs):
            yield "user_id\n"

    monkeypatch.setattr(trace_views, "UsersListManager", Manager)
    return seen


TRACES_OF_SESSION = "/tracer/trace/list_traces_of_session/"


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_traces(rows, monkeypatch, level, role):
    seen = _record_trace_scope(monkeypatch)
    client = _seatless_client(rows, level, role)

    # No project_id: the organization-wide mode of the cross-project pages.
    response = _get(client, TRACES_OF_SESSION)

    assert _refused(response), response.content
    # Refused before the view: no read was made.
    assert seen == []


def test_traces_of_session_scope_follows_workspace_and_admin_rules(rows, monkeypatch):
    seen = _record_trace_scope(monkeypatch)
    projects = {str(rows.a.project.id), str(rows.b.project.id)}

    seated = _signed_in_client(rows.seated, rows.org, rows.a.workspace)
    assert _get(seated, TRACES_OF_SESSION).status_code == status.HTTP_200_OK
    assert seen[-1] & projects == {str(rows.a.project.id)}

    for reader in READERS:
        response = _unmarked_get(
            TraceView.as_view({"get": "list_traces_of_session"}),
            TRACES_OF_SESSION,
            getattr(rows, reader),
            rows.org,
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert projects <= seen[-1]


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_users_list_and_export(
    rows, monkeypatch, level, role
):
    seen = _record_user_scope(monkeypatch)
    client = _seatless_client(rows, level, role)

    listed = _get(client, "/tracer/users/")
    exported = _get(client, "/tracer/users/", {"export": "true"})

    assert _refused(listed), listed.content
    assert _refused(exported), exported.content
    assert seen == []


def test_users_scope_follows_workspace_and_admin_rules(rows, monkeypatch):
    seen = _record_user_scope(monkeypatch)
    projects = {str(rows.a.project.id), str(rows.b.project.id)}

    seated = _signed_in_client(rows.seated, rows.org, rows.a.workspace)
    for data in ({}, {"export": "true"}):
        assert _get(seated, "/tracer/users/", data).status_code == status.HTTP_200_OK
        assert seen[-1] & projects == {str(rows.a.project.id)}

    for reader in READERS:
        for data in ({}, {"export": "true"}):
            response = _unmarked_get(
                UsersView.as_view(),
                "/tracer/users/",
                getattr(rows, reader),
                rows.org,
                data,
            )
            assert response.status_code == status.HTTP_200_OK
            assert projects <= seen[-1]


# --- tracer project scope helpers ------------------------------------------


def _project_view(request):
    view = ProjectView()
    view.request = request
    view.kwargs = {}
    return view._project_scope_queryset()


def _eval_task_view(request):
    view = EvalTaskView()
    view.request = request
    view.kwargs = {}
    return view


def _monitor_view(request):
    view = UserAlertMonitorView()
    view.request = request
    view.kwargs = {}
    return view


# Each request-bound project scope a tracer route reads through, as a
# function from a request to the projects it reaches.
PROJECT_SCOPES = {
    "traces_and_users": trace_views._project_queryset_for_request,
    "sessions": session_views._project_queryset_for_request,
    "spans": lambda request: Project.no_workspace_objects.filter(
        span_views._project_workspace_scope_q(request, project_prefix="")
    ),
    "project_version_runs": lambda request: Project.no_workspace_objects.filter(
        version_views._project_workspace_scope_q(request, project_prefix="")
    ),
    "annotations": lambda request: Project.no_workspace_objects.filter(
        annotation_views._project_workspace_scope_q(request, project_prefix="")
    ),
    "span_attributes": project_queryset_for_request,
    "projects": _project_view,
    "eval_tasks": lambda request: _eval_task_view(request)._scope_project_queryset(
        Project.no_workspace_objects.all()
    ),
    "monitors": lambda request: _monitor_view(request)._visible_observe_projects(),
    "error_feed": lambda request: Project.no_workspace_objects.filter(
        id__in=get_accessible_project_ids(request)
    ),
}


#: Project scopes that read only the request's own workspace, without the
#: organization's projects in no workspace.
OWN_WORKSPACE_ONLY_SCOPES = {"error_feed"}


@pytest.mark.parametrize("scope_name", list(PROJECT_SCOPES))
def test_project_scopes_follow_the_mark(rows, scope_name):
    scope_of = PROJECT_SCOPES[scope_name]
    projects = {str(rows.a.project.id), str(rows.b.project.id)}
    default_project, unassigned_project = _shared_projects(rows)
    shared = {str(default_project.id), str(unassigned_project.id)}

    for level, role in SEATLESS_LEVELS:
        seatless = _org_user(rows.org, level, role)
        assert not _ids(scope_of(_signed_in_request(seatless, rows.org))) & projects

    seated = _signed_in_request(rows.seated, rows.org, rows.a.workspace)
    assert _ids(scope_of(seated)) & projects == {str(rows.a.project.id)}

    # A member seated in the default workspace reads its projects and, through
    # every scope but those above, the organization's projects in no workspace.
    in_default = _ids(scope_of(_default_member_request(rows)))
    assert str(default_project.id) in in_default
    if scope_name not in OWN_WORKSPACE_ONLY_SCOPES:
        assert str(unassigned_project.id) in in_default
    assert not in_default & projects

    # Admins and Owners with no workspace read every project, those in no
    # workspace included.
    for reader in READERS:
        request = _no_workspace_request(getattr(rows, reader), rows.org)
        assert projects | shared <= _ids(scope_of(request))


def test_session_scopes_follow_the_mark(rows):
    sessions = {str(rows.a.session.id), str(rows.b.session.id)}
    clear_workspace_context()
    # One session in each seeded project of the default workspace and of no
    # workspace.
    shared = set()
    for project in _shared_projects(rows):
        session = TraceSession.objects.create(
            project=project, name=_marker("session shared"), bookmarked=False
        )
        shared.add(str(session.id))
    scopes = (
        session_views._trace_session_queryset_for_request,
        trace_views._trace_session_queryset_for_request,
    )

    for level, role in SEATLESS_LEVELS:
        marked = _signed_in_request(_org_user(rows.org, level, role), rows.org)
        for scope_of in scopes:
            assert not _ids(scope_of(marked)) & sessions

    in_default = _default_member_request(rows)
    for scope_of in scopes:
        reached = _ids(scope_of(in_default))
        assert shared <= reached
        assert not reached & sessions

    for reader in READERS:
        request = _no_workspace_request(getattr(rows, reader), rows.org)
        for scope_of in scopes:
            assert sessions | shared <= _ids(scope_of(request))


def test_span_attribute_project_batches_follow_the_mark(rows):
    projects = {str(rows.a.project.id), str(rows.b.project.id)}
    shared = {str(project.id) for project in _shared_projects(rows)}

    for level, role in SEATLESS_LEVELS:
        marked = _signed_in_request(_org_user(rows.org, level, role), rows.org)
        batch, _more = attribute_views._workspace_project_batch(marked)
        assert not set(batch) & projects
        assert not attribute_views._project_is_in_request_scope(
            marked, str(rows.a.project.id)
        )

    batch, _more = attribute_views._workspace_project_batch(
        _default_member_request(rows)
    )
    assert shared <= set(batch)
    assert not set(batch) & projects

    for reader in READERS:
        request = _no_workspace_request(getattr(rows, reader), rows.org)
        batch, _more = attribute_views._workspace_project_batch(request)
        assert projects | shared <= set(batch)


def test_eval_tasks_by_id_follow_the_mark(rows):
    tasks = {str(rows.a.eval_task.id), str(rows.b.eval_task.id)}
    clear_workspace_context()
    # One task in each seeded project of the default workspace and of no
    # workspace.
    shared = set()
    for project in _shared_projects(rows):
        task = EvalTask.no_workspace_objects.create(
            project=project,
            name=_marker("eval task shared"),
            filters={},
            sampling_rate=100,
            run_type=RunType.HISTORICAL,
            status=EvalTaskStatus.PENDING,
        )
        shared.add(str(task.id))

    for level, role in SEATLESS_LEVELS:
        marked = _signed_in_request(_org_user(rows.org, level, role), rows.org)
        view = _eval_task_view(marked)
        scoped = view._scope_eval_task_queryset(EvalTask.objects.all())
        selected = eval_tasks_in_scope(
            EvalTask.objects.all(), organization=rows.org, workspace=None
        )
        assert not _ids(scoped) & tasks
        assert not _ids(selected) & tasks

    in_default = _eval_task_view(_default_member_request(rows))
    reached = _ids(
        in_default._scope_eval_task_queryset(EvalTask.no_workspace_objects.all())
    )
    assert shared <= reached
    assert not reached & tasks

    for reader in READERS:
        request = _no_workspace_request(getattr(rows, reader), rows.org)
        scoped = _eval_task_view(request)._scope_eval_task_queryset(
            EvalTask.objects.all()
        )
        assert tasks | shared <= _ids(scoped)
        selected = eval_tasks_in_scope(
            EvalTask.objects.all(),
            organization=rows.org,
            workspace=None,
            reads_every_workspace=True,
        )
        assert tasks | shared <= _ids(selected)


def test_observe_dataset_project_lookup_follows_the_mark(rows):
    project_ids = [rows.a.project.id, rows.b.project.id]

    for level, role in SEATLESS_LEVELS:
        _signed_in_request(_org_user(rows.org, level, role), rows.org)
        assert (
            tracer_dataset_views._single_allowed_project_id(project_ids, rows.org, None)
            is None
        )

    clear_workspace_context()
    found = tracer_dataset_views._single_allowed_project_id(
        [rows.a.project.id], rows.org, None
    )
    assert str(found) == str(rows.a.project.id)
    with pytest.raises(ValueError, match="more than one project"):
        tracer_dataset_views._single_allowed_project_id(project_ids, rows.org, None)


# --- annotation labels and archived annotation queues ----------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_annotation_labels_and_archived_queues(
    rows, level, role
):
    client = _seatless_client(rows, level, role)

    labels = _get(client, "/tracer/get-annotation-labels/")
    queues = _get(client, "/model-hub/annotation-queues/", {"archived": "true"})

    assert _refused(labels, rows.a.label.name, rows.b.label.name), labels.content
    assert _refused(queues, rows.a.queue.name, rows.b.queue.name), queues.content


def test_labels_and_archived_queues_follow_workspace_and_admin_rules(rows):
    seated = _signed_in_client(rows.seated, rows.org, rows.a.workspace)
    labels = _get(seated, "/tracer/get-annotation-labels/")
    queues = _get(seated, "/model-hub/annotation-queues/", {"archived": "true"})
    assert _shows(labels, rows.a.label.name)
    assert _shows_none(labels, rows.b.label.name)
    assert _shows(queues, rows.a.queue.name)
    assert _shows_none(queues, rows.b.queue.name)

    for reader in READERS:
        user = getattr(rows, reader)
        labels = _unmarked_get(
            GetAnnotationLabelsView.as_view(),
            "/tracer/get-annotation-labels/",
            user,
            rows.org,
        )
        queues = _unmarked_get(
            AnnotationQueueViewSet.as_view({"get": "list"}),
            "/model-hub/annotation-queues/",
            user,
            rows.org,
            {"archived": "true"},
        )
        assert _shows(labels, rows.a.label.name, rows.b.label.name)
        assert _shows(queues, rows.a.queue.name, rows.b.queue.name)


# --- datasets and knowledge bases ------------------------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_datasets_and_knowledge_bases(rows, level, role):
    client = _seatless_client(rows, level, role)
    names = (rows.a.dataset.name, rows.b.dataset.name, *rows.shared.datasets)

    listed = _get(client, "/model-hub/develops/get-datasets/")
    named = _get(client, "/model-hub/develops/get-datasets-names/")
    table = _get(client, f"/model-hub/develops/{rows.a.dataset.id}/get-dataset-table/")
    columns = _get(client, f"/model-hub/dataset/columns/{rows.a.dataset.id}/")
    knowledge = _get(client, "/model-hub/knowledge-base/list/")

    assert _refused(listed, *names), listed.content
    assert _refused(named, *names), named.content
    assert _refused(table, *names), table.content
    assert _refused(columns, rows.a.column.name), columns.content
    assert _refused(knowledge, rows.a.knowledge_base.name), knowledge.content


def test_a_seated_member_reads_their_workspaces_datasets(rows):
    client = _signed_in_client(rows.seated, rows.org, rows.a.workspace)

    listed = _get(client, "/model-hub/develops/get-datasets/")
    named = _get(client, "/model-hub/develops/get-datasets-names/")
    knowledge = _get(client, "/model-hub/knowledge-base/list/")

    for response in (listed, named):
        assert response.status_code == status.HTTP_200_OK, response.content
        assert _shows(response, rows.a.dataset.name)
        assert _shows_none(response, rows.b.dataset.name)
    assert _shows(knowledge, rows.a.knowledge_base.name)
    assert _shows_none(knowledge, rows.b.knowledge_base.name)


@pytest.mark.parametrize("reader", READERS)
def test_admin_and_owner_without_a_workspace_read_every_dataset(rows, reader):
    user = getattr(rows, reader)
    names = (rows.a.dataset.name, rows.b.dataset.name)

    listed = _unmarked_get(
        GetDatasetsView.as_view(), "/model-hub/develops/get-datasets/", user, rows.org
    )
    named = _unmarked_get(
        GetDatasetsNamesView.as_view(),
        "/model-hub/develops/get-datasets-names/",
        user,
        rows.org,
    )
    table = _unmarked_get(
        GetDatasetTableView.as_view(),
        f"/model-hub/develops/{rows.b.dataset.id}/get-dataset-table/",
        user,
        rows.org,
        dataset_id=rows.b.dataset.id,
    )
    columns = _unmarked_get(
        GetColumnDetailView.as_view(),
        f"/model-hub/dataset/columns/{rows.b.dataset.id}/",
        user,
        rows.org,
        dataset_id=rows.b.dataset.id,
    )
    knowledge = _unmarked_get(
        ListKnowledgeBaseDetailsView.as_view(),
        "/model-hub/knowledge-base/list/",
        user,
        rows.org,
    )

    assert _shows(listed, *names)
    assert _shows(named, *names)
    assert table.status_code == status.HTTP_200_OK, table.data
    assert _shows(columns, rows.b.column.name)
    assert _shows(knowledge, rows.a.knowledge_base.name, rows.b.knowledge_base.name)


# --- prompts ----------------------------------------------------------------


def _prompt_paths(row):
    return {
        "get_by_name": (
            "/model-hub/prompt-labels/get-by-name/",
            {"name": row.template.name, "version": row.version.template_version},
        ),
        "template_labels": (
            "/model-hub/prompt-labels/template-labels/",
            {"template_id": str(row.template.id)},
        ),
        "run_status": (
            f"/model-hub/prompt-templates/{row.template.id}/get-run-status/",
            {},
        ),
        "metrics": (
            "/model-hub/prompt/metrics/",
            {"prompt_template_id": str(row.template.id)},
        ),
        "span_metrics": (
            "/model-hub/prompt/span-metrics/",
            {"prompt_template_id": str(row.template.id)},
        ),
    }


def _empty_prompt_metrics(monkeypatch):
    """Replace the two prompt metrics reads with ones that find no spans, as
    model_hub's prompt metrics contract tests do; the template lookup that
    scopes them still runs."""
    for name in (
        "fetch_prompt_metrics_query_sql_cte",
        "fetch_prompt_metrics_span_query",
    ):
        monkeypatch.setattr(
            f"model_hub.services.prompt_metrics.{name}", lambda *a, **k: ([], 0)
        )


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_prompts(rows, level, role):
    client = _seatless_client(rows, level, role)
    content = (
        rows.a.config_marker,
        rows.a.version.template_version,
        *rows.shared.templates,
    )

    for name, (path, data) in _prompt_paths(rows.a).items():
        response = _get(client, path, data)
        assert _refused(response, *content), (name, response.content)


def test_a_seated_member_reads_their_workspaces_prompt(rows, monkeypatch):
    _empty_prompt_metrics(monkeypatch)
    client = _signed_in_client(rows.seated, rows.org, rows.a.workspace)
    paths = _prompt_paths(rows.a)

    by_name = _get(client, *paths["get_by_name"])
    labels = _get(client, *paths["template_labels"])
    run_status = _get(client, *paths["run_status"])
    metrics = _get(client, *paths["metrics"])

    assert by_name.status_code == status.HTTP_200_OK, by_name.content
    assert _shows(by_name, rows.a.config_marker)
    assert labels.status_code == status.HTTP_200_OK, labels.content
    assert _shows(labels, rows.a.version.template_version)
    assert run_status.status_code == status.HTTP_200_OK, run_status.content
    # Found: the metrics of the workspace's own template, with no spans.
    assert metrics.status_code == status.HTTP_200_OK, metrics.content
    assert metrics.json()["result"]["prompt_template_id"] == str(rows.a.template.id)


@pytest.mark.parametrize("reader", READERS)
def test_admin_and_owner_without_a_workspace_read_every_prompt(
    rows, reader, monkeypatch
):
    _empty_prompt_metrics(monkeypatch)
    user = getattr(rows, reader)

    for row in (rows.a, rows.b):
        paths = _prompt_paths(row)
        by_name_path, by_name_data = paths["get_by_name"]
        labels_path, labels_data = paths["template_labels"]
        run_status_path, _no_data = paths["run_status"]
        metrics_path, metrics_data = paths["metrics"]
        span_metrics_path, span_metrics_data = paths["span_metrics"]

        by_name = _unmarked_get(
            PromptLabelViewSet.as_view({"get": "get_by_name"}),
            by_name_path,
            user,
            rows.org,
            by_name_data,
        )
        labels = _unmarked_get(
            PromptLabelViewSet.as_view({"get": "template_labels"}),
            labels_path,
            user,
            rows.org,
            labels_data,
        )
        run_status = _unmarked_get(
            PromptTemplateViewSet.as_view({"get": "get_run_status"}),
            run_status_path,
            user,
            rows.org,
            pk=str(row.template.id),
        )
        metrics = _unmarked_get(
            FetchPromptObserveMetricsView.as_view(),
            metrics_path,
            user,
            rows.org,
            metrics_data,
        )
        span_metrics = _unmarked_get(
            FetchPromptMetricsSpanView.as_view(),
            span_metrics_path,
            user,
            rows.org,
            span_metrics_data,
        )

        assert by_name.status_code == status.HTTP_200_OK, by_name.data
        assert _shows(by_name, row.config_marker)
        assert labels.status_code == status.HTTP_200_OK, labels.data
        assert run_status.status_code == status.HTTP_200_OK, run_status.data
        assert metrics.status_code == status.HTTP_200_OK, metrics.data
        assert metrics.data["result"]["prompt_template_id"] == str(row.template.id)
        assert span_metrics.status_code == status.HTTP_200_OK, span_metrics.data


# --- simulation -------------------------------------------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_scenarios(rows, level, role):
    client = _seatless_client(rows, level, role)
    names = (rows.a.scenario.name, rows.b.scenario.name)
    ids = json.dumps([str(rows.a.scenario.id), str(rows.b.scenario.id)])

    listed = _get(client, "/simulate/scenarios/")
    columns = _get(client, "/simulate/scenarios/get-columns/", {"scenarios": ids})
    detail = _get(client, f"/simulate/scenarios/{rows.a.scenario.id}/")

    assert _refused(listed, *names), listed.content
    assert _refused(columns, *names), columns.content
    assert _refused(detail, *names), detail.content


def test_scenarios_follow_workspace_and_admin_rules(rows):
    names = (rows.a.scenario.name, rows.b.scenario.name)

    seated = _signed_in_client(rows.seated, rows.org, rows.a.workspace)
    listed = _get(seated, "/simulate/scenarios/")
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert _shows(listed, rows.a.scenario.name)
    assert _shows_none(listed, rows.b.scenario.name)

    for reader in READERS:
        listed = _unmarked_get(
            ScenariosListView.as_view(),
            "/simulate/scenarios/",
            getattr(rows, reader),
            rows.org,
        )
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert _shows(listed, *names)


@pytest.fixture
def simulation_rows(rows):
    """A voice agent and a run in each of the two workspaces."""
    for row in (rows.a, rows.b):
        row.agent = AgentDefinition.objects.create(
            agent_name=_marker("agent"),
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="+10000000000",
            inbound=True,
            description="Synthetic",
            organization=rows.org,
            workspace=row.workspace,
            languages=["en"],
        )
        row.run_test = RunTest.objects.create(
            name=_marker("run"),
            organization=rows.org,
            workspace=row.workspace,
            agent_definition=row.agent,
        )
    clear_workspace_context()
    return rows


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_runs_and_agents(simulation_rows, level, role):
    rows = simulation_rows
    client = _seatless_client(rows, level, role)

    runs = _get(client, "/simulate/run-tests/")
    agents = _get(client, "/simulate/agent-definitions/")

    agent_names = (rows.a.agent.agent_name, rows.b.agent.agent_name)
    assert _refused(runs, rows.a.run_test.name, rows.b.run_test.name), runs.content
    assert _refused(agents, *agent_names), agents.content


def test_a_seated_member_lists_their_workspaces_runs_and_agents(simulation_rows):
    rows = simulation_rows
    client = _signed_in_client(rows.seated, rows.org, rows.a.workspace)

    runs = _get(client, "/simulate/run-tests/")
    agents = _get(client, "/simulate/agent-definitions/")

    assert _shows(runs, rows.a.run_test.name)
    assert _shows_none(runs, rows.b.run_test.name)
    assert _shows(agents, rows.a.agent.agent_name)
    assert _shows_none(agents, rows.b.agent.agent_name)


# --- shared links -------------------------------------------------------------


def _project_link(rows, access_type):
    return SharedLink.no_workspace_objects.create(
        resource_type=ResourceType.PROJECT,
        resource_id=str(rows.a.project.id),
        access_type=access_type,
        created_by=rows.owner,
        organization=rows.org,
        workspace=rows.a.workspace,
    )


@pytest.mark.parametrize("level, role", SEATLESS)
def test_a_public_link_opens_anonymously_and_refuses_a_seatless_session(
    rows, level, role
):
    link = _project_link(rows, AccessType.PUBLIC)
    path = f"/tracer/shared/{link.token}/"

    anonymous = _get(APIClient(), path)
    signed_in = _get(_seatless_client(rows, level, role), path)

    assert anonymous.status_code == status.HTTP_200_OK, anonymous.content
    assert _shows(anonymous, rows.a.project.id)
    assert _refused(signed_in, rows.a.project.id), signed_in.content


@pytest.mark.parametrize("level, role", SEATLESS)
def test_a_restricted_link_refuses_a_seatless_session_on_its_list(rows, level, role):
    link = _project_link(rows, AccessType.RESTRICTED)
    path = f"/tracer/shared/{link.token}/"
    seatless = _org_user(rows.org, level, role)
    SharedLinkAccess.no_workspace_objects.create(
        shared_link=link, email=seatless.email, granted_by=rows.owner
    )

    response = _get(_signed_in_client(seatless, rows.org), path)

    assert _refused(response, rows.a.project.id), response.content


def test_a_restricted_link_still_checks_its_own_list_for_a_seated_member(rows):
    link = _project_link(rows, AccessType.RESTRICTED)
    path = f"/tracer/shared/{link.token}/"

    refused = _get(_signed_in_client(rows.seated, rows.org, rows.a.workspace), path)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert _shows_none(refused, rows.a.project.id)

    SharedLinkAccess.no_workspace_objects.create(
        shared_link=link, email=rows.seated.email, granted_by=rows.owner
    )
    granted = _get(_signed_in_client(rows.seated, rows.org, rows.a.workspace), path)
    assert granted.status_code == status.HTTP_200_OK, granted.content
    assert _shows(granted, rows.a.project.id)


# --- reads with no request --------------------------------------------------


def test_reads_with_no_request_or_mark_are_unchanged(rows):
    """Tasks, jobs and commands bind no mark: the managers and the scope
    helpers read every workspace of the organization, as before."""
    clear_workspace_context()
    org = rows.org

    managed = {
        "dataset": _ids(Dataset.objects.filter(organization=org)),
        "scenario": _ids(Scenarios.objects.filter(organization=org)),
        "template": _ids(PromptTemplate.objects.filter(organization=org)),
        "knowledge_base": _ids(KnowledgeBaseFile.objects.filter(organization=org)),
        "queue": _ids(AnnotationQueue.all_objects.filter(organization=org)),
        "label": _ids(AnnotationsLabels.objects.filter(organization=org)),
    }
    for name, ids in managed.items():
        expected = {str(getattr(rows.a, name).id), str(getattr(rows.b, name).id)}
        assert expected <= ids, name

    tasks = eval_tasks_in_scope(
        EvalTask.objects.all(),
        organization=org,
        workspace=None,
        reads_every_workspace=True,
    )
    assert {str(rows.a.eval_task.id), str(rows.b.eval_task.id)} <= _ids(tasks)
    task_scope = SimpleNamespace(organization=org, workspace=None)
    assert {str(rows.a.project.id), str(rows.b.project.id)} <= _ids(
        project_queryset_for_request(task_scope)
    )


# --- account paths a seatless caller still uses -----------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_account_paths_still_answer_a_seatless_caller(rows, level, role):
    """The allowlisted account paths answer as before, each with its own
    usual answer; account paths off the allowlist are refused."""
    seatless = _org_user(rows.org, level, role)
    client = _signed_in_client(seatless, rows.org)

    second_factor = _get(client, "/accounts/2fa/status/")
    onboarding = _get(client, "/accounts/onboarding/")
    organizations = _get(client, "/accounts/organizations/")
    workspaces = _get(client, "/accounts/workspace/list/")

    assert second_factor.status_code == status.HTTP_200_OK, second_factor.content
    assert second_factor.json()["two_factor_enabled"] is False
    assert onboarding.status_code == status.HTTP_200_OK, onboarding.content
    assert organizations.status_code == status.HTTP_200_OK, organizations.content
    listed = organizations.json()["result"]["organizations"]
    assert [entry["id"] for entry in listed] == [str(rows.org.id)]
    assert workspaces.status_code == status.HTTP_200_OK, workspaces.content
    assert workspaces.json()["results"] == []

    try:
        saved = client.post(
            "/accounts/onboarding/",
            {"role": "Data Scientist", "goals": ["Evaluations"]},
            format="json",
        )
        # No seat means no workspace to switch to: refused before the view.
        switched = client.post(
            "/accounts/workspace/switch/",
            {"new_workspace_id": str(rows.a.workspace.id)},
            format="json",
        )
    finally:
        clear_workspace_context()
    assert saved.status_code == status.HTTP_200_OK, saved.content
    assert _refused(switched), switched.content
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=seatless, is_active=True
    ).exists()


@pytest.mark.parametrize("level, role", SEATLESS)
def test_logout_ends_a_seatless_session(rows, level, role):
    client = _seatless_client(rows, level, role)

    try:
        response = client.post("/accounts/logout/", {}, format="json")
    finally:
        clear_workspace_context()

    assert response.status_code == status.HTTP_200_OK, response.content
    after = _get(client, "/accounts/user-info/")
    # The ended session no longer signs in.
    assert after.status_code == 401, after.content
