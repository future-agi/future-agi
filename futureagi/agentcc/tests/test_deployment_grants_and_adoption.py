"""Tests for Item #4: per-deployment gateway grants and legacy parent-key adoption."""

from __future__ import annotations

import secrets
import socket
import time
import uuid
from datetime import timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.admin.sites import AdminSite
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
from agentcc.admin import AgentccAPIKeyAdmin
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
from agentcc.services.gateway_client import GatewayClient, GatewayClientError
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

    def revoke_key(key_id, timeout=None):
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


def _in_admin(action, *keys):
    """Do ``action`` to ``keys`` as Django admin does."""
    model_admin = AgentccAPIKeyAdmin(AgentccAPIKey, AdminSite())
    if action == "delete":
        for key in keys:
            model_admin.delete_model(None, key)
    elif action == "bulk delete":
        pks = [key.pk for key in keys]
        model_admin.delete_queryset(
            None, AgentccAPIKey._base_manager.filter(pk__in=pks)
        )
    else:
        field, value = action
        for key in keys:
            setattr(key, field, value)
            model_admin.save_model(None, key, form=None, change=True)


@pytest.mark.parametrize(
    "action",
    [
        ("status", AgentccAPIKey.REVOKED),
        ("status", AgentccAPIKey.EXPIRED),
        ("deleted", True),
        "delete",
        "bulk delete",
    ],
    ids=str,
)
def test_admin_ends_the_grants_of_an_agent_key_it_stops(
    gateway, console_grants, django_capture_on_commit_callbacks, action
):
    _, make = console_grants
    parent, made = make("dep_one", "dep_two")
    _, (other,) = make("dep_other")
    gateway.revoked.clear()

    with django_capture_on_commit_callbacks(execute=True):
        _in_admin(action, parent)

    assert [_is_live(grant) for grant in made] == [False, False]
    assert sorted(gateway.revoked) == sorted(
        [parent.gateway_key_id, *(grant.api_key.gateway_key_id for grant in made)]
    )
    assert _is_live(other)

    # Stopping the same key again changes nothing.
    ended = [(grant.revoked_at, grant.revoked_reason) for grant in made]
    gateway.revoked.clear()
    with django_capture_on_commit_callbacks(execute=True):
        _in_admin(action, parent)
    assert [_is_live(grant) for grant in made] == [False, False]
    assert [(grant.revoked_at, grant.revoked_reason) for grant in made] == ended
    assert gateway.revoked == [parent.gateway_key_id]


def test_an_admin_edit_that_keeps_the_agent_key_active_keeps_its_grants(
    console_grants,
):
    _, make = console_grants
    parent, (grant,) = make("dep_one")

    _in_admin(("name", "renamed"), parent)

    assert _is_live(grant)


@pytest.mark.parametrize(
    "action", [("status", AgentccAPIKey.REVOKED), "delete"], ids=str
)
def test_admin_stops_a_grant_key_and_only_that_grant(console_grants, action):
    _, make = console_grants
    parent, (grant, sibling) = make("dep_one", "dep_two")

    with CaptureQueriesContext(connection) as queries:
        _in_admin(action, grant.api_key)

    assert not _is_live(grant)
    assert grant.revoked_reason == grants.REASON_KEY_REVOKED
    assert _is_live(sibling)
    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.ACTIVE
    # The grant's row is locked before its key's row is written.
    sqls = [query["sql"] for query in queries]
    grant_locked = next(
        i
        for i, sql in enumerate(sqls)
        if "FOR UPDATE" in sql and AgentccDeploymentGrant._meta.db_table in sql
    )
    key_written = next(
        i
        for i, sql in enumerate(sqls)
        if sql.startswith(f'UPDATE "{AgentccAPIKey._meta.db_table}"')
    )
    assert grant_locked < key_written


def test_an_admin_bulk_delete_of_an_agent_key_and_its_grant_keys(console_grants):
    _, make = console_grants
    parent, made = make("dep_one", "dep_two")

    _in_admin("bulk delete", parent, *(grant.api_key for grant in made))

    assert [_is_live(grant) for grant in made] == [False, False]
    keys = AgentccAPIKey._base_manager.filter(
        pk__in=[parent.pk, *(grant.api_key_id for grant in made)]
    )
    assert set(keys.values_list("status", "deleted")) == {(AgentccAPIKey.REVOKED, True)}


