"""FA-4: live-grant caps for deployment grants.

A grant never counts toward the org's workspace agent-key cap
(``agent_key_cap_reached``). Two caps of its own apply, both refused 409
``grant_cap_reached`` (never ``agent_key_cap_reached``): live grants of one
(organization, deployment) and live grants of the whole org. Live means not
revoked and not expired. The caps are checked under the org lock after a
replay is answered and before the gateway makes any key, so a capped mint
makes nothing. A renewal (a new Idempotency-Key for the same deployment) at
the cap is refused too and leaves every live grant as it was.

The gateway is faked at its admin client; every key and secret is generated
at run time.
"""

from datetime import timedelta

from django.utils import timezone

from agentcc.models import AgentccAPIKey
from agentcc.services import deployment_grants
from agentcc.services import ee_agent_key_policy as policy
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.tests.test_deployment_grants import (  # noqa: F401 (fixtures)
    _env,
    _grant_model,
    _idem,
    _mint,
    _parent,
    gateway,
    pytestmark,
    urlpatterns,
    world,
)
from agentcc.tests.test_mcp_service_provisioning import KEYS, _revoke_url, _seed, uuid7

CAP = deployment_grants.GRANT_CAP_PER_DEPLOYMENT
CODE = "grant_cap_reached"


def _fill(ee, parent, n, deployment="dep-1", **body):
    return [
        _mint(ee, parent, deployment=deployment, **body).json()["result"]
        for _ in range(n)
    ]


def _refused(response, scope, limit, live):
    body = response.json()
    assert response.status_code == 409, body
    assert body["code"] == CODE
    assert body["code"] != policy.CODE_CAP_REACHED
    assert (body["scope"], body["limit"], body["live"]) == (scope, limit, live)
    assert "key" not in body and "sk-agentcc-" not in response.content.decode()


def test_the_caps_are_the_release_leads_numbers():
    assert deployment_grants.GRANT_CAP_PER_DEPLOYMENT == 16
    assert deployment_grants.GRANT_POOL_PER_ORG == 256


