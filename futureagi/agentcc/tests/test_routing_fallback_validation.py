"""Unit tests for routing fallback validation in model_fallback_bounds."""

from __future__ import annotations

import pytest

from agentcc.services.model_fallback_bounds import validate_routing_fallbacks


def test_validate_routing_fallbacks_accepts_valid_config():
    validate_routing_fallbacks(
        {
            "fallback_enabled": True,
            "fallback_on_status_codes": [429, 500, 502, 503, 504],
            "model_fallbacks": {"gpt-4o": ["gpt-4o-mini", "claude-3-5-sonnet"]},
        }
    )


@pytest.mark.parametrize("bad_codes", [[0], [200], [399], [600], [-1], [True]])
def test_validate_routing_fallbacks_rejects_invalid_status_codes(bad_codes):
    with pytest.raises(ValueError, match="400 and 599"):
        validate_routing_fallbacks({"fallback_on_status_codes": bad_codes})


@pytest.mark.parametrize(
    ("bad_fallbacks", "match"),
    [
        ({"": ["gpt-4o-mini"]}, "primary model name must not be empty"),
        ({"   ": ["gpt-4o-mini"]}, "primary model name must not be empty"),
        ({"gpt-4o": []}, "at least one model"),
        ({"gpt-4o": [""]}, "fallback model name must not be empty"),
        ({"gpt-4o": ["   "]}, "fallback model name must not be empty"),
        ({"gpt-4o": ["gpt-4o"]}, "cannot fall back to itself"),
        ({"gpt-4o": ["gpt-4o-mini", "gpt-4o-mini"]}, "duplicate fallback model"),
    ],
)
def test_validate_routing_fallbacks_rejects_unworkable_chains(bad_fallbacks, match):
    with pytest.raises(ValueError, match=match):
        validate_routing_fallbacks({"model_fallbacks": bad_fallbacks})


def test_validate_routing_fallbacks_preserves_unchanged_legacy_entries():
    legacy = {
        "fallback_on_status_codes": [200],
        "model_fallbacks": {"gpt-4o": ["gpt-4o"]},
    }
    validate_routing_fallbacks(legacy, stored=legacy)
