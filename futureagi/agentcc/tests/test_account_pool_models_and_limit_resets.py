"""Models that a person chose stay apart from what the gateway found, one
account can be refreshed, and one of its limit resets can be spent once."""

import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from rest_framework.test import APIRequestFactory

from agentcc.models.account_pool import AgentccAccountPoolRecord
from agentcc.services import account_pool_persistence as persistence
from agentcc.services.account_pool_persistence import (
    export_internal_rehydration_state,
    persist_account_record,
    strip_polluted_fallback_user_models,
    update_persisted_account,
)
from agentcc.services.gateway_client import GatewayClientError
from agentcc.views import account_pools as pool_views
from tfc.constants.levels import Level
from tfc.tests.sign_in import sign_in

POOLS = "/agentcc/account-pools"
FALLBACK = [
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
    "claude-sonnet-4-5",
]
LIVE = ["claude-opus-5-6", "claude-sonnet-4-6"]
ADMIN_TOKEN = "synthetic-strong-admin-token-0123456789abcdef"

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(user, workspace):
    return sign_in(user, workspace=workspace)


@pytest.fixture
def gateway():
    """Answers for the gateway: ``gateway.return_value = (status, body)``."""
    with patch(
        "agentcc.services.gateway_client.GatewayClient.account_pools_request"
    ) as request:
        yield request


def _connect(org, account_id="pool_1", **extra):
    return persist_account_record(
        org.id,
        account_id,
        owner_user_id="user-1",
        provider="anthropic",
        label="Claude",
        credentials={"access_token": "tok-1", "refresh_token": "ref-1"},
        **extra,
    )


def _row(account_id="pool_1"):
    return AgentccAccountPoolRecord.objects.get(gateway_account_id=account_id)


# --- Whose choice a model is -------------------------------------------------


def test_a_new_account_does_not_take_the_reported_models_for_a_choice(organization):
    row = _connect(organization, models_list=FALLBACK)

    assert row.user_models == []
    assert row.discovered_models == []
    assert row.models_verified is False
    # Until the provider has answered, they are what the account serves.
    assert row.models_list == FALLBACK


@pytest.mark.parametrize(
    ("reported", "user_models", "discovered", "verified"),
    [
        ({"models": FALLBACK, "models_verified": False}, [], [], False),
        (
            {"models": LIVE, "discovered_models": LIVE, "models_verified": True},
            [],
            LIVE,
            True,
        ),
        # The gateway names user_models only when a person chose them.
        ({"models": ["mine"], "user_models": ["mine"]}, ["mine"], [], False),
    ],
    ids=["fallback-list", "discovered", "chosen"],
)
@pytest.mark.parametrize("route", ["exchange", "callback"])
def test_a_sign_in_saves_what_was_found_and_no_choice(
    client, gateway, route, reported, user_models, discovered, verified
):
    gateway.return_value = (
        200,
        {"account": {"id": "pool_1", "provider": "anthropic", **reported}},
    )
    if route == "exchange":
        response = client.post(
            f"{POOLS}/oauth/exchange/",
            {"state": "s", "code": "c", "provider": "anthropic"},
            format="json",
        )
    else:
        response = client.get(f"{POOLS}/oauth/callback/", {"state": "s", "code": "c"})

    assert response.status_code == 200, response.content
    row = _row()
    assert (row.user_models, row.discovered_models) == (user_models, discovered)
    assert row.models_verified is verified


def test_renewing_the_sign_in_pins_no_models(client, gateway, organization):
    _connect(organization, user_models=["mine"])
    gateway.return_value = (
        200,
        {
            "account": {
                "id": "pool_1",
                "models": [*LIVE, "mine"],
                "discovered_models": LIVE,
                "models_verified": True,
            }
        },
    )

    assert client.post(f"{POOLS}/pool_1/oauth/refresh/").status_code == 200

    row = _row()
    assert (row.user_models, row.discovered_models) == (["mine"], LIVE)
    assert (row.models_list, row.models_verified) == (["mine", *LIVE], True)


