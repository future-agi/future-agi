"""The Omega deployment Observe and run-event routes are mounted, and their checks run.

test_omega_deployment_observe_ownership.py calls the view through as_view(), which
passed while no urls.py included the module, so the live route was Django's HTML
404 before authentication. These tests go through URL routing with the test client.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from django.urls import resolve
from rest_framework.test import APIClient

from accounts.models import Organization, User, Workspace
from accounts.models.organization_membership import OrganizationMembership
from conftest import WorkspaceAwareAPIClient
from omega_rollout import products as rollout_products
from omega_rollout.testing import admit_for_tests
from tfc.constants.roles import OrganizationRoles
from tracer.models.omega_deployment_link import OmegaDeploymentObserveLink
from tracer.services.deployment_ownership import (
    DeploymentOwnershipError,
    VerifiedDeployment,
)
from tracer.views.omega_deployments import (
    OmegaDeploymentObserveView,
    OmegaRunEventOutcomesView,
)

OBSERVE = "/tracer/omega/deployments/{}/observe/"
OUTCOMES = "/tracer/omega/deployments/{}/run-events/outcomes/"


def test_observe_and_run_event_paths_resolve_to_the_omega_views():
    observe = resolve(OBSERVE.format("dep-abcdef0123456789"))
    assert observe.func.view_class is OmegaDeploymentObserveView
    assert observe.kwargs == {"deployment_id": "dep-abcdef0123456789"}
    assert observe.url_name == "omega-deployment-observe"

    outcomes = resolve(OUTCOMES.format("dep-abcdef0123456789"))
    assert outcomes.func.view_class is OmegaRunEventOutcomesView
    assert outcomes.url_name == "omega-deployment-run-event-outcomes"


@pytest.mark.django_db
def test_unauthenticated_post_reaches_the_view_and_gets_401_json():
    resp = APIClient().post(
        OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
    )
    assert resp.status_code == 401
    assert resp["Content-Type"].startswith("application/json")


@pytest.mark.django_db
class TestOmegaDeploymentObserveThroughRouting:
    @pytest.fixture(autouse=True)
    def _ee_configured(self, monkeypatch):
        monkeypatch.setenv("OMEGA_EE_INTERNAL_URL", "https://omega-ee.internal")
        monkeypatch.setenv("OMEGA_EE_INTERNAL_TOKEN", "ee-internal-secret-token")

    def _org(self):
        org = Organization.objects.create(name="acme-routed-observe")
        creator = User.objects.create_user(
            email="creator-routed@acme.example", password="StrongPassword!123"
        )
        w1 = Workspace.objects.create(name="ws-1", organization=org, created_by=creator)
        w2 = Workspace.objects.create(name="ws-2", organization=org, created_by=creator)
        admit_for_tests(org, products=(rollout_products.DEPLOYMENTS,))
        return org, w1, w2

    def _user(self, email, org, role):
        user = User.objects.create_user(email=email, password="StrongPassword!123")
        user.organization = org
        user.save(update_fields=["organization"])
        OrganizationMembership.objects.create(
            user=user, organization=org, role=role, is_active=True
        )
        return user

    def _client(self, user, workspace):
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        return client

    def test_member_gets_403_and_creates_nothing(self):
        org, w1, _ = self._org()
        member = self._user("member-routed@acme.example", org, OrganizationRoles.MEMBER)
        with patch("tracer.views.omega_deployments.ensure_observe_link") as mock_ensure:
            resp = self._client(member, w1).post(
                OBSERVE.format("dep-abcdef0123456789"), {"name": "demo"}, format="json"
            )
        assert resp.status_code == 403
        mock_ensure.assert_not_called()
        assert OmegaDeploymentObserveLink.objects.count() == 0

    def test_admin_unconfirmed_id_gets_404_and_creates_nothing(self):
        from tracer.models.monitor import UserAlertMonitor
        from tracer.models.project import Project

        org, w1, _ = self._org()
        admin = self._user("admin-routed@acme.example", org, OrganizationRoles.ADMIN)
        projects_before = Project.objects.count()
        alerts_before = UserAlertMonitor.objects.count()
        with patch(
            "tracer.views.omega_deployments.verify_deployment_workspace_ownership",
            side_effect=DeploymentOwnershipError(
                "Deployment not found in this workspace.",
                status_code=404,
                code="deployment_not_found",
            ),
        ):
            resp = self._client(admin, w1).post(
                OBSERVE.format("dep-0000000000000001"), {"name": "demo"}, format="json"
            )
        assert resp.status_code == 404
        assert OmegaDeploymentObserveLink.objects.count() == 0
        assert Project.objects.count() == projects_before
        assert UserAlertMonitor.objects.count() == alerts_before

    def test_w2_admin_cannot_link_w1_id_and_w1_ee_service_ensure_succeeds(self):
        org, w1, w2 = self._org()
        w2_admin = self._user(
            "w2admin-routed@acme.example", org, OrganizationRoles.ADMIN
        )
        w1_member = self._user(
            "w1svc-routed@acme.example", org, OrganizationRoles.MEMBER
        )
        dep_id = "dep-1111222233334444"

        def fake_verify(*, deployment_id, organization_id, workspace_id):
            if workspace_id != str(w1.id):
                raise DeploymentOwnershipError(
                    "Deployment does not belong to this workspace.",
                    status_code=404,
                    code="deployment_not_found",
                )
            return VerifiedDeployment(
                deployment_id=deployment_id,
                organization_id=organization_id,
                workspace_id=workspace_id,
                name="svc-a",
            )

        target = MagicMock()
        target.project.id = "proj-1"
        target.project.name = "deploy/svc-a"
        target.created_project = True
        target.alerts = ()
        target.alerts_deferred = None

        with (
            patch(
                "tracer.views.omega_deployments.verify_deployment_workspace_ownership",
                side_effect=fake_verify,
            ),
            patch(
                "tracer.views.omega_deployments.ensure_observe_link",
                return_value=target,
            ) as mock_ensure,
        ):
            r_w2 = self._client(w2_admin, w2).post(
                OBSERVE.format(dep_id), {"name": "svc-a"}, format="json"
            )
            assert r_w2.status_code == 404
            mock_ensure.assert_not_called()

            # EE's service call: service token plus the expected organization.
            r_w1 = self._client(w1_member, w1).post(
                OBSERVE.format(dep_id),
                {"name": "svc-a"},
                format="json",
                HTTP_X_OMEGA_SERVICE_TOKEN="ee-internal-secret-token",
                HTTP_X_FI_EXPECTED_ORGANIZATION_ID=str(org.id),
            )
        assert r_w1.status_code == 200, r_w1.content
        mock_ensure.assert_called_once()
        assert mock_ensure.call_args.kwargs.get("workspace", w1) == w1
        assert "deploy/svc-a" in r_w1.content.decode()
