"""Unit tests for Connected Account scope persistence and rehydration."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agentcc.services import account_pool_persistence as svc


def test_update_persisted_account_preserves_scope_on_null_or_blank():
    rec = SimpleNamespace(
        scope="workspace_pool",
        label="Shared",
        paused=False,
        priority=1,
        weight=1,
        daily_token_cap=0,
        monthly_usd_cap=0.0,
        strategy="priority",
        user_models=[],
        discovered_models=[],
        models_list=[],
        models_verified=False,
        save=MagicMock(),
    )
    fake_qs = MagicMock()
    fake_qs.first.return_value = rec

    with patch.object(
        svc.AgentccAccountPoolRecord.objects, "filter", return_value=fake_qs
    ):
        svc.update_persisted_account("org-1", "acct-1", {"scope": None})
        assert rec.scope == "workspace_pool"

        svc.update_persisted_account("org-1", "acct-1", {"scope": ""})
        assert rec.scope == "workspace_pool"

        svc.update_persisted_account("org-1", "acct-1", {"scope": "   "})
        assert rec.scope == "workspace_pool"

        svc.update_persisted_account("org-1", "acct-1", {"scope": "personal"})
        assert rec.scope == "personal"

        svc.update_persisted_account("org-1", "acct-1", {"scope": "  workspace_pool  "})
        assert rec.scope == "workspace_pool"


def test_rehydrate_org_accounts_normalizes_empty_scope_to_personal():
    rec = SimpleNamespace(
        gateway_account_id="acct-empty-scope",
        provider="openai",
        label="Empty Scope Account",
        auth_type="oauth",
        scope="",
        owner_user_id="user-1",
        user_models=["gpt-4o"],
        discovered_models=[],
        models_list=["gpt-4o"],
        models_verified=False,
        paused=False,
        oauth_provider="openai",
        priority=1,
        weight=1,
        daily_token_cap=0,
        monthly_usd_cap=0.0,
        encrypted_credentials=b"encrypted",
    )
    fake_client = MagicMock()
    fake_client.account_pools_request.return_value = (
        200,
        {"account": {"id": "acct-empty-scope"}},
    )

    with (
        patch.object(
            svc.AgentccAccountPoolRecord.objects,
            "filter",
            return_value=[rec],
        ),
        patch.object(
            svc, "_decrypt_payload", return_value={"access_token": "tok-test"}
        ),
    ):
        count = svc.rehydrate_org_accounts_to_gateway(
            fake_client, "org-1", {"X-Org-Id": "org-1"}
        )

    assert count == 1
    assert fake_client.account_pools_request.call_count == 1
    post_call = fake_client.account_pools_request.call_args_list[0]
    assert post_call.args[0] == "POST"
    assert post_call.kwargs["json_body"]["scope"] == "personal"