def test_only_a_patch_makes_models_a_choice(client, gateway, organization):
    _connect(organization, discovered_models=LIVE)
    update_persisted_account(organization.id, "pool_1", {"models": FALLBACK})
    assert _row().user_models == []

    gateway.return_value = (200, {"account": {"id": "pool_1"}})
    response = client.patch(
        f"{POOLS}/pool_1/",
        {
            "models": ["mine"],
            "discovered_models": ["invented"],
            "models_verified": True,
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    row = _row()
    assert (row.user_models, row.discovered_models) == (["mine"], LIVE)


def test_the_list_does_not_put_back_a_saved_choice_the_gateway_does_not_name(
    client, gateway, organization
):
    _connect(organization, user_models=FALLBACK)
    _connect(organization, "pool_lost", user_models=["mine"])
    gateway.return_value = (
        200,
        {
            "accounts": [
                {
                    "id": "pool_1",
                    "auth_type": "oauth",
                    "models": LIVE,
                    "discovered_models": LIVE,
                    "models_verified": True,
                    "models_sync": "pending",
                }
            ]
        },
    )

    accounts = {a["id"]: a for a in client.get(f"{POOLS}/").json()["accounts"]}

    assert accounts["pool_1"]["user_models"] == []
    assert accounts["pool_1"]["models"] == LIVE
    assert accounts["pool_1"]["models_sync"] == "pending"
    # The gateway does not have this one, so the saved choice is all there is.
    assert accounts["pool_lost"]["user_models"] == ["mine"]


def test_restore_and_startup_export_send_the_same_models(organization):
    _connect(
        organization,
        scope="workspace_pool",
        user_models=["mine"],
        discovered_models=LIVE,
        models_verified=True,
    )
    sent = []

    class Gateway:
        def account_pools_request(self, method, path, *, json_body, **_kwargs):
            sent.append(json_body)
            return 200, {}

    persistence.rehydrate_org_accounts_to_gateway(Gateway(), organization.id, {})
    exported = [
        a["account"]
        for a in export_internal_rehydration_state()["accounts"]
        if a["workspace_id"] == str(organization.id)
    ]

    fields = ("models", "user_models", "discovered_models", "models_verified")
    expected = (["mine", *LIVE], ["mine"], LIVE, True)
    assert [tuple(p[f] for f in fields) for p in (*sent, *exported)] == [expected] * 2


# --- The saved rows from before (lazy cleanup) -------------------------------

CODEX_FALLBACK = ["gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.4"]


@pytest.mark.parametrize(
    ("provider", "oauth_provider", "user_models", "expected"),
    [
        ("anthropic", "", FALLBACK, []),
        ("anthropic", "", FALLBACK[::-1], []),
        ("anthropic", "", [*FALLBACK, "x"], [*FALLBACK, "x"]),
        (
            "openai",
            "openai-codex",
            [*CODEX_FALLBACK, "my-preview-model"],
            [*CODEX_FALLBACK, "my-preview-model"],
        ),
        ("kimi", "", ["kimi-k3.1-pro", "moonshot-v1-128k"], []),
        ("kimi", "", ["kimi-for-coding", "kimi-k3.1-pro", "moonshot-v1-128k"], []),
        ("openai", "openai-codex", CODEX_FALLBACK, []),
        ("anthropic", "", FALLBACK[:3], FALLBACK[:3]),
        ("anthropic", "", ["mine"], ["mine"]),
        ("mistral", "", FALLBACK, FALLBACK),
        ("anthropic", "", [], []),
        ("anthropic", "", None, []),
    ],
    ids=[
        "fallback",
        "fallback-in-another-order",
        "fallback-and-more",
        "codex-fallback-and-more",
        "kimi-first-fallback",
        "kimi-later-fallback",
        "codex-oauth-provider",
        "part-of-it",
        "own-choice",
        "other-provider",
        "empty",
        "none",
    ],
)
def test_strip_polluted_fallback_user_models(
    provider, oauth_provider, user_models, expected
):
    assert (
        strip_polluted_fallback_user_models(provider, oauth_provider, user_models)
        == expected
    )


def test_saved_model_fields_and_rehydration_ignore_polluted_fallback_choices(
    organization,
):
    rows = {
        # account: provider, oauth_provider, saved choice, discovered, expected choice & served
        "fallback": ("anthropic", "", FALLBACK, LIVE, [], LIVE),
        "never-checked": ("anthropic", "", FALLBACK, [], [], FALLBACK),
        "fallback-and-more": (
            "anthropic",
            "",
            [*FALLBACK, "x"],
            LIVE,
            [*FALLBACK, "x"],
            [*FALLBACK, "x", LIVE[0]],
        ),
        "codex": (
            "openai",
            "openai-codex",
            CODEX_FALLBACK,
            ["gpt-5.4"],
            [],
            ["gpt-5.4"],
        ),
        "part-of-it": ("anthropic", "", FALLBACK[:3], [], FALLBACK[:3], FALLBACK[:3]),
        "own-choice": ("anthropic", "", ["mine"], LIVE, ["mine"], ["mine", *LIVE]),
        "other-provider": ("mistral", "", FALLBACK, [], FALLBACK, FALLBACK),
        "no-choice": ("anthropic", "", [], LIVE, [], LIVE),
    }
    for account_id, (
        provider,
        oauth_provider,
        chosen,
        found,
        *_expected,
    ) in rows.items():
        persist_account_record(
            organization.id,
            account_id,
            scope="workspace_pool",
            provider=provider,
            oauth_provider=oauth_provider,
            credentials={"access_token": "tok-1"},
            user_models=chosen,
            discovered_models=found,
        )

    sent = {}

    class Gateway:
        def account_pools_request(self, method, path, *, json_body, **_kwargs):
            sent[json_body["id"]] = json_body
            return 200, {}

    persistence.rehydrate_org_accounts_to_gateway(Gateway(), organization.id, {})
    exported = {
        a["account"]["id"]: a["account"]
        for a in export_internal_rehydration_state()["accounts"]
        if a["workspace_id"] == str(organization.id)
    }
    listed = {
        a["id"]: a
        for a in persistence.list_persisted_accounts(organization.id, role="admin")
    }

    for account_id, (*_given, chosen, served) in rows.items():
        fields = persistence._saved_model_fields(_row(account_id))
        assert (fields["user_models"], fields["models"]) == (chosen, served), account_id
        for payload in (sent[account_id], exported[account_id], listed[account_id]):
            assert (payload["user_models"], payload["models"]) == (
                chosen,
                served,
            ), account_id


def test_attach_model_metadata_strips_polluted_fallback_user_models(
    client, gateway, organization
):
    _connect(organization, "pool_gw", user_models=FALLBACK, discovered_models=LIVE)
    _connect(organization, "pool_lost", user_models=FALLBACK, discovered_models=LIVE)
    _connect(organization, "pool_custom", user_models=["mine"], discovered_models=LIVE)
    gateway.return_value = (
        200,
        {
            "accounts": [
                {
                    "id": "pool_gw",
                    "provider": "anthropic",
                    "auth_type": "oauth",
                    "models": [*FALLBACK, *LIVE],
                    "user_models": FALLBACK,
                    "discovered_models": LIVE,
                    "models_verified": True,
                },
                {
                    "id": "pool_custom",
                    "provider": "anthropic",
                    "auth_type": "oauth",
                    "models": ["mine", *LIVE],
                    "user_models": ["mine"],
                    "discovered_models": LIVE,
                    "models_verified": True,
                },
            ]
        },
    )

    accounts = {a["id"]: a for a in client.get(f"{POOLS}/").json()["accounts"]}

    assert accounts["pool_gw"]["user_models"] == []
    assert accounts["pool_gw"]["models"] == LIVE
    assert "claude-sonnet-4-5" not in accounts["pool_gw"]["models"]
    assert accounts["pool_lost"]["user_models"] == []
    assert accounts["pool_lost"]["models"] == LIVE
    assert accounts["pool_custom"]["user_models"] == ["mine"]
    assert accounts["pool_custom"]["models"] == ["mine", *LIVE]

    direct = pool_views._attach_model_metadata(
        [
            {
                "id": "codex_1",
                "provider": "openai",
                "oauth_provider": "openai-codex",
                "user_models": CODEX_FALLBACK,
                "discovered_models": ["gpt-5.4"],
                "models": [*CODEX_FALLBACK, "gpt-5.4"],
                "models_verified": True,
            }
        ],
        [],
    )
    assert direct[0]["user_models"] == []
    assert direct[0]["models"] == ["gpt-5.4"]


def test_update_persisted_account_lazily_clears_polluted_fallback_choices(organization):
    rows = {
        # account: provider, oauth_provider, saved choice, patch_discovered, expected choice & list
        "fallback": ("anthropic", "", FALLBACK, LIVE, [], LIVE),
        "never-checked": ("anthropic", "", FALLBACK, [], [], FALLBACK),
        "fallback-and-more": (
            "anthropic",
            "",
            [*FALLBACK, "x"],
            LIVE,
            [*FALLBACK, "x"],
            [*FALLBACK, "x", LIVE[0]],
        ),
        "codex": (
            "openai",
            "openai-codex",
            CODEX_FALLBACK,
            ["gpt-5.4"],
            [],
            ["gpt-5.4"],
        ),
        "part-of-it": (
            "anthropic",
            "",
            FALLBACK[:3],
            LIVE,
            FALLBACK[:3],
            [*FALLBACK[:3], LIVE[0]],
        ),
        "own-choice": ("anthropic", "", ["mine"], LIVE, ["mine"], ["mine", *LIVE]),
        "other-provider": (
            "mistral",
            "",
            FALLBACK,
            LIVE,
            FALLBACK,
            [*FALLBACK, LIVE[0]],
        ),
    }
    for account_id, (
        provider,
        oauth_provider,
        chosen,
        _found,
        *_expected,
    ) in rows.items():
        persist_account_record(
            organization.id,
            account_id,
            provider=provider,
            oauth_provider=oauth_provider,
            user_models=chosen,
        )

    for account_id, (_provider, _oauth, _chosen, found, chosen, served) in rows.items():
        # Idempotent across repeated refreshes/mirrors.
        for _ in range(2):
            update_persisted_account(
                organization.id,
                account_id,
                {"discovered_models": found, "models_verified": bool(found)},
            )
        row = _row(account_id)
        assert (row.user_models, row.models_list) == (chosen, served), account_id


def test_persist_account_record_lazily_clears_polluted_fallback_choices(organization):
    _connect(organization, "polluted_live", user_models=FALLBACK)
    _connect(organization, "polluted_empty", user_models=FALLBACK)
    _connect(organization, "custom_choice", user_models=["mine"])

    persist_account_record(
        organization.id,
        "polluted_live",
        provider="anthropic",
        discovered_models=LIVE,
    )
    persist_account_record(
        organization.id,
        "polluted_empty",
        provider="anthropic",
    )
    persist_account_record(
        organization.id,
        "custom_choice",
        provider="anthropic",
        discovered_models=LIVE,
    )

    live_row = _row("polluted_live")
    assert (live_row.user_models, live_row.discovered_models, live_row.models_list) == (
        [],
        LIVE,
        LIVE,
    )
    empty_row = _row("polluted_empty")
    assert (empty_row.user_models, empty_row.models_list) == ([], FALLBACK)
    custom_row = _row("custom_choice")
    assert (custom_row.user_models, custom_row.models_list) == (
        ["mine"],
        ["mine", *LIVE],
    )


@pytest.mark.parametrize("field", ["models", "user_models"])
def test_a_patched_choice_with_every_default_and_one_more_is_never_cleaned(
    client, gateway, organization, field
):
    chosen = [*FALLBACK, "my-preview-model"]
    served = [*chosen, LIVE[0]]
    _connect(
        organization,
        scope="workspace_pool",
        user_models=FALLBACK,
        discovered_models=LIVE,
        models_verified=True,
    )
    account = {
        "id": "pool_1",
        "provider": "anthropic",
        "auth_type": "oauth",
        "models": served,
        "user_models": chosen,
        **FOUND,
    }

    def saved():
        row = _row()
        return row.user_models, row.models_list

    gateway.return_value = (200, {"account": account})
    response = client.patch(f"{POOLS}/pool_1/", {field: chosen}, format="json")
    assert response.status_code == 200, response.content
    assert saved() == (chosen, served)

    # Read, both from the gateway and from the saved record alone.
    for answer in ((200, {"accounts": [account]}), (503, {})):
        gateway.return_value = answer
        (listed,) = client.get(f"{POOLS}/").json()["accounts"]
        assert (listed["user_models"], listed["models"]) == (chosen, served)

    # Refresh, a renewed sign-in, and what the gateway mirrors on its own.
    gateway.return_value = (200, {"account": account, "models": {"status": "ok"}})
    assert client.post(f"{POOLS}/pool_1/refresh/").status_code == 200
    assert client.post(f"{POOLS}/pool_1/oauth/refresh/").status_code == 200
    assert _mirror(organization.id, models=FOUND) == (200, {"mirrored": True})
    assert saved() == (chosen, served)

    # Restore, and the export a starting gateway reads.
    sent = []

    class Gateway:
        def account_pools_request(self, method, path, *, json_body, **_kwargs):
            sent.append(json_body)
            return 200, {}

    persistence.rehydrate_org_accounts_to_gateway(Gateway(), organization.id, {})
    exported = [
        a["account"]
        for a in export_internal_rehydration_state()["accounts"]
        if a["workspace_id"] == str(organization.id)
    ]
    assert [(p["user_models"], p["models"]) for p in (*sent, *exported)] == [
        (chosen, served)
    ] * 2
    assert saved() == (chosen, served)


# --- What the gateway tells on its own ---------------------------------------


def _mirror(org_id, account_id="pool_1", **parts):
    request = APIRequestFactory().post(
        f"{POOLS}/internal/mirror/",
        data=json.dumps(
            {"workspace_id": str(org_id), "account_id": account_id, **parts}
        ),
        content_type="application/json",
        HTTP_X_AGENTCC_ADMIN_TOKEN=ADMIN_TOKEN,
    )
    with patch("agentcc.permissions.AGENTCC_ADMIN_TOKEN", ADMIN_TOKEN):
        response = pool_views.account_pools_internal_mirror(request)
    return response.status_code, json.loads(response.content)


FOUND = {"discovered_models": LIVE, "models_verified": True}
RENEWED = {"access_token": "tok-2", "refresh_token": "ref-2"}


@pytest.mark.parametrize(
    "parts",
    [
        {"models": FOUND},
        {"credentials": RENEWED},
        {"models": FOUND, "credentials": RENEWED},
    ],
    ids=["models", "credentials", "both"],
)
def test_the_mirror_saves_the_parts_it_is_sent(organization, parts):
    _connect(organization, user_models=["mine"])

    assert _mirror(organization.id, **parts) == (200, {"mirrored": True})

    row = _row()
    assert row.user_models == ["mine"]
    assert row.discovered_models == (LIVE if "models" in parts else [])
    assert row.models_verified is ("models" in parts)
    saved = persistence._decrypt_payload(row.encrypted_credentials)
    assert saved["access_token"] == ("tok-2" if "credentials" in parts else "tok-1")


def test_the_mirror_says_when_the_account_is_not_saved_yet(organization):
    assert _mirror(organization.id, models=FOUND) == (200, {"mirrored": False})
    assert _mirror("no-workspace-id", models=FOUND) == (200, {"mirrored": False})
    assert not AgentccAccountPoolRecord.objects.exists()


@pytest.mark.parametrize(
    "parts",
    [
        {},
        {"models": {}},
        {"models": {"models_verified": True}},
        {"models": {"discovered_models": "claude"}},
        {"models": ["claude"], "credentials": RENEWED},
        {"models": FOUND, "credentials": "tok"},
    ],
)
def test_the_mirror_saves_nothing_of_what_it_cannot_read(organization, parts):
    _connect(organization)

    code, body = _mirror(organization.id, **parts)

    assert (code, body["code"]) == (400, "missing_fields")
    row = _row()
    assert row.discovered_models == []
    saved = persistence._decrypt_payload(row.encrypted_credentials)
    assert saved["access_token"] == "tok-1"


# --- Refreshing one account --------------------------------------------------


@pytest.mark.parametrize("renewed", [True, False])
def test_a_refresh_saves_what_it_found_and_shows_no_sign_in(
    client, gateway, organization, renewed
):
    _connect(organization, user_models=["mine"])
    parts = {
        "credentials": "renewed" if renewed else "ok",
        "models": {"status": "ok", "count": 2, "added": LIVE[:1], "removed": []},
        "usage": {"status": "failed", "error": "HTTP 429"},
    }
    gateway.return_value = (
        200,
        {
            "account": {"id": "pool_1", "models": LIVE, **FOUND},
            **({"mirror_credentials": RENEWED} if renewed else {}),
            **parts,
        },
    )

    response = client.post(f"{POOLS}/pool_1/refresh/")

    assert response.status_code == 200, response.content
    body = response.json()
    assert set(body) == {"account", *parts}
    assert {k: body[k] for k in parts} == parts
    assert "tok-2" not in response.content.decode()
    assert gateway.call_args.args[:2] == ("POST", "/-/account-pools/pool_1/refresh")
    headers = gateway.call_args.kwargs["headers"]
    assert headers["X-Agentcc-Mirror-Credentials"] == "1"
    row = _row()
    assert (row.user_models, row.discovered_models) == (["mine"], LIVE)
    saved = persistence._decrypt_payload(row.encrypted_credentials)
    assert saved["access_token"] == ("tok-2" if renewed else "tok-1")


def test_a_refresh_that_found_nothing_changes_no_models(client, gateway, organization):
    _connect(organization, discovered_models=LIVE)
    gateway.return_value = (
        200,
        {"account": {"id": "pool_1", "models": LIVE}, "models": {"status": "failed"}},
    )

    assert client.post(f"{POOLS}/pool_1/refresh/").status_code == 200
    assert (_row().discovered_models, _row().models_verified) == (LIVE, True)


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ((401, {"error": {"message": "invalid_grant"}}), "oauth_reconnect_required"),
        ((403, {"error": {"code": "forbidden", "message": "no"}}), "forbidden"),
        ((404, {"error": {"code": "not_found", "message": "no"}}), "not_found"),
    ],
)
@pytest.mark.parametrize("action", ["refresh", "limit-reset", "consume"])
def test_a_refusal_is_passed_on_but_never_as_an_ended_session(
    client, gateway, action, answer, code
):
    gateway.return_value = answer
    if action == "limit-reset":
        response = client.get(f"{POOLS}/pool_1/limit-reset/")
    elif action == "consume":
        response = _consume(client, uuid4())
    else:
        response = client.post(f"{POOLS}/pool_1/refresh/")

    assert response.json()["error"]["code"] == code
    # A 401 would end the person's own session in the browser.
    assert response.status_code == (409 if answer[0] == 401 else answer[0])


