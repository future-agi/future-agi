"""T9 repair: usage rows join T2's settlement key, REST capability calls show
up, the row carries the metered sku and units, the settings follow T3's real
schema (``tools.managed.enabled`` and ``tools.managed.workspaces``), and the
settings write is an admin's, attested by the FA host assertion of EE's
signed-in person.

Every key, assertion and value here is generated at run time.
"""

import base64
import json
import secrets
import time
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.core.cache import cache
from django.test import override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.audit_log import AuditLog
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.omega_session import PURPOSE_MANAGED_TOOLS_WRITE, HostAssertionSigner
from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccUsedAssertion,
)
from agentcc.services import mcp_service_provisioning as provisioning
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

urlpatterns = [
    path("agentcc/", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("tfc.urls")),
]

pytestmark = [
    pytest.mark.integration,
    pytest.mark.django_db,
    pytest.mark.urls(__name__),
]

USAGE = "/agentcc/managed-tools/usage/"
SETTINGS = "/agentcc/managed-tools/settings/"
ASSERTION_HEADER = "HTTP_X_HOST_ASSERTION"
ISSUER = "https://fa.example.com/omega"
KEY_ID = "fa-host-test-1"
T0 = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _enabled(settings, monkeypatch, private_key):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    signer = HostAssertionSigner(issuer=ISSUER, key_id=KEY_ID, private_key=private_key)
    try:
        from agentcc.services import ee_host_assertion
    except ImportError:  # before the fix the verifier does not exist
        ee_host_assertion = None
    if ee_host_assertion is not None:
        monkeypatch.setattr(ee_host_assertion, "load_signer", lambda: signer)
    cache.clear()
    return signer


def _org(name="T9R Org"):
    org = Organization.objects.create(name=name)
    owner = _person(org, OrganizationRoles.OWNER, Level.OWNER)
    workspace = Workspace.no_workspace_objects.create(
        name="Engineering",
        organization=org,
        is_default=True,
        is_active=True,
        created_by=owner,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=owner,
        workspace=workspace,
        role="workspace_admin",
        level=Level.OWNER,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=owner, organization=org
        ),
        is_active=True,
    )
    return org, owner, workspace


def _person(org, role, level):
    person = User.objects.create_user(
        email=f"t9r-{secrets.token_hex(4)}@futureagi.com",
        password=secrets.token_urlsafe(16),
        name="T9R Person",
        organization=org,
        organization_role=role,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=person, organization=org, role=role, level=level, is_active=True
    )
    return person


def _session(person):
    """A live browser session of ``person``: its access token row."""
    return AuthToken.objects.create(
        user=person,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )


def _ee(org, owner):
    issued = provisioning.issue_credential(org, owner)
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=issued.credential.api_key, HTTP_X_SECRET_KEY=issued.secret
    )
    return client


def _assertion(signer, person, org, workspace, *, role="owner", sid=None, **kw):
    sid = sid or str(_session(person).id)
    issued = signer.issue(
        subject=str(person.id),
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        role=role,
        audience="omega-squad",
        auth_method=kw.pop("auth_method", "session"),
        credential_id=sid,
        purpose=kw.pop("purpose", PURPOSE_MANAGED_TOOLS_WRITE),
        **kw,
    )
    return issued["accessToken"]


def _put(client, workspace, body, assertion=None):
    extra = {ASSERTION_HEADER: assertion} if assertion else {}
    return client.put(
        SETTINGS + f"?workspace={workspace.pk}", body, format="json", **extra
    )


def _key(org, workspace):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        gateway_key_id=f"gk-{secrets.token_hex(6)}",
        name="agent key",
        key_hash=secrets.token_hex(32),
    )


def _tool_log(org, workspace, n, **meta):
    """A request-log row of a REST capability call as T2's gateway logs it."""
    metadata = {
        "tool_capability": "search",
        "tool_vendor": "exa",
        "tool_sku": "exa.search.results",
        "tool_units": "2",
        "tool_cost_usd": "0.020000",
        "tool_cost_source": "price_card",
        "tool_credential_type": "managed",
        "tool_hold_id": f"req-{secrets.token_hex(4)}",
        "tool_settlement_id": f"tool:req-{secrets.token_hex(6)}",
    }
    metadata.update(meta)
    return AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        request_id=f"req-{secrets.token_hex(4)}",
        started_at=T0 + timedelta(seconds=n),
        api_key_id="gw-key",
        metadata=metadata,
    )


