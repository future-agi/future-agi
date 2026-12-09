"""Only an organization Owner or Admin, or an Admin of the project's workspace,
may change, remove or test a project's OTLP forwarding destination: the
destination receives every future span of the project. Every member keeps
read access. Each change is written to the audit log without the destination
URL or any header value.
"""

import uuid
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from rest_framework import status

from accounts.models import User
from accounts.models.audit_log import AuditLog
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.otlp_forwarding import ProjectOtlpForwarding
from tracer.models.project import Project
from tracer.tests.test_otlp_forwarding import BODY, addrinfo, url_for

pytestmark = pytest.mark.django_db

PUBLIC_IP = "93.184.216.34"
SERVICE = "tracer.services.otlp_forwarding"
OTLP_AUDIT = "tracer.otlp_forwarding_changed"

ORG_ROLES = {
    Level.OWNER: OrganizationRoles.OWNER,
    Level.ADMIN: OrganizationRoles.ADMIN,
    Level.MEMBER: OrganizationRoles.MEMBER,
    Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
}
WORKSPACE_ROLES = {
    Level.WORKSPACE_ADMIN: OrganizationRoles.WORKSPACE_ADMIN,
    Level.WORKSPACE_MEMBER: OrganizationRoles.WORKSPACE_MEMBER,
    Level.WORKSPACE_VIEWER: OrganizationRoles.WORKSPACE_VIEWER,
}


@pytest.fixture(autouse=True)
def key(settings):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()


@pytest.fixture(autouse=True)
def public_dns():
    with patch(f"{SERVICE}.socket.getaddrinfo", addrinfo(PUBLIC_IP)):
        yield


@pytest.fixture
def project(organization, workspace):
    return Project.objects.create(
        name="otlp role project",
        organization=organization,
        workspace=workspace,
        trace_type="observe",
        model_type="GenerativeLLM",
    )


def _user_in(organization, workspace, org_level, workspace_level):
    user = User.objects.create_user(
        email=f"otlp-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="OTLP Role User",
        organization=organization,
        organization_role=ORG_ROLES[org_level],
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=ORG_ROLES[org_level],
        level=org_level,
        is_active=True,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=WORKSPACE_ROLES[workspace_level],
        level=workspace_level,
        organization_membership=membership,
        is_active=True,
    )
    return user


@pytest.fixture
def client_for(organization, workspace):
    clients = []

    def build(org_level, workspace_level):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(
            user=_user_in(organization, workspace, org_level, workspace_level)
        )
        client.set_workspace(workspace)
        clients.append(client)
        return client

    yield build
    for client in clients:
        client.stop_workspace_injection()


DENIED = [
    pytest.param(Level.VIEWER, Level.WORKSPACE_VIEWER, id="viewer"),
    pytest.param(Level.MEMBER, Level.WORKSPACE_MEMBER, id="member"),
    pytest.param(Level.MEMBER, Level.WORKSPACE_VIEWER, id="member-workspace-viewer"),
]
ALLOWED = [
    pytest.param(Level.OWNER, Level.WORKSPACE_ADMIN, id="owner"),
    pytest.param(Level.ADMIN, Level.WORKSPACE_ADMIN, id="admin"),
    pytest.param(Level.MEMBER, Level.WORKSPACE_ADMIN, id="workspace-admin"),
]


def _configure(project):
    return ProjectOtlpForwarding.objects.create(
        project=project,
        endpoint_url="https://otel.owner.example/v1/traces",
        enabled=True,
        sampling_ratio=1.0,
    )


@pytest.mark.parametrize("org_level,workspace_level", DENIED)
def test_a_non_admin_cannot_redirect_the_projects_spans(
    client_for, project, org_level, workspace_level
):
    _configure(project)
    client = client_for(org_level, workspace_level)

    response = client.put(url_for(project), BODY, format="json")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    config = ProjectOtlpForwarding.objects.get(project=project)
    assert config.endpoint_url == "https://otel.owner.example/v1/traces"


