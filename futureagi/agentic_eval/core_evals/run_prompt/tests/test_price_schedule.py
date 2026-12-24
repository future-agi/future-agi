"""Dated catalogue prices: the schedule file and the uncached pricing step.

Gemini 3.6, 3.7 and 3.8 Flash change price at 2027-01-01T00:00:00Z. The rows
live in ``price_schedule.json``, a byte copy of the gateway's file, and
``get_model_pricing`` applies the row in force at the instant it is given (the
clock when none is). A long-lived worker must move to the new row at midnight
without anyone clearing a cache, so no test here calls ``cache_clear``.

New symbols are imported inside each test, so each test fails on its own.
"""

import importlib.util
import json
import sys
import types
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

MODEL_PRICING = "agentic_eval.core_evals.run_prompt.model_pricing"
RUN_PROMPT_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[5]
GATEWAY_SCHEDULE = (
    REPO_ROOT / "agentcc-gateway" / "internal" / "modeldb" / "price_schedule.json"
)

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

PRICES_2026 = {
    "input_per_1M_tokens": 0.75,
    "output_per_1M_tokens": 3.75,
    "cached_input_per_1M_tokens": 0.075,
}
PRICES_2027 = {
    "input_per_1M_tokens": 1.5,
    "output_per_1M_tokens": 7.5,
    "cached_input_per_1M_tokens": 0.15,
}

# The vertex row as the enterprise catalogue carries it, so the Vertex checks
# run whether or not the enterprise package is installed.
VERTEX_37_FLASH_ROW = {
    "model_name": "vertex_ai/gemini-3.7-flash",
    "providers": "vertex_ai",
    "mode": "chat",
    "pricing": {
        "input_per_1M_tokens": 0.75,
        "cached_input_per_1M_tokens": 0.075,
        "output_per_1M_tokens": 3.75,
    },
}

GOOD_ROW = {
    "from": "2026-01-01T00:00:00Z",
    "input_cost_per_token": 7.5e-07,
    "output_cost_per_token": 3.75e-06,
    "cache_read_input_token_cost": 7.5e-08,
    "output_cost_per_reasoning_token": 3.75e-06,
    "input_cost_per_token_batches": 3.75e-07,
    "output_cost_per_token_batches": 1.875e-06,
    "cache_read_input_token_cost_batches": 3.75e-08,
}


def _clock_at(monkeypatch, module, instant):
    """Fix the pricing clock of ``module`` at ``instant``."""
    monkeypatch.setattr(module, "_utcnow", lambda: instant, raising=False)


def _schedule_text(rows=None, models=None, **top):
    doc = {"_about": "test", **top}
    doc["models"] = (
        models if models is not None else {"gemini/gemini-3.7-flash": rows or []}
    )
    return json.dumps(doc)


def _module_with_vertex_row():
    """A private model_pricing whose catalogue holds the vertex 3.7 Flash row."""
    from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS

    models = [m for m in AVAILABLE_MODELS if isinstance(m, dict)]
    if not any(
        m.get("model_name") == VERTEX_37_FLASH_ROW["model_name"] for m in models
    ):
        models.append(VERTEX_37_FLASH_ROW)
    return _module_with_catalogue(models)


def _module_without_vertex_flash_rows():
    """A private model_pricing whose catalogue has no vertex_ai/ Gemini 3.x
    entry, as in OSS, where only the enterprise package adds them."""
    from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS

    return _module_with_catalogue(
        [
            m
            for m in AVAILABLE_MODELS
            if isinstance(m, dict)
            and not str(m.get("model_name", "")).startswith("vertex_ai/gemini-3.")
        ]
    )


def _module_with_catalogue(models):
    """A private model_pricing over ``models``.

    It has its own resolution cache and ``_PRICING_MODELS``, so the shared
    module is untouched and nothing needs a cache cleared.
    """
    catalogue = types.ModuleType("vertex_catalogue")
    catalogue.AVAILABLE_MODELS = models
    spec = importlib.util.spec_from_file_location(
        "model_pricing_with_vertex_row", RUN_PROMPT_DIR / "model_pricing.py"
    )
    module = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {"agentic_eval.core_evals.run_prompt.available_models": catalogue},
    ):
        spec.loader.exec_module(module)
    return module


# =============================================================================
# The file
# =============================================================================