# --- 1 and 2: the join key, and REST capability calls -----------------------


def test_a_rest_capability_call_shows_a_row_keyed_by_its_settlement_id():
    org, owner, workspace = _org()
    log = _tool_log(org, workspace, 1, tool_settlement_id="tool:attempt-123")
    rows = (
        _ee(org, owner)
        .get(USAGE, {"workspace": str(workspace.pk)})
        .json()["result"]["results"]
    )
    assert [r["idempotency_key"] for r in rows] == ["tool:attempt-123"]
    assert rows[0]["capability"] == "search"
    assert rows[0]["vendor"] == "exa"
    assert rows[0]["occurred_at"].startswith("2026-11-01T12:00:01")
    assert rows[0]["workspace_id"] == str(workspace.pk)
    assert log.metadata["tool_settlement_id"] == rows[0]["idempotency_key"]


def test_the_row_key_is_the_key_the_ledger_hook_is_asked_about(monkeypatch):
    from agentcc.services import managed_tool_usage

    org, owner, workspace = _org()
    _tool_log(org, workspace, 1, tool_settlement_id="tool:booked-one")
    _tool_log(org, workspace, 2, tool_settlement_id="tool:pending-one")
    asked = []

    def hook(keys):
        asked.append(set(keys))
        return {"tool:booked-one"}

    monkeypatch.setattr(managed_tool_usage, "is_booked", hook)
    rows = (
        _ee(org, owner)
        .get(USAGE, {"workspace": str(workspace.pk)})
        .json()["result"]["results"]
    )
    assert {r["idempotency_key"]: r["status"] for r in rows} == {
        "tool:booked-one": "booked",
        "tool:pending-one": "pending",
    }
    assert asked == [{"tool:booked-one", "tool:pending-one"}]


def test_a_request_log_row_without_a_tool_settlement_is_not_a_usage_row():
    org, owner, workspace = _org()
    AgentccRequestLog.no_workspace_objects.create(
        organization=org,
        workspace=workspace,
        request_id="plain",
        started_at=T0,
        metadata={"tool_capability": "search"},  # held, never settled
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=org, workspace=workspace, request_id="model", started_at=T0
    )
    rows = (
        _ee(org, owner)
        .get(USAGE, {"workspace": str(workspace.pk)})
        .json()["result"]["results"]
    )
    assert rows == []


def test_only_this_orgs_and_workspaces_request_log_rows_are_listed():
    org, owner, workspace = _org()
    other = Workspace.no_workspace_objects.create(
        name="Other", organization=org, is_active=True, created_by=owner
    )
    _tool_log(org, workspace, 1, tool_settlement_id="tool:mine")
    _tool_log(org, other, 2, tool_settlement_id="tool:other-workspace")
    stranger_org, _, stranger_ws = _org("B")
    _tool_log(stranger_org, stranger_ws, 3, tool_settlement_id="tool:other-org")
    rows = (
        _ee(org, owner)
        .get(USAGE, {"workspace": str(workspace.pk)})
        .json()["result"]["results"]
    )
    assert [r["idempotency_key"] for r in rows] == ["tool:mine"]


