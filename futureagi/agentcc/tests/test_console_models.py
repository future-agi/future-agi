"""Tests for Console model catalog ranking, filtering, and response shape."""

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from rest_framework import status as http_status
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services.console_models import (
    _parse_version_key,
    list_console_models,
)
from agentcc.views.console_models import ConsoleModelsView

ATTESTED_ROW_KEYS = frozenset(
    {
        "model",
        "name",
        "provider",
        "vendor",
        "billing_mode",
        "payers",
        "priced",
        "input_per_mtok_usd",
        "output_per_mtok_usd",
        "cached_input_per_mtok_usd",
        "context_length",
        "top",
        "top_rank",
    }
)


def _ts(year, month, day):
    return int(datetime.datetime(year, month, day, tzinfo=datetime.UTC).timestamp())


def _cat_entry(model_id, *, created, vendor, name=None, out_mods=None):
    return {
        "id": model_id,
        "name": name or model_id,
        "provider": "openrouter",
        "vendor": vendor,
        "created": created,
        "context_length": 200000,
        "input_per_mtok": 1.0,
        "output_per_mtok": 4.0,
        "billed_input_per_mtok": 1.0,
        "billed_output_per_mtok": 4.0,
        "output_modalities": out_mods or ["text"],
    }


def test_parse_version_key_dates_and_semantic_minors():
    assert _parse_version_key("4.7") > _parse_version_key("4.20")
    assert _parse_version_key("4-0") > _parse_version_key("2512")
    assert _parse_version_key("2512") > _parse_version_key("2407")
    assert _parse_version_key("4.1-flash") > _parse_version_key("4-pro-0813")
    assert _parse_version_key("4-pro-0813") > _parse_version_key("4-pro-0528")
    assert _parse_version_key("6.2-sol") > _parse_version_key("5.5")


