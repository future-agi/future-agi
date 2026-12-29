"""Harness authoring is priced at the attempt's or turn's start, not the clock.

The pricing clock is held at the last second of 2026 while the attempt or
turn starts at midnight UTC on 1 Jan 2027, so a price read from the clock
shows the 2026 rate and a price read from the start shows the 2027 rate.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from simulate.models import HostedHarnessAttempt
from simulate.services import harness_usage
from simulate.tests.test_harness_usage import _source_generation
from simulate.tests.test_harness_usage import (
    hosted_attempt as hosted_attempt,
)
from simulate.tests.test_harness_usage import (
    metered_attempt as metered_attempt,
)

LAST_2026 = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)
FIRST_2027 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)

# 1M input tokens (800k of them cached) and 100k output tokens of
# gemini-3.7-flash: $0.585 at the 2026 rates, $1.17 at the 2027 rates.
STAGE = {
    "stage": "build-environment",
    "models": ["gemini-3.7-flash"],
    "tokens_in": 1_000_000,
    "tokens_out": 100_000,
    "tokens_cached": 800_000,
}
USD_2026 = 0.585
USD_2027 = 1.17


@pytest.fixture(autouse=True)
def prices_follow_the_schedule(settings):
    """Cloud holds the prices of 2026 for these charges until somebody decides
    otherwise. Which instant decides is only seen where nothing is held."""
    settings.PLATFORM_AI_PRICES_AT = None


@pytest.fixture
def clock_in_2026(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing

    monkeypatch.setattr(model_pricing, "_utcnow", lambda: LAST_2026, raising=False)


def _started_in_2027(attempt):
    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        created_at=FIRST_2027
    )
    attempt.refresh_from_db()
    return attempt


@pytest.mark.django_db
@pytest.mark.requires_ee
@pytest.mark.usefixtures("clock_in_2026")
def test_authoring_usage_is_priced_at_the_attempts_start(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, _events = metered_attempt
    attempt = _started_in_2027(capability.attempt)

    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_authoring_usage(attempt, {"stages": [STAGE]})

    attempt.refresh_from_db()
    [record] = attempt.authoring_usage_report["records"]
    assert record["cost_usd"] == USD_2027


@pytest.mark.django_db
@pytest.mark.requires_ee
@pytest.mark.usefixtures("clock_in_2026")
def test_live_authoring_estimate_is_priced_at_the_attempts_start(
    metered_attempt, monkeypatch
):
    # One credit per US cent, so the estimate shows the dollars it was priced at
    # without the cloud billing catalogue.
    monkeypatch.setattr(
        harness_usage, "rl_environment_credits_for_usd", lambda usd: float(usd) * 100
    )
    capability, _events = metered_attempt
    attempt = _started_in_2027(capability.attempt)
    job = attempt.job
    job.payload["metadata"] = {
        "harness_spend": {
            "attempts": {str(attempt.attempt_number): {"stages": [STAGE]}}
        }
    }
    job.save(update_fields=["payload"])

    consumption = harness_usage.harness_consumption(job)

    assert consumption["ai_credits"] == pytest.approx(USD_2027 * 100)


@pytest.mark.requires_ee
@pytest.mark.usefixtures("clock_in_2026")
def test_builder_turn_is_priced_at_the_turns_start(monkeypatch):
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    turn = SimpleNamespace(
        command_message_id=uuid4(),
        created_at=FIRST_2027,
        usage={
            "tokens_in": STAGE["tokens_in"],
            "tokens_out": STAGE["tokens_out"],
            "tokens_cached": STAGE["tokens_cached"],
            "models": STAGE["models"],
        },
    )

    report = harness_usage._builder_turn_report(turn)

    [record] = report["records"]
    assert record["cost_usd"] == USD_2027


# Recorders with no attempt to date them price at the instant their events are
# dated, read once. The pricing clock reads after the price change while the
# wall clock is held before it, so a price and a date from two clock reads
# fall either side of it.
AFTER_THE_CHANGE = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
BEFORE_THE_CHANGE = datetime(2026, 12, 31, 23, 0, 0, tzinfo=UTC)


@pytest.fixture
def events(monkeypatch):
    from agentic_eval.core_evals.run_prompt import model_pricing
    from ee.usage.services import emitter

    emitted = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", emitted.append)
    monkeypatch.setattr(model_pricing, "_utcnow", lambda: AFTER_THE_CHANGE)
    monkeypatch.setattr(harness_usage.timezone, "now", lambda: BEFORE_THE_CHANGE)
    return emitted


def _stage(name):
    return {**STAGE, "stage": name}


def _credits_at(stage, at):
    # Compared with credits from the same conversion, so the result holds
    # with or without the cloud billing catalogue.
    return harness_usage._authoring_stage_record(stage, at=at)["credits"]


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_a_reading_is_priced_at_the_instant_its_events_are_dated(events, settings):
    settings.HARNESS_AGENT_READING_CHARGE_ENABLED = True
    stages = [_stage("understand-agent"), _stage("write-checks")]

    harness_usage.record_agent_reading_usage(
        organization_id=uuid4(),
        workspace_id=None,
        subject_id=uuid4(),
        run_id=uuid4(),
        purpose="agent",
        spend={"stages": stages},
    )

    assert [event.timestamp for event in events] == [BEFORE_THE_CHANGE] * 2
    for event, stage in zip(events, stages, strict=True):
        assert event.amount == pytest.approx(_credits_at(stage, event.timestamp))
    assert _credits_at(stages[0], BEFORE_THE_CHANGE) != _credits_at(
        stages[0], AFTER_THE_CHANGE
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_a_source_generation_is_priced_at_the_instant_its_events_are_dated(
    events, hosted_attempt
):
    job = hosted_attempt.attempt.job
    stage = _stage("reviewed-append")

    harness_usage.record_source_generation_usage(
        _source_generation(job),
        job,
        attempt_index=1,
        spend={"stages": [stage]},
        model="gemini-3.7-flash",
    )

    (event,) = events
    assert event.timestamp == BEFORE_THE_CHANGE
    assert event.amount == pytest.approx(_credits_at(stage, event.timestamp))
    assert _credits_at(stage, BEFORE_THE_CHANGE) != _credits_at(stage, AFTER_THE_CHANGE)
