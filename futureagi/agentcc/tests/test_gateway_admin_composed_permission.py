"""A role check inside a composed permission keeps DRF's own 403.

``WorkspaceAgentKeysView`` admits EE's service credential or a signed-in org
Owner or Admin (``IsEEServiceCredential | (IsAuthenticated & ...)``). It is a
read, not a gateway config write, so a Member's 403 there is DRF's default
permission denial, byte for byte as before: no GATEWAY_ADMIN_ONLY refusal, and
the OR still checks each operand.
"""

import pytest
from django.urls import include, path
from rest_framework import status
from rest_framework.exceptions import PermissionDenied

from accounts.authentication import custom_exception_handler
from agentcc.tests.test_mcp_service_provisioning import _bearer, _member, _org

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


@pytest.fixture(autouse=True)
def _provisioning_on(settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True


def test_member_read_of_workspace_agent_keys_keeps_the_default_403_body():
    org, _owner, workspace = _org()
    member = _member(org, workspace)
    response = _bearer(member).get(
        f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-keys/"
    )
    assert response.status_code == status.HTTP_403_FORBIDDEN
    legacy = dict(custom_exception_handler(PermissionDenied(), {}).data)
    body = response.json()
    assert body == legacy
    assert isinstance(body["error"], str)