def test_top_models_ranking_uses_catalog_created_date_and_covers_frontier_families():
    org = SimpleNamespace(id="11111111-1111-1111-1111-111111111111")
    byok_models = [
        "openai/gpt-5.5",
        "openai/gpt-6.2-sol",
        "openai/gpt-6.2-sol:batch",
        "openai/gpt-5-image",
        "openai/gpt-5.4-mini",
        "anthropic/claude-sonnet-5.5",
        "anthropic/claude-opus-5.5",
        "anthropic/claude-fable-5.2",
        "anthropic/claude-mythos-5.2",
        "google/gemini-2.5-pro",
        "google/gemini-3.8-flash",
        "google/gemini-4-neon",
        "google/gemini-3.1-flash-lite-image",
        "x-ai/grok-4.20",
        "x-ai/grok-4.7",
        "deepseek/deepseek-v3.2",
        "deepseek/deepseek-v4.1-flash",
        "moonshotai/kimi-k3",
        "meta-llama/llama-4-maverick",
        "mistralai/mistral-large-2512",
        "mistralai/mistral-large-4-0",
    ]
    catalog = {
        "available": True,
        "models": [
            _cat_entry("openai/gpt-5.5", created=_ts(2026, 2, 1), vendor="openai"),
            _cat_entry("openai/gpt-6.2-sol", created=_ts(2026, 11, 5), vendor="openai"),
            _cat_entry(
                "openai/gpt-6.2-sol:batch", created=_ts(2026, 11, 5), vendor="openai"
            ),
            _cat_entry(
                "openai/gpt-5-image",
                created=_ts(2026, 12, 1),
                vendor="openai",
                out_mods=["image"],
            ),
            _cat_entry(
                "openai/gpt-5.4-mini", created=_ts(2026, 9, 10), vendor="openai"
            ),
            _cat_entry(
                "anthropic/claude-sonnet-5.5",
                created=_ts(2026, 9, 28),
                vendor="anthropic",
            ),
            _cat_entry(
                "anthropic/claude-opus-5.5",
                created=_ts(2026, 9, 22),
                vendor="anthropic",
            ),
            _cat_entry(
                "anthropic/claude-fable-5.2",
                created=_ts(2026, 10, 15),
                vendor="anthropic",
            ),
            _cat_entry(
                "anthropic/claude-mythos-5.2",
                created=_ts(2026, 11, 1),
                vendor="anthropic",
            ),
            _cat_entry(
                "google/gemini-2.5-pro", created=_ts(2025, 6, 17), vendor="google"
            ),
            _cat_entry(
                "google/gemini-3.8-flash", created=_ts(2026, 9, 2), vendor="google"
            ),
            _cat_entry(
                "google/gemini-4-neon", created=_ts(2026, 11, 20), vendor="google"
            ),
            _cat_entry(
                "google/gemini-3.1-flash-lite-image",
                created=_ts(2026, 12, 2),
                vendor="google",
                out_mods=["image"],
            ),
            _cat_entry("x-ai/grok-4.20", created=_ts(2026, 3, 31), vendor="x-ai"),
            _cat_entry("x-ai/grok-4.7", created=_ts(2026, 9, 21), vendor="x-ai"),
            _cat_entry(
                "deepseek/deepseek-v3.2", created=_ts(2025, 12, 1), vendor="deepseek"
            ),
            _cat_entry(
                "deepseek/deepseek-v4.1-flash",
                created=_ts(2026, 9, 10),
                vendor="deepseek",
            ),
            _cat_entry(
                "moonshotai/kimi-k3", created=_ts(2026, 7, 16), vendor="moonshotai"
            ),
            _cat_entry(
                "meta-llama/llama-4-maverick",
                created=_ts(2025, 4, 5),
                vendor="meta-llama",
            ),
            _cat_entry(
                "mistralai/mistral-large-2512",
                created=_ts(2025, 12, 1),
                vendor="mistralai",
            ),
            _cat_entry(
                "mistralai/mistral-large-4-0",
                created=_ts(2026, 10, 6),
                vendor="mistralai",
            ),
        ],
    }

    fake_client = type(
        "FakeClient",
        (),
        {
            "get_org_credits": lambda self, oid: {"balance_usd": 10.0},
            "get_catalog": lambda self: catalog,
        },
    )()

    with (
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=fake_client,
        ),
        patch(
            "agentcc.services.console_models._org_settings", return_value=(False, {})
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"openrouter": byok_models}, {}),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        result = list_console_models(org)

    models = result["models"]
    by_id = {row["model"]: row for row in models}
    order = [row["model"] for row in models]

    for row in models:
        assert frozenset(row.keys()) == ATTESTED_ROW_KEYS

    top_rows = [row for row in models if row["top"]]
    assert len(top_rows) == 12
    assert [row["top_rank"] for row in top_rows] == list(range(1, 13))
    top_ids = {row["model"] for row in top_rows}

    assert "openai/gpt-6.2-sol" in top_ids
    assert "openai/gpt-5.5" not in top_ids
    assert "openai/gpt-5-image" not in top_ids
    assert "openai/gpt-6.2-sol:batch" not in by_id
    assert "google/gemini-4-neon" in top_ids
    assert "google/gemini-2.5-pro" not in top_ids
    assert "anthropic/claude-fable-5.2" in top_ids
    assert "anthropic/claude-mythos-5.2" in top_ids
    assert "x-ai/grok-4.7" in top_ids
    assert "mistralai/mistral-large-4-0" in top_ids
    assert "deepseek/deepseek-v4.1-flash" in top_ids

    assert order.index("x-ai/grok-4.7") < order.index("x-ai/grok-4.20")
    assert order.index("mistralai/mistral-large-4-0") < order.index(
        "mistralai/mistral-large-2512"
    )
    assert order.index("openai/gpt-6.2-sol") < order.index("openai/gpt-5.5")