def test_paging_merges_request_log_and_tool_call_rows_in_order():
    from agentcc.models.mcp_tool_call import AgentccToolCall

    org, owner, workspace = _org()
    key = _key(org, workspace)
    for n in (1, 3, 5):
        _tool_log(org, workspace, n, tool_settlement_id=f"tool:rest-{n}")
    for n in (2, 4, 6):
        AgentccToolCall.objects.create(
            organization=org,
            event_id=f"mcp-{n}",
            tool_call_id=f"mcp-{n}",
            api_key_id=key.gateway_key_id,
            started_at=T0 + timedelta(seconds=n),
            billing_mode="managed",
            credential_type="managed",
            cost_source="price_table",
        )
    client = _ee(org, owner)
    seen, cursor = [], None
    for _ in range(10):
        query = {"workspace": str(workspace.pk), "limit": 2}
        if cursor:
            query["cursor"] = cursor
        result = client.get(USAGE, query).json()["result"]
        seen += [r["idempotency_key"] for r in result["results"]]
        cursor = result["next_cursor"]
        if cursor is None:
            break
    assert seen == [
        "tool:rest-1",
        "mcp-2",
        "tool:rest-3",
        "mcp-4",
        "tool:rest-5",
        "mcp-6",
    ]


# --- 3: real fields ----------------------------------------------------------


def test_a_row_carries_the_metered_sku_units_and_cost():
    org, owner, workspace = _org()
    _tool_log(org, workspace, 1)
    row = (
        _ee(org, owner)
        .get(USAGE, {"workspace": str(workspace.pk)})
        .json()["result"]["results"][0]
    )
    assert row["sku"] == "exa.search.results"
    assert row["units"] == "2"
    assert row["cost_usd"] == "0.020000"
    assert row["cost_source"] == "price_card"
    assert row["charge_state"] == "priced"
    assert row["credential_type"] == "managed"
    assert row["status"] == "pending"
    assert "deployment_id" not in row


def test_an_unpriced_row_is_price_unknown_and_a_byok_row_is_byo():
    org, owner, workspace = _org()
    _tool_log(
        org, workspace, 1, tool_settlement_id="tool:u", tool_cost_source="unpriced"
    )
    _tool_log(
        org, workspace, 2, tool_settlement_id="tool:b", tool_credential_type="byok"
    )
    rows = {
        r["idempotency_key"]: r
        for r in _ee(org, owner)
        .get(USAGE, {"workspace": str(workspace.pk)})
        .json()["result"]["results"]
    }
    assert rows["tool:u"]["charge_state"] == "price_unknown"
    assert rows["tool:b"]["charge_state"] == "byo"
    assert rows["tool:b"]["credential_type"] == "byok"


def test_a_row_never_carries_a_hold_id_or_request_id_or_key():
    org, owner, workspace = _org()
    log = _tool_log(org, workspace, 1)
    text = _ee(org, owner).get(USAGE, {"workspace": str(workspace.pk)}).content.decode()
    assert log.metadata["tool_hold_id"] not in text
    assert log.request_id not in text
    assert "gw-key" not in text


# --- the settings follow T3's real schema ------------------------------------


def _config(org, tools):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=org, version=1, is_active=True, tools=tools
    )


def test_settings_read_t3s_schema():
    org, owner, workspace = _org()
    other = Workspace.no_workspace_objects.create(
        name="Other", organization=org, is_active=True, created_by=owner
    )
    _config(
        org,
        {"managed": {"enabled": False, "workspaces": {str(other.pk): True}}},
    )
    client = _ee(org, owner)
    mine = client.get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    theirs = client.get(SETTINGS, {"workspace": str(other.pk)}).json()["result"]
    assert (mine["org_enabled"], mine["workspace_override"], mine["enabled"]) == (
        False,
        None,
        False,
    )
    assert (theirs["org_enabled"], theirs["workspace_override"], theirs["enabled"]) == (
        False,
        True,
        True,
    )


def test_the_old_guess_at_the_schema_is_not_read():
    org, owner, workspace = _org()
    _config(org, {"workspaces": {str(workspace.pk): {"managed_enabled": False}}})
    result = (
        _ee(org, owner).get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    )
    assert result["workspace_override"] is None and result["enabled"] is True


# --- 4: the settings write, attested by the host assertion -------------------


