"""Server-side authoritative model discovery and retired-id pruning.

Provider HTTP is mocked throughout; no test reaches a real provider.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentcc.services.config_push import _normalize_provider_extra_config
from agentcc.views.provider_credential import (
    AgentccProviderCredentialViewSet,
    _keep_server_discovery,
    models_complete,
)
from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager
from model_hub.models.api_key import ApiKey
from model_hub.services import gateway_provider_keys
from model_hub.utils import provider_key_probe
from model_hub.views.run_prompt import ApiKeyViewSet

pytestmark = pytest.mark.unit


class _FakeManager:
    """Stands in for ``Model._base_manager``: records the single-column update."""

    def __init__(self):
        self.updates: list[tuple[dict, dict]] = []
        self._filter: dict = {}

    def filter(self, **kwargs):
        self._filter = kwargs
        return self

    def update(self, **kwargs):
        self.updates.append((self._filter, kwargs))
        return 1


class _FakeCredential:
    """An AI Gateway ProviderCredential row as the discovery code reads it."""

    _base_manager = _FakeManager()

    def __init__(self, provider_name, models_list=None, extra_config=None):
        self.pk = self.id = uuid.uuid4()
        self.provider_name = provider_name
        self.models_list = models_list or []
        self.extra_config = extra_config or {}


def _response(status_code, body):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = body
    return response


def _snapshot(creds=(), natives=()):
    with (
        patch.object(
            gateway_provider_keys,
            "_active_gateway_credentials",
            return_value=list(creds),
        ),
        patch.object(
            gateway_provider_keys,
            "_active_model_hub_native_keys",
            return_value=list(natives),
        ),
    ):
        return gateway_provider_keys.get_discovered_models_snapshot("org-1")


@pytest.fixture
def listing_enabled(monkeypatch):
    # Save-time provider calls are off in tests; these tests mock them.
    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "true")


@pytest.fixture
def api_key_updates():
    manager = _FakeManager()
    with patch.object(ApiKey._meta, "base_manager", manager):
        yield manager


def _native_key(provider="openai", key="sk-test-native-key"):
    # A saved row, as loaded from the database: the key is stored encrypted.
    return ApiKey(id=uuid.uuid4(), provider=provider, key=ApiKey().encrypt_key(key))


# --- gateway credentials -----------------------------------------------------


def test_successful_discovery_sets_flag_and_adds_new_id():
    cred = _FakeCredential("openai", models_list=["gpt-6-sol"])
    _FakeCredential._base_manager.updates.clear()

    stored = gateway_provider_keys.record_discovery_result(
        cred, ["gpt-6", "gpt-6-sol", "  ", 7, "gpt-6"]
    )

    assert stored is True
    assert cred.extra_config["discovered_models"] == ["gpt-6", "gpt-6-sol"]
    assert cred.extra_config["models_catalog_authoritative"] is True
    assert _FakeCredential._base_manager.updates[-1][1] == {
        "extra_config": cred.extra_config
    }
    # The routing selection pushed to the gateway is left as it was.
    assert cred.models_list == ["gpt-6-sol"]

    entries, authoritative = _snapshot(creds=[cred])
    assert "gpt-6" in {e["model_name"] for e in entries}
    assert "openai" in authoritative


def test_empty_or_failed_discovery_sets_nothing_and_keeps_stored_list():
    cred = _FakeCredential(
        "openai",
        extra_config={
            "discovered_models": ["gpt-6"],
            "models_catalog_authoritative": True,
        },
    )
    _FakeCredential._base_manager.updates.clear()

    assert gateway_provider_keys.record_discovery_result(cred, []) is False
    assert gateway_provider_keys.record_discovery_result(cred, None) is False
    assert _FakeCredential._base_manager.updates == []
    assert cred.extra_config["discovered_models"] == ["gpt-6"]


def test_saved_selection_alone_is_not_authoritative():
    cred = _FakeCredential("openai", models_list=["gpt-6-sol"])
    entries, authoritative = _snapshot(creds=[cred])
    assert "gpt-6-sol" in {e["model_name"] for e in entries}
    assert authoritative == set()


def test_client_cannot_write_discovery_keys_and_a_move_drops_them():
    instance = SimpleNamespace(
        extra_config={
            "weight": 2,
            "discovered_models": ["gpt-6"],
            "models_catalog_authoritative": True,
        }
    )
    sent = {
        "extra_config": {
            "weight": 3,
            "discovered_models": ["forged"],
            "models_catalog_authoritative": True,
        }
    }

    kept = _keep_server_discovery(instance, sent, moves=False)
    assert kept["extra_config"] == {
        "weight": 3,
        "discovered_models": ["gpt-6"],
        "models_catalog_authoritative": True,
    }

    moved = _keep_server_discovery(instance, {"base_url": "https://x"}, moves=True)
    assert moved["extra_config"] == {"weight": 2}

    untouched = {"display_name": "n"}
    assert _keep_server_discovery(instance, untouched, moves=False) is untouched


def test_config_push_leaves_discovery_keys_out_without_warning():
    with patch("agentcc.services.config_push.logger") as log:
        normalized = _normalize_provider_extra_config(
            "openai",
            {"discovered_models": ["gpt-6"], "models_catalog_authoritative": True},
        )
    assert normalized == {}
    log.warning.assert_not_called()


def _pages(*bodies):
    return [_response(200, body) for body in bodies]


@pytest.mark.parametrize(
    "provider, api_format, bodies, expected_query",
    [
        (
            "anthropic",
            "anthropic",
            (
                {"data": [{"id": "claude-b"}], "has_more": True, "last_id": "claude-b"},
                {"data": [{"id": "claude-a"}], "has_more": False},
            ),
            {"after_id": "claude-b"},
        ),
        (
            "google",
            "google",
            (
                {"models": [{"name": "models/gemini-b"}], "nextPageToken": "t2"},
                {"models": [{"name": "models/gemini-a"}]},
            ),
            {"pageToken": "t2"},
        ),
        (
            "openai",
            "openai",
            (
                {"data": [{"id": "gpt-b"}], "has_more": True, "last_id": "gpt-b"},
                {"data": [{"id": "gpt-a"}]},
            ),
            {"after": "gpt-b"},
        ),
    ],
)
def test_gateway_listing_reads_every_page(provider, api_format, bodies, expected_query):
    """Ids past the first page are part of the catalog, not hidden."""
    with patch("agentcc.views.provider_credential.http_requests.get") as get:
        get.side_effect = _pages(*bodies)
        models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            provider, "", "k-123", api_format
        )
    assert len(models) == 2 and models == sorted(models)
    assert models_complete(models) is True
    assert "params" not in get.call_args_list[0].kwargs
    assert get.call_args_list[1].kwargs["params"] == expected_query


@pytest.mark.parametrize(
    "body",
    [
        # More pages than are read.
        {"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"},
        # More pages, with no cursor to ask for them.
        {"data": [{"id": "claude-a"}], "has_more": True},
    ],
)
def test_gateway_listing_with_unread_pages_is_partial(body):
    with patch(
        "agentcc.views.provider_credential.http_requests.get",
        return_value=_response(200, body),
    ):
        models = AgentccProviderCredentialViewSet()._fetch_models_from_provider(
            "anthropic", "", "k-123", "anthropic"
        )
    assert "claude-a" in models
    assert models_complete(models) is False


def test_native_listing_reads_every_page(listing_enabled):
    bodies = _pages(
        {"data": [{"id": "claude-b"}], "has_more": True, "last_id": "claude-b"},
        {"data": [{"id": "claude-a"}, {"id": "claude-b"}], "has_more": False},
    )
    with patch.object(provider_key_probe.requests, "get", side_effect=bodies) as get:
        ids = provider_key_probe.list_provider_models("anthropic", "k-123")
    assert ids == ["claude-b", "claude-a"]
    assert get.call_args_list[1].kwargs["params"] == {
        "limit": "1000",
        "after_id": "claude-b",
    }


def test_listing_past_the_id_cap_is_never_stored(listing_enabled, api_key_updates):
    too_many = [f"gpt-{n}" for n in range(2001)]
    cred = _FakeCredential("openai")
    _FakeCredential._base_manager.updates.clear()
    assert gateway_provider_keys.record_discovery_result(cred, too_many) is False
    assert _FakeCredential._base_manager.updates == []
    assert gateway_provider_keys.record_discovery_result(cred, too_many[:2000])

    api_key = _native_key()
    body = {"data": [{"id": model_id} for model_id in too_many]}
    with patch.object(
        provider_key_probe.requests, "get", return_value=_response(200, body)
    ):
        assert gateway_provider_keys.refresh_native_key_discovery(api_key) is False
    assert api_key_updates.updates == []


def test_partial_native_listing_stores_nothing(listing_enabled, api_key_updates):
    api_key = _native_key(provider="anthropic")
    endless = _response(
        200, {"data": [{"id": "claude-a"}], "has_more": True, "last_id": "claude-a"}
    )
    with patch.object(provider_key_probe.requests, "get", return_value=endless):
        assert gateway_provider_keys.refresh_native_key_discovery(api_key) is False
    assert api_key_updates.updates == []
    assert api_key.discovered_models == ([], False)


# --- Model Hub native keys ---------------------------------------------------


def test_native_key_save_writes_models_list(listing_enabled, api_key_updates):
    api_key = _native_key()
    listing = _response(
        200, {"data": [{"id": "gpt-6"}, {"id": "gpt-6-sol"}, {"id": "gpt-6"}]}
    )
    with patch.object(provider_key_probe.requests, "get", return_value=listing) as get:
        assert ApiKeyViewSet._refresh_model_discovery(api_key, ([], False)) is True

    assert get.call_args.args[0] == "https://api.openai.com/v1/models"
    assert get.call_args.kwargs["allow_redirects"] is False
    assert api_key.discovered_models == (["gpt-6", "gpt-6-sol"], True)
    stored = api_key_updates.updates[-1][1]["config_json"]
    # Stored encrypted like every config_json value, and read back decrypted.
    assert "gpt-6" not in str(stored)
    assert ApiKey().decrypt_json(stored) == {
        "provider_listing": ["gpt-6", "gpt-6-sol"],
        "provider_listing_authoritative": True,
    }
    # The discovery keys are not credentials: the key stays the credential.
    assert api_key.actual_json == {}
    assert api_key.actual_key == "sk-test-native-key"
    assert "gpt" not in (api_key.masked_actual_key or "")


def _v168_extract_models_list(raw_cfg):
    """How v1.68.0 reads a saved key's listing (its gateway_provider_keys.py,
    ``_extract_models_list_from_api_key``): from config_json as stored."""
    models_list = raw_cfg.get("models_list") or raw_cfg.get("discovered_models")
    if not isinstance(models_list, list):
        return [], False
    return models_list, bool(raw_cfg.get("models_catalog_authoritative", False))


def test_v168_finds_no_listing_on_a_key_saved_by_this_version(
    api_key_updates, settings
):
    """Both versions share the row during a rollout and after a rollback. v1.68.0
    would take the encrypted ids for the provider's catalog and refuse every
    real model of that provider."""
    settings.FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET = False
    api_key = _native_key()
    # As a pre-release build stored it: the older names go with the next listing.
    api_key._actual_json = {"models_list": ["o3"], "models_catalog_authoritative": True}

    api_key.record_discovered_models(["gpt-4o-mini", "gpt-5", "o3", "tts-1"])

    stored = api_key_updates.updates[-1][1]["config_json"]
    assert _v168_extract_models_list(stored) == ([], False)
    assert api_key.discovered_models == (["gpt-4o-mini", "gpt-5", "o3", "tts-1"], True)


@pytest.mark.parametrize(
    "provider, body, expected",
    [
        ("anthropic", {"data": [{"id": "claude-opus-5-5"}]}, ["claude-opus-5-5"]),
        (
            "gemini",
            {"models": [{"name": "models/gemini-4-carbon"}]},
            ["gemini-4-carbon"],
        ),
    ],
)
def test_native_listing_parses_each_provider(listing_enabled, provider, body, expected):
    with patch.object(
        provider_key_probe.requests, "get", return_value=_response(200, body)
    ):
        assert provider_key_probe.list_provider_models(provider, "k-123") == expected


def test_native_discovered_flagships_reach_the_picker(listing_enabled, api_key_updates):
    """AC1: ids a native key's listing returns are offered."""
    rows = []
    for provider, body in (
        ("openai", {"data": [{"id": "gpt-6"}]}),
        ("anthropic", {"data": [{"id": "claude-opus-5-5"}]}),
        ("gemini", {"models": [{"name": "models/gemini-4"}]}),
    ):
        row = _native_key(provider=provider, key=f"k-{provider}")
        with patch.object(
            provider_key_probe.requests, "get", return_value=_response(200, body)
        ):
            assert gateway_provider_keys.refresh_native_key_discovery(row) is True
        rows.append(row)

    entries, authoritative = _snapshot(natives=rows)
    names = {e["model_name"] for e in entries}
    assert {"gpt-6", "claude-opus-5-5", "gemini/gemini-4"} <= names
    assert {"openai", "anthropic", "gemini"} <= authoritative


