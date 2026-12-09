"""FA-1 repair r2, part C (F10): a key that exists on the gateway but not in
Django, whose server metadata says ``scopes=models``, is a grant key whose row
is gone. Key sync revokes it on the gateway and never adopts it as a local
record (an adopted copy would be an ordinary user key, scope and budget lost).
"""

import secrets

import pytest

from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    _env,
    gateway,
    urlpatterns,
    world,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


def _orphan(org, owner, **metadata):
    return {
        "id": "key_" + secrets.token_hex(12),
        "status": "active",
        "key_prefix": "sk-agentcc-ab",
        "name": "Omega EE grant: dep",
        "metadata": {"org_id": str(org.id), "user_id": str(owner.id), **metadata},
    }


@pytest.mark.parametrize("scoped_to_org", [True, False])
def test_a_gateway_only_models_scoped_key_is_revoked_never_adopted(
    world, gateway, scoped_to_org
):
    org, owner, workspace, ee, parent = world
    orphan = _orphan(org, owner, scopes="models")
    ordinary = _orphan(org, owner)
    gateway.listing = [orphan, ordinary]

    auth_bridge.sync_keys(org if scoped_to_org else None)

    assert orphan["id"] in gateway.revoked
    assert not AgentccAPIKey._base_manager.filter(gateway_key_id=orphan["id"]).exists()
    # Any other gateway-only key of a live member is adopted, as before.
    assert ordinary["id"] not in gateway.revoked
    adopted = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=ordinary["id"])
    assert adopted.status == AgentccAPIKey.ACTIVE


def test_an_already_revoked_gateway_only_models_key_is_left_alone(world, gateway):
    org, owner, workspace, ee, parent = world
    orphan = {**_orphan(org, owner, scopes="models"), "status": "revoked"}
    gateway.listing = [orphan]
    auth_bridge.sync_keys(org)
    assert orphan["id"] not in gateway.revoked
    assert not AgentccAPIKey._base_manager.filter(gateway_key_id=orphan["id"]).exists()