def test_an_admin_assertion_writes_the_org_switch_and_audits_it(_enabled):
    org, owner, workspace = _org()
    _config(org, {"capabilities": {"search": {"enabled": True}}})
    admin = _person(org, OrganizationRoles.ADMIN, Level.ADMIN)
    client = _ee(org, owner)
    response = _put(
        client,
        workspace,
        {"enabled": False},
        _assertion(_enabled, admin, org, workspace, role="admin"),
    )
    assert response.status_code == 200, response.content
    assert response.json()["result"]["org_enabled"] is False
    read = client.get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    assert (read["org_enabled"], read["enabled"]) == (False, False)
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    assert active.tools["managed"]["enabled"] is False
    assert active.tools["capabilities"] == {"search": {"enabled": True}}
    audit = AuditLog.objects.filter(
        organization=org, action="agentcc.managed_tools.settings_changed"
    ).get()
    assert audit.actor_id == admin.id
    assert audit.metadata["actor"] == "omega-ee"
    assert audit.metadata["enabled"] is False
    assert audit.metadata["workspace"] == str(workspace.pk)


def test_an_admin_assertion_writes_a_workspace_override_and_can_clear_it(_enabled):
    org, owner, workspace = _org()
    client = _ee(org, owner)
    _put(
        client,
        workspace,
        {"workspace_override": False},
        _assertion(_enabled, owner, org, workspace),
    )
    read = client.get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    assert (read["org_enabled"], read["workspace_override"], read["enabled"]) == (
        True,
        False,
        False,
    )
    _put(
        client,
        workspace,
        {"workspace_override": None},
        _assertion(_enabled, owner, org, workspace),
    )
    read = client.get(SETTINGS, {"workspace": str(workspace.pk)}).json()["result"]
    assert (read["workspace_override"], read["enabled"]) == (None, True)


def test_the_audit_row_is_value_free(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace)
    _put(_ee(org, owner), workspace, {"enabled": False}, token)
    text = json.dumps(
        list(AuditLog.objects.filter(organization=org).values("metadata", "action"))
    )
    assert token not in text and token.split(".")[2] not in text


def test_service_only_is_403(_enabled):
    org, owner, workspace = _org()
    response = _put(_ee(org, owner), workspace, {"enabled": False})
    assert response.status_code == 403
    assert response.json()["code"] == "admin_attestation_required"


def test_a_member_is_403_and_nothing_is_written(_enabled):
    org, owner, workspace = _org()
    member = _person(org, OrganizationRoles.MEMBER, Level.MEMBER)
    before = AgentccOrgConfig.no_workspace_objects.filter(organization=org).count()
    response = _put(
        _ee(org, owner),
        workspace,
        {"enabled": False},
        _assertion(_enabled, member, org, workspace, role="admin"),  # a lying claim
    )
    assert response.status_code == 403
    assert AgentccOrgConfig.no_workspace_objects.filter(organization=org).count() == (
        before
    )


def test_a_person_who_left_the_org_is_403(_enabled):
    org, owner, workspace = _org()
    admin = _person(org, OrganizationRoles.ADMIN, Level.ADMIN)
    token = _assertion(_enabled, admin, org, workspace, role="admin")
    OrganizationMembership.no_workspace_objects.filter(
        user=admin, organization=org
    ).update(is_active=False)
    assert (
        _put(_ee(org, owner), workspace, {"enabled": False}, token).status_code == 403
    )


def test_an_ended_session_is_401(_enabled):
    org, owner, workspace = _org()
    session = _session(owner)
    token = _assertion(_enabled, owner, org, workspace, sid=str(session.id))
    AuthToken.objects.filter(pk=session.pk).update(is_active=False)
    assert (
        _put(_ee(org, owner), workspace, {"enabled": False}, token).status_code == 401
    )


def test_a_forged_assertion_is_401(_enabled):
    org, owner, workspace = _org()
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    forger = HostAssertionSigner(issuer=ISSUER, key_id=KEY_ID, private_key=other_key)
    token = _assertion(forger, owner, org, workspace)
    client = _ee(org, owner)
    assert _put(client, workspace, {"enabled": False}, token).status_code == 401
    for junk in ("x", "omega_delegate_a.b.c", token[:-4] + "AAAA"):
        assert _put(client, workspace, {"enabled": False}, junk).status_code == 401


def test_an_expired_assertion_is_401(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace, now=int(time.time()) - 600)
    assert (
        _put(_ee(org, owner), workspace, {"enabled": False}, token).status_code == 401
    )


