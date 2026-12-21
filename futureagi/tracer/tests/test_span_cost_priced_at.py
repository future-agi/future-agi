"""A span's token cost is read at the span's start, with the dated schedule.

The litellm package table is set to the 2026 rates for each key the tests use,
so the result does not depend on the installed package. The pricing clock is
held at the last second of 2026. 1M input and 100k output tokens of Gemini 3.7
Flash cost $1.125 at the 2026 rates and $2.25 at the 2027 rates.
"""

from datetime import UTC, datetime, tzinfo
from types import SimpleNamespace
from unittest.mock import patch

import litellm
import pytest

from tracer.utils.otel import _convert_single_span, calculate_cost_from_tokens

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
COST_2026 = 1.125
COST_2027 = 2.25
PACKAGE_ROW_2026 = {
    "input_cost_per_token": 7.5e-07,
    "output_cost_per_token": 3.75e-06,
    "cache_read_input_token_cost": 7.5e-08,
    "litellm_provider": "gemini",
    "mode": "chat",
}


def _ns(instant: datetime) -> int:
    return int(instant.timestamp()) * 1_000_000_000


def _package_cost_per_token(*, model, prompt_tokens, completion_tokens):
    row = litellm.model_cost[model]
    return (
        prompt_tokens * row["input_cost_per_token"],
        completion_tokens * row["output_cost_per_token"],
    )


@pytest.fixture(autouse=True)
def package_and_clock_in_2026(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    for key in ("gemini/gemini-3.7-flash", "openrouter/google/gemini-3.7-flash"):
        monkeypatch.setitem(litellm.model_cost, key, dict(PACKAGE_ROW_2026))
    # The package's own rate, read from the table above: litellm's
    # cost_per_token does not map every reseller id from the table alone.
    monkeypatch.setattr("tracer.utils.otel.cost_per_token", _package_cost_per_token)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: LAST_2026, raising=False)


def _cost(model, at=None):
    kwargs = {} if at is None else {"at": at}
    return calculate_cost_from_tokens(
        prompt_tokens=1_000_000,
        completion_tokens=100_000,
        model=model,
        **kwargs,
    )


def test_scheduled_key_is_priced_at_the_instant_given():
    assert _cost("gemini/gemini-3.7-flash", at=FIRST_2027) == pytest.approx(COST_2027)
    assert _cost("gemini/gemini-3.7-flash", at=LAST_2026) == pytest.approx(COST_2026)


def test_scheduled_key_without_an_instant_is_priced_at_the_clock(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    assert _cost("gemini/gemini-3.7-flash") == pytest.approx(COST_2026)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: FIRST_2027, raising=False)
    assert _cost("gemini/gemini-3.7-flash") == pytest.approx(COST_2027)


def test_reseller_key_keeps_the_package_rate():
    assert _cost("openrouter/google/gemini-3.7-flash", at=FIRST_2027) == pytest.approx(
        COST_2026
    )


def _span(**times):
    return {
        "span_id": "01" * 8,
        "trace_id": "02" * 16,
        "project_name": "test",
        "project_type": "observe",
        "attributes": {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": "gemini/gemini-3.7-flash",
            "gen_ai.usage.input_tokens": 1_000_000,
            "gen_ai.usage.output_tokens": 100_000,
        },
        **times,
    }


@pytest.mark.parametrize(
    "times, expected",
    [
        pytest.param(
            {"start_time": _ns(FIRST_2027), "end_time": _ns(FIRST_2027) + 10**9},
            FIRST_2027,
            id="start",
        ),
        pytest.param(
            {"start_time": _ns(LAST_2026), "end_time": _ns(FIRST_2027) + 10**9},
            LAST_2026,
            id="start-before-midnight-end-after",
        ),
        pytest.param(
            {"start_time": 0, "end_time": _ns(FIRST_2027)},
            FIRST_2027,
            id="zero-start-uses-end",
        ),
        pytest.param({"start_time": 0, "end_time": 0}, None, id="neither-uses-clock"),
        pytest.param({}, None, id="absent-uses-clock"),
    ],
)
def test_span_conversion_prices_at_the_spans_start(times, expected):
    project = SimpleNamespace(id="project", trace_type="observe")
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=1.0
    ) as price:
        _convert_single_span(
            _span(**times), {("test", "org", "observe"): project}, {}, "org"
        )
    assert price.call_count >= 1
    for call in price.call_args_list:
        assert call.kwargs.get("at", "missing") == expected


