"""A gateway authoring request is priced at the instant it was observed.

The webhook can deliver, retry or replay a request long after the gateway
served it. Across a scheduled price change (gemini-3.7-flash doubles at
midnight UTC on 1 Jan 2027) the request keeps the rate of its own
`observed_at`, which is also the timestamp its usage event carries, whatever
the clock reads when it is priced.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from simulate.models import HarnessAuthoringRequest
from simulate.services import harness_usage
from simulate.services.hosted_harness import HostedHarnessError
from simulate.tests.test_harness_authoring_meter import bound as bound
from simulate.tests.test_harness_authoring_meter import entry, post, settle
from simulate.tests.test_harness_usage import hosted_attempt as hosted_attempt

# No ee/cloud billing needed: the charge is checked against the event's own
# credits, so these run in every lane that has ee/.
pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

LAST_2026 = datetime(2026, 12, 31, 23, 59, 58, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
# Either side of the Gemini token prices' start, midnight UTC on 1 Feb 2027.
BEFORE_GEMINI_START = datetime(2027, 1, 31, 23, 59, 58, tzinfo=UTC)
AFTER_GEMINI_START = datetime(2027, 2, 1, 0, 0, 1, tzinfo=UTC)
CROSSINGS = (
    # (observed by the gateway, priced by the clock)
    pytest.param(LAST_2026, FIRST_2027, id="observed-2026-priced-in-2027"),
    pytest.param(FIRST_2027, LAST_2026, id="observed-2027-priced-in-2026"),
)


@pytest.fixture(autouse=True)
def prices_follow_the_schedule(settings):
    """Cloud holds the prices of 2026 for these charges until somebody decides
    otherwise. Which instant decides is only seen where nothing is held."""
    settings.PLATFORM_AI_PRICES_AT = None


def set_clock(monkeypatch, instant):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: instant)


def cost_at(instant):
    """The cost of entry()'s tokens at `instant`, priced the way the meter prices."""
    record = harness_usage._authoring_stage_record(
        {
            "stage": "gateway-authoring",
            "models": ["gemini-3.7-flash"],
            "tokens_in": 100_000,
            "tokens_out": 10_000,
            "tokens_cached": 20_000,
        },
        at=instant,
    )
    return record["cost_usd"]


def test_the_price_changes_at_the_cutover():
    # The premise of the tests below: the two instants have different rates.
    assert cost_at(FIRST_2027) == pytest.approx(2 * cost_at(LAST_2026))


def charged(request, events):
    [record] = request.report["records"]
    [event] = events
    assert event.timestamp == request.observed_at
    assert event.amount == record["credits"]
    return record["cost_usd"]


@pytest.mark.parametrize(("observed", "clock"), CROSSINGS)
def test_a_delivered_request_is_priced_when_it_was_observed(
    bound, monkeypatch, django_capture_on_commit_callbacks, observed, clock
):
    attempt, key, _, events, _ = bound
    settle(attempt)
    set_clock(monkeypatch, clock)
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key, timestamp=observed.isoformat())).status_code == 200

    request = HarnessAuthoringRequest.no_workspace_objects.get()
    assert request.observed_at == observed
    usd = charged(request, events)
    assert usd == cost_at(observed)
    assert usd != cost_at(clock)


@pytest.mark.parametrize(("observed", "clock"), CROSSINGS)
def test_a_replayed_request_is_priced_when_it_was_observed(
    bound, monkeypatch, django_capture_on_commit_callbacks, observed, clock
):
    from simulate.services import harness_authoring_meter as meter

    attempt, key, _, events, _ = bound
    settle(attempt)
    # Pricing is unavailable when the request arrives, so it waits for replay.
    set_clock(monkeypatch, observed)
    with monkeypatch.context() as outage:

        def unavailable(*args, **kwargs):
            raise HostedHarnessError("authoring_model_unpriced", "pricing unavailable")

        outage.setattr(harness_usage, "_authoring_stage_record", unavailable)
        with django_capture_on_commit_callbacks(execute=True):
            assert post(entry(key, timestamp=observed.isoformat())).status_code == 200
    request = HarnessAuthoringRequest.no_workspace_objects.get()
    assert request.report is None
    assert events == []

    # The replay runs on the other side of the cutover.
    set_clock(monkeypatch, clock)
    meter.replay_requests(attempt_id=attempt.id)

    request.refresh_from_db()
    assert request.pricing_error == ""
    usd = charged(request, events)
    assert usd == cost_at(observed)
    assert usd != cost_at(clock)


# The harness's own ledger for the attempt has no times, only stage totals.
LEDGER_STAGE = {
    "stage": "author",
    "models": ["gemini-3.7-flash"],
    "tokens_in": 100_000,
    "tokens_out": 10_000,
    "tokens_cached": 20_000,
}