def test_a_revoke_learned_from_the_key_sync_ends_the_grants(
    gateway, console_grants, monkeypatch, django_capture_on_commit_callbacks
):
    _, make = console_grants
    parent, made = make("dep_one", "dep_two")
    _, (other,) = make("dep_other")

    def entry(key, status="active"):
        return {
            "id": key.gateway_key_id,
            "key_prefix": key.key_prefix,
            "status": status,
            "source": "sync",
            "metadata": {"org_id": str(key.organization_id)},
        }

    listed = [entry(parent, "revoked"), *(entry(grant.api_key) for grant in made)]
    monkeypatch.setattr(gateway, "list_keys", lambda: {"data": listed}, raising=False)
    imported = MagicMock(return_value={"loaded": 0})
    monkeypatch.setattr(gateway, "import_keys", imported, raising=False)
    gateway.revoked.clear()

    with django_capture_on_commit_callbacks(execute=True):
        auth_bridge.sync_keys(org=parent.organization)

    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.REVOKED
    assert [_is_live(grant) for grant in made] == [False, False]
    assert {grant.revoked_reason for grant in made} == {grants.REASON_PARENT_REVOKED}
    grant_keys = {grant.api_key.gateway_key_id for grant in made}
    assert set(gateway.revoked) == grant_keys
    assert _is_live(other)
    # Neither the agent key nor its grants' keys are pushed back.
    pushed = {key["id"] for call in imported.call_args_list for key in call.args[0]}
    assert not pushed & {parent.gateway_key_id, *grant_keys}

    ended = [grant.revoked_at for grant in made]
    auth_bridge.sync_keys(org=parent.organization)
    assert [_is_live(grant) for grant in made] == [False, False]
    assert [grant.revoked_at for grant in made] == ended


@pytest.fixture
def rotate(console_grants, gateway, monkeypatch, django_capture_on_commit_callbacks):
    """Rotates an agent key's secret, or ends the grace period, as the console
    does."""
    owner, _ = console_grants
    monkeypatch.setattr(gateway, "import_keys", MagicMock(), raising=False)

    def post(key, action="rotate-secret", **data):
        with django_capture_on_commit_callbacks(execute=True):
            response = _bearer(owner).post(
                f"/agentcc/api-keys/{key.pk}/{action}/", data, format="json"
            )
        assert response.status_code == 200, response.json()
        key.refresh_from_db()
        assert key.status == AgentccAPIKey.ACTIVE

    return post


def _ends_at(grant):
    """When a live grant ends; its key always says the same."""
    assert _is_live(grant)
    assert AgentccAPIKey._base_manager.get(pk=grant.api_key_id).expires_at == (
        grant.expires_at
    )
    return grant.expires_at


def _grant_made_at(grant, moment):
    AgentccDeploymentGrant.objects.filter(pk=grant.pk).update(created_at=moment)


def test_rotating_with_no_grace_period_ends_the_grants_at_once(
    gateway, console_grants, rotate
):
    _, make = console_grants
    parent, made = make("dep_one", "dep_two")
    _, (other,) = make("dep_other")
    gateway.revoked.clear()

    rotate(parent, grace_period="none")

    assert [_is_live(grant) for grant in made] == [False, False]
    assert sorted(gateway.revoked) == sorted(
        grant.api_key.gateway_key_id for grant in made
    )
    assert _is_live(other)


def test_rotating_with_a_grace_period_ends_the_grants_with_the_old_secret(
    gateway, console_grants, rotate
):
    _, make = console_grants
    parent, (long, short) = make("dep_long", "dep_short")
    _, (other,) = make("dep_other")
    now = timezone.now()
    for grant, ends in ((long, now + timedelta(days=5)), (other, now + timedelta(5))):
        AgentccDeploymentGrant.objects.filter(pk=grant.pk).update(expires_at=ends)
        AgentccAPIKey._base_manager.filter(pk=grant.api_key_id).update(expires_at=ends)
    ends_already = short.expires_at
    gateway.revoked.clear()

    rotate(parent, grace_period="24h")

    assert _ends_at(long) == parent.previous_key_expires_at
    # One that ends sooner keeps its end.
    assert _ends_at(short) == ends_already
    assert _ends_at(other) == now + timedelta(days=5)
    assert gateway.revoked == []