# --- Limit resets ------------------------------------------------------------


STATUS = {
    "supported": True,
    "state": "available",
    "can_reset": True,
    "available_count": 2,
    "next_expires_at": "2027-01-17T00:00:00Z",
    "next_available_at": None,
    "credits": [
        {
            "type": "codex_rate_limits",
            "status": "available",
            "granted_at": "2026-12-17T00:00:00Z",
            "expires_at": "2027-01-17T00:00:00Z",
            "title": "Limit reset",
        }
    ],
    "synced_at": "2026-12-30T10:00:00Z",
}
WITH_IDS = {
    **STATUS,
    "credits": [{**STATUS["credits"][0], "id": "credit-secret"}],
    "raw": {"credit_id": "credit-secret"},
}


def _consume(client, request_id):
    return client.post(
        f"{POOLS}/pool_1/limit-reset/consume/",
        {"redeem_request_id": str(request_id)},
        format="json",
    )


@pytest.mark.parametrize("nested", [False, True])
def test_the_resets_are_shown_without_credit_ids(client, gateway, nested):
    gateway.return_value = (200, {"limit_reset": WITH_IDS} if nested else WITH_IDS)

    response = client.get(f"{POOLS}/pool_1/limit-reset/")

    assert (response.status_code, response.json()) == (200, STATUS)
    assert gateway.call_args.args[:2] == ("GET", "/-/account-pools/pool_1/limit-reset")