def test_the_last_nanosecond_of_2026_is_priced_in_2026():
    # A float of the nanoseconds loses the last ~119 ns of 2026 to 2027.
    project = SimpleNamespace(id="project", trace_type="observe")
    last_nanosecond = _ns(FIRST_2027) - 1
    with patch(
        "tracer.utils.otel.calculate_cost_from_tokens", return_value=1.0
    ) as price:
        _convert_single_span(
            _span(start_time=last_nanosecond, end_time=last_nanosecond),
            {("test", "org", "observe"): project},
            {},
            "org",
        )
    for call in price.call_args_list:
        assert call.kwargs["at"] < FIRST_2027


class _NoOffset(tzinfo):
    def utcoffset(self, dt):
        return None

    def dst(self, dt):
        return None


@pytest.mark.parametrize(
    "start, end, expected",
    [
        pytest.param("2026-12-31T23:59:59Z", None, LAST_2026, id="start"),
        pytest.param(None, "2026-12-31T23:59:59Z", LAST_2026, id="no-start-uses-end"),
        # A time with no offset is UTC, as Django stores it (TIME_ZONE is UTC)
        # and as log ingestion and voice calls read it.
        pytest.param(
            "2026-12-31T23:59:59",
            "2027-01-01T00:00:00Z",
            LAST_2026,
            id="naive-start-is-utc",
        ),
        pytest.param(
            datetime(2026, 12, 31, 23, 59, 59, tzinfo=_NoOffset()),
            None,
            LAST_2026,
            id="zone-without-offset-is-utc",
        ),
        pytest.param(
            "2027-01-01T05:29:59+05:30",
            None,
            LAST_2026,
            id="offset-start-in-utc",
        ),
        pytest.param("not a time", "2026-12-31T23:59:59", LAST_2026, id="bad-start"),
        pytest.param(None, None, None, id="neither"),
    ],
)
def test_posted_span_is_priced_at_its_start_else_its_end(start, end, expected):
    from tracer.views.observation_span import _span_start_instant

    assert _span_start_instant(start, end) == expected


@pytest.mark.django_db
def test_bulk_created_span_is_priced_at_its_start(
    monkeypatch, auth_client, observe_project, session_trace
):
    """A span posted to bulk_create with no cost is estimated at its own start
    time, as the collector prices spans: one that started on 31 Dec 2026 keeps
    the 2026 rate when it arrives after midnight. With no usable start time it
    is priced at the clock."""
    from agentic_eval.core_evals.run_prompt import model_pricing
    from tracer.models.observation_span import ObservationSpan

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: FIRST_2027, raising=False)
    span = {
        "project": str(observe_project.pk),
        "trace": str(session_trace.pk),
        "observation_type": "llm",
        "model": "gemini/gemini-3.7-flash",
        "prompt_tokens": 1_000_000,
        "completion_tokens": 100_000,
    }
    response = auth_client.post(
        "/tracer/observation-span/bulk_create/",
        {
            "spans": [
                {**span, "name": "started 2026", "start_time": "2026-12-31T23:59:59Z"},
                {**span, "name": "no start"},
                {**span, "name": "naive start", "start_time": "2026-12-31T23:59:59"},
            ]
        },
        format="json",
    )

    assert response.status_code == 200
    costs = dict(
        ObservationSpan.objects.filter(trace=session_trace).values_list("name", "cost")
    )
    assert costs["started 2026"] == pytest.approx(COST_2026)
    assert costs["no start"] == pytest.approx(COST_2027)
    # A start with no zone is UTC, as it is stored.
    assert costs["naive start"] == pytest.approx(COST_2026)