def audited(
    bound, monkeypatch, capture, caplog, *, started, observed, stage, billable=True
):
    """Discrepancy lines for an attempt started at `started` with one gateway
    request per item of `observed`, in that order: an instant, for entry()'s
    tokens, or (instant, changes to entry()). `stage` is None for no ledger."""
    import logging

    from simulate.services import harness_authoring_meter as meter

    attempt, key, _, _, _ = bound
    if not billable:
        type(key)._base_manager.filter(pk=key.pk).update(billable=False)
        key.refresh_from_db()
    type(attempt)._base_manager.filter(pk=attempt.pk).update(created_at=started)
    attempt.refresh_from_db()
    for index, item in enumerate(observed):
        instant, changes = item if isinstance(item, tuple) else (item, {})
        set_clock(monkeypatch, instant)
        log = entry(
            key, request_id=f"request-{index}", timestamp=instant.isoformat(), **changes
        )
        with capture(execute=True):
            assert post(log).status_code == 200
    job = attempt.job
    payload = dict(job.payload or {})
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "harness_spend": {
            "attempts": {
                str(attempt.attempt_number): {"stages": [stage] if stage else []}
            }
        },
    }
    type(job)._base_manager.filter(pk=job.pk).update(payload=payload)
    attempt.job.refresh_from_db()
    caplog.set_level(logging.WARNING, logger=meter.__name__)
    meter.audit_guest_spend(attempt)
    return [
        r for r in caplog.records if "authoring_usage_discrepancy" in r.getMessage()
    ]


def test_an_attempt_across_the_cutover_reporting_its_tokens_is_not_a_discrepancy(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Started in 2026, served in 2027: both sides are priced at the 2026 rate
    # in force at the start, so the ledger's same tokens give the same credits.
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(FIRST_2027,),
        stage=LEDGER_STAGE,
    )
    assert lines == []


@pytest.mark.parametrize(
    ("started", "observed"),
    [
        pytest.param(LAST_2026, (FIRST_2027,), id="across-the-cutover"),
        pytest.param(FIRST_2027, (FIRST_2027,), id="within-2027"),
    ],
)
def test_an_attempt_that_reports_fewer_tokens_than_served_is_a_discrepancy(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog, started, observed
):
    half = {
        **LEDGER_STAGE,
        "tokens_in": 50_000,
        "tokens_out": 5_000,
        "tokens_cached": 10_000,
    }
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=started,
        observed=observed,
        stage=half,
    )
    assert len(lines) == 1


def doubled(stage):
    return {
        **stage,
        **{
            name: 2 * stage[name]
            for name in ("tokens_in", "tokens_out", "tokens_cached")
        },
    }


@pytest.mark.parametrize(
    "observed",
    [
        pytest.param((LAST_2026, FIRST_2027), id="2026-request-first"),
        pytest.param((FIRST_2027, LAST_2026), id="2027-request-first"),
    ],
)
def test_an_honest_ledger_writes_no_line_whatever_the_order_of_requests_across_the_cutover(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog, observed
):
    # The gateway prices one request at each rate; the ledger, with no times,
    # holds both requests' tokens. Whatever order they arrive in, the same
    # tokens priced the same way are equal.
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=observed,
        stage=doubled(LEDGER_STAGE),
    )
    assert lines == []


def test_an_attempt_with_no_gateway_request_writes_no_line(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Nothing was measured, so nothing is under-reported.
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(),
        stage=LEDGER_STAGE,
    )
    assert lines == []


SPIKE_FROM = datetime(2026, 12, 31, 23, 0, tzinfo=UTC)
SPIKE_UNTIL = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)


def test_an_honest_ledger_writes_no_line_with_a_request_inside_a_price_spike(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # The 2027 rate holds only from 23:00 to 23:30, so one request is billed at
    # the high rate between two at the old one. Neither side's rates enter the
    # comparison, so the honest ledger is still equal.
    from agentic_eval.core_evals.run_prompt import model_pricing

    spiked = {}
    for key, rows in model_pricing._PRICE_SCHEDULE.items():
        if key.endswith("gemini-3.7-flash"):
            (first, low), (_, high) = rows
            rows = ((first, low), (SPIKE_FROM, high), (SPIKE_UNTIL, low))
        spiked[key] = rows
    monkeypatch.setattr(model_pricing, "_PRICE_SCHEDULE", spiked)
    inside = datetime(2026, 12, 31, 23, 10, tzinfo=UTC)
    after = datetime(2026, 12, 31, 23, 40, tzinfo=UTC)
    assert cost_at(inside) == pytest.approx(2 * cost_at(after))

    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=datetime(2026, 12, 31, 22, 0, tzinfo=UTC),
        observed=(inside, after),
        stage=doubled(LEDGER_STAGE),
    )
    assert lines == []


def scaled(stage, fraction):
    return {
        **stage,
        **{
            name: int(stage[name] * fraction)
            for name in ("tokens_in", "tokens_out", "tokens_cached")
        },
    }


