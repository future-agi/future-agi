"""Every model name dev priced on 2026-12-11 keeps a price of its own.

Saved usage is repriced when read, so a model name that leaves the catalog
must keep a pricing-only row in ``_PRICING_MODELS``. Otherwise the resolver
quietly hands it a sibling's price: ``openrouter/mistralai/mistral-large``
(Mistral Large 2, 2/6) fell to Mistral Large 3 (``-2512``, 0.5/1.5).

``dev_priced_models_2026_12_11.json`` lists the names dev priced on
2026-12-11, each tagged with where its row came from: the OSS catalog
(``oss``), the enterprise catalog (``ee``) or a pricing-only row.
"""

import json
from pathlib import Path

import pytest

from agentic_eval.core_evals.run_prompt.available_models import (
    vertex_ai_sdk_available,
    vertex_model_requires_sdk,
)
from agentic_eval.core_evals.run_prompt.model_pricing import (
    _PRICING_MODELS,
    _resolve_model_info,
    get_model_pricing,
)

DEV_PRICED_MODELS = json.loads(
    (Path(__file__).with_name("dev_priced_models_2026_12_11.json")).read_text()
)

# Names that now price through another row on purpose. Each was reviewed
# (OME-2053): the same rate under another spelling, or a correction of a
# clearly wrong dev rate (cohere/command-r-plus was 1000/3000 per 1M).
REVIEWED_REROUTES = {
    "anthropic/claude-3-5-sonnet-20241022": "claude-3-5-sonnet-20241022",
    "gemini-1.5-flash-002": "vertex_ai/gemini-1.5-flash-002",
    "gemini-1.5-pro-002": "vertex_ai/gemini-1.5-pro-002",
    "openrouter/anthropic/claude-3.5-sonnet": (
        "openrouter/anthropic/claude-3.5-sonnet:beta"
    ),
    "openrouter/cohere/command-r-plus": "azure/command-r-plus",
    "openrouter/deepseek/deepseek-coder": "deepseek-coder",
    "openrouter/openai/gpt-4": "gpt-4",
}


def _ee_catalog_loaded() -> bool:
    try:
        from ee.prompts.additional_models import (  # noqa: F401
            EE_ONLY_AVAILABLE_MODELS,
        )
    except ImportError:
        return False
    return True


def _names_this_install_can_price() -> list[str]:
    """Leave out rows this install drops on purpose: enterprise-only rows
    without ``ee``, and Vertex SDK models without the ``gcp`` extra."""
    ee_loaded = _ee_catalog_loaded()
    vertex_sdk = vertex_ai_sdk_available()
    names = []
    for name, source in sorted(DEV_PRICED_MODELS.items()):
        if source == "ee" and not ee_loaded:
            continue
        if not vertex_sdk and vertex_model_requires_sdk(name):
            continue
        names.append(name)
    return names


NAMES = _names_this_install_can_price()


def test_fixture_covers_the_dev_price_table():
    assert len(DEV_PRICED_MODELS) == 321
    assert set(DEV_PRICED_MODELS.values()) == {"oss", "ee", "pricing_only"}
    assert len(NAMES) >= 250


@pytest.mark.parametrize("name", NAMES)
def test_dev_priced_name_still_has_a_price(name):
    assert get_model_pricing(name), f"{name} lost its price"


@pytest.mark.parametrize("name", NAMES)
def test_dev_priced_name_prices_through_its_own_or_a_reviewed_row(name):
    info = _resolve_model_info(name, _PRICING_MODELS)
    assert info is not None, f"{name} no longer resolves"
    expected = REVIEWED_REROUTES.get(name, name)
    assert info["model_name"] == expected, (
        f"{name} now takes {info['model_name']}'s price; give it a "
        "pricing-only row in _PRICING_MODELS, or review the new row"
    )


def test_openrouter_mistral_large_keeps_mistral_large_2_price():
    assert get_model_pricing("openrouter/mistralai/mistral-large") == {
        "input_per_1M_tokens": 2.0,
        "output_per_1M_tokens": 6.0,
    }


def test_mistral_large_3_still_prices_through_its_own_row():
    info = _resolve_model_info(
        "openrouter/mistralai/mistral-large-2512", _PRICING_MODELS
    )
    assert info["model_name"] == "openrouter/mistralai/mistral-large-2512"