@pytest.mark.parametrize(
    "outcome",
    [
        "reset",
        "already_redeemed",
        "nothing_to_reset",
        "no_credit",
        "refused",
        "reauth_required",
        "unconfirmed",
    ],
)
def test_a_reset_tells_its_outcome_and_is_logged(client, gateway, user, outcome):
    request_id = uuid4()
    gateway.return_value = (
        200,
        {
            "outcome": outcome,
            "windows_reset": 2,
            "credit_id": "credit-secret",
            "quota": {"limit_reset": {**WITH_IDS, "available_count": 1}},
        },
    )

    with patch.object(pool_views, "logger") as log:
        response = _consume(client, request_id)

    assert response.status_code == 200, response.content
    body = response.json()
    assert (body["outcome"], body["available_count"]) == (outcome, 1)
    assert body["redeem_request_id"] == str(request_id)
    assert "credit-secret" not in response.content.decode()
    call = gateway.call_args
    assert call.args == ("POST", "/-/account-pools/pool_1/limit-reset/consume")
    assert call.kwargs["json_body"] == {"redeem_request_id": str(request_id)}
    assert call.kwargs["timeout"] == 40.0
    log.info.assert_called_once_with(
        "account_pool_limit_reset",
        org_id=str(user.organization.id),
        user_id=str(user.id),
        role="owner",
        account_id="pool_1",
        redeem_request_id=str(request_id),
        outcome=outcome,
        gateway_status=200,
    )


