"""Connected Accounts durability, OAuth token mirroring, and startup state rehydration tests."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.models.account_pool import (
    AgentccAccountPoolRecord,
)
from agentcc.services.account_pool_persistence import (
    _decrypt_payload,
    persist_pool_policy,
)
from agentcc.views import account_pools as pool_views
from tfc.constants.levels import Level


@pytest.mark.django_db
def test_oauth_exchange_and_refresh_strip_browser_secrets_and_support_store_wipe_rehydration(
    organization,
):
    org = organization
    user = SimpleNamespace(
        id=101,
        pk=101,
        email="admin@acme-pools.test",
        is_authenticated=True,
        get_membership_level=lambda _org: Level.OWNER,
    )

    # 1. Persist fallback_to_byok=False policy in Postgres.
    persist_pool_policy(
        org.id, {"fallback_to_byok": False, "default_strategy": "round_robin"}
    )

    # 2. OAuth exchange forwards X-Agentcc-Mirror-Credentials=1, persists encrypted tokens,
    #    and strips raw credentials from the browser HTTP response!
    captured_headers = {}

    def _fake_exchange_gw(method, path, caller, **kwargs):
        captured_headers["exchange"] = dict(kwargs.get("extra_headers") or {})
        return 200, {
            "provider": "openai-codex",
            "state": "st-1",
            "account": {
                "id": "acc-oauth-durable-1",
                "provider": "openai",
                "oauth_provider": "openai-codex",
                "label": "Durable Codex",
                "auth_type": "oauth",
                "scope": "workspace",
                "models": ["gpt-5"],
            },
            "credentials": {
                "access_token": "tok-exchange-secret-1",
                "refresh_token": "ref-exchange-secret-1",
            },
        }

    req = APIRequestFactory().post(
        "/agentcc/account-pools/oauth/exchange/",
        data={"state": "st-1", "code": "code-1", "provider": "openai-codex"},
        format="json",
    )
    force_authenticate(req, user=user)
    req.organization = org

    with (
        patch.object(
            pool_views,
            "_verified_caller_context",
            return_value=((org.id, user.id, "owner"), None),
        ),
        patch.object(pool_views, "_codex_workspace_sharing_error", return_value=None),
        patch.object(pool_views, "_forward_gateway", side_effect=_fake_exchange_gw),
    ):
        resp = pool_views.AccountPoolOAuthExchangeView.as_view()(req)

    assert resp.status_code == 200, resp.data
    assert captured_headers["exchange"].get("X-Agentcc-Mirror-Credentials") == "1"
    assert "credentials" not in resp.data
    assert "credentials" not in (resp.data.get("account") or {})

    rec = AgentccAccountPoolRecord.objects.get(
        organization_id=org.id, gateway_account_id="acc-oauth-durable-1"
    )
    assert rec.encrypted_credentials
    decrypted = _decrypt_payload(rec.encrypted_credentials)
    assert decrypted["access_token"] == "tok-exchange-secret-1"
    assert decrypted["refresh_token"] == "ref-exchange-secret-1"

    # 3. Explicit OAuth refresh mirrors rotated tokens and strips them from browser response.
    def _fake_refresh_gw(method, path, caller, **kwargs):
        captured_headers["refresh"] = dict(kwargs.get("extra_headers") or {})
        return 200, {
            "account": {
                "id": "acc-oauth-durable-1",
                "provider": "openai",
                "label": "Durable Codex",
                "models": ["gpt-5", "gpt-5-mini"],
            },
            "credentials": {
                "access_token": "tok-refreshed-2",
                "refresh_token": "ref-refreshed-2",
            },
        }

    ref_req = APIRequestFactory().post(
        "/agentcc/account-pools/acc-oauth-durable-1/oauth/refresh/",
        data={},
        format="json",
    )
    force_authenticate(ref_req, user=user)
    ref_req.organization = org
    with (
        patch.object(
            pool_views,
            "_verified_caller_context",
            return_value=((org.id, user.id, "owner"), None),
        ),
        patch.object(pool_views, "_forward_gateway", side_effect=_fake_refresh_gw),
    ):
        ref_resp = pool_views.AccountPoolsOAuthRefreshView.as_view()(
            ref_req, account_id="acc-oauth-durable-1"
        )

    assert ref_resp.status_code == 200
    assert captured_headers["refresh"].get("X-Agentcc-Mirror-Credentials") == "1"
    assert "credentials" not in ref_resp.data
    rec.refresh_from_db()
    assert (
        _decrypt_payload(rec.encrypted_credentials)["access_token"] == "tok-refreshed-2"
    )

    # 4. Gateway background refresh callback (/internal/mirror/) requires admin token and persists rotated tokens.
    mirror_payload = json.dumps(
        {
            "workspace_id": str(org.id),
            "account_id": "acc-oauth-durable-1",
            "credentials": {
                "access_token": "tok-bg-rotated-3",
                "refresh_token": "ref-bg-rotated-3",
            },
        }
    )
    unauth_mirror = APIRequestFactory().post(
        "/agentcc/account-pools/internal/mirror/",
        data=mirror_payload,
        content_type="application/json",
    )
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", "strong-internal-tok"):
        assert (
            pool_views.account_pools_internal_mirror(unauth_mirror).status_code == 401
        )

        auth_mirror = APIRequestFactory().post(
            "/agentcc/account-pools/internal/mirror/",
            data=mirror_payload,
            content_type="application/json",
            HTTP_X_AGENTCC_ADMIN_TOKEN="strong-internal-tok",
        )
        m_resp = pool_views.account_pools_internal_mirror(auth_mirror)
        assert m_resp.status_code == 200
        assert json.loads(m_resp.content)["mirrored"] is True

    rec.refresh_from_db()
    assert (
        _decrypt_payload(rec.encrypted_credentials)["access_token"]
        == "tok-bg-rotated-3"
    )

    # 5. Gateway startup rehydration endpoint (/internal/state/) requires admin token and returns
    #    both fallback_to_byok=False and the latest rotated OAuth credentials.
    unauth_state = APIRequestFactory().get("/agentcc/account-pools/internal/state/")
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", "strong-internal-tok"):
        assert pool_views.account_pools_internal_state(unauth_state).status_code == 401

        auth_state = APIRequestFactory().get(
            "/agentcc/account-pools/internal/state/",
            HTTP_X_AGENTCC_ADMIN_TOKEN="strong-internal-tok",
        )
        s_resp = pool_views.account_pools_internal_state(auth_state)
        assert s_resp.status_code == 200
        state_data = json.loads(s_resp.content)

    pol_match = [p for p in state_data["policies"] if p["workspace_id"] == str(org.id)]
    assert len(pol_match) == 1
    assert pol_match[0]["fallback_to_byok"] is False

    acc_match = [
        a
        for a in state_data["accounts"]
        if a["workspace_id"] == str(org.id)
        and a["account"]["id"] == "acc-oauth-durable-1"
    ]
    assert len(acc_match) == 1
    assert acc_match[0]["account"]["credentials"]["access_token"] == "tok-bg-rotated-3"