def test_a_grant_mints_with_the_org_at_its_workspace_key_cap(
    world,  # noqa: F811
    gateway,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setenv(policy.CAP_ENV, "1")
    org, owner, workspace, ee, parent = world
    assert policy.live_agent_keys(org).count() == policy.cap() == 1
    response = _mint(ee, parent)
    assert response.status_code == 201, response.json()
    assert policy.live_agent_keys(org).count() == 1


def test_live_grants_never_block_a_workspace_key_mint_or_rotation(
    world,  # noqa: F811
    gateway,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(provisioning, "broker_enabled", lambda: True)
    # The workspace-key mint and rotation go through the agent-key gate too.
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    monkeypatch.setenv(provisioning.PUBLIC_URL_ENV, "https://gateway.example.com")
    monkeypatch.setenv(policy.CAP_ENV, "2")
    org, owner, workspace, ee, parent = world
    # The existing agent-key mint passes no person to the key-creation path,
    # which refuses it (ValueError) while CN22 is off, so the test gives it
    # the org's owner; the cap and rotation logic under test are unchanged.
    real_provision = provisioning.auth_bridge.provision_key
    monkeypatch.setattr(
        provisioning.auth_bridge,
        "provision_key",
        lambda **kw: real_provision(**{**kw, "user": kw.get("user") or owner}),
    )
    _seed(org)
    assert len(_fill(ee, parent, 3)) == 3  # more grants than the key cap
    assert policy.live_agent_keys(org).count() == 1

    minted = ee.post(
        KEYS,
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=uuid7(),
    )
    assert minted.status_code == 201, minted.json()
    assert policy.live_agent_keys(org).count() == 2
    # Rotation: revoke the old key, mint its successor.
    first = minted.json()["result"]["agent_key_id"]
    assert ee.post(_revoke_url(first)).status_code == 200
    again = ee.post(
        KEYS,
        {"workspace": str(workspace.id)},
        format="json",
        HTTP_IDEMPOTENCY_KEY=uuid7(),
    )
    assert again.status_code == 201, again.json()


def test_the_next_live_grant_of_a_deployment_is_refused_and_makes_nothing(
    world,  # noqa: F811
    gateway,  # noqa: F811
):
    org, owner, workspace, ee, parent = world
    _fill(ee, parent, CAP)
    made = len(gateway.created)
    refused = _mint(ee, parent, deployment="dep-1")
    _refused(refused, "deployment", CAP, CAP)
    assert len(gateway.created) == made  # the gateway was not called
    assert _grant_model().objects.count() == CAP
    # Another deployment of the org is unaffected.
    assert _mint(ee, parent, deployment="dep-2").status_code == 201


def test_the_org_pool_refuses_across_deployments(world, gateway, monkeypatch):  # noqa: F811
    monkeypatch.setattr(deployment_grants, "GRANT_POOL_PER_ORG", 3)
    org, owner, workspace, ee, parent = world
    for name in ("a", "b", "c"):
        assert _mint(ee, parent, deployment=f"dep-{name}").status_code == 201
    made = len(gateway.created)
    _refused(_mint(ee, parent, deployment="dep-d"), "org", 3, 3)
    assert len(gateway.created) == made
    # Another org has its own pool.
    from agentcc.tests.test_deployment_grants import _ee, _org

    org2, owner2, ws2 = _org("Other org")
    ee2, _ = _ee(org2, owner2)
    assert _mint(ee2, _parent(org2, ws2, owner2), deployment="dep-a").status_code == 201


def test_a_revoked_or_expired_grant_frees_its_slot(world, gateway, monkeypatch):  # noqa: F811
    monkeypatch.setattr(deployment_grants, "GRANT_POOL_PER_ORG", 3)
    org, owner, workspace, ee, parent = world
    grants = [
        _mint(ee, parent, deployment=f"dep-{i}").json()["result"] for i in range(3)
    ]
    assert _mint(ee, parent, deployment="dep-x").status_code == 409

    revoke = ee.delete(
        f"/agentcc/agent-keys/{parent.gateway_key_id}/grants/{grants[0]['grant_id']}/",
        {"reason": "grant_rejected"},
        format="json",
    )
    assert revoke.status_code == 200
    assert _mint(ee, parent, deployment="dep-x").status_code == 201

    assert _mint(ee, parent, deployment="dep-y").status_code == 409
    _grant_model().objects.filter(pk=grants[1]["grant_id"]).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )
    assert _mint(ee, parent, deployment="dep-y").status_code == 201


def test_a_replay_at_the_cap_is_still_a_replay(world, gateway):  # noqa: F811
    org, owner, workspace, ee, parent = world
    _fill(ee, parent, CAP - 1)
    key = _idem()
    assert _mint(ee, parent, key, deployment="dep-1").status_code == 201
    replay = _mint(ee, parent, key, deployment="dep-1")
    assert replay.status_code == 409
    assert replay.json()["code"] == "agent_key_exchange_replayed"
    _refused(_mint(ee, parent, deployment="dep-1"), "deployment", CAP, CAP)


def test_capped_renewal_keeps_the_current_live_grant(world, gateway):  # noqa: F811
    org, owner, workspace, ee, parent = world
    live = _fill(ee, parent, CAP, deployment="dep-1", revision=4)
    rows = {
        r.pk: (r.expires_at, r.revoked_at, r.api_key.status)
        for r in _grant_model().objects.all()
    }
    made, revoked = len(gateway.created), list(gateway.revoked)

    renewal = _mint(ee, parent, _idem(), deployment="dep-1", revision=4)
    _refused(renewal, "deployment", CAP, CAP)
    for made_grant in live:
        assert made_grant["key"] not in renewal.content.decode()

    assert len(gateway.created) == made
    assert gateway.revoked == revoked  # no revoke push
    after = _grant_model().objects.all()
    assert len(after) == CAP
    for r in after:
        assert (r.expires_at, r.revoked_at, r.api_key.status) == rows[r.pk]
        assert r.revoked_at is None
        assert r.api_key.status == AgentccAPIKey.ACTIVE
