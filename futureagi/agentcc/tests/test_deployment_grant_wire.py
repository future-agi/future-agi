"""FA-1 repair r2, part D (F12, ADDENDUM-1): the wire EE's strict reader
depends on, name for name.

The tests pin each answer's exact key set, no more and no fewer.
"""

import hashlib

import pytest

from agentcc.tests import test_deployment_grants as _test_deployment_grants
from agentcc.tests.test_deployment_grants import (  # noqa: F401
    _env,
    _grant_model,
    _idem,
    _mint,
    _parent,
    _url,
    urlpatterns,
)

# Shared fixtures, bound by name so pytest finds them in this module.
world = _test_deployment_grants.world
gateway = _test_deployment_grants.gateway

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

MINT_KEYS = {
    "grant_id",
    "agent_key_id",
    "organization",
    "workspace",
    "deployment",
    "revision",
    "gateway_scopes",
    "spend_cap_micros",
    "issued_at",
    "expires_at",
    "key",
}
ITEM_KEYS = {
    "grant_id",
    "agent_key_id",
    "organization",
    "workspace",
    "deployment",
    "revision",
    "gateway_scopes",
    "spend_cap_micros",
    "issued_at",
    "expires_at",
    "created_at",
    "revoked_at",
    "revoked_reason",
    "exchange_idempotency_key_sha256",
    "spent_micros",
    "calls",
}


def _iso(moment):
    return moment.isoformat().replace("+00:00", "Z")


def test_the_201_has_exactly_the_wire_keys(world):
    org, owner, workspace, ee, parent = world
    response = _mint(ee, parent, deployment="dep-1", revision=3, spend_cap_micros=900)
    assert response.status_code == 201, response.json()
    result = response.json()["result"]
    assert set(result) == MINT_KEYS
    grant = _grant_model().objects.get(pk=result["grant_id"])
    assert result["agent_key_id"] == result["grant_id"] == str(grant.id)
    assert result["organization"] == str(org.id)
    assert result["workspace"] == str(workspace.id)
    assert result["deployment"] == "dep-1" and result["revision"] == 3
    assert result["gateway_scopes"] == ["models"]
    assert result["spend_cap_micros"] == 900
    assert result["issued_at"] == _iso(grant.created_at)
    assert result["expires_at"] == _iso(grant.expires_at)
    assert result["key"].startswith("sk-agentcc-")
    # No revision asked: the answer says null.
    assert _mint(ee, parent, deployment="dep-2").json()["result"]["revision"] is None


@pytest.mark.parametrize(
    "scopes", [["models", "mcp"], ["mcp"], "models", [], None, ["Models"], [1]]
)
def test_gateway_scopes_if_present_must_equal_models(world, gateway, scopes):
    org, owner, workspace, ee, parent = world
    refused = _mint(ee, parent, gateway_scopes=scopes)
    assert refused.status_code == 400, refused.json()
    assert refused.json()["code"] == "invalid"
    # Refused for its value, not as an unknown field.
    assert "Unknown field" not in refused.json()["message"]
    assert "gateway_scopes" in refused.json()["message"]
    assert gateway.created == []
    assert not _grant_model().objects.exists()


def test_gateway_scopes_models_is_accepted_and_other_unknown_fields_are_not(
    world, gateway
):
    org, owner, workspace, ee, parent = world
    ok = _mint(ee, parent, gateway_scopes=["models"])
    assert ok.status_code == 201, ok.json()
    assert ok.json()["result"]["gateway_scopes"] == ["models"]
    other = _mint(ee, parent, replica="r1")
    assert other.status_code == 400
    assert "Unknown field: replica" in other.json()["message"]
    assert len(gateway.created) == 1


