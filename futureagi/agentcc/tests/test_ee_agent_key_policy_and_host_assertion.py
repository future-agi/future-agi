"""Tests for Item #9: EE agent-key policy, refusals/usage views, host assertion replay, and scope middleware."""

from __future__ import annotations

import secrets
import time
from datetime import timedelta
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from django.http import JsonResponse
from django.test import RequestFactory
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditLog
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.omega_session import (
    AUDIENCE,
    PURPOSE_AGENT_KEYS_MINT,
    PURPOSE_MANAGED_TOOLS_WRITE,
    HostAssertionSigner,
)
from agentcc.middleware_ee_agent_key import EEAgentKeyScopeMiddleware
from agentcc.models import AgentccEEWorkspacePolicy, AgentccUsedAssertion
from agentcc.services import ee_agent_key_policy as policy
from agentcc.services import ee_host_assertion as assertion
from agentcc.services import mcp_service_provisioning as provisioning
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
def gateway(monkeypatch, settings):
    settings.EE_SERVICE_PROVISIONING_ENABLED = True
    settings.AGENTCC_MCP_VIRTUAL_SERVERS_ENABLED = True
    monkeypatch.setattr(provisioning, "agent_key_minting_enabled", lambda: True)
    fake = FakeGateway()
    for target in (
        "agentcc.services.auth_bridge.get_gateway_client",
        "agentcc.services.config_push.get_gateway_client",
        "agentcc.services.mcp_service_provisioning.get_gateway_client",
    ):
        monkeypatch.setattr(target, lambda: fake)
    return fake


def _make_signer(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signer = HostAssertionSigner(
        issuer="https://host.example.com",
        key_id="kid-policy-1",
        private_key=private_key,
    )
    monkeypatch.setattr(assertion, "load_signer", lambda: signer)
    return signer


def _issue_session_assertion(signer, user, org, workspace, *, purpose, now=None):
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
        now=int(time.time()) if now is None else now,
        auth_method="session",
        credential_id=str(session.id),
        purpose=purpose,
    )
    return issued["accessToken"]


def test_workspace_agent_key_policy_get_put_and_permissions(gateway):
    org, owner, workspace = _org()
    member = _member(org, workspace)
    url = f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-key-policy/"

    # Default policy returned for org Owner.
    r_get = _bearer(owner).get(url)
    assert r_get.status_code == 200
    assert r_get.json()["result"]["default"] is True
    assert r_get.json()["result"]["scopes"] == policy.SCOPES

    # Owner updates workspace budget policy.
    r_put = _bearer(owner).put(
        url, {"budget_usd": "42.50", "budget_period": "weekly"}, format="json"
    )
    assert r_put.status_code == 200
    assert r_put.json()["result"]["default"] is False
    assert r_put.json()["result"]["budget_usd"] == "42.50"
    assert r_put.json()["result"]["budget_period"] == "weekly"
    row = AgentccEEWorkspacePolicy.objects.get(workspace=workspace)
    assert row.agent_key_budget_usd == Decimal("42.50")
    assert row.budget_period == "weekly"

    # Negative budget is refused 400.
    r_bad = _bearer(owner).put(
        url, {"budget_usd": "-1.00", "budget_period": "daily"}, format="json"
    )
    assert r_bad.status_code == 400

    # Member is refused 403.
    assert (
        _bearer(member)
        .put(url, {"budget_usd": "10.00", "budget_period": "monthly"}, format="json")
        .status_code
        == 403
    )


