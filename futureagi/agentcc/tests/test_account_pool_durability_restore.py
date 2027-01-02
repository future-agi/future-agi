"""Connected Accounts durability, OAuth token mirroring, and startup state rehydration tests."""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.db import connection
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Organization
from agentcc.models.account_pool import (
    AgentccAccountPoolPolicy,
    AgentccAccountPoolRecord,
)
from agentcc.services import account_pool_persistence as persistence
from agentcc.services.account_pool_persistence import (
    _decrypt_payload,
    export_internal_rehydration_state,
    persist_account_record,
    persist_pool_policy,
    soft_delete_persisted_account,
    update_persisted_account,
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

    # 1. Persist non-default pool policy in Postgres.
    persist_pool_policy(
        org.id,
        {
            "fallback_to_byok": False,
            "strategy": "round_robin",
            "managed_prompt_caching": True,
            "soft_balance_cap_pct": 65.0,
            "sticky_affinity_ttl_sec": 1800,
        },
    )

    # 2. OAuth exchange forwards X-Agentcc-Mirror-Credentials=1, persists encrypted tokens,
    #    and strips raw credentials from the browser HTTP response.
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
    assert "credentials" not in (ref_resp.data.get("account") or {})

    rec.refresh_from_db()
    decrypted_after = _decrypt_payload(rec.encrypted_credentials)
    assert decrypted_after["access_token"] == "tok-refreshed-2"
    assert decrypted_after["refresh_token"] == "ref-refreshed-2"

    # 4. Internal mirror callback updates rotated credentials from gateway background refresh.
    mirror_req = APIRequestFactory().post(
        "/agentcc/account-pools/internal/mirror/",
        data=json.dumps(
            {
                "workspace_id": str(org.id),
                "account_id": "acc-oauth-durable-1",
                "credentials": {
                    "access_token": "tok-bg-rotated-3",
                    "refresh_token": "ref-bg-rotated-3",
                },
            }
        ),
        content_type="application/json",
        HTTP_X_AGENTCC_ADMIN_TOKEN="synthetic-strong-admin-token-0123456789abcdef",
    )
    unauth_req = APIRequestFactory().get("/agentcc/account-pools/internal/state/")
    with patch(
        "agentcc.permissions.AGENTCC_ADMIN_TOKEN",
        "synthetic-strong-admin-token-0123456789abcdef",
    ):
        assert pool_views.account_pools_internal_state(unauth_req).status_code == 401
        m_resp = pool_views.account_pools_internal_mirror(mirror_req)
        assert m_resp.status_code == 200
        assert json.loads(m_resp.content)["mirrored"] is True

        # 5. Internal startup rehydration endpoint exports durable policy + rotated OAuth account.
        state_req = APIRequestFactory().get(
            "/agentcc/account-pools/internal/state/",
            HTTP_X_AGENTCC_ADMIN_TOKEN="synthetic-strong-admin-token-0123456789abcdef",
        )
        s_resp = pool_views.account_pools_internal_state(state_req)
        assert s_resp.status_code == 200
        assert s_resp["Cache-Control"] == "no-store"
        state_data = json.loads(s_resp.content)

    pol_rows = [p for p in state_data["policies"] if p["workspace_id"] == str(org.id)]
    assert len(pol_rows) == 1
    assert pol_rows[0]["fallback_to_byok"] is False
    assert pol_rows[0]["strategy"] == "round_robin"
    assert pol_rows[0]["managed_prompt_caching"] is True
    assert pol_rows[0]["soft_balance_cap_pct"] == 65.0
    assert pol_rows[0]["sticky_affinity_ttl_sec"] == 1800

    acc_rows = [
        a
        for a in state_data["accounts"]
        if a["workspace_id"] == str(org.id)
        and a["account"]["id"] == "acc-oauth-durable-1"
    ]
    assert len(acc_rows) == 1
    assert acc_rows[0]["account"]["credentials"]["access_token"] == "tok-bg-rotated-3"
    assert acc_rows[0]["account"]["credentials"]["refresh_token"] == "ref-bg-rotated-3"


@pytest.mark.django_db
def test_export_internal_rehydration_state_preserves_all_policy_fields_and_skips_deleted(
    organization,
):
    """Regression test for policy export bugs:
    - reads `strategy` (not `default_strategy`),
    - defaults `managed_prompt_caching` to True (while honoring explicit False),
    - exports `soft_balance_cap_pct` and `sticky_affinity_ttl_sec`,
    - skips soft-deleted AgentccAccountPoolPolicy rows.
    """
    org_custom = organization
    org_defaults = Organization.objects.create(name="org-policy-defaults")
    org_deleted = Organization.objects.create(name="org-policy-deleted")

    persist_pool_policy(
        org_custom.id,
        {
            "strategy": "least_utilized",
            "managed_prompt_caching": False,
            "soft_balance_cap_pct": 55.5,
            "sticky_affinity_ttl_sec": 1200,
            "fallback_to_byok": False,
        },
    )
    persist_pool_policy(
        org_defaults.id,
        {
            "fallback_to_byok": True,
        },
    )
    deleted_pol = AgentccAccountPoolPolicy.objects.create(
        organization=org_deleted,
        policy_config={"strategy": "round_robin", "fallback_to_byok": False},
        deleted=True,
    )
    assert deleted_pol.deleted is True

    exported = export_internal_rehydration_state()
    by_ws = {row["workspace_id"]: row for row in exported["policies"]}

    assert str(org_deleted.id) not in by_ws

    custom_row = by_ws[str(org_custom.id)]
    assert custom_row["strategy"] == "least_utilized"
    assert custom_row["managed_prompt_caching"] is False
    assert custom_row["soft_balance_cap_pct"] == 55.5
    assert custom_row["sticky_affinity_ttl_sec"] == 1200
    assert custom_row["fallback_to_byok"] is False

    default_row = by_ws[str(org_defaults.id)]
    assert default_row["strategy"] == "cache_sticky_balanced"
    assert default_row["managed_prompt_caching"] is True
    assert default_row["soft_balance_cap_pct"] == 80.0
    assert default_row["sticky_affinity_ttl_sec"] == 600
    assert default_row["fallback_to_byok"] is True


@pytest.mark.django_db
def test_internal_endpoints_reject_published_or_weak_admin_token_without_insecure_opt_in(
    monkeypatch, organization
):
    """Published default or weak admin tokens must fail closed (401) unless
    AGENTCC_ALLOW_INSECURE_ADMIN_TOKEN is explicitly enabled."""
    from agentcc.admin_token import (
        ENV_ALLOW_INSECURE_ADMIN_TOKEN,
        PUBLISHED_ADMIN_TOKENS,
    )

    monkeypatch.delenv(ENV_ALLOW_INSECURE_ADMIN_TOKEN, raising=False)
    published_tok = PUBLISHED_ADMIN_TOKENS[0]
    mirror_body = json.dumps(
        {
            "workspace_id": str(organization.id),
            "account_id": "acc-published-guard-1",
            "credentials": {"access_token": "tok-1", "refresh_token": "ref-1"},
        }
    )

    # Current token is a published default -> 401 on both internal endpoints.
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", published_tok),
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN_PREVIOUS", ""),
    ):
        state_req = APIRequestFactory().get(
            "/agentcc/account-pools/internal/state/",
            HTTP_X_AGENTCC_ADMIN_TOKEN=published_tok,
        )
        mirror_req = APIRequestFactory().post(
            "/agentcc/account-pools/internal/mirror/",
            data=mirror_body,
            content_type="application/json",
            HTTP_X_AGENTCC_ADMIN_TOKEN=published_tok,
        )
        assert pool_views.account_pools_internal_state(state_req).status_code == 401
        assert pool_views.account_pools_internal_mirror(mirror_req).status_code == 401

    # Previous token is a published default -> also 401 on both internal endpoints.
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ""),
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN_PREVIOUS", published_tok),
    ):
        state_req = APIRequestFactory().get(
            "/agentcc/account-pools/internal/state/",
            HTTP_X_AGENTCC_ADMIN_TOKEN=published_tok,
        )
        mirror_req = APIRequestFactory().post(
            "/agentcc/account-pools/internal/mirror/",
            data=mirror_body,
            content_type="application/json",
            HTTP_X_AGENTCC_ADMIN_TOKEN=published_tok,
        )
        assert pool_views.account_pools_internal_state(state_req).status_code == 401
        assert pool_views.account_pools_internal_mirror(mirror_req).status_code == 401

    # Explicit strong token succeeds and returns Cache-Control: no-store on /internal/state/.
    strong_tok = "synthetic-rotated-strong-admin-token-9876543210fedcba"
    with (
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ""),
        patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN_PREVIOUS", strong_tok),
    ):
        state_req = APIRequestFactory().get(
            "/agentcc/account-pools/internal/state/",
            HTTP_X_AGENTCC_ADMIN_TOKEN=strong_tok,
        )
        resp = pool_views.account_pools_internal_state(state_req)
        assert resp.status_code == 200
        assert resp["Cache-Control"] == "no-store"


