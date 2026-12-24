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
