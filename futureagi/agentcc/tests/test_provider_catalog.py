"""The provider catalog against every place that names providers.

These tests read the other places' own source and never write. A failure means
that a provider was added, renamed or moved in one place only: change
``agentcc/services/provider_catalog.py`` in the same pull request.
"""

import re
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from agentcc.services.provider_catalog import (
    PROVIDER_CATALOG,
    PROVIDER_SURFACES,
    RETIRED_PROVIDER_IDS,
    get_provider_catalog,
    providers_for_surface,
    resolve_provider_alias,
)

ROOT = Path(__file__).resolve().parents[3]
PAGE_PRESETS = ROOT / "frontend/src/sections/gateway/providers/byok-presets.js"
PAGE_CONSTANTS = ROOT / "frontend/src/sections/gateway/providers/utils.js"
GO = ROOT / "agentcc-gateway/internal"

# Has a Settings entry here before LiteLlmModelProvider has the value: Grok models
# are in the model catalog already. Once the enum has it, this changes nothing.
SETTINGS_IDS_AHEAD_OF_THE_ENUM = {"xai"}

# Usable with a saved key though the bundled model list has no model of theirs:
# Perplexity's models come from the key's own list, Hugging Face's key opens
# embedding models by name, and TypeSafe's Jev models are not LiteLLM's.
NO_BUNDLED_MODELS = {
    "evals": {"perplexity", "typesafe"},
    "prompts": {"perplexity"},
    "voice": set(),
    "embeddings": {"huggingface"},
}
# Future AGI's own models take no customer key.
OWN_MODEL_PROVIDERS = {"futureagi", "turing"}
MODES = {
    "evals": {"chat", "completion"},
    "prompts": {"chat", "completion"},
    "voice": {"tts", "stt", "speech-to-text", "audio_transcription"},
    "embeddings": {"embedding"},
}


def _section(source, start, end):
    """The text between two markers, each of which must be there."""
    _, found, rest = source.partition(start)
    assert found, f"{start!r} is gone: this test must learn the new layout"
    body, found, _ = rest.partition(end)
    assert found, f"no {end!r} after {start!r}: this test must learn the new layout"
    return body


def _fields(body, indent, constants):
    """The string fields of a JavaScript object, without those nested in it."""
    fields = {}
    pattern = rf'^ {{{indent}}}(\w+): (?:"([^"]*)"|([A-Z_]+)),?$'
    for name, text, constant in re.findall(pattern, body, re.MULTILINE):
        fields[name] = constants[constant] if constant else text
    return fields


def _objects(body, constants):
    return {
        name: _fields(fields, 4, constants)
        for name, fields in re.findall(
            r'^  "?([\w-]+)"?: \{\n(.*?)^  \},', body, re.MULTILINE | re.DOTALL
        )
    }


def _page_presets():
    """What the Add provider dialog offers: its ID -> label, address and format."""
    constants = dict(
        re.findall(
            r'^export const ([A-Z_]+) = "([^"]*)";',
            PAGE_CONSTANTS.read_text(),
            re.MULTILINE,
        )
    )
    source = PAGE_PRESETS.read_text()
    presets = _objects(
        _section(source, "const NATIVE_PRESETS = {\n", "\n};"), constants
    )
    presets |= _objects(
        _section(source, "export const PROVIDER_PRESETS = Object.freeze({\n", "\n});"),
        constants,
    )
    presets["custom"] = _fields(
        _section(source, "const CUSTOM_PRESET = {\n", "\n};"), 2, constants
    )
    hosts = _section(source, "export const REGISTRY_HOSTS = Object.freeze([\n", "\n]);")
    blocks = re.findall(r"^  \{\n(.*?)^  \},", hosts + "\n", re.MULTILINE | re.DOTALL)
    assert len(blocks) == hosts.count("displayName:")
    hidden = {}
    for block in blocks:
        host = _fields(block, 4, constants)
        host["label"] = host.pop("displayName")
        offered = not re.search(r"^    endpoints: \[\],$", block, re.MULTILINE)
        (presets if offered else hidden)[host.pop("id")] = host
    return presets, hidden


def _page_group_ids():
    source = PAGE_PRESETS.read_text()
    groups = _section(
        source, "export const PROVIDER_GROUPS = Object.freeze([\n", "\n]);"
    )
    return [
        name
        for ids in re.findall(r"ids: \[(.*?)\]", groups, re.DOTALL)
        for name in re.findall(r'"([^"]+)"', ids)
    ]


def _go_presets():
    source = (GO / "config/provider_presets.go").read_text()
    body = _section(source, "var KnownProviders = map[string]ProviderPreset{\n", "\n}")
    presets = {
        name: dict(re.findall(r'(\w+):\s*"([^"]*)"', fields))
        for name, fields in re.findall(
            r'^\s*"([^"]+)":\s*\{([^}]*)\},$', body + "\n", re.MULTILINE
        )
    }
    assert len(presets) == body.count("APIFormat:")
    return presets