@pytest.mark.parametrize("ended_by", ["the console", "a second rotation"])
def test_grants_end_at_once_when_their_secret_is_dropped(
    gateway, console_grants, rotate, ended_by
):
    _, make = console_grants
    parent, (before, after) = make("dep_before", "dep_after")
    rotate(parent, grace_period="24h")
    _grant_made_at(before, parent.secret_rotated_at - timedelta(minutes=1))
    _grant_made_at(after, parent.secret_rotated_at + timedelta(microseconds=1))
    assert _is_live(before)

    if ended_by == "the console":
        rotate(parent, "end-grace-period")
    else:
        rotate(parent, grace_period="24h")

    assert not _is_live(before)
    assert _is_live(after)
    assert before.api_key.gateway_key_id in gateway.revoked
    assert after.api_key.gateway_key_id not in gateway.revoked


def test_rotating_a_grant_keys_secret_keeps_the_grant(
    gateway, console_grants, monkeypatch
):
    _, make = console_grants
    _, (grant,) = make("dep_one")
    monkeypatch.setattr(gateway, "import_keys", MagicMock(), raising=False)

    auth_bridge.rotate_key_secret(grant.api_key)

    assert _is_live(grant)


@pytest.mark.parametrize("ends_in", [timedelta(hours=-1), timedelta(minutes=10)])
def test_an_earlier_expiry_set_in_admin_reaches_the_grants(console_grants, ends_in):
    _, make = console_grants
    parent, made = make("dep_one", "dep_two")
    _, (other,) = make("dep_other")
    before = other.expires_at
    ends = timezone.now() + ends_in

    _in_admin(("expires_at", ends), parent)

    for grant in made:
        grant.refresh_from_db()
        assert grant.expires_at == ends
        key = AgentccAPIKey._base_manager.get(pk=grant.api_key_id)
        assert key.expires_at == ends
        # The gateway has yet to confirm it, so the sweep and the key sync do.
        assert key.sync_version > key.gateway_notified_version
    other.refresh_from_db()
    assert other.expires_at == before


@pytest.mark.django_db(transaction=True)
def test_a_gateway_that_never_answers_does_not_hold_back_the_new_secret(
    gateway, console_grants, monkeypatch
):
    owner, make = console_grants
    parent, made = make(*(f"dep_{n}" for n in range(6)))
    monkeypatch.setattr(gateway, "import_keys", MagicMock(), raising=False)
    tried = []

    with socket.create_server(("127.0.0.1", 0)) as silent:
        client = GatewayClient(f"http://127.0.0.1:{silent.getsockname()[1]}", "token")

        def revoke_key(key_id, timeout=None):
            tried.append(key_id)
            return client.revoke_key(key_id, timeout=timeout)

        monkeypatch.setattr(gateway, "revoke_key", revoke_key)
        started = time.monotonic()
        response = _bearer(owner).post(
            f"/agentcc/api-keys/{parent.pk}/rotate-secret/",
            {"grace_period": "none"},
            format="json",
        )
        took = time.monotonic() - started

    assert response.status_code == 200, response.json()
    assert response.json()["result"]["key"].startswith("sk-agentcc-")
    # Two calls of 3 seconds, then the 5 seconds have passed.
    assert len(tried) == 2
    assert took < 9
    assert not any(_is_live(grant) for grant in made)

    # The scheduled sweep sends every one of them.
    cache.delete(key_notices.NOTICE_SWEEP_FAILED_RUNS_KEY)
    back = MagicMock()
    key_notices.sweep(back)
    sent = {call.args[0] for call in back.revoke_key.call_args_list}
    assert {grant.api_key.gateway_key_id for grant in made} <= sent


