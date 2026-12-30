"""Which payer and provider the Console model list names for each model.

The gateway asks the organization's own keys first, then the person's connected
accounts, then Future AGI credits.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agentcc.services import console_models
from agentcc.services.gateway_client import GatewayClientError

ORG = SimpleNamespace(id="org-payers")
USER = SimpleNamespace(pk=7, get_membership_level=lambda _org: None)


def _managed(model, **extra):
    return {
        "id": model,
        "name": model,
        "provider": "openrouter",
        "vendor": model.split("/")[0],
        "input_per_mtok": 1.0,
        "output_per_mtok": 2.0,
        "billed_input_per_mtok": 1.1,
        "billed_output_per_mtok": 2.2,
        **extra,
    }


def _entry(model, owner="vercel-ai-gateway", **extra):
    return {"id": model, "object": "model", "created": 0, "owned_by": owner, **extra}


@pytest.fixture
def listing(monkeypatch):
    """``listing(...)`` answers the model list of an organization with these
    providers, managed catalog, connected accounts and gateway listing."""

    def run(
        *, providers=None, managed=(), accounts=(), gateway=(), credits=True, maps=None
    ):
        client = MagicMock()
        client.get_org_credits.return_value = {"balance_usd": 5, "markup_percent": 10}
        client.get_catalog.return_value = {"models": [_managed(m) for m in managed]}
        client.account_pools_request.return_value = (200, {"models": list(accounts)})
        if isinstance(gateway, Exception):
            client.get_org_models.side_effect = gateway
        else:
            client.get_org_models.return_value = (
                gateway
                if isinstance(gateway, dict)
                else {"object": "list", "data": list(gateway)}
            )
        monkeypatch.setattr(console_models, "get_gateway_client", lambda: client)
        monkeypatch.setattr(
            console_models, "_org_settings", lambda _org: (credits, maps or {})
        )
        monkeypatch.setattr(
            console_models, "_usable_org_providers", lambda _id: (providers or {}, {})
        )
        monkeypatch.setattr(console_models.cache, "get", lambda _key: None)
        monkeypatch.setattr(console_models.cache, "set", lambda *_args: None)
        result = console_models.list_console_models(ORG, user=USER)
        run.client = client
        run.sources = result["sources"]
        run.order = [row["model"] for row in result["models"]]
        return {row["model"]: row for row in result["models"]}

    return run


@pytest.mark.parametrize("provider", ["vercel", "vercel-ai-gateway"])
def test_a_vercel_key_without_a_model_list_shows_the_vercel_catalog(listing, provider):
    rows = listing(
        providers={provider: []},
        credits=False,
        gateway=[
            _entry(
                "anthropic/claude-sonnet-5.5",
                provider,
                mode="chat",
                max_input_tokens=200000,
                pricing={"input_per_m_tokens": 3, "output_per_m_tokens": 15},
            ),
            _entry("openai/gpt-6.2-sol", provider),
            _entry("agentcc/auto", "agentcc"),
        ],
    )

    assert set(rows) == {"anthropic/claude-sonnet-5.5", "openai/gpt-6.2-sol"}
    row = rows["anthropic/claude-sonnet-5.5"]
    assert (row["billing_mode"], row["payers"]) == ("byok", ["byok"])
    assert (row["provider"], row["vendor"]) == (provider, "anthropic")
    assert (row["input_per_mtok_usd"], row["output_per_mtok_usd"]) == (3, 15)
    assert row["context_length"] == 200000
    assert rows["openai/gpt-6.2-sol"]["priced"] is False
    assert listing.sources["byok"] == {
        "available": True,
        "providers": [provider],
        "error": None,
    }
    listing.client.get_org_models.assert_called_once_with("org-payers")


def test_the_vercel_catalog_pays_with_the_key_before_credits(listing):
    rows = listing(
        providers={"vercel-ai-gateway": []},
        managed=["openai/gpt-6.2-sol", "x-ai/grok-4.7"],
        gateway=[_entry("openai/gpt-6.2-sol")],
    )

    assert rows["openai/gpt-6.2-sol"]["billing_mode"] == "byok"
    assert rows["openai/gpt-6.2-sol"]["payers"] == ["byok", "managed"]
    assert rows["openai/gpt-6.2-sol"]["provider"] == "vercel-ai-gateway"
    assert rows["x-ai/grok-4.7"]["billing_mode"] == "managed"


def test_the_vercel_catalog_leaves_out_what_a_chat_cannot_run(listing):
    rows = listing(
        providers={"vercel-ai-gateway": []},
        gateway=[
            _entry("openai/gpt-6.2-sol", mode="responses"),
            _entry("anthropic/claude-opus-5-6", mode="chat"),
            # The mode goes before the name.
            _entry("acme/chat-with-video", mode="language"),
            *(
                _entry(f"acme/plain-name-{mode}", mode=mode)
                for mode in (
                    "audio",
                    "audio_speech",
                    "audio_transcription",
                    "embedding",
                    "evaluation",
                    "extraction",
                    "image",
                    "image_generation",
                    "moderation",
                    "rerank",
                    "video",
                )
            ),
            _entry("openai/gpt-6.2-sol-batch", mode="chat"),
        ],
    )

    assert set(rows) == {
        "openai/gpt-6.2-sol",
        "anthropic/claude-opus-5-6",
        "acme/chat-with-video",
    }


def test_without_a_mode_the_name_says_what_a_chat_cannot_run(listing):
    chats = [
        "openai/gpt-6.2-sol",
        "anthropic/claude-sonnet-5.5",
        "google/gemini-4-neon",
        "perplexity/sonar-pro",
        "alibaba/qwen4-max",
        "minimax/minimax-m3",
        "anthropic/claude-opus-5-6",
        "google/gemini-2.5-flash-image",
        "google/gemini-3.1-flash-image",
        "openai/gpt-4o-audio-preview",
        "openai/gpt-4o-mini-search-preview",
        "openai/gpt-4o-search-preview",
        "openai/gpt-5-search-api",
        "scaledown/scaledown-summarize-1",
    ]
    others = [
        "alibaba/wan-v2.6-t2v",
        "baseten/bison-1",
        "bfl/flux-2-pro",
        "bytedance/seedance-2.5",
        "bytedance/seedream-5.0-pro",
        "cohere/embed-v5.0-pro",
        "cohere/rerank-v5-pro",
        "convaiinnovations/laya",
        "deepgram/nova-3",
        "elevenlabs/eleven-v4",
        "google/gemini-3.8-flash-tts",
        "google/gemini-decision-2",
        "google/veo-3.1-generate-001",
        "langchain/raven-1",
        "liquid/d1.2",
        "liquid/d1.3-ultra",
        "meta/llama-guard-4-12b",
        "minimax/minimax-h3",
        "minimax/minimax-h3-image",
        "minimax/minimax-h3-max",
        "minimax/minimax-max",
        "modaic/mo",
        "nace-ai/drex-max-v2.5",
        "openai/gpt-image-2",
        "openai/gpt-live-1",
        "openai/gpt-realtime-2",
        "openai/text-embedding-3-large",
        "openai/whisper-1",
        "scaledown/extract-1",
        "scaledown/scaledown-classify-1",
        "subquadratic/subq-snap-1.3",
        "typesafe-ai/jev",
        "typesafe-ai/jev-1.16.0",
        "voyage/voyage-4",
    ]

    rows = listing(
        providers={"vercel-ai-gateway": []},
        gateway=[
            *(_entry(model, mode="") for model in chats + others),
            # What the gateway does say goes before the name.
            _entry("acme/live-chat", mode="chat"),
        ],
    )

    assert set(rows) == {*chats, "acme/live-chat"}


def test_a_provider_that_names_the_model_keeps_it(listing):
    rows = listing(
        providers={"vercel": [], "xai": ["x-ai/grok-4.7"]},
        gateway=[_entry("x-ai/grok-4.7", "vercel"), _entry("openai/gpt-5.5", "vercel")],
    )

    assert rows["x-ai/grok-4.7"]["provider"] == "xai"
    assert rows["openai/gpt-5.5"]["provider"] == "vercel"


def test_a_vercel_key_with_its_own_list_is_not_widened(listing):
    rows = listing(
        providers={"vercel": ["openai/gpt-5.5"], "some-proxy": []},
        gateway=[_entry("openai/gpt-6.2-sol", "vercel")],
    )

    assert set(rows) == {"openai/gpt-5.5"}
    listing.client.get_org_models.assert_not_called()


@pytest.mark.parametrize(
    "answer",
    [
        GatewayClientError("down", status_code=503, error_code="gateway_unavailable"),
        ValueError("not JSON"),
        {"object": "error"},
    ],
    ids=["down", "not-json", "no-data"],
)
def test_an_unread_vercel_catalog_is_reported_and_keeps_the_rest(listing, answer):
    rows = listing(
        providers={"vercel": [], "openai": ["gpt-5.5"]},
        gateway=answer,
    )

    assert set(rows) == {"gpt-5.5"}
    error = listing.sources["byok"]["error"]
    assert set(error) == {"code", "message"}
    assert "down" not in error["message"]


def test_the_row_limit_cuts_the_vercel_catalog_before_connected_accounts(
    listing, monkeypatch
):
    monkeypatch.setattr(console_models, "MAX_ROWS", 3)
    rows = listing(
        providers={"vercel": [], "openai": ["own-model"]},
        accounts=[{"id": "account-model", "provider": "openai"}],
        gateway=[_entry(f"vendor/model-{n}", "vercel") for n in range(5)],
    )

    assert listing.order[:2] == ["own-model", "account-model"]
    assert len(rows) == 3


def test_a_connected_account_takes_over_the_row_credits_paid_for(listing):
    rows = listing(
        managed=["openai/gpt-6.2-sol"],
        accounts=[{"id": "openai/gpt-6.2-sol", "provider": "openai"}],
    )

    row = rows["openai/gpt-6.2-sol"]
    assert (row["billing_mode"], row["payers"]) == ("byos", ["byos", "managed"])
    assert row["provider"] == "openai"
    # A subscription has no price per token.
    assert row["priced"] is False
    assert row["input_per_mtok_usd"] is None
    assert row["output_per_mtok_usd"] is None


@pytest.mark.parametrize(
    ("catalog_id", "account_model", "provider"),
    [
        ("anthropic/claude-sonnet-4-6", "claude-sonnet-4-6", "anthropic"),
        ("openai/gpt-5.4", "gpt-5.4", "openai-codex"),
        ("x-ai/grok-4.7", "grok-4.7", "xai"),
    ],
)
def test_a_bare_account_model_and_its_catalog_row_are_one(
    listing, catalog_id, account_model, provider
):
    rows = listing(
        managed=[catalog_id],
        accounts=[{"id": account_model, "provider": provider}],
    )

    assert set(rows) == {catalog_id}
    assert rows[catalog_id]["billing_mode"] == "byos"
    assert rows[catalog_id]["provider"] == provider


def test_a_same_named_model_of_another_vendor_stays_apart(listing):
    rows = listing(
        managed=["mistralai/shared-name"],
        accounts=[{"id": "shared-name", "provider": "openai"}],
    )

    assert rows["mistralai/shared-name"]["billing_mode"] == "managed"
    assert rows["shared-name"]["billing_mode"] == "byos"


def test_an_own_key_stays_ahead_of_a_connected_account(listing):
    rows = listing(
        providers={"openai": ["gpt-5.4"], "openrouter": ["anthropic/claude-opus-5.5"]},
        accounts=[
            {"id": "gpt-5.4", "provider": "openai"},
            {"id": "claude-opus-5.5", "provider": "anthropic"},
        ],
    )

    assert rows["gpt-5.4"]["billing_mode"] == "byok"
    assert rows["gpt-5.4"]["payers"] == ["byok", "byos"]
    # The own key takes every call of the prefixed ID, so only the bare one
    # reaches the account.
    assert rows["anthropic/claude-opus-5.5"]["payers"] == ["byok"]
    assert rows["claude-opus-5.5"]["billing_mode"] == "byos"


@pytest.mark.parametrize(
    ("provider", "label"),
    [
        ("openai-codex", "openai-codex"),
        ("claude-code", "claude-code"),
        ("github-copilot", "github-copilot"),
        ("github-models", "github-models"),
        ("kimi", "kimi"),
        ("openrouter", "openrouter"),
        ("acme-internal-idp", "custom"),
    ],
)
def test_a_connected_account_is_shown_under_its_provider(listing, provider, label):
    rows = listing(accounts=[{"id": "some-model", "provider": provider}])

    assert rows["some-model"]["provider"] == label
    assert listing.sources["byos"]["providers"] == [label]
