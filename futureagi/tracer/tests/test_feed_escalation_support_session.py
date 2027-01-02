"""Feed escalation settings enforce support-session write restrictions."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.feed_escalation import FeedEscalationPolicy

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

SETTINGS_URL = "/tracer/feed/escalation-settings/"


def _workspace_admin(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="feed-escalation-admin",
    )


def _workspace_viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="feed-escalation-viewer",
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="feed-escalation-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture(autouse=True)
def _allow_error_feed(monkeypatch):
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **kw: None)


def _policy(workspace):
    return FeedEscalationPolicy.no_workspace_objects.get(workspace=workspace)


def test_support_admin_patch_has_no_side_effects(
    organization, workspace, django_capture_on_commit_callbacks
):
    actor = _workspace_admin(organization, workspace)
    policy = _policy(workspace)
    saved = FeedEscalationPolicy.no_workspace_objects.values().get(workspace=workspace)

    with django_capture_on_commit_callbacks(execute=True):
        with patch("tracer.services.feed_escalation_settings._wake_workspace") as wake:
            response = _support_client(actor, workspace).patch(
                SETTINGS_URL,
                {"revision": policy.revision, "min_findings": 25},
                format="json",
            )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    policy.refresh_from_db()
    current = FeedEscalationPolicy.no_workspace_objects.values().get(
        workspace=workspace
    )
    assert current == saved
    wake.assert_not_called()


def test_support_admin_can_read_policy(organization, workspace):
    actor = _workspace_admin(organization, workspace)
    _policy(workspace)

    response = _support_client(actor, workspace).get(SETTINGS_URL)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.data["result"]["can_edit"] is True


def test_admin_patch_and_viewer_refusal(organization, workspace):
    admin = _workspace_admin(organization, workspace)
    viewer = _workspace_viewer(organization, workspace)
    policy = _policy(workspace)

    response = sign_in(admin, workspace=workspace).patch(
        SETTINGS_URL,
        {"revision": policy.revision, "min_findings": 25},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    policy.refresh_from_db()
    assert policy.min_findings == 25
    assert policy.revision == 1
    assert policy.updated_by_id == admin.id

    response = sign_in(viewer, workspace=workspace).patch(
        SETTINGS_URL,
        {"revision": policy.revision, "min_findings": 30},
        format="json",
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    policy.refresh_from_db()
    assert policy.min_findings == 25
    assert policy.revision == 1