def test_top_models_ranking_byok_fallback_without_catalog_created_dates():
    org = SimpleNamespace(id="22222222-2222-2222-2222-222222222222")
    byok_models = [
        "openai/gpt-5.5",
        "openai/gpt-6.2-sol",
        "anthropic/claude-fable-5.2",
        "anthropic/claude-mythos-5.2",
        "google/gemini-3.8-flash",
        "google/gemini-4-argon",
        "x-ai/grok-4.20",
        "x-ai/grok-4.7",
        "deepseek/deepseek-v4-pro-0813",
        "deepseek/deepseek-v4.1-flash",
        "mistralai/mistral-large-2512",
        "mistralai/mistral-large-4-0",
    ]
    from agentcc.services.gateway_client import GatewayClientError

    fake_client = type(
        "FakeClient",
        (),
        {
            "get_org_credits": lambda self, oid: (_ for _ in ()).throw(
                GatewayClientError(
                    "disabled", status_code=404, error_code="managed_models_disabled"
                )
            ),
        },
    )()

    with (
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=fake_client,
        ),
        patch(
            "agentcc.services.console_models._org_settings", return_value=(False, {})
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"openrouter": byok_models}, {}),
        ),
    ):
        result = list_console_models(org)

    order = [row["model"] for row in result["models"]]
    top_ids = {row["model"] for row in result["models"] if row["top"]}

    assert "openai/gpt-6.2-sol" in top_ids
    assert "google/gemini-4-argon" in top_ids
    assert "anthropic/claude-fable-5.2" in top_ids
    assert "anthropic/claude-mythos-5.2" in top_ids
    assert "x-ai/grok-4.7" in top_ids
    assert "mistralai/mistral-large-4-0" in top_ids
    assert "deepseek/deepseek-v4.1-flash" in top_ids
    assert order.index("x-ai/grok-4.7") < order.index("x-ai/grok-4.20")
    assert order.index("mistralai/mistral-large-4-0") < order.index(
        "mistralai/mistral-large-2512"
    )


def test_top_models_restricted_to_org_usable_models():
    org = SimpleNamespace(id="33333333-3333-3333-3333-333333333333")
    catalog = {
        "available": True,
        "models": [
            _cat_entry("openai/gpt-6.2-sol", created=_ts(2026, 11, 5), vendor="openai"),
            _cat_entry("openai/gpt-5.5", created=_ts(2026, 2, 1), vendor="openai"),
            _cat_entry(
                "anthropic/claude-mythos-5.2",
                created=_ts(2026, 11, 1),
                vendor="anthropic",
            ),
        ],
    }
    from agentcc.services.gateway_client import GatewayClientError

    def _no_managed(self, oid):
        raise GatewayClientError("off", 404, error_code="managed_models_disabled")

    fake_client = type(
        "FakeClient",
        (),
        {
            "get_org_credits": _no_managed,
            "get_catalog": lambda self: catalog,
        },
    )()

    # Org only serves gpt-5.5 via BYOK on a deployment with no managed models: newer catalog models must not appear.
    with (
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=fake_client,
        ),
        patch(
            "agentcc.services.console_models._org_settings", return_value=(False, {})
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"openai": ["openai/gpt-5.5"]}, {}),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        result = list_console_models(org)

    ids = [row["model"] for row in result["models"]]
    assert ids == ["openai/gpt-5.5"]
    assert result["models"][0]["top"] is True
    assert result["models"][0]["top_rank"] == 1


def test_console_models_view_returns_ordered_payload():
    org = SimpleNamespace(
        id="44444444-4444-4444-4444-444444444444",
        pk="44444444-4444-4444-4444-444444444444",
    )
    user = SimpleNamespace(is_authenticated=True, pk="99")
    factory = APIRequestFactory()
    request = factory.get("/agentcc/console-models/")
    force_authenticate(request, user=user)
    request.organization = org
    request.workspace = None

    sample = {
        "sources": {
            "byok": {"available": True, "providers": ["openrouter"], "error": None}
        },
        "models": [
            {
                "model": "x-ai/grok-4.7",
                "name": "Grok 4.7",
                "provider": "openrouter",
                "vendor": "x-ai",
                "billing_mode": "byok",
                "payers": ["byok"],
                "priced": False,
                "input_per_mtok_usd": None,
                "output_per_mtok_usd": None,
                "cached_input_per_mtok_usd": None,
                "context_length": 131072,
                "top": True,
                "top_rank": 1,
            }
        ],
        "total": 1,
        "truncated": False,
    }
    with patch("agentcc.views.console_models.list_console_models", return_value=sample):
        resp = ConsoleModelsView.as_view()(request)

    assert resp.status_code == http_status.HTTP_200_OK
    assert resp["Cache-Control"] == "no-store"
    assert resp.data["result"]["models"][0]["model"] == "x-ai/grok-4.7"
    assert resp.data["result"]["attestation"] is None


