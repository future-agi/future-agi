"""Tests for Item #4: per-deployment gateway grants and legacy parent-key adoption."""

from __future__ import annotations

import secrets
import time
import uuid
from unittest.mock import MagicMock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import include, path
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.omega_session import (
    AUDIENCE,
    PURPOSE_DEPLOYMENT_GRANTS_MINT,
    HostAssertionSigner,
)
from agentcc.models import AgentccAPIKey, AgentccDeploymentGrant
from agentcc.models.mcp_service_provisioning import AgentccEEAgentKey
from agentcc.services import (
    auth_bridge,
    ee_host_assertion,
    key_notices,
    retirement_733,
)
from agentcc.services import deployment_grants as grants
from agentcc.services import mcp_service_provisioning as provisioning
from agentcc.services.gateway_client import GatewayClientError
from agentcc.tests.test_mcp_service_provisioning import (
    FakeGateway,
    _bearer,
    _ee,
    _member,
    _mint,
    _org,
    _seed,
)

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]


@pytest.fixture
def signer(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    s = HostAssertionSigner(
        issuer="https://host.example.com",
        key_id="kid-test-1",
        private_key=private_key,
    )
    monkeypatch.setattr(ee_host_assertion, "load_signer", lambda: s)
    return s


@pytest.fixture
def gateway(monkeypatch, settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = True
    settings.AGENTCC_DEPLOYMENT_GRANT_MINT_ENABLED = True
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    fake = FakeGateway()
    for target in (
        "agentcc.services.auth_bridge.get_gateway_client",
        "agentcc.services.config_push.get_gateway_client",
        "agentcc.services.mcp_service_provisioning.get_gateway_client",
        "agentcc.services.deployment_grants.get_gateway_client",
    ):
        monkeypatch.setattr(target, lambda: fake)
    return fake


def _uuidv7() -> str:
    ms = time.time_ns() // 1_000_000
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return str(uuid.UUID(int=value))


def _assertion_for(
    signer, user, org, workspace, *, purpose=PURPOSE_DEPLOYMENT_GRANTS_MINT
):
    session = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )
    issued = signer.issue(
        subject=str(user.id),
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        role="owner",
        audience=AUDIENCE,
        now=int(time.time()),
        auth_method="session",
        credential_id=str(session.id),
        purpose=purpose,
    )
    return issued["accessToken"]


def test_adopt_legacy_parent_key_and_mint_list_revoke_grant(gateway, signer):
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _ee(org, owner)
    parent_id = _mint(ee, workspace)["agent_key_id"]
    parent_binding = AgentccEEAgentKey.objects.select_related("api_key").get(
        api_key__gateway_key_id=parent_id
    )
    assert parent_binding.api_key.user is None
    assert parent_binding.adopted_by is None

    # A non-admin Member cannot adopt a legacy parent key.
    member = _member(org, workspace)
    r_mem = _bearer(member).post(
        f"/agentcc/agent-keys/{parent_id}/adopt/", {}, format="json"
    )
    assert r_mem.status_code == 403

    # Owner adopts the unowned legacy parent key.
    r_adopt = _bearer(owner).post(
        f"/agentcc/agent-keys/{parent_id}/adopt/", {}, format="json"
    )
    assert r_adopt.status_code == 200
    assert r_adopt.json()["result"] == {
        "agent_key_id": parent_id,
        "owner": str(owner.id),
    }
    parent_binding.refresh_from_db()
    assert parent_binding.adopted_by_id == owner.id

    # Minting without X-Host-Assertion is refused 403 admin_attestation_required.
    idem = _uuidv7()
    body = {
        "deployment": "dep_alpha",
        "revision": 2,
        "spend_cap_micros": 5_000_000,
        "ttl_seconds": 3600,
    }
    r_no_assert = ee.post(
        f"/agentcc/agent-keys/{parent_id}/grants/",
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem,
    )
    assert r_no_assert.status_code == 403
    assert r_no_assert.json()["code"] == "admin_attestation_required"

    # Minting with a fresh host assertion succeeds (201) and returns the raw key once.
    tok1 = _assertion_for(signer, owner, org, workspace)
    r_mint = ee.post(
        f"/agentcc/agent-keys/{parent_id}/grants/",
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem,
        HTTP_X_HOST_ASSERTION=tok1,
    )
    assert r_mint.status_code == 201, r_mint.json()
    res = r_mint.json()["result"]
    grant_id = res["grant_id"]
    assert res["deployment"] == "dep_alpha"
    assert res["revision"] == 2
    assert res["spend_cap_micros"] == 5_000_000
    assert res["key"].startswith("sk-agentcc-")
    assert AgentccDeploymentGrant.objects.filter(pk=grant_id).exists()

    # Replaying the same Idempotency-Key with a new assertion returns 409 conflict without raw key.
    tok2 = _assertion_for(signer, owner, org, workspace)
    r_replay = ee.post(
        f"/agentcc/agent-keys/{parent_id}/grants/",
        body,
        format="json",
        HTTP_IDEMPOTENCY_KEY=idem,
        HTTP_X_HOST_ASSERTION=tok2,
    )
    assert r_replay.status_code == 409
    assert "key" not in r_replay.json()

    # Listing grants returns the grant metadata (and never the secret).
    r_list = ee.get(f"/agentcc/agent-keys/{parent_id}/grants/")
    assert r_list.status_code == 200
    listed = r_list.json()["result"]["grants"]
    assert len(listed) == 1
    assert listed[0]["grant_id"] == grant_id
    assert "key" not in listed[0]

    # Revoking the grant marks it revoked locally and revokes its key on gateway.
    r_rev = ee.delete(
        f"/agentcc/agent-keys/{parent_id}/grants/{grant_id}/",
        {"reason": grants.SUBJECTLESS_REASONS[0]},
        format="json",
    )
    assert r_rev.status_code == 200
    grant_row = AgentccDeploymentGrant.objects.select_related("api_key").get(
        pk=grant_id
    )
    assert grant_row.revoked_at is not None
    assert grant_row.revoked_reason == grants.SUBJECTLESS_REASONS[0]
    assert grant_row.api_key.status == AgentccAPIKey.REVOKED


def test_grant_cascade_on_parent_revoke_delete_and_workspace_deactivation(
    gateway, signer
):
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _ee(org, owner)
    parent_id = _mint(ee, workspace)["agent_key_id"]
    assert (
        _bearer(owner)
        .post(f"/agentcc/agent-keys/{parent_id}/adopt/", {}, format="json")
        .status_code
        == 200
    )

    def _make_grant(dep: str):
        tok = _assertion_for(signer, owner, org, workspace)
        resp = ee.post(
            f"/agentcc/agent-keys/{parent_id}/grants/",
            {"deployment": dep, "spend_cap_micros": 1_000_000, "ttl_seconds": 3600},
            format="json",
            HTTP_IDEMPOTENCY_KEY=_uuidv7(),
            HTTP_X_HOST_ASSERTION=tok,
        )
        assert resp.status_code == 201, resp.json()
        return AgentccDeploymentGrant.objects.select_related("api_key").get(
            pk=resp.json()["result"]["grant_id"]
        )

    # 1. Hard deleting a grant triggers pre_delete signal revoking its gateway key.
    g1 = _make_grant("dep_delete")
    g1_key_id = g1.api_key_id
    g1.delete()
    assert AgentccAPIKey._base_manager.get(pk=g1_key_id).status == AgentccAPIKey.REVOKED

    # 2. Deactivating the workspace triggers post_save signal revoking workspace grants.
    g2 = _make_grant("dep_ws_inactive")
    workspace.is_active = False
    workspace.save(update_fields=["is_active"])
    g2.refresh_from_db()
    assert g2.revoked_at is not None
    assert (
        AgentccAPIKey._base_manager.get(pk=g2.api_key_id).status
        == AgentccAPIKey.REVOKED
    )

    # 3. Re-activating workspace & revoking parent key cascades to live grants.
    workspace.is_active = True
    workspace.save(update_fields=["is_active"])
    g3 = _make_grant("dep_parent_revoke")
    r_parent_rev = ee.post(
        f"/agentcc/mcp/service/agent-keys/{parent_id}/revoke/", {}, format="json"
    )
    assert r_parent_rev.status_code == 200
    g3.refresh_from_db()
    assert g3.revoked_at is not None
    assert (
        AgentccAPIKey._base_manager.get(pk=g3.api_key_id).status
        == AgentccAPIKey.REVOKED
    )


@pytest.fixture
def console_grants(gateway, signer):
    """An Owner, and a function that makes an agent key with live grants."""
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _ee(org, owner)

    def make(*deployments):
        parent_id = _mint(ee, workspace)["agent_key_id"]
        adopted = _bearer(owner).post(
            f"/agentcc/agent-keys/{parent_id}/adopt/", {}, format="json"
        )
        assert adopted.status_code == 200
        made = []
        for deployment in deployments:
            response = ee.post(
                f"/agentcc/agent-keys/{parent_id}/grants/",
                {
                    "deployment": deployment,
                    "spend_cap_micros": 1_000_000,
                    "ttl_seconds": 3600,
                },
                format="json",
                HTTP_IDEMPOTENCY_KEY=_uuidv7(),
                HTTP_X_HOST_ASSERTION=_assertion_for(signer, owner, org, workspace),
            )
            assert response.status_code == 201, response.json()
            made.append(
                AgentccDeploymentGrant.objects.select_related("api_key").get(
                    pk=response.json()["result"]["grant_id"]
                )
            )
        return AgentccAPIKey._base_manager.get(gateway_key_id=parent_id), made

    return owner, make


def _is_live(grant):
    grant.refresh_from_db()
    key = AgentccAPIKey._base_manager.get(pk=grant.api_key_id)
    live = grant.revoked_at is None
    # The row and its key always say the same.
    assert (key.status == AgentccAPIKey.ACTIVE) is live
    return live


@pytest.mark.parametrize("action", ["revoke", "delete"])
def test_console_revoke_or_delete_of_an_agent_key_ends_its_grants(
    gateway, console_grants, django_capture_on_commit_callbacks, action
):
    owner, make = console_grants
    parent, made = make("dep_one", "dep_two")
    _, (other,) = make("dep_other")
    gateway.revoked.clear()

    url = f"/agentcc/api-keys/{parent.pk}/"
    with django_capture_on_commit_callbacks(execute=True):
        if action == "revoke":
            response = _bearer(owner).post(f"{url}revoke/", {}, format="json")
            assert response.status_code == 200, response.json()
        else:
            assert _bearer(owner).delete(url).status_code == 204

    parent = AgentccAPIKey._base_manager.get(pk=parent.pk)
    assert parent.status == AgentccAPIKey.REVOKED
    assert parent.deleted is (action == "delete")
    assert [_is_live(grant) for grant in made] == [False, False]
    assert {grant.revoked_reason for grant in made} == {grants.REASON_PARENT_REVOKED}
    # The gateway hears of the agent key and of each grant key.
    assert sorted(gateway.revoked) == sorted(
        [parent.gateway_key_id, *(grant.api_key.gateway_key_id for grant in made)]
    )
    # Another agent key's grant goes on.
    assert _is_live(other)


@pytest.mark.parametrize("action", ["revoke", "delete"])
def test_console_revoke_or_delete_of_a_grant_key_ends_only_that_grant(
    console_grants, action
):
    owner, make = console_grants
    parent, (grant, sibling) = make("dep_one", "dep_two")

    url = f"/agentcc/api-keys/{grant.api_key_id}/"
    if action == "revoke":
        assert _bearer(owner).post(f"{url}revoke/", {}).status_code == 200
    else:
        assert _bearer(owner).delete(url).status_code == 204

    assert not _is_live(grant)
    assert grant.revoked_reason == grants.REASON_KEY_REVOKED
    assert _is_live(sibling)
    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.ACTIVE


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "error",
    [
        GatewayClientError("unavailable", status_code=503),
        httpx.ReadError("the connection broke"),
    ],
    ids=["503", "broken connection"],
)
def test_a_grant_key_the_gateway_did_not_revoke_is_sent_again(
    gateway, console_grants, monkeypatch, error
):
    owner, make = console_grants
    parent, made = make("dep_one", "dep_two")
    grant_keys = {grant.api_key.gateway_key_id for grant in made}
    tried = []

    def revoke_key(key_id):
        tried.append(key_id)
        if key_id in grant_keys:
            raise error
        return {}

    monkeypatch.setattr(gateway, "revoke_key", revoke_key)

    response = _bearer(owner).post(f"/agentcc/api-keys/{parent.pk}/revoke/", {})

    assert response.status_code == 200, response.json()
    assert [_is_live(grant) for grant in made] == [False, False]
    # The first failure does not stop the second call.
    assert set(tried) == {parent.gateway_key_id, *grant_keys}

    # The gateway is back: the scheduled sweep sends both again.
    cache.delete(key_notices.NOTICE_SWEEP_FAILED_RUNS_KEY)
    back = MagicMock()
    key_notices.sweep(back)
    sent_again = {call.args[0] for call in back.revoke_key.call_args_list}
    assert grant_keys <= sent_again