def _go_default_endpoints():
    source = (GO / "providers/override.go").read_text()
    body = _section(source, "func defaultProviderEndpoint(", "\n}")
    endpoints = {}
    cases = re.findall(r'case ([^\n]+):\n\s*return "([^"]+)", "([^"]+)", true', body)
    assert len(cases) == body.count("\tcase ")
    for names, url, api_format in cases:
        for name in re.findall(r'"([^"]+)"', names):
            endpoints[name] = (url, api_format)
    return endpoints


def _catalog(name):
    provider_id = resolve_provider_alias(name)
    assert provider_id, f"{name!r} is not in PROVIDER_CATALOG"
    return PROVIDER_CATALOG[provider_id]


def _root(provider):
    """base_url with its version segment, as the gateway's defaults write it."""
    return provider.base_url + (provider.path_prefix or "")


# The adapter of Google's API answers to both names.
def _wire(api_format):
    return "gemini" if api_format == "google" else api_format


# ---- Settings > AI Providers


def test_every_settings_provider_is_in_the_catalog():
    from model_hub.models.choices import LiteLlmModelProvider

    enum_ids = {member.value for member in LiteLlmModelProvider}
    active = enum_ids - RETIRED_PROVIDER_IDS
    for name in active:
        assert name in _catalog(name).settings_ids, name

    mapped = [name for p in get_provider_catalog() for name in p.settings_ids]
    assert len(mapped) == len(set(mapped))
    assert set(mapped) - active <= SETTINGS_IDS_AHEAD_OF_THE_ENUM
    assert len(active | SETTINGS_IDS_AHEAD_OF_THE_ENUM) == len(mapped)


def test_the_settings_surface_is_the_providers_with_a_card():
    assert set(providers_for_surface("settings")) == {
        p for p in get_provider_catalog() if p.settings_ids
    }


def test_retired_providers_are_the_ones_the_pages_hide():
    source = (
        ROOT / "frontend/src/components/custom-model-dropdown/KeysHelper.js"
    ).read_text()
    hidden = _section(source, "export const HIDDEN_PROVIDERS = new Set([", "]);")
    assert set(re.findall(r'"([^"]+)"', hidden)) == RETIRED_PROVIDER_IDS
    assert all(resolve_provider_alias(name) is None for name in RETIRED_PROVIDER_IDS)


def test_settings_providers_with_a_form_of_their_own_are_not_plain_keys():
    from model_hub.views.run_prompt import PROVIDERS_WITH_JSON

    assert {
        name
        for p in providers_for_surface("settings")
        if p.auth_type != "api_key"
        for name in p.settings_ids
    } == set(PROVIDERS_WITH_JSON)


# ---- AI Gateway > Providers


def test_the_gateway_surface_is_what_the_add_provider_dialog_offers():
    presets, hidden = _page_presets()
    groups = _page_group_ids()
    assert sorted(presets) == sorted(groups)
    assert {p.id for p in providers_for_surface("gateway")} == set(groups)
    for name in hidden:
        assert _catalog(name).gateway_config_only, name


def test_the_catalog_has_the_dialogs_label_address_and_format():
    presets, hidden = _page_presets()
    for name, preset in (presets | hidden).items():
        provider = _catalog(name)
        assert provider.id == name
        assert (
            provider.label,
            provider.base_url,
            provider.api_format,
            provider.path_prefix,
        ) == (
            preset["label"],
            preset["baseUrl"],
            preset["apiFormat"],
            preset.get("apiPathPrefix"),
        ), name


def test_the_catalog_has_the_dialogs_kind_of_credentials():
    presets, _ = _page_presets()
    auth_types = {"gcp": "gcp_vertex", "aws": "aws_bedrock"}
    for name, preset in presets.items():
        if name == "azure":
            expected = "azure_openai"
        elif preset.get("source") == "custom":
            expected = "custom"
        else:
            expected = auth_types.get(preset.get("authType"), "api_key")
        assert _catalog(name).auth_type == expected, name


def test_the_catalog_has_the_pages_aliases():
    source = PAGE_PRESETS.read_text()
    aliases = _section(
        source, "export const PRESET_ID_ALIASES = Object.freeze({", "});"
    )
    pairs = re.findall(r'"?([\w-]+)"?: "([^"]+)"', aliases)
    assert pairs
    for alias, name in pairs:
        assert resolve_provider_alias(alias) == name


def test_the_console_serves_the_gateways_chat_providers():
    assert {p.id for p in providers_for_surface("gateway")} - {
        p.id for p in providers_for_surface("console")
    } == {
        p.id
        for p in providers_for_surface("gateway")
        if p.api_format in {"deepgram", "systemone"}
    }
    assert set(providers_for_surface("console")) <= set(
        providers_for_surface("gateway")
    )


# ---- The gateway