@pytest.mark.parametrize(
    "failure",
    [
        _response(500, {}),
        _response(401, {}),
        provider_key_probe.requests.exceptions.ConnectionError("down"),
    ],
)
def test_failed_native_discovery_sets_nothing(
    listing_enabled, api_key_updates, failure
):
    api_key = _native_key()
    kwargs = (
        {"side_effect": failure}
        if isinstance(failure, Exception)
        else {"return_value": failure}
    )
    with patch.object(provider_key_probe.requests, "get", **kwargs):
        assert gateway_provider_keys.refresh_native_key_discovery(api_key) is False
    assert api_key_updates.updates == []
    assert api_key.discovered_models == ([], False)


def test_failed_listing_on_resave_keeps_the_stored_list(
    listing_enabled, api_key_updates
):
    api_key = _native_key()  # a re-save: config_json was just rewritten
    with patch.object(
        provider_key_probe.requests, "get", return_value=_response(503, {})
    ):
        assert (
            ApiKeyViewSet._refresh_model_discovery(api_key, (["gpt-6"], True)) is False
        )
    assert api_key.discovered_models == (["gpt-6"], True)


def test_listing_is_off_when_save_time_provider_calls_are(monkeypatch):
    monkeypatch.setenv("VALIDATE_PROVIDER_KEYS_ON_SAVE", "false")
    with patch.object(provider_key_probe.requests, "get") as get:
        assert provider_key_probe.list_provider_models("openai", "sk-x") == []
    get.assert_not_called()


