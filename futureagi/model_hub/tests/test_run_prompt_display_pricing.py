"""Model pickers show a catalogue entry's price in force now.

Custom and org-discovered models keep the pricing they carry, even when their
name is a scheduled catalogue name. The pricing clock is fixed in each test.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS

pytestmark = pytest.mark.django_db

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
PRICES_2027 = {
    "input_per_1M_tokens": 1.5,
    "cached_input_per_1M_tokens": 0.15,
    "output_per_1M_tokens": 7.5,
}
DISCOVERED_PRICING = {"input_per_1M_tokens": 0.5, "output_per_1M_tokens": 2.0}
# Their token prices start on 1 Feb 2027; until then they show what they showed.
GEMINI_PRICES_START = datetime(2027, 2, 1, tzinfo=UTC)
GEMINI_ROWS_WITH_A_LATER_START = (
    "gemini/gemini-2.5-pro",
    "gemini/gemini-2.5-flash",
    "gemini/gemini-2.5-flash-lite",
    "gemini/gemini-2.0-flash",
    "gemini/gemini-2.0-flash-lite",
)


def _catalogue(name):
    return next(m for m in AVAILABLE_MODELS if m.get("model_name") == name)


def _models():
    """The rows a model manager can hold: a catalogue entry as bundled, a
    custom model and a discovered model under scheduled names, and an
    unscheduled catalogue entry."""
    return [
        _catalogue("gemini/gemini-3.8-flash"),
        # _add_custom_models: a custom model has no pricing of its own.
        {
            "model_name": "gemini/gemini-3.7-flash",
            "providers": "gemini",
            "mode": "chat",
        },
        # A discovered listing that carries its own price.
        {
            "model_name": "gemini/gemini-3.6-flash",
            "providers": "gemini",
            "mode": "chat",
            "pricing": dict(DISCOVERED_PRICING),
        },
        _catalogue("gpt-4o"),
    ]


@pytest.fixture
def clock_in_2027(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: FIRST_2027, raising=False)


def _headers(organization, workspace):
    return {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }


def _check(rows):
    rows = {row["model_name"]: row for row in rows}
    assert rows["gemini/gemini-3.8-flash"]["pricing"] == PRICES_2027
    assert rows["gemini/gemini-3.7-flash"].get("pricing") is None
    assert rows["gemini/gemini-3.6-flash"]["pricing"] == DISCOVERED_PRICING
    assert rows["gpt-4o"]["pricing"] == _catalogue("gpt-4o")["pricing"]


@pytest.mark.usefixtures("clock_in_2027")
def test_model_list_shows_the_dated_catalogue_price_and_keeps_others(
    auth_client, organization, workspace
):
    before = copy.deepcopy(_catalogue("gemini/gemini-3.8-flash"))
    with (
        patch("model_hub.views.run_prompt.one_time_model_providers_update"),
        patch(
            "model_hub.views.run_prompt.LiteLLMModelManager",
            return_value=MagicMock(models=_models()),
        ),
    ):
        resp = auth_client.get(
            "/model-hub/api/models_list/?model_type=llm&page_size=50",
            **_headers(organization, workspace),
        )

    assert resp.status_code == 200, resp.content
    _check(resp.json()["results"])
    assert _catalogue("gemini/gemini-3.8-flash") == before


@pytest.mark.usefixtures("clock_in_2027")
def test_run_prompt_options_show_the_dated_catalogue_price_and_keep_others(
    auth_client, organization, workspace
):
    before = copy.deepcopy(_catalogue("gemini/gemini-3.8-flash"))
    with patch(
        "model_hub.views.run_prompt.LiteLLMModelManager",
        return_value=MagicMock(models=_models()),
    ):
        resp = auth_client.get(
            "/model-hub/develops/retrieve_run_prompt_options/",
            **_headers(organization, workspace),
        )

    assert resp.status_code == 200, resp.content
    body = resp.json()
    _check(body.get("result", body)["models"])
    assert _catalogue("gemini/gemini-3.8-flash") == before


def test_every_catalogue_entry_shows_its_own_price_in_2026(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing
    from model_hub.views.run_prompt import _display_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: LAST_2026, raising=False)
    for entry in AVAILABLE_MODELS:
        if isinstance(entry, dict) and entry.get("pricing"):
            name = entry["model_name"]
            if name in GEMINI_ROWS_WITH_A_LATER_START:
                continue
            assert _display_pricing(entry) == entry["pricing"], name


@pytest.mark.parametrize("name", GEMINI_ROWS_WITH_A_LATER_START)
def test_a_gemini_row_shows_the_price_in_force(monkeypatch, name):
    from agentic_eval.core_evals.run_prompt import model_pricing
    from model_hub.views.run_prompt import _display_pricing

    last_before = GEMINI_PRICES_START - timedelta(microseconds=1)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: last_before)
    assert "input_per_1k_characters" in _display_pricing(_catalogue(name))

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: GEMINI_PRICES_START)
    assert _display_pricing(_catalogue(name)) == _catalogue(name)["pricing"]
    assert "cached_input_per_1M_tokens" in _catalogue(name)["pricing"]