@pytest.mark.django_db(transaction=True)
def test_a_delete_that_fails_leaves_the_key_and_its_grants_revoked(
    console_grants, monkeypatch
):
    _, make = console_grants
    parent, (grant,) = make("dep_one")
    monkeypatch.setattr(
        AgentccAPIKey, "delete", MagicMock(side_effect=RuntimeError("no database"))
    )

    with pytest.raises(RuntimeError):
        auth_bridge.retire_key(parent)

    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.REVOKED
    assert not _is_live(grant)


def test_retirement_locks_a_grant_before_its_key(gateway, console_grants, monkeypatch):
    monkeypatch.setattr(gateway, "list_keys", lambda: {"data": []}, raising=False)
    _, make = console_grants
    _, (grant,) = make("dep_one")
    AgentccAPIKey._base_manager.filter(pk=grant.api_key_id).update(owner="playground")

    with CaptureQueriesContext(
        connection,
    ) as queries:
        retirement_733.retire_selected_keys(MagicMock(issuance_is_off=lambda: True))

    locked = [
        "grant" if f'FROM "{AgentccDeploymentGrant._meta.db_table}"' in sql else "key"
        for sql in (query["sql"] for query in queries)
        if "FOR UPDATE" in sql and grant.api_key_id.hex in sql
    ]
    assert locked[:2] == ["grant", "key"]
    assert not _is_live(grant)