def test_a_wrong_issuer_or_an_api_key_assertion_is_401(_enabled, private_key):
    org, owner, workspace = _org()
    other = HostAssertionSigner(
        issuer="https://elsewhere.example.com/omega",
        key_id=KEY_ID,
        private_key=private_key,
    )
    client = _ee(org, owner)
    assert (
        _put(
            client,
            workspace,
            {"enabled": False},
            _assertion(other, owner, org, workspace),
        ).status_code
        == 401
    )
    api_key_token = _enabled.issue(
        subject=str(owner.id),
        organization_id=str(org.id),
        workspace_id=str(workspace.id),
        role="owner",
        audience="omega-squad",
        auth_method="api_key",
        credential_id="key-1",
    )["accessToken"]
    assert _put(client, workspace, {"enabled": False}, api_key_token).status_code == 401


def test_an_assertion_is_single_use(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace)
    client = _ee(org, owner)
    assert _put(client, workspace, {"enabled": False}, token).status_code == 200
    assert _put(client, workspace, {"enabled": True}, token).status_code == 401


def test_an_assertion_minted_with_no_purpose_is_403_and_writes_nothing(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace, purpose=None)
    response = _put(_ee(org, owner), workspace, {"enabled": False}, token)
    assert response.status_code == 403
    assert "assertion_purpose_mismatch" in json.dumps(response.json())
    assert not AuditLog.objects.filter(
        organization=org, action="agentcc.managed_tools.settings_changed"
    ).exists()
    assert AgentccUsedAssertion.objects.count() == 0


def test_an_assertion_for_another_purpose_is_403(_enabled, private_key):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace, purpose=None)
    # Re-sign with another purpose claim: the verifier must still refuse it.
    head, body, _ = token[len("omega_delegate_") :].split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["purpose"] = "something.else"
    body = (
        base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode())
        .rstrip(b"=")
        .decode()
    )
    sig = private_key.sign(
        f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    forged = (
        f"omega_delegate_{head}.{body}."
        + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
    )
    response = _put(_ee(org, owner), workspace, {"enabled": False}, forged)
    assert response.status_code == 403
    assert "assertion_purpose_mismatch" in json.dumps(response.json())


def test_the_signer_refuses_an_unknown_purpose(_enabled):
    with pytest.raises(ValueError):
        _enabled.issue(
            subject=str(secrets.token_hex(4)),
            organization_id="o",
            workspace_id="w",
            role="owner",
            audience="omega-squad",
            auth_method="session",
            credential_id="s",
            purpose="nope",
        )


def test_replay_state_is_the_database_not_the_cache(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace)
    first = _ee(org, owner)
    second = APIClient()  # a fresh client, as a second replica would be
    second.credentials(**first._credentials)
    assert _put(first, workspace, {"enabled": False}, token).status_code == 200
    assert AgentccUsedAssertion.objects.count() == 1
    cache.clear()  # a second replica shares no cache; a second client shares the table
    assert _put(second, workspace, {"enabled": True}, token).status_code == 401


def test_an_assertion_for_another_org_is_refused(_enabled):
    org, owner, workspace = _org("A")
    other_org, other_owner, other_ws = _org("B")
    token = _assertion(_enabled, other_owner, other_org, other_ws)
    assert (
        _put(_ee(org, owner), workspace, {"enabled": False}, token).status_code == 401
    )


def test_another_orgs_workspace_is_404_even_with_a_valid_assertion(_enabled):
    org, owner, workspace = _org("A")
    _, _, other_ws = _org("B")
    token = _assertion(_enabled, owner, org, workspace)
    assert _put(_ee(org, owner), other_ws, {"enabled": False}, token).status_code == 404


def test_a_bad_body_is_400(_enabled):
    org, owner, workspace = _org()
    client = _ee(org, owner)
    for body in ({}, {"enabled": "no"}, {"workspace_override": 3}, {"x": True}):
        token = _assertion(_enabled, owner, org, workspace)
        assert _put(client, workspace, body, token).status_code == 400, body


def test_no_assertion_is_ever_stored_or_logged(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace)
    _put(_ee(org, owner), workspace, {"enabled": False}, token)
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    assert token not in json.dumps(active.tools)
    assert (
        base64.urlsafe_b64decode(token.split(".")[1] + "==")
        not in json.dumps(active.tools).encode()
    )


# --- fi-security's replica proof, and the one-per-org rule -------------------


def _replica(name):
    """One app instance's settings: a process-local cache of its own, shared
    with no other instance. Only the database is common to two of them."""
    return override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": f"t9r4-replica-{name}",
            }
        }
    )