# Disconnected rows too: the usual manager leaves them out.
EVERY_ROW = AgentccAccountPoolRecord._base_manager


def _connect(org, account_id, owner="user-1", token="tok-first"):
    return persist_account_record(
        org.id,
        account_id,
        owner_user_id=owner,
        provider="anthropic",
        label=account_id,
        credentials={"access_token": token, "refresh_token": f"ref-{token}"},
        user_models=["model-a"],
    )


def _stored(org, account_id):
    """What the table holds: whether it is disconnected, and its sign-in."""
    row = EVERY_ROW.filter(
        organization_id=org.id, gateway_account_id=account_id
    ).values_list("deleted", "encrypted_credentials")
    return [(deleted, _decrypt_payload(blob)) for deleted, blob in row]


@pytest.mark.django_db
def test_a_disconnected_account_keeps_no_sign_in(organization):
    _connect(organization, "acc-goes")
    _connect(organization, "acc-stays", token="tok-stays")

    # Somebody else's account is not theirs to disconnect, and keeps its sign-in.
    assert (
        soft_delete_persisted_account(
            organization.id, "acc-goes", caller_user_id="user-2", role="member"
        )
        == 0
    )
    assert _stored(organization, "acc-goes")[0][1]["access_token"] == "tok-first"

    assert (
        soft_delete_persisted_account(
            organization.id, "acc-goes", caller_user_id="user-1", role="member"
        )
        == 1
    )
    row = EVERY_ROW.get(gateway_account_id="acc-goes")
    assert (row.deleted, bytes(row.encrypted_credentials)) == (True, b"")
    assert _stored(organization, "acc-stays") == [
        (False, {"access_token": "tok-stays", "refresh_token": "ref-tok-stays"})
    ]

    # What an older server beside this one left goes with the next disconnect of
    # the same company, and nothing of another company does.
    other = Organization.objects.create(name="org-pool-other")
    for org in (organization, other):
        _connect(org, f"acc-left-{org.id}")
        EVERY_ROW.filter(gateway_account_id=f"acc-left-{org.id}").update(deleted=True)
    _connect(organization, "acc-next")
    assert soft_delete_persisted_account(organization.id, "acc-next") == 1
    assert _stored(organization, f"acc-left-{organization.id}") == [(True, {})]
    assert _stored(other, f"acc-left-{other.id}")[0][1] != {}
    assert _stored(organization, "acc-stays")[0][1]["access_token"] == "tok-stays"

    # The same account can be connected again, with its new sign-in only.
    _connect(organization, "acc-goes", token="tok-second")
    assert sorted(
        (deleted, creds.get("access_token"))
        for deleted, creds in _stored(organization, "acc-goes")
    ) == [(False, "tok-second"), (True, None)]