# --- picker list -------------------------------------------------------------


def _manager_with(discovered, authoritative):
    manager = LiteLLMModelManager(model_name="")
    with patch(
        "model_hub.services.gateway_provider_keys.get_discovered_models_snapshot",
        return_value=(discovered, authoritative),
    ):
        manager._merge_discovered_models("org-1")
    return manager


def _bundled(provider):
    return [
        m["model_name"]
        for m in LiteLLMModelManager(model_name="").models
        if m.get("providers") == provider
    ]


def test_authoritative_discovery_drops_stale_bundled_ids_for_that_provider_only():
    bundled_openai = _bundled("openai")
    bundled_anthropic = _bundled("anthropic")
    assert len(bundled_openai) > 1 and bundled_anthropic
    kept, stale = bundled_openai[0], bundled_openai[1]

    manager = _manager_with(
        [
            {"model_name": kept, "providers": "openai", "mode": "chat"},
            {"model_name": "gpt-6", "providers": "openai", "mode": "chat"},
        ],
        {"openai"},
    )
    names = [m["model_name"] for m in manager.models]

    assert kept in names and "gpt-6" in names
    assert stale not in names
    # Other providers' bundled rows stay.
    assert set(bundled_anthropic) <= set(names)
    # AC2: a saved reference to the dropped id still resolves.
    assert manager.resolve_model_alias(stale) == ("openai", stale)
    assert manager.find_hidden_model(stale)["model_name"] == stale


