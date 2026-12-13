"""Tests for OME-1857 AC3: object-shaped models_list entries normalize to strings before push."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentcc.services.config_push import (
    ProviderConfigRefused,
    _normalize_models_list,
    _provider_raw,
    _provider_entry,
)


def test_normalize_models_list_extracts_ids_from_object_entries():
    raw_models = [
        {"name": "model-a"},
        {"id": "model-b"},
        {"model": "model-c"},
        "model-d",
        {"name": "model-a"},  # duplicate removed
        "  ",  # blank removed
    ]
    assert _normalize_models_list(raw_models) == [
        "model-a",
        "model-b",
        "model-c",
        "model-d",
    ]


def test_provider_push_accepts_object_shaped_models_list():
    """An org provider storing models_list=[{"name": "model-a"}] is validated and pushed, not dropped."""
    cred = SimpleNamespace(
        provider_name="openai",
        base_url="https://api.openai.com/v1",
        api_format="openai",
        models_list=[{"name": "model-a"}, {"id": "model-b"}],
        extra_config={},
        default_timeout_seconds=60,
        max_concurrent=100,
        conn_pool_size=20,
    )
    raw, unsupported = _provider_raw(cred, {"api_key": "sk-test-placeholder"})
    assert unsupported == []
    assert raw["models"] == ["model-a", "model-b"]

    entry = _provider_entry("openai", raw)
    assert entry["models"] == ["model-a", "model-b"]


def test_provider_push_still_refuses_malformed_model_entries():
    cred = SimpleNamespace(
        provider_name="openai",
        base_url="https://api.openai.com/v1",
        api_format="openai",
        models_list=[{"unexpected_key": 123}],
        extra_config={},
        default_timeout_seconds=60,
        max_concurrent=100,
        conn_pool_size=20,
    )
    raw, _ = _provider_raw(cred, {"api_key": "sk-test-placeholder"})
    with pytest.raises(ProviderConfigRefused):
        _provider_entry("openai", raw)