def test_every_gateway_preset_is_in_the_catalog():
    for name, preset in _go_presets().items():
        provider = _catalog(name)
        assert "gateway" in provider.surfaces or provider.gateway_config_only, name
        assert provider.base_url == preset.get("BaseURL", ""), name
        assert provider.api_format == preset["APIFormat"], name
        # Only an OpenAI-format preset has a prefix: other adapters have their own
        # paths, and Go cannot tell "none" from "not stated" for them.
        if preset["APIFormat"] == "openai":
            assert provider.path_prefix == preset["PathPrefix"], name
        else:
            assert not provider.path_prefix, name


def test_every_default_endpoint_of_the_gateway_is_in_the_catalog():
    for name, (url, api_format) in _go_default_endpoints().items():
        provider = _catalog(name)
        assert "gateway" in provider.surfaces or provider.gateway_config_only, name
        assert _root(provider) == url, name
        assert _wire(provider.api_format) == _wire(api_format), name


def test_nothing_is_said_to_be_in_the_gateway_that_is_not():
    known = {
        resolve_provider_alias(n) for n in (*_go_presets(), *_go_default_endpoints())
    }
    registry = (GO / "providers/registry.go").read_text()
    formats = set(
        re.findall(r'"([^"]+)"', _section(registry, "var providerFormats = ", "\n"))
    ) | {"systemone"}
    for provider in get_provider_catalog():
        if provider.gateway_config_only:
            assert "gateway" not in provider.surfaces, provider.id
            # A provider with an adapter of its own needs no preset.
            assert provider.id in known | formats, provider.id
        if provider.gateway_config_only or "gateway" in provider.surfaces:
            assert provider.api_format in formats, provider.id
        else:
            assert (provider.base_url, provider.api_format) == ("", ""), provider.id


# ---- Evals, prompts, voice and embeddings


def test_the_bridge_from_settings_names_to_gateway_names_agrees():
    from model_hub.services.gateway_provider_keys import (
        _MODEL_HUB_TO_GATEWAY_PROVIDERS,
    )

    for name, gateway_names in _MODEL_HUB_TO_GATEWAY_PROVIDERS.items():
        assert _catalog(name) is _catalog(gateway_names[0]), name
        for gateway_name in gateway_names:
            _catalog(gateway_name)


@pytest.mark.parametrize("surface", sorted(MODES))
def test_a_surface_has_the_providers_with_models_for_it(surface):
    from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS

    with_models = {
        _catalog(model["providers"]).id
        for model in AVAILABLE_MODELS
        if model.get("mode") in MODES[surface]
        and model["providers"] not in OWN_MODEL_PROVIDERS
    }
    assert with_models
    assert {p.id for p in providers_for_surface(surface)} == (
        with_models | NO_BUNDLED_MODELS[surface]
    )


# ---- The catalog itself


@pytest.mark.parametrize(
    ("name", "provider_id"),
    [
        ("gemini", "google"),
        ("google", "google"),
        ("vertex_ai", "vertex"),
        ("vertex", "vertex"),
        ("together_ai", "together"),
        ("together", "together"),
        ("fireworks_ai", "fireworks"),
        ("fireworks", "fireworks"),
        ("vercel", "vercel-ai-gateway"),
        ("vercel-ai-gateway", "vercel-ai-gateway"),
        ("x-ai", "xai"),
        ("  Together_AI ", "together"),
        ("my-openai", None),
        ("", None),
        (None, None),
    ],
)
def test_resolve_provider_alias(name, provider_id):
    assert resolve_provider_alias(name) == provider_id


def test_a_name_means_one_provider():
    names = [n for p in get_provider_catalog() for n in (p.id, *p.aliases)]
    assert len(names) == len(set(names))
    for provider in get_provider_catalog():
        assert set(provider.settings_ids) <= {provider.id, *provider.aliases}
        for name in (provider.id, *provider.aliases):
            assert name == name.strip().lower()
            assert resolve_provider_alias(name) == provider.id


def test_every_entry_is_whole():
    assert tuple(PROVIDER_CATALOG.values()) == get_provider_catalog()
    for provider in get_provider_catalog():
        assert provider.label.strip() == provider.label != ""
        assert provider.surfaces or provider.gateway_config_only, provider.id
        assert provider.surfaces <= set(PROVIDER_SURFACES)
        if provider.base_url:
            assert provider.base_url.startswith("https://"), provider.id
            assert not provider.base_url.endswith("/"), provider.id
            assert provider.api_format, provider.id
        elif provider.api_format:
            # The customer states the address, or the cloud's region does.
            assert provider.auth_type != "api_key", provider.id
        if provider.path_prefix:
            assert re.fullmatch(r"(/[\w.]+)+", provider.path_prefix), provider.id
            assert not provider.base_url.endswith(provider.path_prefix), provider.id


def test_the_catalog_cannot_be_changed_by_a_caller():
    with pytest.raises(TypeError):
        PROVIDER_CATALOG["openai"] = None
    with pytest.raises(FrozenInstanceError):
        PROVIDER_CATALOG["openai"].label = "x"


def test_an_unknown_surface_is_refused():
    with pytest.raises(ValueError, match="Unknown surface"):
        providers_for_surface("billing")