def test_agent_key_refusals_ingestion_and_usage_view(gateway, monkeypatch):
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _ee(org, owner)
    minted = _mint(ee, workspace)
    agent_key_id = minted["agent_key_id"]

    # Usage view returns the minted key for Owner.
    r_usage = _bearer(owner).get(
        f"/agentcc/mcp/service/workspaces/{workspace.id}/agent-keys/"
    )
    assert r_usage.status_code == 200
    keys = r_usage.json()["result"]["keys"]
    assert len(keys) == 1
    assert keys[0]["agent_key_id"] == agent_key_id

    # Gateway reports refusals via admin token.
    admin_token = secrets.token_hex(24)
    monkeypatch.setattr("agentcc.permissions.AGENTCC_ADMIN_TOKEN", admin_token)
    now_iso = timezone.now().isoformat()
    client = APIClient()
    r_ref = client.post(
        "/agentcc/mcp/service/agent-key-refusals/",
        {
            "events": [
                {
                    "agent_key_id": agent_key_id,
                    "code": policy.CODE_SCOPE_DENIED,
                    "method": "GET",
                    "path": "/v1/admin/secret",
                    "count": 3,
                    "first_at": now_iso,
                    "last_at": now_iso,
                },
                {
                    "agent_key_id": "key_unknown_not_ee",
                    "code": policy.CODE_SCOPE_DENIED,
                    "method": "GET",
                    "path": "/v1/other",
                    "count": 1,
                    "first_at": now_iso,
                    "last_at": now_iso,
                },
            ]
        },
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {admin_token}",
    )
    assert r_ref.status_code == 200, r_ref.json()
    res = r_ref.json()["result"]
    assert res["audited"] == 1
    assert res["skipped"] == 1
    assert res["invalid"] == 0
    assert AuditLog.objects.filter(
        organization=org, action=policy.AUDIT_AGENT_KEY_SCOPE_REFUSED
    ).exists()