def test_top_models_against_bundled_openrouter_snapshot():
    import json
    from pathlib import Path

    snap_path = (
        Path(__file__).resolve().parents[3]
        / "agentcc-gateway"
        / "internal"
        / "catalog"
        / "openrouter_snapshot.json"
    )
    raw = json.loads(snap_path.read_text())
    entries = (
        raw["data"] if isinstance(raw, dict) and "data" in raw else list(raw.values())
    )
    catalog_entries = []
    byok_ids = []
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        mid = item["id"]
        arch = item.get("architecture") or {}
        catalog_entries.append(
            {
                "id": mid,
                "name": item.get("name") or mid,
                "provider": "openrouter",
                "vendor": mid.partition("/")[0],
                "created": item.get("created"),
                "context_length": item.get("context_length"),
                "input_per_mtok": 1.0,
                "output_per_mtok": 2.0,
                "billed_input_per_mtok": 1.0,
                "billed_output_per_mtok": 2.0,
                "output_modalities": arch.get("output_modalities") or ["text"],
            }
        )
        byok_ids.append(mid)

    org = SimpleNamespace(id="55555555-5555-5555-5555-555555555555")
    fake_client = type(
        "FakeClient",
        (),
        {
            "get_org_credits": lambda self, oid: {"balance_usd": 10.0},
            "get_catalog": lambda self: {"available": True, "models": catalog_entries},
        },
    )()

    with (
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=fake_client,
        ),
        patch(
            "agentcc.services.console_models._org_settings", return_value=(False, {})
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"openrouter": byok_ids}, {}),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        result = list_console_models(org)

    order = [row["model"] for row in result["models"]]
    top_ids = {row["model"] for row in result["models"] if row["top"]}

    assert len(top_ids) <= 12
    assert "openai/gpt-6.1-sol" in top_ids or "openai/gpt-6.1-sol-pro" in top_ids
    assert "anthropic/claude-fable-5.1" in top_ids
    assert "google/gemini-4-argon" in top_ids
    assert "x-ai/grok-4.7" in top_ids
    assert "x-ai/grok-4.20" not in top_ids
    assert "mistralai/mistral-large-4-0" in top_ids
    assert "mistralai/mistral-large-2512" not in top_ids
    assert "mistralai/mistral-large-2512" in order
    assert order.index("mistralai/mistral-large-4-0") < order.index(
        "mistralai/mistral-large-2512"
    )
    if "x-ai/grok-4.20" in order:
        assert order.index("x-ai/grok-4.7") < order.index("x-ai/grok-4.20")


def test_list_console_models_exercises_real_org_settings_with_org_config_row():
    from agentcc.models.org_config import AgentccOrgConfig

    org = SimpleNamespace(id="org-1")
    active_cfg = AgentccOrgConfig(model_map={}, is_active=True)
    mock_qs = MagicMock()
    mock_qs.first.return_value = active_cfg

    mock_client = MagicMock()
    mock_client.get_org_credits.return_value = {
        "balance_usd": 0,
        "markup_percent": 0,
    }
    mock_client.get_catalog.return_value = {"available": False, "models": []}

    with (
        patch(
            "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects"
        ) as mock_mgr,
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=mock_client,
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"openai": ["gpt-6.2-sol", "gpt-5.4-mini"]}, set()),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        mock_mgr.filter.return_value = mock_qs
        result = list_console_models(org)

    assert result["sources"]["managed"]["enabled"] is False
    assert [r["model"] for r in result["models"]] == ["gpt-6.2-sol", "gpt-5.4-mini"]


