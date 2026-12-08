"""Sync log reads from a request that resolved an organization but no workspace.

Without a workspace, a member lists no sync logs of the organization's
connections. Organization Admins and Owners list the logs of every workspace.
A request with a workspace lists that workspace's logs.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
    SyncLog,
    SyncStatus,
)
from integrations.views.sync_log import SyncLogViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    set_workspace_context,
)

pytestmark = [pytest.mark.django_db, pytest.mark.api]

SYNC_LOGS = "/integrations/sync-logs/"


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
        email=f"sync-scope-{uuid.uuid4().hex[:8]}@example.invalid",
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


def _list(user, organization, workspace):
    """List sync logs as authentication leaves a request: this organization and
    workspace on the request and in the request context."""
    clear_workspace_context()
    request = APIRequestFactory().get(SYNC_LOGS)
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    set_workspace_context(workspace=workspace, organization=organization, user=user)
    try:
        return SyncLogViewSet.as_view({"get": "list"})(request)
    finally:
        clear_workspace_context()


def _log_ids(response):
    return {str(row["id"]) for row in response.data["result"]["sync_logs"]}


def _connection_with_log(organization, workspace, creator, credentials, label):
    connection = IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=creator,
        platform=IntegrationPlatform.LANGFUSE,
        display_name=f"Synthetic Langfuse {label}",
        host_url="https://langfuse.example.invalid",
        encrypted_credentials=credentials,
        external_project_name=f"synthetic-project-{label}",
        status=ConnectionStatus.ACTIVE,
        sync_interval_seconds=300,
        backfill_completed=True,
    )
    now = datetime.now(UTC)
    return SyncLog.objects.create(
        connection=connection,
        status=SyncStatus.SUCCESS,
        started_at=now - timedelta(minutes=2),
        completed_at=now - timedelta(minutes=1),
    )


@pytest.fixture
def scope(organization, user, encrypted_credentials):
    """Two workspaces of one organization, a logged connection in each, and
    three users of the organization."""
    workspace_a = _workspace(organization, user, "Sync A")
    workspace_b = _workspace(organization, user, "Sync B")
    return SimpleNamespace(
        org=organization,
        b=workspace_b,
        log_a=_connection_with_log(
            organization, workspace_a, user, encrypted_credentials, "a"
        ),
        log_b=_connection_with_log(
            organization, workspace_b, user, encrypted_credentials, "b"
        ),
        member=_org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER),
        member_of_b=_org_user(
            organization,
            Level.MEMBER,
            OrganizationRoles.MEMBER,
            (workspace_b,),
        ),
        admin=_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN),
    )


def test_member_without_workspace_lists_no_sync_logs(scope):
    response = _list(scope.member, scope.org, None)

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"]["metadata"]["total_count"] == 0
    assert response.data["result"]["sync_logs"] == []


def test_admin_without_workspace_lists_sync_logs_of_every_workspace(scope):
    response = _list(scope.admin, scope.org, None)

    assert response.status_code == status.HTTP_200_OK
    assert _log_ids(response) == {str(scope.log_a.id), str(scope.log_b.id)}


def test_member_with_workspace_lists_only_that_workspace(scope):
    response = _list(scope.member_of_b, scope.org, scope.b)

    assert response.status_code == status.HTTP_200_OK
    assert _log_ids(response) == {str(scope.log_b.id)}