def test_a_gateway_listing_hides_nothing_while_the_org_has_its_own_key():
    """Calls use the organization's own key first, so the listing of a gateway
    provider at another address (a proxy) must not replace that key's models."""
    bundled_openai = _bundled("openai")
    kept, not_listed = bundled_openai[0], bundled_openai[1]
    proxy = _FakeCredential(
        "openai",
        models_list=[kept, "gpt-saved-on-gateway"],
        extra_config={
            "discovered_models": [kept, "gpt-only-on-proxy"],
            "models_catalog_authoritative": True,
        },
    )

    # The gateway provider alone: its listing is the catalog.
    discovered, authoritative = _snapshot(creds=[proxy])
    alone = {m["model_name"] for m in _manager_with(discovered, authoritative).models}
    assert authoritative == {"openai"}
    assert "gpt-only-on-proxy" in alone and not_listed not in alone

    # With a key of the organization's own that has no stored listing.
    discovered, authoritative = _snapshot(creds=[proxy], natives=[_native_key()])
    names = {m["model_name"] for m in _manager_with(discovered, authoritative).models}
    assert authoritative == set()
    assert set(bundled_openai) <= names
    assert "gpt-only-on-proxy" not in names
    # What was saved on the gateway provider is still offered.
    assert "gpt-saved-on-gateway" in names

    # A key of another provider changes nothing here.
    _, authoritative = _snapshot(
        creds=[proxy], natives=[_native_key(provider="anthropic")]
    )
    assert authoritative == {"openai"}