@pytest.mark.parametrize("org_level,workspace_level", DENIED)
def test_a_non_admin_cannot_remove_or_test_the_destination(
    client_for, project, org_level, workspace_level
):
    _configure(project)
    client = client_for(org_level, workspace_level)

    assert client.delete(url_for(project)).status_code == status.HTTP_403_FORBIDDEN
    with patch("tracer.views.otlp_forwarding.send_test_span") as send:
        tested = client.post(url_for(project, "test/"))
    assert tested.status_code == status.HTTP_403_FORBIDDEN
    send.assert_not_called()
    assert ProjectOtlpForwarding.objects.filter(project=project).exists()


@pytest.mark.parametrize("org_level,workspace_level", DENIED)
def test_a_non_admin_still_reads_the_settings(
    client_for, project, org_level, workspace_level
):
    _configure(project)
    client = client_for(org_level, workspace_level)

    response = client.get(url_for(project))

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["endpoint_url"] == "https://otel.owner.example/v1/traces"


@pytest.mark.parametrize("org_level,workspace_level", ALLOWED)
def test_an_admin_changes_and_removes_the_destination(
    client_for, project, org_level, workspace_level
):
    client = client_for(org_level, workspace_level)

    assert client.put(url_for(project), BODY, format="json").status_code == 200
    assert (
        ProjectOtlpForwarding.objects.get(project=project).endpoint_url
        == BODY["endpoint_url"]
    )
    assert client.delete(url_for(project)).status_code == 204
    assert not ProjectOtlpForwarding.all_objects.filter(project=project).exists()


def test_each_change_is_audited_without_the_url_or_header_values(client_for, project):
    client = client_for(Level.ADMIN, Level.WORKSPACE_ADMIN)

    client.put(url_for(project), BODY, format="json")
    client.delete(url_for(project))

    rows = list(
        AuditLog.objects.filter(
            organization_id=project.organization_id, action=OTLP_AUDIT
        ).order_by("created_at")
    )
    assert [row.metadata["change"] for row in rows] == ["updated", "removed"]
    for row in rows:
        assert row.target_id == project.id
        assert row.metadata["project_id"] == str(project.id)
        dumped = str(row.metadata)
        assert "otel.customer.example" not in dumped
        assert BODY["headers"]["Authorization"] not in dumped
        assert "Authorization" not in dumped
    assert rows[0].metadata["has_headers"] is True
    assert rows[0].metadata["enabled"] is True


def test_a_denied_change_writes_no_audit_row(client_for, project):
    client = client_for(Level.VIEWER, Level.WORKSPACE_VIEWER)

    client.put(url_for(project), BODY, format="json")

    assert not AuditLog.objects.filter(action=OTLP_AUDIT).exists()


@pytest.mark.parametrize("org_level,workspace_level", DENIED)
def test_a_non_admin_is_refused_before_the_destination_is_resolved(
    client_for, project, org_level, workspace_level
):
    client = client_for(org_level, workspace_level)

    with patch(f"{SERVICE}.socket.getaddrinfo") as resolve:
        private = client.put(
            url_for(project),
            {**BODY, "endpoint_url": "http://127.0.0.1/v1/traces"},
            format="json",
        )
        public = client.put(url_for(project), BODY, format="json")

    assert private.status_code == status.HTTP_403_FORBIDDEN
    assert public.status_code == status.HTTP_403_FORBIDDEN
    resolve.assert_not_called()


def test_a_project_out_of_scope_is_not_found_before_the_body_is_validated(
    client_for, user
):
    from accounts.models import Organization
    from accounts.models.workspace import Workspace

    other_org = Organization.objects.create(name="Elsewhere")
    other_ws = Workspace.objects.create(
        name="Elsewhere",
        organization=other_org,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    elsewhere = Project.no_workspace_objects.create(
        name="elsewhere",
        organization=other_org,
        workspace=other_ws,
        trace_type="observe",
        model_type="GenerativeLLM",
    )
    client = client_for(Level.VIEWER, Level.WORKSPACE_VIEWER)

    response = client.put(url_for(elsewhere), {"endpoint_url": 7}, format="json")

    assert response.status_code == status.HTTP_404_NOT_FOUND