@pytest.mark.parametrize(
    "answer",
    [
        GatewayClientError("slow", status_code=504, error_code="timeout"),
        GatewayClientError("cut", status_code=502, error_code="gateway_unavailable"),
        (500, None),
        (200, None),
        (200, {}),
        (200, {"outcome": "something-new"}),
    ],
    ids=["timeout", "cut", "gateway-500", "unreadable", "empty", "unknown"],
)
def test_an_open_result_is_unconfirmed_with_the_id_to_repeat(client, gateway, answer):
    request_id = uuid4()
    if isinstance(answer, Exception):
        gateway.side_effect = answer
    else:
        gateway.return_value = answer

    with patch.object(pool_views, "logger") as log:
        response = _consume(client, request_id)

    assert response.status_code == 200, response.content
    assert response.json() == {
        "outcome": "unconfirmed",
        "redeem_request_id": str(request_id),
    }
    assert log.info.call_args.kwargs["outcome"] == "unconfirmed"


@pytest.mark.parametrize(
    "answer",
    [
        GatewayClientError(
            "Gateway admin token is not configured.",
            status_code=503,
            error_code="gateway_unavailable",
        ),
        (503, {"error": {"code": "reset_not_started", "message": "Try again."}}),
    ],
    ids=["no-gateway", "not-recorded"],
)
def test_a_reset_that_was_never_sent_is_not_unconfirmed(client, gateway, answer):
    if isinstance(answer, Exception):
        gateway.side_effect = answer
    else:
        gateway.return_value = answer

    response = _consume(client, uuid4())

    assert response.status_code == 503
    assert "outcome" not in response.json()