@pytest.mark.parametrize("authoritative", [{"openai"}, set()])
def test_a_listed_bare_id_is_the_bundled_prefixed_model(authoritative):
    """OpenAI lists "tts-1"; the bundled row with its voices is "openai/tts-1"."""
    manager = _manager_with(
        [{"model_name": "tts-1", "providers": "openai", "mode": "tts"}], authoritative
    )
    rows = [m for m in manager.models if m["model_name"].endswith("tts-1")]
    [row] = [m for m in rows if m["providers"] == "openai"]

    assert row["model_name"] == "openai/tts-1"
    assert len(row["supported_voices"]) == 6
    assert manager.find_hidden_model("openai/tts-1") is None
    # A saved reference to the bare id still resolves.
    assert manager.resolve_model_alias("tts-1") == ("openai", "tts-1")
    assert len(manager.find_hidden_model("tts-1")["supported_voices"]) == 6


@pytest.mark.parametrize("authoritative", [{"openai"}, set()])
@pytest.mark.parametrize(
    "listed",
    [
        "tts-1-1106",
        "tts-1-hd-1106",
        "gpt-4o-mini-tts-2025-03-20",
        "gpt-4o-mini-tts-2025-12-15",
    ],
)
def test_a_dated_speech_id_has_the_voices_of_its_base_model(listed, authoritative):
    manager = _manager_with(
        [{"model_name": listed, "providers": "openai", "mode": "tts"}], authoritative
    )
    [row] = [m for m in manager.models if m["model_name"] == listed]

    assert len(row["supported_voices"]) == 6
    assert "mp3" in row["supported_formats"]


def test_a_speech_id_without_a_bundled_base_model_gets_no_voices():
    manager = _manager_with(
        [{"model_name": "new-tts-2025-03-20", "providers": "openai", "mode": "tts"}],
        {"openai"},
    )
    [row] = [m for m in manager.models if m["model_name"] == "new-tts-2025-03-20"]

    assert "supported_voices" not in row


def test_retired_ids_are_hidden_but_saved_references_resolve():
    manager = LiteLLMModelManager(model_name="")
    names = {m["model_name"] for m in manager.models}
    assert "openrouter/openai/o3" not in names
    assert manager.resolve_model_alias("openrouter/openai/o3") == (
        "openrouter",
        "openrouter/openai/o3",
    )


# --- review follow-ups ---------------------------------------------------------


def test_client_config_json_cannot_carry_discovery_keys():
    view = ApiKeyViewSet()
    payload = view._normalize_provider_key_payload(
        {
            "provider": "azure",
            "config_json": {
                "api_base": "https://example.openai.azure.com",
                "api_key": "k",
                "api_version": "2024-02-01",
                "models_list": ["forged"],
                "models_catalog_authoritative": True,
                "provider_listing": ["forged"],
                "provider_listing_authoritative": True,
            },
        }
    )
    assert set(payload["config_json"]) == {"api_base", "api_key", "api_version"}


def test_failed_listing_restores_the_previous_flag_as_it_was(
    listing_enabled, api_key_updates
):
    api_key = _native_key(provider="bedrock")  # listing does not apply
    assert ApiKeyViewSet._refresh_model_discovery(api_key, (["m-1"], False)) is False
    assert api_key.discovered_models == (["m-1"], False)


def test_denied_ids_do_not_resolve_through_the_hidden_list():
    manager = _manager_with(
        [{"model_name": "gpt-6", "providers": "openai", "mode": "chat"}], {"openai"}
    )
    manager._remove_failed_models()
    assert manager.find_hidden_model("text-embedding-3-large") is None
