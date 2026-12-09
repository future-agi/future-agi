"""FA-1 repair r2, part B (FA-3 wiring, lens #6613 F1): the grant key carries
its cap to the gateway as the reserved budget, over the grant's whole life.

``budget_limit_usd`` is ``spend_cap_micros`` in dollars, an exact decimal
string, and ``budget_period`` is ``grant``. The mint sets both, and every key
sync derives them from the grant row (as it does ``scopes``), so a tenant's
stored value is overridden.
"""

import pytest

from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    _env,
    _grant_model,
    _mint,
    gateway,
    urlpatterns,
    world,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


@pytest.mark.parametrize(
    "micros, dollars",
    [
        (50_000_000, "50"),
        (1_234_567, "1.234567"),
        (1, "0.000001"),
        (2_500_000, "2.5"),
        (49_999_999, "49.999999"),
    ],
)
def test_the_mint_sets_the_grant_budget_exactly(world, gateway, micros, dollars):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, spend_cap_micros=micros).json()["result"]
    assert made["spend_cap_micros"] == micros
    grant = _grant_model().objects.get(pk=made["grant_id"])
    sent = gateway.metadata[grant.api_key.gateway_key_id]
    assert sent["budget_limit_usd"] == dollars
    assert sent["budget_period"] == "grant"
    assert sent["scopes"] == "models"


def test_the_key_sync_derives_the_budget_from_the_grant_row(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent, spend_cap_micros=1_234_567).json()["result"]
    grant = _grant_model().objects.get(pk=made["grant_id"])
    # A tenant's stored values never reach the gateway; the row's do.
    AgentccAPIKey.no_workspace_objects.filter(pk=grant.api_key.pk).update(
        metadata={"budget_limit_usd": "9999", "budget_period": "monthly"}
    )
    key = AgentccAPIKey.no_workspace_objects.get(pk=grant.api_key.pk)
    sent = auth_bridge.server_owned_metadata([key])[key.pk]
    assert sent["budget_limit_usd"] == "1.234567"
    assert sent["budget_period"] == "grant"
    assert sent["scopes"] == "models"
    payload = auth_bridge.gateway_key_payload(key, sent)
    assert payload["metadata"]["budget_limit_usd"] == "1.234567"
    assert payload["metadata"]["budget_period"] == "grant"

    # A key that is no grant and no agent key gets none of it.
    plain, _ = auth_bridge.provision_key(
        name="console", user=owner, organization=org
    )
    assert plain.pk not in auth_bridge.server_owned_metadata([plain])