@pytest.mark.django_db
def test_a_renewed_sign_in_does_not_connect_a_disconnected_account_again(organization):
    _connect(organization, "acc-race")
    renewed = {"credentials": {"access_token": "tok-renewed"}, "label": "Renewed"}
    encrypt = persistence._encrypt_payload

    def disconnected_meanwhile(payload):
        soft_delete_persisted_account(organization.id, "acc-race")
        return encrypt(payload)

    with patch.object(persistence, "_encrypt_payload", disconnected_meanwhile):
        assert update_persisted_account(organization.id, "acc-race", renewed) is None
    assert _stored(organization, "acc-race") == [(True, {})]
    # One that comes later finds nothing to renew.
    assert update_persisted_account(organization.id, "acc-race", renewed) is None
    assert _stored(organization, "acc-race") == [(True, {})]


@pytest.mark.django_db
def test_a_change_of_a_connected_account_is_stored_and_moves_its_time(organization):
    before = _connect(organization, "acc-change").updated_at
    rec = update_persisted_account(
        organization.id,
        "acc-change",
        {
            "label": "New name",
            "paused": True,
            "discovered_models": ["model-b"],
            "credentials": {"access_token": "tok-renewed"},
        },
    )
    row = EVERY_ROW.get(gateway_account_id="acc-change")
    assert rec.label == row.label == "New name"
    assert row.paused is True
    assert (row.user_models, row.discovered_models) == (["model-a"], ["model-b"])
    assert (row.models_list, row.models_verified) == (["model-a", "model-b"], True)
    assert _decrypt_payload(row.encrypted_credentials) == {
        "access_token": "tok-renewed"
    }
    assert row.updated_at > before