def test_a_ledger_short_by_a_tenth_across_the_cutover_is_a_discrepancy(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Priced at the dearest instant, the ledger's 90% passed for the 75% the
    # gateway measured at its own rates. Both sides at the start: 90% < 100%.
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(LAST_2026, FIRST_2027),
        stage=scaled(doubled(LEDGER_STAGE), 0.9),
    )
    [line] = lines
    # The compared figures are at the start's rate; the billed total, a third
    # field, is the gateway's own: one request at each rate.
    message = line.getMessage()
    billed = float(message.split("billed_credits=")[1].split()[0])
    measured = float(message.split("measured_credits=")[1].split()[0])
    assert billed == pytest.approx(1.5 * measured)


def fallen(rows):
    """The schedule's two rows with their rates swapped: the price halves at 2027."""
    (first, low), (second, high) = rows
    return ((first, high), (second, low))


def test_a_ledger_short_by_a_tenth_after_a_price_fall_is_a_discrepancy(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Started before the fall, every request after it. Priced at the start, the
    # ledger read the old, higher rate and hid the shortfall.
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(
        model_pricing,
        "_PRICE_SCHEDULE",
        {
            key: fallen(rows) if key.endswith("gemini-3.7-flash") else rows
            for key, rows in model_pricing._PRICE_SCHEDULE.items()
        },
    )
    assert cost_at(LAST_2026) == pytest.approx(2 * cost_at(FIRST_2027))
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(FIRST_2027,),
        stage=scaled(LEDGER_STAGE, 0.9),
    )
    assert len(lines) == 1


ODD = {"prompt_tokens": 1_001, "completion_tokens": 101, "cached_prompt_tokens": 0}


def test_requests_rounded_one_by_one_are_not_a_discrepancy_for_a_ledger_of_their_sum(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Each priced record rounds its input and output cost to six places. Three
    # of these round up together by two millionths of a dollar; one sum per
    # side, priced once, rounds the same numbers the same way.
    instant = datetime(2026, 12, 31, 12, tzinfo=UTC)
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=instant,
        observed=((instant, ODD),) * 3,
        stage={
            **LEDGER_STAGE,
            "tokens_in": 3_003,
            "tokens_out": 303,
            "tokens_cached": 0,
        },
    )
    assert lines == []


def test_input_before_and_output_after_the_cutover_reported_honestly_is_not_a_discrepancy(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Weighting each instant by its share of tokens would price this ledger's
    # output at the 2026 rate the gateway never used for it.
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(
            (
                LAST_2026,
                {
                    "prompt_tokens": 1_000_000,
                    "completion_tokens": 0,
                    "cached_prompt_tokens": 0,
                },
            ),
            (
                FIRST_2027,
                {
                    "prompt_tokens": 0,
                    "completion_tokens": 1_000_000,
                    "cached_prompt_tokens": 0,
                },
            ),
        ),
        stage={
            **LEDGER_STAGE,
            "tokens_in": 1_000_000,
            "tokens_out": 1_000_000,
            "tokens_cached": 0,
        },
    )
    assert lines == []


def test_a_request_from_a_key_that_is_not_billable_is_not_measured(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(LAST_2026,),
        stage=None,
        billable=False,
    )
    assert lines == []


def test_a_gateway_model_unpriced_at_the_start_raises_nothing(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # The request is priced when served; at the attempt's start its model has
    # no price. The audit runs where nothing guards it, so it must not raise.
    real = harness_usage._authoring_stage_record

    def unpriced_at_start(item, at=None):
        if at == LAST_2026:
            raise HostedHarnessError("authoring_model_unpriced", "no price then")
        return real(item, at=at)

    monkeypatch.setattr(harness_usage, "_authoring_stage_record", unpriced_at_start)
    lines = audited(
        bound,
        monkeypatch,
        django_capture_on_commit_callbacks,
        caplog,
        started=LAST_2026,
        observed=(FIRST_2027,),
        stage=LEDGER_STAGE,
    )
    assert lines == []


@pytest.mark.parametrize(
    ("observed", "priced"),
    [(BEFORE_GEMINI_START, False), (AFTER_GEMINI_START, True)],
    ids=["before-the-start", "after-the-start"],
)
def test_a_gemini_2_5_request_is_priced_only_from_the_start(
    bound, monkeypatch, django_capture_on_commit_callbacks, observed, priced
):
    from simulate.services import harness_authoring_meter as meter

    attempt, key, _, events, _ = bound
    settle(attempt)
    set_clock(monkeypatch, observed)
    log = entry(
        key,
        timestamp=observed.isoformat(),
        model="vertex_ai/gemini-2.5-flash",
        resolved_model="gemini-2.5-flash",
    )
    with django_capture_on_commit_callbacks(execute=True):
        assert post(log).status_code == 200

    # A replay after the start must not price a request from before it.
    set_clock(monkeypatch, AFTER_GEMINI_START)
    meter.replay_requests(attempt_id=attempt.id)

    request = HarnessAuthoringRequest.no_workspace_objects.get()
    if priced:
        assert request.pricing_error == ""
        [record] = request.report["records"]
        assert record["cost_usd"] > 0
        # The replay emits the same charge again, under the same request.
        assert {(event.amount, event.timestamp) for event in events} == {
            (record["credits"], observed)
        }
    else:
        assert request.pricing_error == "authoring_model_unpriced"
        assert request.report is None
        assert events == []