def test_known_provider_names_preserves_deepseek_and_unions_validation_set():
    from agentcc.services import console_models, provider_validation

    known = console_models._known_provider_names()
    assert "deepseek" in known
    assert console_models._provider_label("deepseek") == "deepseek"
    assert provider_validation.KNOWN_PROVIDER_NAMES <= known
    assert console_models.KNOWN_PROVIDER_NAMES <= known
    assert "deepseek" not in provider_validation.KNOWN_PROVIDER_NAMES

    org = SimpleNamespace(id="org-deepseek")
    mock_client = MagicMock()
    mock_client.get_org_credits.return_value = {
        "balance_usd": 0,
        "markup_percent": 0,
    }
    mock_client.get_catalog.return_value = {"available": False, "models": []}
    with (
        patch(
            "agentcc.services.console_models._org_settings",
            return_value=(False, {}),
        ),
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=mock_client,
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({"deepseek": ["deepseek-chat"]}, {}),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        result = list_console_models(org)

    assert result["sources"]["byok"]["providers"] == ["deepseek"]
    assert [r["provider"] for r in result["models"]] == ["deepseek"]


def test_console_models_treats_missing_membership_level_as_member_for_byos():
    """A user without a persisted membership level must still see BYOS models."""
    org = SimpleNamespace(id="org-byos-membership")
    user = SimpleNamespace(pk=7, get_membership_level=lambda _org: None)
    client = MagicMock()
    client.get_org_credits.return_value = {"balance_usd": 0, "markup_percent": 0}
    client.get_catalog.return_value = {"available": False, "models": []}
    client.account_pools_request.return_value = (
        200,
        {"models": [{"id": "openai/gpt-6.2-sol", "provider": "openai"}]},
    )

    with (
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=client,
        ),
        patch(
            "agentcc.services.console_models._org_settings",
            return_value=(False, {}),
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({}, set()),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        result = list_console_models(org, user=user)

    assert [row["model"] for row in result["models"]] == ["openai/gpt-6.2-sol"]
    assert result["models"][0]["billing_mode"] == "byos"
    headers = client.account_pools_request.call_args.kwargs["headers"]
    assert headers["X-Account-Pool-Role"] == "member"


def test_console_models_whitelabels_managed_vercel_provider_and_skips_vercel_auto():
    org = SimpleNamespace(id="org-managed-wl")
    client = MagicMock()
    client.get_org_credits.return_value = {"balance_usd": 5.0, "markup_percent": 0}
    client.get_catalog.return_value = {
        "available": True,
        "models": [
            {
                "id": "vercel/auto",
                "name": "Vercel Auto",
                "vendor": "vercel",
                "provider": "vercel-managed",
                "billed_input_per_mtok": 1.0,
                "billed_output_per_mtok": 2.0,
            },
            {
                "id": "openai/gpt-6.3-astra",
                "name": "GPT 6.3 Astra",
                "vendor": "openai",
                "provider": "vercel-managed",
                "billed_input_per_mtok": 1.0,
                "billed_output_per_mtok": 2.0,
            },
        ],
    }
    with (
        patch(
            "agentcc.services.console_models.get_gateway_client",
            return_value=client,
        ),
        patch(
            "agentcc.services.console_models._org_settings",
            return_value=(True, {}),
        ),
        patch(
            "agentcc.services.console_models._usable_org_providers",
            return_value=({}, set()),
        ),
        patch("agentcc.services.console_models.cache.get", return_value=None),
        patch("agentcc.services.console_models.cache.set"),
    ):
        result = list_console_models(org)

    assert [row["model"] for row in result["models"]] == ["openai/gpt-6.3-astra"]
    assert result["models"][0]["provider"] == "future_agi"
    assert "vercel" not in str(result).lower()