@pytest.mark.unit
class TestScheduleFile:
    def test_copy_is_byte_identical_to_the_gateway_schedule(self):
        copy = RUN_PROMPT_DIR / "price_schedule.json"
        assert copy.is_file(), f"missing {copy}"
        assert GATEWAY_SCHEDULE.is_file(), f"missing {GATEWAY_SCHEDULE}"
        assert copy.read_bytes() == GATEWAY_SCHEDULE.read_bytes()

    def test_schedule_prefix_aliases_match_the_gateways_provider_prefixes(self):
        # Python reads a provider's name as the gateway files it. Every gateway
        # alias onto a prefix the schedule prices must be Python's too, and
        # Python keeps no alias the gateway does not: the hand-kept maps agree
        # on every prefix with dated rows.
        import re

        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _PRICE_SCHEDULE,
            _SCHEDULE_PREFIX_ALIASES,
        )

        go = GATEWAY_SCHEDULE.with_name("provider_prefix.go").read_text()
        go = re.sub(r"//[^\n]*", "", go)
        block = re.search(
            r"providerDBPrefixes = map\[string\]string\{(.*?)\n\}", go, re.S
        )
        assert block, "providerDBPrefixes not found"
        gateway = dict(re.findall(r'"([^"]+)":\s*"([^"]+)"', block.group(1)))
        assert gateway, "providerDBPrefixes has no entries"
        scheduled = {key.split("/", 1)[0] for key in _PRICE_SCHEDULE if "/" in key}
        expected = {
            provider: prefix
            for provider, prefix in gateway.items()
            if prefix in scheduled
        }
        assert expected, "no gateway alias reaches a scheduled prefix"
        assert _SCHEDULE_PREFIX_ALIASES == expected

    def test_loaded_schedule_has_nine_keys_of_two_rows(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import _PRICE_SCHEDULE

        expected = {
            f"{prefix}gemini-3.{minor}-flash"
            for prefix in ("gemini/", "vertex_ai/", "")
            for minor in (6, 7, 8)
        }
        assert set(_PRICE_SCHEDULE) == expected
        for key, rows in _PRICE_SCHEDULE.items():
            assert [start for start, _ in rows] == [
                datetime(2026, 1, 1, tzinfo=UTC),
                FIRST_2027,
            ], key

    def test_loader_accepts_a_valid_file(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _load_price_schedule,
        )

        later = {
            **GOOD_ROW,
            "from": "2027-01-01T00:00:00Z",
            "input_cost_per_token": 1.5e-06,
        }
        schedule = _load_price_schedule(_schedule_text([GOOD_ROW, later]))
        rows = schedule["gemini/gemini-3.7-flash"]
        assert [start for start, _ in rows] == [
            datetime(2026, 1, 1, tzinfo=UTC),
            FIRST_2027,
        ]
        assert rows[1][1]["input_cost_per_token"] == 1.5e-06

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(
                _schedule_text([{**GOOD_ROW, "flex_cost": 1e-06}]),
                id="unknown-row-field",
            ),
            pytest.param(
                _schedule_text([GOOD_ROW], extra=1), id="unknown-top-level-field"
            ),
            pytest.param(
                _schedule_text(
                    [
                        {
                            k: v
                            for k, v in GOOD_ROW.items()
                            if k != "output_cost_per_token_batches"
                        }
                    ]
                ),
                id="missing-field",
            ),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "input_cost_per_token": 0}]), id="zero"
            ),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "input_cost_per_token": -1e-06}]),
                id="negative",
            ),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "input_cost_per_token": True}]), id="bool"
            ),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "input_cost_per_token": "1e-06"}]),
                id="string",
            ),
            pytest.param(
                _schedule_text([GOOD_ROW]).replace("7.5e-07", "Infinity", 1),
                id="infinite",
            ),
            pytest.param(
                _schedule_text([GOOD_ROW]).replace("7.5e-07", "NaN", 1), id="nan"
            ),
            pytest.param(
                _schedule_text(
                    [GOOD_ROW, {**GOOD_ROW, "from": "2025-06-01T00:00:00Z"}]
                ),
                id="descending",
            ),
            pytest.param(_schedule_text([GOOD_ROW, GOOD_ROW]), id="same-date-twice"),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "from": "2026-01-01T00:00:01Z"}]),
                id="first-row-after-2026-01-01",
            ),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "from": "2026-01-01T00:00:00"}]),
                id="naive-from",
            ),
            pytest.param(
                _schedule_text([{**GOOD_ROW, "from": "1 Jan 2026"}]), id="bad-from"
            ),
            pytest.param(_schedule_text([]), id="no-rows"),
            pytest.param(_schedule_text(models={}), id="no-models"),
            pytest.param("[]", id="not-an-object"),
        ],
    )
    def test_loader_rejects_a_bad_file(self, text):
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _load_price_schedule,
        )

        with pytest.raises(ValueError):
            _load_price_schedule(text)

    def test_file_ships_beside_the_module(self):
        # The backend image copies the source tree whole (Dockerfile `COPY . .`);
        # the module reads the file from its own folder.
        from agentic_eval.core_evals.run_prompt import model_pricing

        assert model_pricing._SCHEDULE_PATH == RUN_PROMPT_DIR / "price_schedule.json"