def test_a_reset_beside_another_one_waits(client, gateway):
    request_id = uuid4()
    gateway.return_value = (409, {"error": {"code": "reset_in_progress"}})

    response = _consume(client, request_id)

    assert response.status_code == 409
    body = response.json()
    assert body["outcome"] == body["error"]["code"] == "reset_in_progress"
    assert body["redeem_request_id"] == str(request_id)


@pytest.mark.parametrize("inside_error", [True, False])
def test_an_earlier_open_attempt_is_named_to_be_finished_first(
    client, gateway, inside_error
):
    earlier = str(uuid4())
    error = {"code": "reset_unresolved", "message": "Finish it first."}
    body = {"error": error}
    (error if inside_error else body)["redeem_request_id"] = earlier
    gateway.return_value = (409, body)

    response = _consume(client, uuid4())

    assert response.status_code == 200
    assert response.json() == {"outcome": "unconfirmed", "redeem_request_id": earlier}


@pytest.mark.parametrize("body", [{}, {"redeem_request_id": "again"}])
def test_a_reset_needs_an_id_to_repeat(client, gateway, body):
    response = client.post(f"{POOLS}/pool_1/limit-reset/consume/", body, format="json")

    assert response.status_code == 400
    gateway.assert_not_called()


def test_the_gateway_decides_by_the_callers_own_role(user, workspace, gateway):
    """A member may not spend a reset of a shared account: the gateway is told
    who asks and says so, and nothing in the request can claim another role."""
    gateway.return_value = (403, {"error": {"code": "forbidden", "message": "no"}})

    with patch.object(type(user), "get_membership_level", return_value=Level.MEMBER):
        response = sign_in(user, workspace=workspace).post(
            f"{POOLS}/pool_1/limit-reset/consume/",
            {"redeem_request_id": str(uuid4()), "role": "owner"},
            format="json",
            HTTP_X_ACCOUNT_POOL_ROLE="owner",
        )

    assert response.status_code == 403, response.content
    headers = gateway.call_args.kwargs["headers"]
    assert headers["X-Account-Pool-Role"] == "member"
    assert headers["X-Account-Pool-User-Id"] == str(user.id)
