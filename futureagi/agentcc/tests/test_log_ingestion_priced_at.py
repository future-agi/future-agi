"""A spooled gateway log is repriced at its own timestamp, not at the clock.

The pricing clock is held at the last second of 2026. 1M input and 100k
output tokens of gemini/gemini-3.7-flash cost $1.125 at the 2026 rates and
$2.25 at the 2027 rates.
"""

from datetime import UTC, datetime

import pytest

from agentcc.services.log_ingestion import _compute_cost

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
COST_2026 = 1.125
COST_2027 = 2.25


@pytest.fixture(autouse=True)
def clock_in_2026(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: LAST_2026, raising=False)


def _entry(**fields):
    return {
        "cost": 0,
        "metadata": {},
        "model": "gemini/gemini-3.7-flash",
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
        **fields,
    }


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"timestamp": "2027-01-01T00:00:00Z"}, id="timestamp"),
        pytest.param({"timestamp": "2027-01-01T00:00:00+00:00"}, id="offset"),
        pytest.param({"started_at": "2027-01-01T00:00:00Z"}, id="started_at"),
        # No offset: the gateway writes UTC, so it is read as UTC rather than
        # refused (a refusal here would be swallowed and store a zero cost).
        pytest.param({"timestamp": "2027-01-01T00:00:00"}, id="naive"),
        pytest.param({"timestamp": FIRST_2027}, id="datetime"),
    ],
)
def test_entry_is_priced_at_its_own_timestamp(fields):
    assert _compute_cost(_entry(**fields)) == pytest.approx(COST_2027)


def test_entry_from_2026_keeps_the_2026_rate_after_midnight(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: FIRST_2027, raising=False)
    entry = _entry(timestamp="2026-12-31T23:59:59Z")
    assert _compute_cost(entry) == pytest.approx(COST_2026)


@pytest.mark.parametrize("timestamp", [None, "", "not a time"])
def test_entry_without_a_usable_timestamp_is_priced_at_the_clock(timestamp):
    assert _compute_cost(_entry(timestamp=timestamp)) == pytest.approx(COST_2026)


def test_an_unreadable_timestamp_falls_back_to_the_start():
    entry = _entry(timestamp="not a time", started_at="2027-01-01T00:00:00Z")
    assert _compute_cost(entry) == pytest.approx(COST_2027)