@pytest.mark.django_db
def test_the_migration_empties_only_accounts_that_are_disconnected(organization):
    migration = importlib.import_module(
        "agentcc.migrations.0065_empty_sign_ins_of_disconnected_accounts"
    )
    _connect(organization, "acc-old")
    # Disconnected before that rule.
    EVERY_ROW.filter(gateway_account_id="acc-old").update(deleted=True)
    _connect(organization, "acc-live")
    assert _stored(organization, "acc-old")[0][1] != {}
    with connection.schema_editor() as schema_editor:
        for _ in range(2):
            migration.empty_sign_ins(django_apps, schema_editor)
    assert _stored(organization, "acc-old") == [(True, {})]
    assert _stored(organization, "acc-live")[0][1]["access_token"] == "tok-first"


@pytest.mark.django_db
def test_admin_visits_restore_a_lost_account_once_under_its_saved_id(organization):
    persist_account_record(
        organization.id,
        "acct_saved_1",
        owner_user_id="owner-7",
        provider="openai",
        label="Team Codex",
        scope="workspace_pool",
        credentials={"access_token": "tok-saved", "refresh_token": "ref-saved"},
        user_models=["my-model"],
        paused=True,
        oauth_provider="openai-codex",
    )
    on_gateway = {}
    calls = []

    class Gateway:
        def account_pools_request(self, method, path, *, headers, json_body, **_kwargs):
            calls.append((method, path, headers["X-Account-Pool-User-Id"]))
            # As the gateway: only its restore route keeps an ID it is given.
            restored = path == "/-/account-pools/restore"
            account_id = json_body["id"] if restored else f"acct_new_{len(calls)}"
            on_gateway[account_id] = json_body
            return 200, {"id": account_id}

    headers = {"X-Account-Pool-User-Id": "admin-1", "X-Account-Pool-Role": "admin"}
    for _visit in range(2):
        persistence.rehydrate_org_accounts_to_gateway(
            Gateway(), organization.id, headers, existing_ids=set(on_gateway)
        )

    assert calls == [("POST", "/-/account-pools/restore", "admin-1")]
    sent = on_gateway["acct_saved_1"]
    assert (sent["owner_user_id"], sent["paused"]) == ("owner-7", True)
    assert sent["user_models"] == ["my-model"]
    assert sent["credentials"] == {
        "access_token": "tok-saved",
        "refresh_token": "ref-saved",
    }


@pytest.mark.django_db
@pytest.mark.parametrize("gateway_status", [403, 405, 503])
def test_an_account_the_gateway_does_not_restore_is_not_counted(
    organization, gateway_status
):
    persist_account_record(
        organization.id,
        "acct_saved_1",
        provider="xai",
        scope="workspace_pool",
        credentials={"access_token": "tok-saved"},
    )
    client = SimpleNamespace(
        account_pools_request=lambda *_args, **_kwargs: (gateway_status, {})
    )

    assert (
        persistence.rehydrate_org_accounts_to_gateway(client, organization.id, {}) == 0
    )