# =============================================================================
# get_model_pricing over midnight, in one process with no cache_clear
# =============================================================================


@pytest.mark.unit
class TestGetModelPricingAcrossMidnight:
    def test_gemini_37_flash_moves_to_2027_at_midnight_without_a_cache_clear(
        self, monkeypatch
    ):
        from agentic_eval.core_evals.run_prompt import model_pricing

        _clock_at(monkeypatch, model_pricing, LAST_2026)
        assert model_pricing.get_model_pricing("gemini/gemini-3.7-flash") == PRICES_2026
        _clock_at(monkeypatch, model_pricing, FIRST_2027)
        assert model_pricing.get_model_pricing("gemini/gemini-3.7-flash") == PRICES_2027
        # And an explicit instant still reads the row in force then.
        assert (
            model_pricing.get_model_pricing("gemini/gemini-3.7-flash", at=LAST_2026)
            == PRICES_2026
        )

    def test_vertex_37_flash_moves_to_2027_at_midnight_without_a_cache_clear(
        self, monkeypatch
    ):
        module = _module_with_vertex_row()
        assert VERTEX_37_FLASH_ROW["model_name"] in {
            m.get("model_name") for m in module._PRICING_MODELS
        }
        resolved = module._catalogue_pricing("vertex_ai/gemini-3.7-flash")
        assert resolved[0] == "vertex_ai/gemini-3.7-flash"

        _clock_at(monkeypatch, module, LAST_2026)
        assert module.get_model_pricing("vertex_ai/gemini-3.7-flash") == PRICES_2026
        _clock_at(monkeypatch, module, FIRST_2027)
        assert module.get_model_pricing("vertex_ai/gemini-3.7-flash") == PRICES_2027

    def test_the_row_is_found_by_the_resolved_model_name(self, monkeypatch):
        from agentic_eval.core_evals.run_prompt import model_pricing

        # Give the bare key and the gemini/ key different 2027 rows. A bare
        # request resolves to the gemini/ catalogue entry, so the gemini/ row
        # applies and the bare row does not.
        distinct = {
            "input_cost_per_token": 9e-06,
            "output_cost_per_token": 9e-05,
            "cache_read_input_token_cost": 9e-07,
        }
        bare_rows = tuple(
            (start, {**rates, **distinct})
            for start, rates in model_pricing._PRICE_SCHEDULE["gemini-3.7-flash"]
        )
        monkeypatch.setitem(
            model_pricing._PRICE_SCHEDULE, "gemini-3.7-flash", bare_rows
        )

        assert model_pricing._catalogue_pricing("gemini-3.7-flash")[0] == (
            "gemini/gemini-3.7-flash"
        )
        assert model_pricing.get_model_pricing("gemini-3.7-flash", at=FIRST_2027) == (
            PRICES_2027
        )

    def test_gemini_36_flash_gets_no_cached_field(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        assert get_model_pricing("gemini/gemini-3.6-flash", at=LAST_2026) == {
            "input_per_1M_tokens": 0.75,
            "output_per_1M_tokens": 3.75,
        }
        assert get_model_pricing("gemini/gemini-3.6-flash", at=FIRST_2027) == {
            "input_per_1M_tokens": 1.5,
            "output_per_1M_tokens": 7.5,
        }

    def test_gemini_38_flash_moves_to_2027(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        assert get_model_pricing("gemini/gemini-3.8-flash", at=LAST_2026) == PRICES_2026
        assert (
            get_model_pricing("gemini/gemini-3.8-flash", at=FIRST_2027) == PRICES_2027
        )

    def test_before_the_first_row_the_catalogue_price_applies(self, monkeypatch):
        from agentic_eval.core_evals.run_prompt import model_pricing

        # Start the rows later and at a rate of their own, so the catalogue
        # price (today the same as the 2026 row) can be told apart.
        resolved, _ = model_pricing._catalogue_pricing("gemini/gemini-3.7-flash")
        key = model_pricing._schedule_key("gemini/gemini-3.7-flash", resolved)
        first_from = datetime(2026, 6, 1, tzinfo=UTC)
        own = {
            "input_cost_per_token": 9e-06,
            "output_cost_per_token": 9e-05,
            "cache_read_input_token_cost": 9e-07,
        }
        rows = model_pricing._PRICE_SCHEDULE[key]
        monkeypatch.setitem(
            model_pricing._PRICE_SCHEDULE,
            key,
            ((first_from, {**rows[0][1], **own}), *rows[1:]),
        )

        before = first_from - timedelta(seconds=1)
        assert (
            model_pricing.get_model_pricing("gemini/gemini-3.7-flash", at=before)
            == PRICES_2026
        )
        assert model_pricing.get_model_pricing(
            "gemini/gemini-3.7-flash", at=first_from
        ) == {
            "input_per_1M_tokens": 9.0,
            "output_per_1M_tokens": 90.0,
            "cached_input_per_1M_tokens": 0.9,
        }

    def test_each_call_returns_a_new_dict(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        first = get_model_pricing("gemini/gemini-3.7-flash", at=LAST_2026)
        second = get_model_pricing("gemini/gemini-3.7-flash", at=LAST_2026)
        assert first is not second
        first["input_per_1M_tokens"] = 999
        assert get_model_pricing("gemini/gemini-3.7-flash", at=LAST_2026) == PRICES_2026

    def test_unscheduled_model_still_returns_a_new_dict(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        first = get_model_pricing("gpt-4o")
        assert first is not get_model_pricing("gpt-4o")

    def test_a_naive_instant_is_refused(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        with pytest.raises(ValueError):
            get_model_pricing("gemini/gemini-3.7-flash", at=datetime(2027, 1, 1))

    def test_an_aware_instant_in_another_zone_is_compared_in_utc(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        # 19:00 on 31 Dec in UTC-5 is midnight UTC.
        eastern = timezone(timedelta(hours=-5))
        at = datetime(2026, 12, 31, 19, 0, 0, tzinfo=eastern)
        assert get_model_pricing("gemini/gemini-3.7-flash", at=at) == PRICES_2027
        before = at - timedelta(seconds=1)
        assert get_model_pricing("gemini/gemini-3.7-flash", at=before) == PRICES_2026

    def test_an_instant_before_the_first_row_keeps_the_catalogue_price(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        at = datetime(2025, 6, 1, tzinfo=UTC)
        assert get_model_pricing("gemini/gemini-3.7-flash", at=at) == PRICES_2026

    def test_2026_prices_equal_the_catalogue_for_every_scheduled_entry(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _PRICE_SCHEDULE,
            _PRICING_MODELS,
            get_model_pricing,
        )

        checked = 0
        for entry in _PRICING_MODELS:
            name = entry.get("model_name")
            if name not in _PRICE_SCHEDULE or "pricing" not in entry:
                continue
            checked += 1
            assert get_model_pricing(name, at=LAST_2026) == entry["pricing"], name
        assert checked >= 3

    @pytest.mark.parametrize(
        "name",
        [
            "openrouter/google/gemini-3.7-flash",
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-cyber",
        ],
    )
    def test_unscheduled_neighbours_are_unaffected_on_1_jan(self, monkeypatch, name):
        from agentic_eval.core_evals.run_prompt import model_pricing

        _clock_at(monkeypatch, model_pricing, LAST_2026)
        before = model_pricing.get_model_pricing(name)
        _clock_at(monkeypatch, model_pricing, FIRST_2027)
        assert model_pricing.get_model_pricing(name) == before

    def test_openrouter_37_flash_keeps_its_reseller_price(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        assert get_model_pricing(
            "openrouter/google/gemini-3.7-flash", at=FIRST_2027
        ) == {
            "input_per_1M_tokens": 0.75,
            "output_per_1M_tokens": 3.75,
        }

    @pytest.mark.parametrize(
        "name",
        [
            "groq/gemini-3.7-flash",
            "github_copilot/gemini-3.7-flash",
            "aihubmix/gemini-3.7-flash",
            "github_copilot/gemini-3.6-flash",
            "aihubmix/gemini-3.8-flash",
        ],
    )
    def test_another_sellers_name_keeps_its_dev_price_on_1_jan(self, name):
        # Pinned as these resolve on dev: no entry of their own, so the tail
        # finds the gemini/ entry. The new rows are Google's own price, so a
        # name under another seller's prefix keeps the catalogue price.
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _catalogue_pricing,
            get_model_pricing,
        )

        resolved_name, catalogue = _catalogue_pricing(name)
        assert resolved_name.startswith("gemini/")
        assert get_model_pricing(name, at=LAST_2026) == catalogue
        assert get_model_pricing(name, at=FIRST_2027) == catalogue

    @pytest.mark.parametrize(
        ("name", "key"),
        [
            ("gemini/gemini-3.6-flash", "gemini/gemini-3.6-flash"),
            ("gemini-3.7-flash", "gemini-3.7-flash"),
            ("google/gemini-3.8-flash", "gemini/gemini-3.8-flash"),
            ("vertex_ai/gemini-3.7-flash", "vertex_ai/gemini-3.7-flash"),
        ],
    )
    def test_price_changes_are_the_scheduled_rows_starts(self, name, key):
        from agentic_eval.core_evals.run_prompt import model_pricing

        changes = model_pricing.price_changes(name)
        assert changes == tuple(
            start for start, _rates in model_pricing._PRICE_SCHEDULE[key]
        )
        assert FIRST_2027 in changes

    @pytest.mark.parametrize(
        "name",
        ["gpt-5-mini", "openrouter/google/gemini-3.7-flash", "groq/gemini-3.7-flash"],
    )
    def test_a_model_priced_from_the_catalogue_has_no_price_changes(self, name):
        from agentic_eval.core_evals.run_prompt import model_pricing

        assert model_pricing.price_changes(name) == ()

    @pytest.mark.parametrize(
        ("name", "own_name"),
        [
            ("google/gemini-3.7-flash", "gemini/gemini-3.7-flash"),
            ("google/gemini-3.8-flash", "gemini/gemini-3.8-flash"),
            ("vertex/gemini-3.7-flash", "vertex_ai/gemini-3.7-flash"),
        ],
    )
    def test_the_gateways_provider_names_follow_the_sellers_own_row(
        self, name, own_name
    ):
        # The gateway files its "google" provider under gemini/ and "vertex"
        # under vertex_ai/ (providerDBPrefixes), and prices them at those
        # rows; a name under either prefix is the same seller's price here.
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        for at in (LAST_2026, FIRST_2027):
            assert get_model_pricing(name, at=at) == get_model_pricing(
                own_name, at=at
            ), at
        assert get_model_pricing(name, at=LAST_2026) != get_model_pricing(
            name, at=FIRST_2027
        )

    @pytest.mark.parametrize(
        "name",
        [
            "vertex_ai/gemini-3.6-flash",
            "vertex_ai/gemini-3.7-flash",
            "vertex_ai/gemini-3.8-flash",
            "vertex_ai/gemini-3.8-flash-20260813",
            "vertex_ai/gemini-3.7-flash-preview",
        ],
    )
    def test_a_vertex_name_follows_the_vertex_row_whatever_entry_it_resolves_to(
        self, name
    ):
        # The catalogue may hold no vertex_ai/ entry for a scheduled model
        # (3.8 Flash in enterprise, all three in OSS), so the name resolves to
        # the gemini/ entry. Vertex has its own row, so the name still takes it.
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        at_2026 = get_model_pricing(name, at=LAST_2026)
        at_2027 = get_model_pricing(name, at=FIRST_2027)
        assert at_2026 is not None and "input_per_1M_tokens" in at_2026
        for field in at_2026.keys() & PRICES_2026.keys():
            assert at_2026[field] == PRICES_2026[field], field
            assert at_2027[field] == PRICES_2027[field], field

    @pytest.mark.parametrize(
        "name",
        [
            "vertex_ai/gemini-3.6-flash",
            "vertex_ai/gemini-3.7-flash",
            "vertex_ai/gemini-3.8-flash",
        ],
    )
    def test_a_vertex_name_takes_its_row_in_a_catalogue_without_vertex_entries(
        self, name
    ):
        module = _module_without_vertex_flash_rows()
        resolved_name, _ = module._catalogue_pricing(name)
        assert resolved_name.startswith("gemini/")
        at_2026 = module.get_model_pricing(name, at=LAST_2026)
        at_2027 = module.get_model_pricing(name, at=FIRST_2027)
        for field in at_2026.keys() & PRICES_2026.keys():
            assert at_2026[field] == PRICES_2026[field], field
            assert at_2027[field] == PRICES_2027[field], field

    def test_tts_and_cyber_names_have_no_catalogue_price_on_dev(self):
        # Pinned as they resolve on dev: neither name has a catalogue entry,
        # and neither falls back to the scheduled 3.8 Flash entry.
        from agentic_eval.core_evals.run_prompt.model_pricing import get_model_pricing

        assert get_model_pricing("gemini-3.8-flash-tts", at=FIRST_2027) is None
        assert get_model_pricing("gemini-3.8-flash-cyber", at=FIRST_2027) is None

    def test_preview_name_resolves_to_the_scheduled_entry(self):
        # Pinned as it resolves on dev: "-preview" is a snapshot suffix, so the
        # name prices as gemini/gemini-3.7-flash and follows its row.
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            _catalogue_pricing,
            get_model_pricing,
        )

        assert _catalogue_pricing("gemini-3.7-flash-preview")[0] == (
            "gemini/gemini-3.7-flash"
        )
        assert (
            get_model_pricing("gemini-3.7-flash-preview", at=LAST_2026) == PRICES_2026
        )
        assert (
            get_model_pricing("gemini-3.7-flash-preview", at=FIRST_2027) == PRICES_2027
        )

    def test_dated_vertex_name_resolves_to_the_scheduled_vertex_entry(self):
        # Pinned as it resolves on dev: the date stamp is a snapshot suffix, so
        # the name prices as vertex_ai/gemini-3.7-flash and follows its row.
        module = _module_with_vertex_row()
        name = "vertex_ai/gemini-3.7-flash-20260813"
        assert module._catalogue_pricing(name)[0] == "vertex_ai/gemini-3.7-flash"
        assert module.get_model_pricing(name, at=LAST_2026) == PRICES_2026
        assert module.get_model_pricing(name, at=FIRST_2027) == PRICES_2027

    def test_calculate_total_cost_bills_at_the_instant_given(self):
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            calculate_total_cost,
        )

        usage = {
            "prompt_tokens": 1000,
            "cached_input_tokens": 800,
            "completion_tokens": 100,
        }
        before = calculate_total_cost("gemini-3.7-flash", usage, at=LAST_2026)
        after = calculate_total_cost("gemini-3.7-flash", usage, at=FIRST_2027)
        assert before["total_cost"] == 0.000585
        assert after["total_cost"] == 0.00117
        assert after["pricing_source"] == "available_models"


# =============================================================================
# scheduled_rates, for readers of the litellm package table
# =============================================================================


@pytest.mark.unit
class TestScheduledRates:
    def test_exact_scheduled_key_returns_per_token_rates_in_force(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import scheduled_rates

        assert scheduled_rates("gemini/gemini-3.7-flash", LAST_2026) == {
            "input_cost_per_token": 7.5e-07,
            "output_cost_per_token": 3.75e-06,
            "cache_read_input_token_cost": 7.5e-08,
        }
        assert scheduled_rates("vertex_ai/gemini-3.6-flash", FIRST_2027) == {
            "input_cost_per_token": 1.5e-06,
            "output_cost_per_token": 7.5e-06,
            "cache_read_input_token_cost": 1.5e-07,
        }

    def test_without_an_instant_it_reads_the_clock(self, monkeypatch):
        from agentic_eval.core_evals.run_prompt import model_pricing

        _clock_at(monkeypatch, model_pricing, LAST_2026)
        assert model_pricing.scheduled_rates("gemini-3.8-flash")[
            "input_cost_per_token"
        ] == (7.5e-07)
        _clock_at(monkeypatch, model_pricing, FIRST_2027)
        assert model_pricing.scheduled_rates("gemini-3.8-flash")[
            "input_cost_per_token"
        ] == (1.5e-06)

    @pytest.mark.parametrize(
        "key",
        [
            "openrouter/google/gemini-3.7-flash",
            "google/gemini-3.7-flash",
            "gemini-3.7-flash-preview",
            "Gemini/Gemini-3.7-Flash",
            "gemini/gemini-3.8-flash-tts",
            "gpt-4o",
        ],
    )
    def test_any_other_key_returns_none(self, key):
        from agentic_eval.core_evals.run_prompt.model_pricing import scheduled_rates

        assert scheduled_rates(key, FIRST_2027) is None

    def test_a_naive_instant_is_refused(self):
        from agentic_eval.core_evals.run_prompt.model_pricing import scheduled_rates

        with pytest.raises(ValueError):
            scheduled_rates("gemini/gemini-3.7-flash", datetime(2027, 1, 1))
