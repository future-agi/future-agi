"""The voice simulation plan check reads the organization authentication
resolved for the request, never the one the legacy ``User.organization`` FK
names.

U's FK names A; U works in B. Before this change the LiveKit listener-token
and validate-credentials endpoints checked A's plan for B's work, and a
request with no organization had A's plan checked.
"""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization_membership import OrganizationMembership
from accounts.tests.legacy_org_helpers import (
    member_of_b_with_fk_a,
    org_with_workspace,
    signed_in,
)
from accounts.tests.test_rbac_regressions import _make_workspace_user
from simulate.views.livekit_api import LiveCallListenerTokenView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

VALIDATE_URL = "/simulate/api/livekit/validate-credentials/"
CALL_ID = "00000000-0000-4000-8000-000000000001"
LISTENER_URL = f"/simulate/api/livekit/listener-token/{CALL_ID}/"


@pytest.fixture
def orgs(db):
    org_a, ws_a = org_with_workspace("Legacy Org A")
    org_b, ws_b = org_with_workspace("Working Org B")
    return org_a, ws_a, org_b, ws_b


def _call_both(client):
    """Call both endpoints with the plan check stood in for, refusing, and
    return both responses and the organization each plan check was for."""
    checked = []

    def gate(organization):
        checked.append(organization.id)
        return Response({"message": "Voice simulation is unavailable"}, status=402)

    with patch("tfc.ee_gates.voice_sim_gate_response", side_effect=gate):
        validate = client.post(
            VALIDATE_URL,
            {
                "livekit_url": "wss://example.livekit.cloud",
                "api_key": "key",
                "api_secret": "secret",
            },
            format="json",
        )
        listener = client.get(LISTENER_URL)
    clear_workspace_context()
    return validate, listener, checked


def _checked_plans(client):
    """Return the organization each endpoint's plan check was for."""
    validate, listener, checked = _call_both(client)
    assert validate.status_code == 402, validate.content
    assert listener.status_code == 402, listener.content
    return checked


@pytest.mark.integration
@pytest.mark.django_db
class TestVoicePlanFollowsTheRequestOrganization:
    def test_the_working_organizations_plan_is_checked(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b)

        assert _checked_plans(signed_in(u, org_b, ws_b)) == [org_b.id, org_b.id]

    def test_a_user_removed_from_the_fk_organization_is_never_checked_there(self, orgs):
        org_a, ws_a, org_b, ws_b = orgs
        u = member_of_b_with_fk_a(org_a, ws_a, org_b, ws_b, still_in_a=False)

        # Asking for A, which they were removed from, is refused before any
        # plan check runs. The request is not moved to B either.
        validate, listener, checked = _call_both(signed_in(u, org_a, ws_a))

        for response in (validate, listener):
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
            assert response.json()["code"] == "tenant_selection_unavailable"
        assert checked == []

        # Working in B, only B's plan is checked.
        assert _checked_plans(signed_in(u, org_b, ws_b)) == [org_b.id, org_b.id]

    def test_without_a_request_organization_no_plan_is_checked(self, orgs):
        org_a, ws_a, _, _ = orgs
        # Removed from A, and a member of nothing else.
        u = _make_workspace_user(
            org_a,
            ws_a,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="sole-a-member",
        )
        OrganizationMembership._base_manager.filter(user=u).update(is_active=False)
        # Forced authentication resolves no organization, so the view is
        # left with only the FK, which names A.
        request = APIRequestFactory().get(LISTENER_URL)
        force_authenticate(request, user=u)
        checked = []

        def gate(organization):
            checked.append(organization.id)
            return Response({"message": "Voice simulation is unavailable"}, status=402)

        clear_workspace_context()
        try:
            with patch("tfc.ee_gates.voice_sim_gate_response", side_effect=gate):
                response = LiveCallListenerTokenView.as_view()(request, call_id=CALL_ID)
        finally:
            clear_workspace_context()

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
        assert checked == []