def test_host_assertion_verification_and_jti_replay_detection(monkeypatch):
    org, owner, workspace = _org()
    member = _member(org, workspace)
    signer = _make_signer(monkeypatch)

    # Stale used-assertion rows past retention are purged on next verify.
    AgentccUsedAssertion.objects.create(
        jti="stale-jti",
        expires_at=timezone.now() - timedelta(minutes=10),
    )

    token = _issue_session_assertion(
        signer, owner, org, workspace, purpose=PURPOSE_MANAGED_TOOLS_WRITE
    )
    attested = assertion.verify(token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
    assert attested.user.id == owner.id
    assert not AgentccUsedAssertion.objects.filter(jti="stale-jti").exists()

    # Replaying the exact same assertion JTI is refused 401.
    with pytest.raises(assertion.AssertionRefused) as exc:
        assertion.verify(token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
    assert exc.value.status == 401

    # Wrong purpose is refused 403 assertion_purpose_mismatch.
    wrong_purpose_token = _issue_session_assertion(
        signer, owner, org, workspace, purpose=PURPOSE_AGENT_KEYS_MINT
    )
    with pytest.raises(assertion.AssertionRefused) as exc2:
        assertion.verify(wrong_purpose_token, org, PURPOSE_MANAGED_TOOLS_WRITE)
    assert exc2.value.status == 403
    assert exc2.value.code == "assertion_purpose_mismatch"

    # Non-admin Member is refused 403 permission_denied.
    member_token = _issue_session_assertion(
        signer, member, org, workspace, purpose=PURPOSE_MANAGED_TOOLS_WRITE
    )
    with pytest.raises(assertion.AssertionRefused) as exc3:
        assertion.verify(member_token, org, PURPOSE_MANAGED_TOOLS_WRITE)
    assert exc3.value.status == 403
    assert exc3.value.code == "permission_denied"


def test_ee_agent_key_scope_middleware_refuses_django_routes(gateway, settings):
    org, owner, workspace = _org()
    _seed(org)
    ee, _ = _ee(org, owner)
    raw_key = _mint(ee, workspace)["key"]

    mw = EEAgentKeyScopeMiddleware(lambda req: JsonResponse({"ok": True}))
    rf = RequestFactory()

    # Live EE agent key hitting any Django route gets 403 key_scope_denied + audit.
    req = rf.get("/api/v1/projects/", HTTP_AUTHORIZATION=f"Bearer {raw_key}")
    resp = mw(req)
    assert resp.status_code == 403
    assert b"key_scope_denied" in resp.content

    # The audit row of a refused review link names its route, not its token.
    review_token = "s7" * 20
    review_req = rf.get(
        f"/model-hub/review-links/{review_token}/",
        HTTP_AUTHORIZATION=f"Bearer {raw_key}",
    )
    assert mw(review_req).status_code == 403
    audited = [
        str(row.metadata)
        for row in AuditLog.objects.filter(
            organization=org, action=policy.AUDIT_AGENT_KEY_SCOPE_REFUSED
        )
    ]
    assert any("/model-hub/review-links/[token]/" in row for row in audited)
    assert not any(review_token in row for row in audited)

    # Non-agent request passes through untouched.
    plain_req = rf.get("/api/v1/projects/")
    assert mw(plain_req).status_code == 200

    # When provisioning is disabled, presenting an EE agent key returns 401 authentication_failed.
    settings.EE_SERVICE_PROVISIONING_ENABLED = False
    resp_off = mw(req)
    assert resp_off.status_code == 401
    assert b"authentication_failed" in resp_off.content


def test_ownerless_agent_key_minting_defaults_off_and_raises_409():
    assert provisioning.agent_key_minting_enabled() is False
    assert provisioning.broker_enabled() is False
    err = provisioning.broker_off_error()
    assert err.status == 409
    assert err.code == "feature_unavailable_733"


def test_host_assertion_rejects_bad_alg_kid_foreign_key_expiry_and_audience(
    monkeypatch,
):
    import base64
    import json

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    from accounts.omega_session import ASSERTION_PREFIX

    org, owner, workspace = _org()
    signer = _make_signer(monkeypatch)
    session = AuthToken.objects.create(
        user=owner,
        auth_type=AuthTokenType.ACCESS.value,
        is_active=True,
        last_used_at=timezone.now(),
    )

    def _b64(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def _sign_raw(header: dict, payload: dict, key) -> str:
        signing_input = f"{_b64(header)}.{_b64(payload)}"
        sig = key.sign(
            signing_input.encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
        return f"{ASSERTION_PREFIX}{signing_input}.{sig_b64}"

    now = int(time.time())
    valid_payload = {
        "iss": signer.issuer,
        "sub": str(owner.id),
        "aud": AUDIENCE,
        "org_id": str(org.id),
        "workspace_id": str(workspace.id),
        "role": "owner",
        "auth_method": "session",
        "credential_id": str(session.id),
        "purpose": PURPOSE_MANAGED_TOOLS_WRITE,
        "iat": now,
        "exp": now + 60,
        "jti": secrets.token_hex(12),
    }

    # 1. Wrong alg (HS256 and none)
    for bad_alg in ("HS256", "none"):
        bad_alg_token = _sign_raw(
            {"alg": bad_alg, "typ": "JWT", "kid": signer.key_id},
            {**valid_payload, "jti": secrets.token_hex(12)},
            signer.private_key,
        )
        with pytest.raises(assertion.AssertionRefused) as exc:
            assertion.verify(bad_alg_token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
        assert exc.value.status == 401
        assert exc.value.code == "invalid_assertion"

    # 2. Wrong kid
    wrong_kid_token = _sign_raw(
        {"alg": "RS256", "typ": "JWT", "kid": "kid-unknown"},
        {**valid_payload, "jti": secrets.token_hex(12)},
        signer.private_key,
    )
    with pytest.raises(assertion.AssertionRefused) as exc_kid:
        assertion.verify(wrong_kid_token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
    assert exc_kid.value.status == 401
    assert exc_kid.value.code == "invalid_assertion"

    # 3. Signed by a foreign RSA keypair despite matching kid
    foreign_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    foreign_token = _sign_raw(
        {"alg": "RS256", "typ": "JWT", "kid": signer.key_id},
        {**valid_payload, "jti": secrets.token_hex(12)},
        foreign_key,
    )
    with pytest.raises(assertion.AssertionRefused) as exc_foreign:
        assertion.verify(foreign_token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
    assert exc_foreign.value.status == 401
    assert exc_foreign.value.code == "invalid_assertion"

    # 4. Expired assertion
    expired_token = _issue_session_assertion(
        signer,
        owner,
        org,
        workspace,
        purpose=PURPOSE_MANAGED_TOOLS_WRITE,
        now=now - 600,
    )
    with pytest.raises(assertion.AssertionRefused) as exc_exp:
        assertion.verify(expired_token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
    assert exc_exp.value.status == 401
    assert exc_exp.value.code == "invalid_assertion"

    # 5. Wrong audience
    wrong_aud_token = _sign_raw(
        {"alg": "RS256", "typ": "JWT", "kid": signer.key_id},
        {
            **valid_payload,
            "aud": "https://wrong-audience.example.com",
            "jti": secrets.token_hex(12),
        },
        signer.private_key,
    )
    with pytest.raises(assertion.AssertionRefused) as exc_aud:
        assertion.verify(wrong_aud_token, org, PURPOSE_MANAGED_TOOLS_WRITE, workspace)
    assert exc_aud.value.status == 401
    assert exc_aud.value.code == "invalid_assertion"
