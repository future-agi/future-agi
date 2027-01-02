"""Support-session and authentication coverage for the Omega Observe writer."""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIClient

from accounts.models import Organization, OrgApiKey, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.services.workspace_membership import create_workspace_membership
from conftest import WorkspaceAwareAPIClient
from omega_rollout import products as rollout_products
from omega_rollout.testing import admit_for_tests
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient
from tracer.services.deployment_ownership import DeploymentOwnershipError

OBSERVE = "/tracer/omega/deployments/{}/observe/"


@pytest.fixture
def tenant():
    def make_tenant(*, role, admitted=True):
        org = Organization.objects.create(name=f"omega-support-{uuid.uuid4().hex[:8]}")
        user = User.objects.create_user(
            email=f"omega-{uuid.uuid4().hex[:8]}@example.com",
            password="StrongPassword!123",
            organization=org,
        )
        workspace = Workspace.objects.create(
            name=f"omega-ws-{uuid.uuid4().hex[:8]}",
            organization=org,
            created_by=user,
        )
        membership = OrganizationMembership.objects.create(
            user=user,
            organization=org,
            role=role,
            is_active=True,
        )
        level = {
            OrganizationRoles.OWNER: Level.OWNER,
            OrganizationRoles.ADMIN: Level.ADMIN,
            OrganizationRoles.MEMBER: Level.MEMBER,
            OrganizationRoles.MEMBER_VIEW_ONLY: Level.VIEWER,
        }[role]
        create_workspace_membership(
            workspace=workspace,
            user=user,
            role=role,
            level=level,
            organization_membership=membership,
        )
        if admitted:
            admit_for_tests(org, products=(rollout_products.DEPLOYMENTS,))
        return org, workspace, user

    return make_tenant


def _signed_in_client(user, workspace):
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return client


def _support_client(user, workspace):
    access = start_sos_session(user, source="omega-deployment-observe-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(org, user, workspace):
    secret = f"secret_{uuid.uuid4().hex}"
    values = {
        "organization": org,
        "user": user,
        "workspace": workspace,
        "api_key": f"pq_{uuid.uuid4().hex}",
        "secret_key": secret,
        "name": "omega-full-scope",
        "enabled": True,
        "type": "user",
    }
    if any(field.name == "scope" for field in OrgApiKey._meta.get_fields()):
        values["scope"] = "full"
    key = OrgApiKey.objects.create(**values)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=secret)
    return client


def _target():
    target = MagicMock()
    target.project.id = "proj-omega-support"
    target.project.name = "deploy/demo"
    target.alerts = ()
    target.alerts_deferred = None
    return target


def _allow_ownership():
    return patch(
        "tracer.views.omega_deployments.verify_deployment_workspace_ownership",
        return_value=MagicMock(),
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "organization_role",
    [OrganizationRoles.OWNER, OrganizationRoles.ADMIN],
)
def test_support_session_post_is_refused_before_observe_link(
    tenant, organization_role, monkeypatch
):
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    _org, workspace, user = tenant(role=organization_role)

    with patch(
        "tracer.views.omega_deployments.ensure_observe_link",
        return_value=_target(),
    ) as ensure:
        response = _support_client(user, workspace).post(
            OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
        )

    assert response.status_code == 403, response.content
    assert response.json()["code"] == "support_session"
    assert response.json()["detail"] == RefusesSupportSession.message
    ensure.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "organization_role",
    [OrganizationRoles.OWNER, OrganizationRoles.ADMIN],
)
def test_signed_in_owner_and_admin_can_post(tenant, organization_role, monkeypatch):
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    _org, workspace, user = tenant(role=organization_role)

    with (
        _allow_ownership(),
        patch(
            "tracer.views.omega_deployments.ensure_observe_link",
            return_value=_target(),
        ) as ensure,
    ):
        response = _signed_in_client(user, workspace).post(
            OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
        )

    assert response.status_code == 200, response.content
    ensure.assert_called_once()


@pytest.mark.django_db
def test_full_scope_api_key_can_post(tenant, monkeypatch):
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    org, workspace, user = tenant(role=OrganizationRoles.ADMIN)

    with (
        _allow_ownership(),
        patch(
            "tracer.views.omega_deployments.ensure_observe_link",
            return_value=_target(),
        ) as ensure,
    ):
        response = _api_key_client(org, user, workspace).post(
            OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
        )

    assert response.status_code == 200, response.content
    ensure.assert_called_once()


@pytest.mark.django_db
def test_unauthenticated_post_remains_401():
    response = APIClient().post(
        OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
    )

    assert response.status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize(
    "organization_role",
    [OrganizationRoles.MEMBER, OrganizationRoles.MEMBER_VIEW_ONLY],
)
def test_member_and_viewer_denials_remain_unchanged(
    tenant, organization_role, monkeypatch
):
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    _org, workspace, user = tenant(role=organization_role)

    with patch(
        "tracer.views.omega_deployments.ensure_observe_link",
        return_value=_target(),
    ) as ensure:
        response = _signed_in_client(user, workspace).post(
            OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
        )

    assert response.status_code == 403, response.content
    ensure.assert_not_called()


@pytest.mark.django_db
def test_rollout_wall_denial_remains_404(tenant, monkeypatch):
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    _org, workspace, user = tenant(role=OrganizationRoles.ADMIN, admitted=False)

    with patch(
        "tracer.views.omega_deployments.ensure_observe_link",
        return_value=_target(),
    ) as ensure:
        response = _signed_in_client(user, workspace).post(
            OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
        )

    assert response.status_code == 404, response.content
    ensure.assert_not_called()


@pytest.mark.django_db
def test_cross_workspace_ownership_denial_remains_404(tenant, monkeypatch):
    monkeypatch.delenv("OMEGA_EE_INTERNAL_TOKEN", raising=False)
    org, workspace, user = tenant(role=OrganizationRoles.ADMIN)
    other_workspace = Workspace.objects.create(
        name=f"omega-other-{uuid.uuid4().hex[:8]}",
        organization=org,
        created_by=user,
    )
    membership = OrganizationMembership.objects.get(user=user, organization=org)
    create_workspace_membership(
        workspace=other_workspace,
        user=user,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
        organization_membership=membership,
    )

    with (
        patch(
            "tracer.views.omega_deployments.verify_deployment_workspace_ownership",
            side_effect=DeploymentOwnershipError(
                "Deployment does not belong to this workspace.",
                status_code=404,
                code="deployment_not_found",
            ),
        ),
        patch(
            "tracer.views.omega_deployments.ensure_observe_link",
            return_value=_target(),
        ) as ensure,
    ):
        response = _signed_in_client(user, other_workspace).post(
            OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
        )

    assert response.status_code == 404, response.content
    ensure.assert_not_called()