def _ee_clients(org, owner):
    """Two clients of the org's one service credential, one per instance."""
    first = _ee(org, owner)
    second = APIClient()
    second.credentials(**first._credentials)
    return first, second


def test_two_replicas_share_only_the_database_and_a_replayed_assertion_is_refused(
    _enabled,
):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace)
    on_a, on_b = _ee_clients(org, owner)

    # The two instances' caches really are separate: what A caches, B misses.
    with _replica("a"):
        cache.set("t9r4-probe", "a-only")
    with _replica("b"):
        assert cache.get("t9r4-probe") is None
    with _replica("a"):
        assert cache.get("t9r4-probe") == "a-only"

    with _replica("a"):
        used = _put(on_a, workspace, {"enabled": False}, token)
    assert used.status_code == 200
    assert AgentccUsedAssertion.objects.count() == 1

    with _replica("b"):
        replayed = _put(on_b, workspace, {"enabled": True}, token)
    assert replayed.status_code == 401
    assert "invalid_assertion" in json.dumps(replayed.json())
    # Instance B changed nothing: the switch is still what A wrote.
    active = AgentccOrgConfig.no_workspace_objects.get(
        organization=org, is_active=True, deleted=False
    )
    assert active.tools["managed"]["enabled"] is False
    assert AgentccUsedAssertion.objects.count() == 1


def test_a_second_ee_service_credential_for_an_org_is_refused(_enabled):
    org, owner, _workspace = _org()
    first = provisioning.issue_credential(org, owner)

    with pytest.raises(provisioning.ProvisioningError) as refused:
        provisioning.issue_credential(org, owner)

    assert refused.value.status == 409
    current = provisioning.current_credential(org)
    assert current is not None and current.pk == first.credential.pk
    assert (
        provisioning.AgentccEEServiceCredential.objects.filter(
            organization=org, status=provisioning.CredentialStatus.ACTIVE
        ).count()
        == 1
    )


def test_an_assertion_of_an_expired_browser_session_is_401(_enabled):
    from accounts.models.auth_token import AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES

    org, owner, workspace = _org()
    session = _session(owner)
    AuthToken.objects.filter(pk=session.pk).update(
        last_used_at=timezone.now()
        - timedelta(minutes=AUTH_TOKEN_EXPIRATION_TIME_IN_MINUTES + 1)
    )
    token = _assertion(_enabled, owner, org, workspace, sid=str(session.id))
    response = _put(_ee(org, owner), workspace, {"enabled": False}, token)
    assert response.status_code == 401


def test_an_assertion_of_an_inactive_user_is_401(_enabled):
    org, owner, workspace = _org()
    token = _assertion(_enabled, owner, org, workspace)
    User.objects.filter(pk=owner.pk).update(is_active=False)
    response = _put(_ee(org, owner), workspace, {"enabled": False}, token)
    assert response.status_code == 401


def test_tenant_chosen_tool_and_vendor_names_are_capped():
    from agentcc.services.managed_tool_usage import MAX_NAME_LENGTH, _row

    long = "<img src=x onerror=1>" + "a" * 500
    row = _row(
        {
            "at": T0,
            "key": "k",
            "capability": long,
            "vendor": long,
            "sku": None,
            "units": 1,
            "unit": "call",
            "cost_usd": None,
            "cost_source": "",
            "charge_state": "price_unknown",
            "credential_type": "managed",
        },
        "w",
        set(),
    )
    assert len(row["capability"]) == len(row["vendor"]) == MAX_NAME_LENGTH
