"""Regression tests for OmegaDeploymentObserveView role and ownership verification."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from omega_rollout import products as rollout_products
from omega_rollout.testing import admit_for_tests
from tfc.constants.roles import OrganizationRoles
from tracer.models.omega_deployment_link import OmegaDeploymentObserveLink
from tracer.services.deployment_ownership import (
    DeploymentOwnershipError,
    VerifiedDeployment,
)
from tracer.views.omega_deployments import OmegaDeploymentObserveView


@pytest.mark.django_db
class TestOmegaDeploymentObserveOwnership:
    def _make_org_and_workspaces(self):
        org = Organization.objects.create(name="acme-observe-org")
        creator = User.objects.create_user(
            email="creator@acme.example", password="StrongPassword!123"
        )
        w1 = Workspace.objects.create(name="ws-1", organization=org, created_by=creator)
        w2 = Workspace.objects.create(name="ws-2", organization=org, created_by=creator)
        admit_for_tests(org, products=(rollout_products.DEPLOYMENTS,))
        return org, w1, w2

    def _make_user(self, email: str, org: Organization, role: str) -> User:
        user = User.objects.create_user(email=email, password="StrongPassword!123")
        user.organization = org
        user.save(update_fields=["organization"])
        OrganizationMembership.objects.create(
            user=user, organization=org, role=role, is_active=True
        )
        return user

    def _post(
        self, user, workspace, deployment_id: str, name: str = "demo", headers=None
    ):
        factory = APIRequestFactory()
        extra = {}
        for k, v in (headers or {}).items():
            extra["HTTP_" + k.upper().replace("-", "_")] = v
        req = factory.post(
            f"/tracer/omega/deployments/{deployment_id}/observe/",
            {"name": name},
            format="json",
            **extra,
        )
        force_authenticate(req, user=user)
        req.organization = workspace.organization
        req.workspace = workspace
        return OmegaDeploymentObserveView.as_view()(req, deployment_id=deployment_id)

    def test_non_admin_member_gets_403_and_creates_nothing(self):
        org, w1, _ = self._make_org_and_workspaces()
        member = self._make_user("member@acme.example", org, OrganizationRoles.MEMBER)

        resp = self._post(member, w1, "dep-abcdef0123456789")
        assert resp.status_code == 403
        assert OmegaDeploymentObserveLink.objects.count() == 0

    def test_unknown_deployment_id_returns_404_and_creates_nothing(self):
        org, w1, _ = self._make_org_and_workspaces()
        owner = self._make_user("owner@acme.example", org, OrganizationRoles.OWNER)

        with patch(
            "tracer.views.omega_deployments.verify_deployment_workspace_ownership",
            side_effect=DeploymentOwnershipError(
                "Deployment not found in this workspace.",
                status_code=404,
                code="deployment_not_found",
            ),
        ) as mock_verify:
            resp = self._post(owner, w1, "dep-0000000000000001")

        assert resp.status_code == 404
        mock_verify.assert_called_once_with(
            deployment_id="dep-0000000000000001",
            organization_id=str(org.id),
            workspace_id=str(w1.id),
        )
        assert OmegaDeploymentObserveLink.objects.count() == 0

    def test_w2_cannot_claim_w1_deployment_and_w1_ensure_still_succeeds(self):
        org, w1, w2 = self._make_org_and_workspaces()
        w2_admin = self._make_user("w2admin@acme.example", org, OrganizationRoles.ADMIN)
        w1_owner = self._make_user("w1owner@acme.example", org, OrganizationRoles.OWNER)
        dep_id = "dep-1111222233334444"

        def fake_verify(*, deployment_id, organization_id, workspace_id):
            if workspace_id != str(w1.id):
                raise DeploymentOwnershipError(
                    "Deployment does not belong to this workspace.",
                    status_code=403,
                    code="deployment_workspace_mismatch",
                )
            return VerifiedDeployment(
                deployment_id=deployment_id,
                organization_id=organization_id,
                workspace_id=workspace_id,
                name="svc-a",
            )

        fake_target = MagicMock()
        fake_target.project.id = "proj-1"
        fake_target.project.name = "deploy/svc-a"
        fake_target.created_project = True
        fake_target.alerts = ()
        fake_target.alerts_deferred = None

        with (
            patch(
                "tracer.views.omega_deployments.verify_deployment_workspace_ownership",
                side_effect=fake_verify,
            ),
            patch(
                "tracer.views.omega_deployments.ensure_observe_link",
                return_value=fake_target,
            ) as mock_ensure,
        ):
            r_w2 = self._post(w2_admin, w2, dep_id, name="svc-a")
            assert r_w2.status_code == 404
            mock_ensure.assert_not_called()

            r_w1 = self._post(w1_owner, w1, dep_id, name="svc-a")
            assert r_w1.status_code == 200
            mock_ensure.assert_called_once()

    def test_ee_service_token_with_matching_expected_org_bypasses_role_check(
        self, monkeypatch
    ):
        org, w1, _ = self._make_org_and_workspaces()
        member = self._make_user("svc@acme.example", org, OrganizationRoles.MEMBER)
        monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "ee-internal-secret-token")

        fake_target = MagicMock()
        fake_target.project.id = "proj-2"
        fake_target.project.name = "deploy/svc-b"
        fake_target.created_project = True
        fake_target.alerts = ()
        fake_target.alerts_deferred = None

        with patch(
            "tracer.views.omega_deployments.ensure_observe_link",
            return_value=fake_target,
        ) as mock_ensure:
            resp = self._post(
                member,
                w1,
                "dep-aaaabbbbccccdddd",
                name="svc-b",
                headers={
                    "X-Omega-Service-Token": "ee-internal-secret-token",
                    "X-FI-Expected-Organization-Id": str(org.id),
                },
            )
        assert resp.status_code == 200
        mock_ensure.assert_called_once()

    def test_missing_ee_url_fails_closed_with_503_and_creates_nothing(
        self, monkeypatch
    ):
        org, w1, _ = self._make_org_and_workspaces()
        owner = self._make_user("owner503@acme.example", org, OrganizationRoles.OWNER)
        monkeypatch.delenv("OMEGA_EE_INTERNAL_URL", raising=False)
        monkeypatch.delenv("OMEGA_REMOTE_BASE_URL", raising=False)

        resp = self._post(owner, w1, "dep-nourl00000000001")
        assert resp.status_code == 503
        assert OmegaDeploymentObserveLink.objects.count() == 0

    def test_real_ee_http_404_and_mapped_tenant_200_paths(self, monkeypatch):
        org, w1, w2 = self._make_org_and_workspaces()
        owner = self._make_user("ownerhttp@acme.example", org, OrganizationRoles.OWNER)
        monkeypatch.setenv("OMEGA_EE_INTERNAL_URL", "https://omega-ee.internal")
        monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "ee-verify-token")

        resp_404 = MagicMock(status_code=404)
        with patch(
            "tracer.services.deployment_ownership.requests.get",
            return_value=resp_404,
        ) as mock_get:
            r_unknown = self._post(owner, w1, "dep:unknown.001")
        assert r_unknown.status_code == 404
        assert OmegaDeploymentObserveLink.objects.count() == 0
        assert (
            mock_get.call_args.kwargs["headers"]["Authorization"]
            == "Bearer ee-verify-token"
        )

        resp_200_other_ws = MagicMock(status_code=200)
        resp_200_other_ws.json.return_value = {
            "deployment": {
                "id": "dep:real.001",
                "futureAgiOrganizationId": str(org.id),
                "futureAgiWorkspaceId": str(w2.id),
                "name": "svc-real",
            }
        }
        with patch(
            "tracer.services.deployment_ownership.requests.get",
            return_value=resp_200_other_ws,
        ):
            r_mismatch = self._post(owner, w1, "dep:real.001", name="svc-real")
        assert r_mismatch.status_code == 404
        assert OmegaDeploymentObserveLink.objects.count() == 0

        resp_200_match = MagicMock(status_code=200)
        resp_200_match.json.return_value = {
            "deployment": {
                "id": "dep:real.001",
                "organizationId": "ee-native-org-1",
                "workspaceId": "ee-native-ws-1",
                "futureAgiOrganizationId": str(org.id),
                "futureAgiWorkspaceId": str(w1.id),
                "name": "svc-real",
            }
        }
        fake_target = MagicMock()
        fake_target.project.id = "proj-real"
        fake_target.project.name = "deploy/svc-real"
        fake_target.created_project = True
        fake_target.alerts = ()
        fake_target.alerts_deferred = None

        with (
            patch(
                "tracer.services.deployment_ownership.requests.get",
                return_value=resp_200_match,
            ),
            patch(
                "tracer.views.omega_deployments.ensure_observe_link",
                return_value=fake_target,
            ) as mock_ensure,
        ):
            r_ok = self._post(owner, w1, "dep:real.001", name="svc-real")
        assert r_ok.status_code == 200
        mock_ensure.assert_called_once()


def test_helm_backend_deployment_includes_omega_issuer_env_and_internal_token():
    repo_root = Path(__file__).resolve().parents[3]
    backend_tpl = (
        repo_root / "deploy/helm/futureagi/templates/backend/deployment.yaml"
    ).read_text()
    env_tpl = (
        repo_root / "deploy/helm/futureagi/templates/_env.tpl"
    ).read_text()
    omega_tpl = (
        repo_root / "deploy/helm/futureagi/templates/omega/_omega.tpl"
    ).read_text()
    assert 'include "futureagi.omega.issuer.env"' in backend_tpl
    assert 'OMEGA_EE_INTERNAL_URL' in omega_tpl
    assert 'OMEGA_EE_INTERNAL_TOKEN' in env_tpl