def test_the_list_has_exactly_the_wire_keys_and_filters_by_the_exchange_key(world):
    org, owner, workspace, ee, parent = world
    first_raw, second_raw = _idem(), _idem()
    first = _mint(ee, parent, first_raw, deployment="dep-1", revision=2).json()
    second = _mint(ee, parent, second_raw, deployment="dep-2").json()
    assert first["result"]["key"] not in str(second)
    other_parent = _parent(org, workspace, owner)
    _mint(ee, other_parent, deployment="dep-3")

    everything = ee.get(_url(parent))
    assert everything.status_code == 200
    result = everything.json()["result"]
    assert set(result) == {"organization", "workspace", "grants"}
    assert result["organization"] == str(org.id)
    assert result["workspace"] == str(workspace.id)
    assert len(result["grants"]) == 2
    for item in result["grants"]:
        assert set(item) == ITEM_KEYS
        assert item["agent_key_id"] == item["grant_id"]
        assert item["organization"] == str(org.id)
        assert item["workspace"] == str(workspace.id)
        assert item["gateway_scopes"] == ["models"]
        assert item["issued_at"] == item["created_at"]
        assert item["revoked_at"] is None and item["revoked_reason"] is None
    # The raw Idempotency-Keys and the secrets are never echoed.
    body = everything.content.decode()
    assert first_raw not in body and second_raw not in body
    assert "sk-agentcc-" not in body

    by_deployment = {i["deployment"]: i for i in result["grants"]}
    assert by_deployment["dep-1"]["revision"] == 2
    assert by_deployment["dep-2"]["revision"] is None
    assert by_deployment["dep-1"]["exchange_idempotency_key_sha256"] == (
        hashlib.sha256(first_raw.encode()).hexdigest()
    )
    assert by_deployment["dep-2"]["exchange_idempotency_key_sha256"] == (
        hashlib.sha256(second_raw.encode()).hexdigest()
    )
    # The stored value is the hash, not the raw key.
    stored = _grant_model().objects.get(pk=first["result"]["grant_id"])
    assert stored.idempotency_key_sha256 == (
        hashlib.sha256(first_raw.encode()).hexdigest()
    )

    found = ee.get(_url(parent), {"exchange_idempotency_key": first_raw})
    assert found.status_code == 200
    assert [g["grant_id"] for g in found.json()["result"]["grants"]] == [
        first["result"]["grant_id"]
    ]
    assert found.json()["result"]["organization"] == str(org.id)
    assert first_raw not in found.content.decode()
    nothing = ee.get(_url(parent), {"exchange_idempotency_key": _idem()})
    assert nothing.json()["result"]["grants"] == []
    # Another parent's grant is never found through this parent.
    assert (
        len(ee.get(_url(parent)).json()["result"]["grants"]) == 2
    )  # absent parameter: today's answer


def test_the_409_replay_names_the_grant_as_agent_key_id_too(world):
    org, owner, workspace, ee, parent = world
    raw = _idem()
    first = _mint(ee, parent, raw, deployment="dep-1").json()["result"]
    replay = _mint(ee, parent, raw, deployment="dep-1")
    assert replay.status_code == 409
    body = replay.json()
    assert body["code"] == "agent_key_exchange_replayed"
    assert body["grant_id"] == body["agent_key_id"] == first["grant_id"]
    assert {"grant_id", "agent_key_id", "expires_at", "revoked"} <= set(body)
    assert "sk-agentcc-" not in replay.content.decode()


def test_the_delete_still_takes_the_grant_uuid_and_names_agent_key_id(world):
    org, owner, workspace, ee, parent = world
    made = _mint(ee, parent).json()["result"]
    response = ee.delete(
        _url(parent, made["grant_id"]), {"reason": "grant_rejected"}, format="json"
    )
    assert response.status_code == 200
    assert response.json()["result"] == {
        "grant_id": made["grant_id"],
        "agent_key_id": made["grant_id"],
        "revoked": True,
        "revoked_reason": "grant_rejected",
    }
    assert ee.get(_url(parent)).json()["result"]["grants"][0]["revoked_at"] is not None