def _replace(owner, parent):
    """The console's "Rotate key": a new key, and the old one is revoked."""
    return _bearer(owner).post(
        "/agentcc/api-keys/",
        {
            "name": "replacement",
            "rotates_key_id": str(parent.pk),
            "revoke_rotated_key": True,
        },
        format="json",
    )


def test_an_agent_key_with_grants_is_not_replaced(gateway, console_grants):
    # A key of its own would lack what makes the old one an agent key, its scopes
    # and budget included. Rotate secret and Revoke still end the grants.
    owner, make = console_grants
    parent, made = make("dep_one", "dep_two")
    keys = AgentccAPIKey._base_manager.count()

    response = _replace(owner, parent)

    assert response.status_code == 409, response.json()
    assert "it belongs to Omega EE" in response.json()["message"]
    assert "Use Rotate secret instead" in response.json()["message"]
    parent.refresh_from_db()
    assert parent.status == AgentccAPIKey.ACTIVE
    assert [_is_live(grant) for grant in made] == [True, True]
    assert AgentccAPIKey._base_manager.count() == keys


def test_replacing_a_key_survives_a_failure_after_the_old_one_is_revoked(
    console_grants, monkeypatch
):
    owner, _ = console_grants
    created = _bearer(owner).post(
        "/agentcc/api-keys/", {"name": "plain"}, format="json"
    )
    assert created.status_code == 201, created.json()
    old = AgentccAPIKey._base_manager.get(pk=created.json()["result"]["id"])
    monkeypatch.setattr(
        auth_bridge, "revoke_key", MagicMock(side_effect=RuntimeError("stopped"))
    )

    response = _replace(owner, old)

    # The secret is only ever returned here.
    assert response.status_code == 201, response.json()
    result = response.json()["result"]
    assert result["key"].startswith("sk-agentcc-")
    assert "gateway could not be reached" in result["rotation"]["warning"]
    old.refresh_from_db()
    assert old.status == AgentccAPIKey.REVOKED


@pytest.mark.parametrize(
    "stop",
    [
        lambda owner, key: _in_admin(("status", AgentccAPIKey.REVOKED), key),
        lambda owner, key: _in_admin("delete", key),
        lambda owner, key: auth_bridge.rotate_key_secret(key, grace="none"),
    ],
    ids=["admin status", "admin delete", "rotate secret"],
)
def test_a_key_whose_grants_cannot_be_ended_stays_as_it_was(
    gateway, console_grants, monkeypatch, stop
):
    owner, make = console_grants
    parent, (grant,) = make("dep_one")
    before = AgentccAPIKey._base_manager.get(pk=parent.pk)
    failing = MagicMock(side_effect=RuntimeError("no database"))
    monkeypatch.setattr(grants, "_revoke_live", failing)

    try:
        stop(owner, parent)
    except RuntimeError:
        pass  # The console's view answers an error instead.

    failing.assert_called()
    after = AgentccAPIKey._base_manager.get(pk=parent.pk)
    for field in ("status", "deleted", "key_hash", "secret_rotated_at"):
        assert getattr(after, field) == getattr(before, field), field
    assert _is_live(grant)


@pytest.mark.django_db(transaction=True)
def test_an_admin_bulk_delete_commits_each_key_on_its_own(console_grants, monkeypatch):
    _, make = console_grants
    first, (first_grant,) = make("dep_one")
    second, (second_grant,) = make("dep_two")
    end = grants.key_revoked
    calls = []

    def key_revoked(key):
        calls.append(key.pk)
        if len(calls) == 2:
            raise RuntimeError("no database")
        return end(key)

    monkeypatch.setattr(grants, "key_revoked", key_revoked)

    with pytest.raises(RuntimeError):
        _in_admin("bulk delete", first, second)

    # The first key and its grant ended; the second's change was rolled back.
    by_parent = {first.pk: first_grant, second.pk: second_grant}
    assert not _is_live(by_parent[calls[0]])
    assert _is_live(by_parent[calls[1]])
    deleted = AgentccAPIKey._base_manager.filter(pk__in=calls, deleted=True)
    assert [key.pk for key in deleted] == [calls[0]]
