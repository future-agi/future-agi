"""FA-1 repair r3 (lens #6788 F4b): a console revoke of a grant key that is
already REVOKED locally (an admin edit) still marks the grant row revoked."""

import pytest

from agentcc.models import AgentccAPIKey
from agentcc.services import deployment_grants
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    GATEWAY_TARGETS,
    MetadataGateway,
    _env,
    _grant_model,
    _mint,
    gateway,
    world,
)
from agentcc.tests.test_mcp_service_provisioning import _bearer

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def test_revoking_an_already_revoked_grant_key_still_marks_the_grant(world, gateway):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    # An admin's status edit: the key is revoked, the grant row is not.
    AgentccAPIKey.no_workspace_objects.filter(pk=grant.api_key_id).update(
        status=AgentccAPIKey.REVOKED
    )
    response = _bearer(owner).post(f"/agentcc/api-keys/{grant.api_key_id}/revoke/")
    assert response.status_code == 200, response.content[:300]
    grant.refresh_from_db()
    assert grant.revoked_at is not None, "EE's list would still call it live"
    assert grant.revoked_reason == deployment_grants.REASON_KEY_REVOKED
    listed = ee.get(f"/agentcc/agent-keys/{parent.gateway_key_id}/grants/").json()
    assert [g["revoked_at"] is not None for g in listed["result"]["grants"]] == [True]
