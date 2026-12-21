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
from simulate.tests.test_harness_authoring_meter import entry, post
from simulate.tests.test_harness_usage import hosted_attempt as hosted_attempt

# No ee/cloud billing needed: the charge is checked against the event's own
# credits, so these run in every lane that has ee/.
pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

LAST_2026 = datetime(2026, 12, 31, 23, 59, 58, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
CROSSINGS = (
    # (observed by the gateway, priced by the clock)
    pytest.param(LAST_2026, FIRST_2027, id="observed-2026-priced-in-2027"),
    pytest.param(FIRST_2027, LAST_2026, id="observed-2027-priced-in-2026"),
)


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
    _, key, _, events, _ = bound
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


def audited(bound, monkeypatch, capture, caplog, *, started, observed, stage):
    """Discrepancy lines for an attempt started at `started` with one gateway
    request of entry()'s tokens per instant in `observed`, in that order."""
    import logging

    from simulate.services import harness_authoring_meter as meter

    attempt, key, _, _, _ = bound
    type(attempt)._base_manager.filter(pk=attempt.pk).update(created_at=started)
    attempt.refresh_from_db()
    for index, instant in enumerate(observed):
        set_clock(monkeypatch, instant)
        log = entry(key, request_id=f"request-{index}", timestamp=instant.isoformat())
        with capture(execute=True):
            assert post(log).status_code == 200
    job = attempt.job
    payload = dict(job.payload or {})
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "harness_spend": {
            "attempts": {str(attempt.attempt_number): {"stages": [stage]}}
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
    # Started in 2026, served in 2027: the gateway's request is priced at the
    # 2027 rate, so the ledger's same tokens must be allowed that rate too.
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
def test_requests_on_both_sides_of_the_cutover_reporting_their_tokens_are_not_a_discrepancy(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog, observed
):
    # The gateway prices one request at each rate. The ledger, with no times,
    # holds both requests' tokens; priced at the 2026 start and the 2026
    # request alone it would fall short of the 2027 request's rate.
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


def test_an_attempt_with_no_gateway_request_is_priced_at_its_start(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # Nothing was measured, so nothing is under-reported; the start is the one
    # instant left to price the ledger at.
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


def test_a_request_inside_a_price_spike_counts_even_when_it_is_not_the_latest(
    bound, monkeypatch, django_capture_on_commit_callbacks, caplog
):
    # With one price change the latest request's rate is the highest; here the
    # 2027 rate holds only from 23:00 to 23:30, so the start and the later
    # request both read the 2026 rate and only the 23:10 request reads the high one.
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
