from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4, uuid5

import pytest
from rest_framework.test import APIClient

from simulate.models import (
    HarnessSourceReview,
    HarnessSourceScenarioGeneration,
    HostedHarnessJob,
    HostedHarnessReceipt,
)
from simulate.services import harness_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    provision_scenarios,
    record_cleanup,
    register_attempt,
)
from simulate.services.hosted_harness_gateway import _read_harness_spend
from simulate.services.hosted_sandbox import SandboxFileNotFoundError
from simulate.tests.sandbox_reads import reading_exec
from simulate.tests.test_hosted_harness_channels import BASE, _headers, _payload
from simulate.tests.test_reading_charge_ledger import _credits
from simulate.tests.test_reading_charge_ledger import (  # noqa: F401
    catalog_rl_rate as catalog_rl_rate,
)
from tfc.ee_loader import has_ee

# Credit amounts come from billing.yaml, which ships only with the private
# cloud overlay (ee/cloud); without it BillingConfig falls open to empty
# defaults and prices differently.
requires_cloud_billing = pytest.mark.skipif(
    not has_ee("ee.cloud"), reason="requires ee/cloud billing.yaml (OSS lane)"
)

# The authoring stages below at gemini-3.7-flash's list price, in US dollars:
# 200k uncached and 800k cached input tokens and 100k output tokens are $0.585
# (test_model_pricing.py prices the same counts per thousand), and a second
# attempt with 200k output tokens adds $0.96.
ONE_STAGE_USD = Decimal("0.585")
TWO_ATTEMPTS_USD = Decimal("1.545")

# The credits each is charged at the test catalog's rate (see catalog_rl_rate).
ONE_STAGE_CREDITS = float(_credits(ONE_STAGE_USD))
TWO_ATTEMPTS_CREDITS = float(_credits(TWO_ATTEMPTS_USD))

# Usage is priced at the start of its attempt or turn, which is the real time
# in these tests, and gemini-3.7-flash's price doubles on 1 Jan 2027. These
# tests are about credits at the 2026 list price, so every price read is held
# in 2026; which price is in force when is tested in
# agentic_eval/core_evals/run_prompt/tests/test_price_schedule.py.
PRICED_AT = datetime(2026, 6, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def priced_in_2026(monkeypatch):
    from agentic_eval.core_evals.fi_utils import token_count_helper
    from agentic_eval.core_evals.run_prompt import model_pricing

    get_pricing = model_pricing.get_model_pricing
    total_cost = token_count_helper.calculate_total_cost
    monkeypatch.setattr(
        model_pricing,
        "get_model_pricing",
        lambda model_name, at=None: get_pricing(model_name, at=PRICED_AT),
    )
    monkeypatch.setattr(
        token_count_helper,
        "calculate_total_cost",
        lambda *args, at=None, **kwargs: total_cost(*args, at=PRICED_AT, **kwargs),
    )


@pytest.fixture
def hosted_attempt(organization):
    job, _ = create_hosted_job(organization, _payload(), idempotency_key=str(uuid4()))
    return register_attempt(job.id, endpoint_base_url="https://platform.example")


@pytest.fixture
def metered_attempt(hosted_attempt, monkeypatch):
    from ee.usage.services import emitter
    from simulate.tasks.hosted_harness_usage import seal_hosted_harness_usage

    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    # Cleanup enqueues the seal after commit; run it inline so these tests see its events.
    monkeypatch.setattr(
        seal_hosted_harness_usage,
        "apply_async",
        lambda args, **_: seal_hosted_harness_usage._original_func(*args),
    )
    return hosted_attempt, events


@pytest.mark.django_db
def test_oss_hosted_authoring_usage_is_free(hosted_attempt, monkeypatch):
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)

    assert harness_usage.check_harness_action(
        str(hosted_attempt.attempt.job.organization_id), "harness_authoring"
    ) == {"allowed": True}
    harness_usage.record_harness_authoring_usage(
        hosted_attempt.attempt,
        {
            "stages": [
                {
                    "stage": "understand-agent",
                    "models": ["gemini-3.7-flash"],
                    "tokens_in": 1,
                    "tokens_out": 1,
                }
            ]
        },
    )

    hosted_attempt.attempt.refresh_from_db()
    assert hosted_attempt.attempt.authoring_usage_report is None


def _record(
    action="text_call",
    *,
    amount=1,
    funding="platform",
    outcome="completed",
    failure_domain=None,
    occurred_at=None,
):
    record = {
        "id": str(uuid4()),
        "action": action,
        "scenario_key": "case-one",
        "amount": amount,
        "funding": funding,
        "occurred_at": occurred_at or datetime.now(UTC).isoformat(),
        "outcome": outcome,
    }
    if failure_domain is not None:
        record["failure_domain"] = failure_domain
    return record


def _report(records):
    return {
        "schema_version": "futureagi.harness-usage.v1",
        "operation": "report",
        "records": records,
    }


def _receipt(attempt, *, failure_domain="simulator", started=True):
    registration = attempt.job.scenario_registrations.get()
    return HostedHarnessReceipt.objects.create(
        job=attempt.job,
        attempt=attempt,
        scenario=registration,
        attempt_number=attempt.attempt_number,
        status="errored",
        digest="sha256:" + "0" * 64,
        body={
            "call": {"duration_ms": 15000} if started else None,
            "failure": {"domain": failure_domain, "code": "run_failed"},
        },
    )


def _provision(attempt):
    provision_scenarios(
        attempt,
        {
            "name": "Usage suite",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": "case-one",
                    "name": "Caller",
                    "situation": "Ask",
                    "outcome": "Answer",
                }
            ],
        },
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.usefixtures("catalog_rl_rate")
def test_authoring_tokens_become_deterministic_ai_credit_events(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    spend = {
        "stages": [
            {
                "stage": "build-environment",
                "models": ["gemini-3.7-flash"],
                "tokens_in": 1_000_000,
                "tokens_out": 100_000,
                "tokens_cached": 800_000,
            }
        ]
    }
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_authoring_usage(capability.attempt, spend)
        harness_usage.record_harness_authoring_usage(capability.attempt, spend)

    assert len(events) == 2
    assert events[0].event_id == events[1].event_id
    assert events[0].event_type == "harness_authoring"
    assert events[0].amount == pytest.approx(ONE_STAGE_CREDITS)
    assert events[0].properties["model"] == "gemini-3.7-flash"
    assert events[0].properties["cached_input_tokens"] == 800_000
    capability.attempt.job.refresh_from_db()
    assert harness_usage.harness_consumption(capability.attempt.job)[
        "ai_credits"
    ] == pytest.approx(ONE_STAGE_CREDITS)


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_saved_simulation_run_does_not_rebill_authoring(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    job = capability.attempt.job
    job.payload["metadata"] = {
        "simulation_only": True,
        "harness_spend": {
            "attempts": {
                "1": {
                    "stages": [
                        {
                            "stage": "build-environment",
                            "models": ["gemini-3.7-flash"],
                            "tokens_in": 1_000_000,
                            "tokens_out": 100_000,
                        }
                    ]
                }
            }
        },
    }
    job.save(update_fields=["payload"])
    capability.attempt.cleanup_verified_at = datetime.now(UTC)
    capability.attempt.sandbox_runtime = {"seconds": 10}
    capability.attempt.save(update_fields=["cleanup_verified_at", "sandbox_runtime"])

    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.replay_harness_usage(capability.attempt)

    capability.attempt.refresh_from_db()
    job.refresh_from_db()
    assert capability.attempt.authoring_usage_report is None
    assert events == []
    assert harness_usage.harness_consumption(job)["ai_credits"] == 0


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.usefixtures("catalog_rl_rate")
def test_live_authoring_estimates_refresh_without_charging_or_double_counting(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    job = capability.attempt.job
    first_stage = {
        "stage": "understand-agent",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1_000_000,
        "tokens_out": 100_000,
        "tokens_cached": 800_000,
    }
    first_spend = {"stages": [first_stage]}
    job.payload["metadata"] = {
        "harness_spend": {"attempts": {"1": first_spend}},
    }
    job.save(update_fields=["payload"])

    consumption = harness_usage.harness_consumption(job)
    assert consumption["ai_credits"] == pytest.approx(ONE_STAGE_CREDITS)
    assert events == []

    second = register_attempt(job.id, endpoint_base_url="https://platform.example")
    second_spend = {"stages": [{**first_stage, "tokens_out": 200_000}]}
    job.refresh_from_db()
    job.payload["metadata"]["harness_spend"]["attempts"]["2"] = second_spend
    job.save(update_fields=["payload"])
    assert harness_usage.harness_consumption(job)["ai_credits"] == pytest.approx(
        TWO_ATTEMPTS_CREDITS
    )
    assert events == []

    with django_capture_on_commit_callbacks(execute=True):
        record_cleanup(capability.attempt.id, provider_ref="", verified_absent=True)
    job.refresh_from_db()
    consumption = harness_usage.harness_consumption(job)
    assert consumption["ai_credits"] == pytest.approx(TWO_ATTEMPTS_CREDITS)

    with django_capture_on_commit_callbacks(execute=True):
        record_cleanup(second.attempt.id, provider_ref="", verified_absent=True)
    job.refresh_from_db()
    consumption = harness_usage.harness_consumption(job)
    assert consumption["ai_credits"] == pytest.approx(TWO_ATTEMPTS_CREDITS)
    assert sum(event.amount for event in events) == pytest.approx(TWO_ATTEMPTS_CREDITS)
    register_attempt(job.id, endpoint_base_url="https://platform.example")
    job.refresh_from_db()
    job.payload["metadata"]["harness_spend"]["attempts"]["3"] = {
        "stages": [
            {
                "stage": "understand-agent",
                "models": ["not-a-priced-model"],
                "tokens_in": 1000,
                "tokens_out": 100,
            }
        ]
    }
    job.save(update_fields=["payload"])
    assert harness_usage.harness_consumption(job)["ai_credits"] is None


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_unpriceable_live_authoring_is_unavailable_not_zero(metered_attempt):
    capability, events = metered_attempt
    job = capability.attempt.job
    job.payload["metadata"] = {
        "harness_spend": {
            "attempts": {
                "1": {
                    "stages": [
                        {
                            "stage": "understand-agent",
                            "models": ["not-a-priced-model"],
                            "tokens_in": 1000,
                            "tokens_out": 100,
                        }
                    ],
                },
            },
        },
    }
    consumption = harness_usage.harness_consumption(job)
    assert consumption["ai_credits"] is None
    assert events == []


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.usefixtures("catalog_rl_rate")
def test_a_build_run_as_a_chat_turn_bills_the_chats_ledger_at_cleanup(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    ledger = {
        "schema": "futureagi.harness-spend.v1",
        "total_usd": 0.42,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "builder",
                "usd": 0.42,
                "turns": 3,
                "models": ["gemini-3.7-flash"],
                "tokens_in": 1_000_000,
                "tokens_out": 100_000,
                "tokens_cached": 800_000,
            }
        ],
    }
    files = {"/work/builder-cost.json": json.dumps(ledger).encode()}

    # A build runs as a chat turn: its sandbox holds the chat's ledger and no cost.json.
    _read_harness_spend(
        attempt, SimpleNamespace(process=SimpleNamespace(exec=reading_exec(files)))
    )
    with django_capture_on_commit_callbacks(execute=True):
        record_cleanup(attempt.id, provider_ref="", verified_absent=True)

    assert [(event.event_type, event.properties["model"]) for event in events] == [
        ("harness_authoring", "gemini-3.7-flash")
    ]
    assert events[0].amount == pytest.approx(ONE_STAGE_CREDITS)


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_cleanup_finalizes_when_live_authoring_is_unpriced(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    job = capability.attempt.job
    job.payload["metadata"] = {
        "harness_spend": {
            "attempts": {
                "1": {
                    "stages": [
                        {
                            "stage": "understand-agent",
                            "models": ["not-a-priced-model"],
                            "tokens_in": 1000,
                            "tokens_out": 100,
                        }
                    ]
                }
            }
        }
    }
    job.save(update_fields=["payload"])

    with django_capture_on_commit_callbacks(execute=True):
        record_cleanup(
            capability.attempt.id,
            provider_ref="",
            verified_absent=True,
        )

    capability.attempt.refresh_from_db()
    job.refresh_from_db()
    assert capability.attempt.cleanup_verified_at is not None
    assert job.state == job.State.FAILED
    assert events == []


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_cleanup_seals_measured_calls_through_the_backend_job(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    record = _record("voice_call", amount=2)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(attempt, _report([record]))
    _receipt(attempt)
    assert events == []

    with django_capture_on_commit_callbacks(execute=True):
        record_cleanup(attempt.id, provider_ref="", verified_absent=True)

    assert [(event.event_type, float(event.amount)) for event in events] == [
        ("voice_call", 2.0)
    ]
    assert events[0].event_id == str(uuid5(attempt.id, record["id"]))


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_stale_snapshot_cannot_erase_or_change_finalized_usage(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, _ = metered_attempt
    first, second = _record(), _record()
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(capability.attempt, _report([first, second]))
        harness_usage.record_harness_usage(capability.attempt, _report([first]))
    capability.attempt.refresh_from_db()
    stored = capability.attempt.usage_report
    assert stored["records"] == [first, second]
    with pytest.raises(HostedHarnessError, match="cannot change"):
        harness_usage.record_harness_usage(
            capability.attempt, _report([{**first, "amount": 2}, second])
        )


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_receipt_replay_bills_platform_text_and_all_voice_minutes(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    records = [
        _record("text_call", amount=200, funding="customer"),
        _record("text_call", amount=35),
        _record("voice_call", amount=0.25, funding="customer"),
        _record("voice_call", amount=2),
    ]
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(attempt, _report(records))
    assert events == []

    _receipt(attempt)
    harness_usage.replay_harness_usage(attempt)

    assert {(event.event_type, float(event.amount)) for event in events} == {
        ("text_call", 200.0),
        ("text_call", 35.0),
        ("voice_call", 0.25),
        ("voice_call", 2.0),
    }
    attempt.job.refresh_from_db()
    assert harness_usage.harness_consumption(attempt.job) == {
        "text_sim_tokens": 235,
        "voice_sim_minutes": 2.25,
        "ai_credits": 0,
        "sandbox_seconds": 0,
    }


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_infrastructure_receipt_does_not_bill_measured_call(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(
            attempt,
            _report(
                [
                    _record(
                        "voice_call",
                        amount=0.25,
                        outcome="failed",
                        failure_domain="infrastructure",
                    )
                ]
            ),
        )
    _receipt(attempt, failure_domain="infrastructure")

    harness_usage.replay_harness_usage(attempt)

    assert events == []
    attempt.job.refresh_from_db()
    assert harness_usage.harness_consumption(attempt.job)["voice_sim_minutes"] == 0


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_infrastructure_receipt_does_not_bill_completed_record(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(
            attempt,
            _report([_record("voice_call", amount=0.25, outcome="completed")]),
        )
    _receipt(attempt, failure_domain="infrastructure")

    harness_usage.replay_harness_usage(attempt)

    assert events == []
    attempt.job.refresh_from_db()
    assert harness_usage.harness_consumption(attempt.job)["voice_sim_minutes"] == 0


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_simulator_failure_remains_billable_as_measured_usage(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(
            attempt,
            _report(
                [
                    _record(
                        "voice_call",
                        amount=0.25,
                        outcome="failed",
                        failure_domain="simulator",
                    )
                ]
            ),
        )
    _receipt(attempt, failure_domain="simulator")

    harness_usage.replay_harness_usage(attempt)

    assert {(event.event_type, float(event.amount)) for event in events} == {
        ("voice_call", 0.25)
    }


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_a_call_that_never_started_is_not_billed_whatever_the_domain(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(
            attempt,
            _report(
                [
                    _record(
                        "voice_call",
                        amount=0.25,
                        outcome="failed",
                        failure_domain="simulator",
                    )
                ]
            ),
        )
    # The simulator's setup broke before the call started: billable domain, no call.
    _receipt(attempt, failure_domain="simulator", started=False)

    harness_usage.replay_harness_usage(attempt)

    assert events == []


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_guest_usage_timestamp_is_clamped_to_attempt_window(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    attempt = capability.attempt
    _provision(attempt)
    occurred_at = (attempt.created_at - timedelta(days=30)).isoformat()
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(
            attempt,
            _report([_record("voice_call", amount=0.25, occurred_at=occurred_at)]),
        )
    _receipt(attempt)

    harness_usage.replay_harness_usage(attempt)

    assert len(events) == 1
    assert events[0].timestamp == attempt.created_at


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_retried_receipt_history_keeps_prior_attempt_usage_billable(
    metered_attempt, django_capture_on_commit_callbacks
):
    capability, events = metered_attempt
    first = capability.attempt
    _provision(first)
    record = _record("voice_call", amount=2)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_harness_usage(first, _report([record]))
    receipt = _receipt(first)

    second = register_attempt(
        first.job_id, endpoint_base_url="https://platform.example"
    )
    first.refresh_from_db()
    first.receipt_history = {
        "case-one": {
            "status": receipt.status,
            "body": receipt.body,
            "attempt_number": receipt.attempt_number,
            "digest": receipt.digest,
        }
    }
    first.save(update_fields=["receipt_history", "updated_at"])
    receipt.attempt = second.attempt
    receipt.attempt_number = second.attempt.attempt_number
    receipt.save(update_fields=["attempt", "attempt_number", "updated_at"])

    harness_usage.replay_harness_usage(first)

    assert {(event.event_type, float(event.amount)) for event in events} == {
        ("voice_call", 2.0)
    }


@pytest.mark.django_db
def test_sandbox_runtime_stops_at_verified_teardown_without_billing(
    hosted_attempt, monkeypatch
):
    capability, events = hosted_attempt, []
    started = datetime.now(UTC)
    moment = [started]
    monkeypatch.setattr(harness_usage.timezone, "now", lambda: moment[0])
    harness_usage.record_sandbox_runtime(capability.attempt, started=True)
    moment[0] = started + timedelta(seconds=30)
    harness_usage.record_sandbox_runtime(capability.attempt)
    moment[0] = started + timedelta(seconds=60)
    harness_usage.record_sandbox_runtime(capability.attempt, final=True)
    moment[0] = started + timedelta(seconds=90)
    harness_usage.record_sandbox_runtime(capability.attempt)

    capability.attempt.job.refresh_from_db()
    assert (
        harness_usage.harness_consumption(capability.attempt.job)["sandbox_seconds"]
        == 60
    )
    assert events == []


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_usage_refusal_preserves_budget_dimension_without_starting_work(
    metered_attempt, monkeypatch
):
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    capability, events = metered_attempt
    monkeypatch.setattr(
        metering,
        "check_usage",
        lambda *args: CheckResult(
            allowed=False,
            error_code="BUDGET_PAUSED",
            dimension="voice_sim_minutes",
            reason="Usage paused — you set a budget limit for voice_sim_minutes",
        ),
    )
    response = APIClient().post(
        f"{BASE}/{capability.attempt.id}/usage/",
        {"operation": "check", "action": "voice_call"},
        format="json",
        **_headers(capability),
    )
    assert response.status_code == 402
    body = response.json()
    assert body["error_code"] == "BUDGET_PAUSED"
    assert body["dimension"] == "voice_sim_minutes"
    assert events == []
    assert not capability.attempt.job.scenario_registrations.exists()


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_successful_admission_clears_persisted_budget_refusal(
    metered_attempt, monkeypatch
):
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    capability, _ = metered_attempt
    decisions = iter(
        [
            CheckResult(
                allowed=False,
                error_code="BUDGET_PAUSED",
                dimension="text_sim_tokens",
                reason="Paused",
            ),
            CheckResult(allowed=True, dimension="text_sim_tokens"),
        ]
    )
    monkeypatch.setattr(metering, "check_usage", lambda *args: next(decisions))
    assert not harness_usage.check_harness_usage(capability.attempt, "text_call")[
        "allowed"
    ]
    capability.attempt.job.refresh_from_db()
    assert (
        capability.attempt.job.payload["metadata"]["usage_limit"]["error_code"]
        == "BUDGET_PAUSED"
    )
    assert harness_usage.check_harness_usage(capability.attempt, "text_call")["allowed"]
    capability.attempt.job.refresh_from_db()
    assert "usage_limit" not in capability.attempt.job.payload["metadata"]


@pytest.fixture
def required_actions(monkeypatch):
    actions = []
    monkeypatch.setattr(
        harness_usage,
        "_require_harness_action",
        lambda organization_id, action: actions.append(action),
    )
    return actions


@pytest.mark.parametrize(
    ("agent", "metadata", "expected"),
    [
        ({"connector": "phone"}, {}, ["harness_authoring", "voice_call"]),
        ({"connector": "livekit"}, {}, ["harness_authoring", "voice_call"]),
        ({"connector": "retell_chat"}, {}, ["harness_authoring", "text_call"]),
        (
            {"connector": "auto"},
            {"modality": "voice"},
            ["harness_authoring", "voice_call"],
        ),
        ({"connector": "auto"}, {}, ["harness_authoring"]),
        ({}, {}, ["harness_authoring"]),
    ],
)
def test_run_usage_checks_the_rail_the_connector_names(
    required_actions, agent, metadata, expected
):
    harness_usage.require_harness_run_usage(
        "org-1", {"agent": agent, "metadata": metadata}
    )

    assert required_actions == expected


@pytest.mark.parametrize(
    ("payload", "detected", "expected"),
    [
        ({"agent": {"connector": "auto"}}, ["livekit"], ["voice_call"]),
        ({"agent": {"connector": "auto"}}, ["phone", "openai"], ["voice_call"]),
        ({"agent": {"connector": "auto"}}, ["openai"], []),
        ({"agent": {"connector": "auto"}}, [], []),
        (
            {"agent": {"connector": "auto"}, "metadata": {"modality": "text"}},
            ["livekit"],
            [],
        ),
        ({"agent": {"connector": "livekit"}}, ["livekit"], []),
        ({}, ["livekit"], []),
    ],
)
def test_source_scan_checks_voice_minutes_only_for_an_undecided_source(
    required_actions, payload, detected, expected
):
    harness_usage.require_harness_source_call_usage("org-1", payload, detected)

    assert required_actions == expected


@pytest.mark.django_db
def test_selected_run_checks_the_rail_of_the_authored_modality(
    hosted_attempt, required_actions
):
    job = hosted_attempt.attempt.job

    harness_usage.require_harness_call_usage(job)
    assert required_actions == ["text_call"]

    job.stage_outputs = [{"kind": "contract", "data": {"modality": "voice"}}]
    job.save(update_fields=["stage_outputs", "updated_at"])
    required_actions.clear()

    harness_usage.require_harness_call_usage(job)
    assert required_actions == ["voice_call"]


@pytest.mark.django_db
def test_selected_run_reads_the_modality_past_malformed_contract_outputs(
    hosted_attempt, required_actions
):
    job = hosted_attempt.attempt.job
    job.stage_outputs = [
        None,
        "contract",
        {"kind": "contract"},
        {"kind": "contract", "data": "voice"},
        {"kind": "contract", "data": {"modality": "VOICE"}},
    ]
    job.save(update_fields=["stage_outputs", "updated_at"])

    harness_usage.require_harness_call_usage(job)

    assert required_actions == ["voice_call"]


@pytest.mark.django_db
def test_oss_call_and_source_usage_checks_never_refuse(hosted_attempt, monkeypatch):
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)
    job = hosted_attempt.attempt.job
    organization_id = str(job.organization_id)
    job.stage_outputs = [{"kind": "contract", "data": {"modality": "voice"}}]
    job.save(update_fields=["stage_outputs", "updated_at"])

    harness_usage.require_harness_call_usage(job)
    harness_usage.require_harness_source_call_usage(
        organization_id, {"agent": {"connector": "auto"}}, ["livekit"]
    )
    harness_usage.require_harness_run_usage(
        organization_id, {"agent": {"connector": "phone"}}
    )

    assert harness_usage.check_harness_action(organization_id, "voice_call") == {
        "allowed": True
    }


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
@pytest.mark.parametrize("complete", [True, False, None])
def test_a_reading_bill_says_whether_it_holds_every_turn(
    monkeypatch, settings, complete
):
    from ee.usage.services import emitter

    settings.HARNESS_AGENT_READING_CHARGE_ENABLED = True
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    spend = {
        "stages": [
            {
                "stage": "understanding-agent",
                "models": ["gemini-3.7-flash"],
                "tokens_in": 1_000_000,
                "tokens_out": 100_000,
                "tokens_cached": 0,
            }
        ]
    }
    if complete is not None:
        spend["complete"] = complete

    harness_usage.record_agent_reading_usage(
        organization_id=uuid4(),
        workspace_id=None,
        subject_id=uuid4(),
        run_id=uuid4(),
        purpose="agent",
        spend=spend,
    )

    assert len(events) == 1
    assert events[0].properties["source"] == "agent_reading"
    assert events[0].properties["complete"] is complete


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_every_attempt_at_one_reading_is_one_charge(monkeypatch, settings):
    from ee.usage.services import emitter

    settings.HARNESS_AGENT_READING_CHARGE_ENABLED = True
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    spend = {
        "stages": [
            {
                "stage": "understanding-agent",
                "models": ["gemini-3.7-flash"],
                "tokens_in": 1_000_000,
                "tokens_out": 100_000,
                "tokens_cached": 0,
            }
        ]
    }
    subject_id, first_run, retried_run = uuid4(), uuid4(), uuid4()

    for run_id in (first_run, first_run, retried_run):
        harness_usage.record_agent_reading_usage(
            organization_id=uuid4(),
            workspace_id=None,
            subject_id=subject_id,
            run_id=str(run_id),
            purpose="agent",
            spend=spend,
        )

    # The run id is new on each attempt; the charge's key is not. The ledger keeps
    # one charge per key, so the replay and the retry add nothing.
    key = str(uuid5(subject_id, "reading:agent:understanding-agent"))
    assert [event.event_id for event in events] == [key, key, key]
    assert {event.properties["source_id"] for event in events} == {str(subject_id)}
    assert [event.properties["reading_run_id"] for event in events] == [
        str(first_run),
        str(first_run),
        str(retried_run),
    ]


@pytest.mark.django_db
@pytest.mark.requires_ee
@requires_cloud_billing
def test_a_scan_and_an_agent_reading_of_one_subject_are_two_charges(
    monkeypatch, settings
):
    from ee.usage.services import emitter

    settings.HARNESS_AGENT_READING_CHARGE_ENABLED = True
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    stage = {
        "stage": "understanding-agent",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1_000,
        "tokens_out": 100,
        "tokens_cached": 0,
    }
    subject_id = uuid4()

    for purpose in ("agent", "scan"):
        harness_usage.record_agent_reading_usage(
            organization_id=uuid4(),
            workspace_id=None,
            subject_id=subject_id,
            run_id=str(uuid4()),
            purpose=purpose,
            spend={"stages": [dict(stage)]},
        )

    assert len({event.event_id for event in events}) == 2
    assert [event.properties["reading_purpose"] for event in events] == [
        "agent",
        "scan",
    ]


def test_a_reading_that_reports_a_stage_twice_is_refused(monkeypatch, settings):
    from ee.usage.services import emitter

    settings.HARNESS_AGENT_READING_CHARGE_ENABLED = True
    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    stage = {
        "stage": "understanding-agent",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1_000,
        "tokens_out": 100,
        "tokens_cached": 0,
    }

    with pytest.raises(HostedHarnessError) as refused:
        harness_usage.record_agent_reading_usage(
            organization_id=uuid4(),
            workspace_id=None,
            subject_id=uuid4(),
            run_id=str(uuid4()),
            purpose="agent",
            spend={"stages": [stage, dict(stage)]},
        )

    assert refused.value.code == "reading_usage_invalid"
    assert events == []


@pytest.mark.django_db
def test_sandbox_runtime_metadata_keys_do_not_break_consumption_or_invent_start(
    hosted_attempt, monkeypatch
):
    attempt = hosted_attempt.attempt
    job = attempt.job
    attempt.sandbox_runtime = {
        "diagnostics_content_sha256": "abc123",
        "entrypoint_command_id": "cmd-1",
    }
    attempt.save(update_fields=["sandbox_runtime", "updated_at"])

    assert harness_usage.harness_consumption(job) is None

    harness_usage.record_sandbox_runtime(attempt)
    attempt.refresh_from_db()
    assert "started_at" not in (attempt.sandbox_runtime or {})
    assert attempt.sandbox_runtime["diagnostics_content_sha256"] == "abc123"
    assert attempt.sandbox_runtime["entrypoint_command_id"] == "cmd-1"

    payload = dict(job.payload or {})
    metadata = dict(payload.get("metadata") or {})
    metadata["sandbox_runtime"] = {str(attempt.id): {"seconds": 42.5}}
    payload["metadata"] = metadata
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])

    assert harness_usage.harness_consumption(job)["sandbox_seconds"] == 42.5

    started = datetime.now(UTC)
    monkeypatch.setattr(harness_usage.timezone, "now", lambda: started)
    harness_usage.record_sandbox_runtime(attempt, started=True)
    attempt.refresh_from_db()
    assert attempt.sandbox_runtime["started_at"] == started.isoformat()
    assert attempt.sandbox_runtime["diagnostics_content_sha256"] == "abc123"
    assert attempt.sandbox_runtime["entrypoint_command_id"] == "cmd-1"


@pytest.mark.django_db
@pytest.mark.parametrize("ended", [False, True])
def test_sandbox_tick_stops_a_run_whose_spend_cannot_be_priced(
    hosted_attempt, monkeypatch, django_capture_on_commit_callbacks, ended
):
    def unpriced(_job):
        raise RuntimeError("billing database unavailable")

    attempt, canceled = hosted_attempt.attempt, []
    HostedHarnessJob.no_workspace_objects.filter(id=attempt.job_id).update(
        max_credits=100
    )
    moment = [datetime.now(UTC)]
    monkeypatch.setattr(harness_usage.timezone, "now", lambda: moment[0])
    monkeypatch.setattr(harness_usage, "is_cloud_billing_active", lambda: True)
    monkeypatch.setattr(harness_usage, "provisional_sim_usd", unpriced)
    monkeypatch.setattr(
        harness_usage, "flush_pending_sandbox_runtime_events", lambda _attempt_id: 0
    )
    monkeypatch.setattr(
        harness_usage, "_cancel_sandbox_workflow_after_credit_cap", canceled.append
    )
    harness_usage.record_sandbox_runtime(attempt, started=True)
    type(attempt).no_workspace_objects.filter(id=attempt.id).update(
        terminal_event_received=ended
    )

    moment[0] += timedelta(seconds=30)
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.record_sandbox_runtime(attempt)

    job = HostedHarnessJob.no_workspace_objects.get(id=attempt.job_id)
    refusal = job.payload["metadata"].get("usage_limit") or {}
    # A run that has ended by itself has nothing left to stop.
    assert canceled == ([] if ended else [str(job.id)])
    assert (job.cancel_requested_at is None) is ended
    assert refusal.get("error_code") == (None if ended else "usage_check_failed")
    # The customer's limit was not reached, and the run does not say that it was.
    assert job.limit_reached_at is None


@pytest.mark.django_db
def test_record_harness_usage_skips_redundant_save_and_syncs_attempt_in_memory(
    hosted_attempt,
):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    attempt = hosted_attempt.attempt
    report = {
        "schema_version": "1",
        "records": [
            {
                "id": "rec-1",
                "action": "text_call",
                "amount": 100,
                "unit": "tokens",
            }
        ],
    }

    first = harness_usage.record_harness_usage(attempt, report, emit=False)
    assert first == {"accepted": True}
    assert attempt.usage_report is not None
    assert len(attempt.usage_report["records"]) == 1

    with CaptureQueriesContext(connection) as queries:
        second = harness_usage.record_harness_usage(attempt, report, emit=False)

    assert second == {"accepted": True}
    updates = [
        q["sql"] for q in queries if q["sql"].lstrip().upper().startswith("UPDATE")
    ]
    assert updates == []


def _source_generation(job):
    review = HarnessSourceReview.objects.create(
        organization=job.organization,
        workspace=job.workspace,
        owner=job,
        owner_kind=HarnessSourceReview.Owner.ENVIRONMENT,
        state=HarnessSourceReview.State.ACCEPTED,
        basis={},
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    return HarnessSourceScenarioGeneration.objects.create(
        review=review,
        requested_count=1,
        source_digest="sha256:" + "a" * 64,
        basis={},
    )


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_source_generation_usage_prices_alk_stages_idempotently_and_persists(
    hosted_attempt, monkeypatch
):
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    job = hosted_attempt.attempt.job
    generation = _source_generation(job)

    stage_one = {
        "stage": "reviewed-append",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 1_000_000,
        "tokens_out": 100_000,
        "tokens_cached": 800_000,
    }
    stage_two = {
        "stage": "reviewed-append",
        "models": ["gemini-3.7-flash"],
        "tokens_in": 500_000,
        "tokens_out": 50_000,
        "tokens_cached": 0,
    }
    expected_one = harness_usage._authoring_stage_record(stage_one)
    expected_two = harness_usage._authoring_stage_record(stage_two)
    assert expected_one is not None
    assert expected_two is not None
    spend_one = {
        "stages": [
            stage_one,
            dict(stage_one),
            {
                "stage": "unpriced",
                "models": ["not-a-priced-model"],
                "tokens_in": 100,
                "tokens_out": 10,
            },
        ]
    }

    report_one = harness_usage.record_source_generation_usage(
        generation,
        job,
        attempt_index=1,
        spend=spend_one,
        model="gemini-3.7-flash",
    )
    report_replay = harness_usage.record_source_generation_usage(
        generation,
        job,
        attempt_index=1,
        spend=spend_one,
        model="gemini-3.7-flash",
    )
    report_two = harness_usage.record_source_generation_usage(
        generation,
        job,
        attempt_index=2,
        spend={"stages": [stage_two]},
        model="gemini-3.7-flash",
    )

    assert report_one == report_replay
    assert report_two is not None
    expected_id_one = str(
        uuid5(
            uuid5(generation.id, "source-generation-attempt:1"),
            "authoring:reviewed-append",
        )
    )
    expected_id_two = str(
        uuid5(
            uuid5(generation.id, "source-generation-attempt:2"),
            "authoring:reviewed-append",
        )
    )
    assert [event.event_id for event in events] == [
        expected_id_one,
        expected_id_one,
        expected_id_two,
    ]
    assert events[0].org_id == str(job.organization_id)
    assert events[0].event_type == "harness_authoring"
    assert events[0].amount == pytest.approx(expected_one["credits"])
    assert events[2].amount == pytest.approx(expected_two["credits"])
    assert events[0].properties["source_generation_id"] == str(generation.id)
    assert events[0].properties["source_review_id"] == str(generation.review_id)
    assert events[0].properties["attempt_index"] == "1"
    assert events[0].properties["model"] == "gemini-3.7-flash"
    assert events[0].properties["authoring_stage"] == "reviewed-append"

    generation.refresh_from_db()
    assert generation.result == {}
    assert [entry["attempt_index"] for entry in generation.usage_reports] == [1, 2]
    assert generation.usage_reports[0]["total_credits"] == pytest.approx(
        expected_one["credits"]
    )
    assert generation.usage_reports[0]["total_cost_usd"] == pytest.approx(
        expected_one["cost_usd"]
    )
    assert generation.usage_reports[0]["recorded_at"]


@pytest.mark.django_db
@pytest.mark.requires_ee
@pytest.mark.parametrize(
    "spend",
    [
        None,
        {"stages": []},
        {
            "stages": [
                {
                    "stage": "reviewed-append",
                    "models": ["not-a-priced-model"],
                    "tokens_in": 100,
                    "tokens_out": 10,
                }
            ]
        },
    ],
    ids=["missing", "empty_stages", "unpriced_stage"],
)
def test_source_generation_usage_falls_back_when_spend_missing_or_empty(
    hosted_attempt, monkeypatch, spend
):
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    job = hosted_attempt.attempt.job
    generation = _source_generation(job)

    report = harness_usage.record_source_generation_usage(
        generation,
        job,
        attempt_index=1,
        spend=spend,
        model="gemini-3.7-flash",
    )

    assert report is not None
    assert len(events) == 1
    assert events[0].org_id == str(job.organization_id)
    assert events[0].event_type == "harness_authoring"
    assert events[0].amount == pytest.approx(1.0)
    assert events[0].properties["pricing_source"] == "fallback"
    assert events[0].properties["authoring_stage"] == "reviewed-append"
    assert events[0].properties["model"] == "gemini-3.7-flash"
    generation.refresh_from_db()
    assert len(generation.usage_reports) == 1
    assert generation.usage_reports[0]["total_credits"] == pytest.approx(1.0)


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_source_generation_usage_total_usd_fallback_and_guards(
    hosted_attempt, monkeypatch
):
    from ee.usage.services import emitter

    events = []
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", events.append)
    job = hosted_attempt.attempt.job
    generation = _source_generation(job)

    assert (
        harness_usage.record_source_generation_usage(
            generation,
            job,
            attempt_index=1,
            spend={"total_usd": 0.25, "stages": []},
            executed=False,
        )
        is None
    )
    assert events == []

    report = harness_usage.record_source_generation_usage(
        generation,
        job,
        attempt_index=1,
        spend={"total_usd": 0.25, "stages": []},
        model="gemini-3.7-flash",
    )

    expected_credits = harness_usage.rl_environment_credits_for_usd(0.25)
    assert report is not None
    assert len(events) == 1
    assert events[0].amount == pytest.approx(expected_credits)
    assert events[0].properties["pricing_source"] == "spend_total_usd"
    assert events[0].properties["raw_cost_usd"] == pytest.approx(0.25)

    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)
    assert (
        harness_usage.record_source_generation_usage(
            generation,
            job,
            attempt_index=2,
            spend={"total_usd": 0.25, "stages": []},
        )
        is None
    )
    assert len(events) == 1
    generation.refresh_from_db()
    assert len(generation.usage_reports) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("writer_exit", [0, 1])
def test_author_additions_captures_spend_journal_on_success_and_failure(
    monkeypatch, settings, organization, writer_exit
):
    from unittest.mock import Mock

    from simulate.services import harness_source_writer as writer
    from simulate.services.harness_versioning import archives

    ledger = {
        "schema": "futureagi.harness-spend.v1",
        "total_usd": 0.12,
        "unpriced_turns": 0,
        "stages": [
            {
                "stage": "reviewed-append",
                "models": ["gemini-3.7-flash"],
                "tokens_in": 10_000,
                "tokens_out": 2_000,
                "tokens_cached": 0,
            }
        ],
    }
    files = {"scenarios.json": b"[]", "manifest.json": b"{}"}
    provider = Mock(name="provider", max_egress_domains=8)
    provider.name = "e2b"
    sandbox = provider.create.return_value
    sandbox.process.exec.return_value.exit_code = writer_exit

    def download_file(path, timeout=None):
        if path == writer.WRITER_SPEND_PATH:
            return json.dumps(ledger).encode()
        if path == "/work/additions.tgz":
            return archives.pack_archive(files)
        raise SandboxFileNotFoundError(path)

    sandbox.fs.download_file.side_effect = download_file
    monkeypatch.setattr(
        writer,
        "read_archive_to_spool",
        lambda _sb, _path, **_kw: io.BytesIO(archives.pack_archive(files)),
    )
    monkeypatch.setattr(
        writer.gateway, "HostedHarnessGateway", lambda: SimpleNamespace(client=provider)
    )
    monkeypatch.setattr(
        writer.gateway,
        "_platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash"},
    )
    monkeypatch.setattr(writer.gateway, "_alk_source_overlay", lambda: None)
    # The writer's model calls go through the platform's endpoint on a run token.
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    owner = SimpleNamespace(
        pk="writer-test",
        organization_id=organization.id,
        payload={"runtime": {"cpu_units": 2, "memory_mb": 2048}},
    )
    spend_out: dict[str, object] = {}

    if writer_exit:
        with pytest.raises(HostedHarnessError) as exc:
            writer.author_additions(owner, files, {}, [], spend_out=spend_out)
        assert exc.value.code == "source_writer_failed"
    else:
        assert (
            writer.author_additions(owner, files, {}, [], spend_out=spend_out) == files
        )

    assert any(
        call.kwargs.get("env", {}).get("ALK_SPEND_JOURNAL") == writer.WRITER_SPEND_PATH
        for call in sandbox.process.exec.call_args_list
    )
    assert spend_out == {
        "executed": True,
        "spend": ledger,
        "model": "gemini-3.7-flash",
    }
    sandbox.delete.assert_called_once()


@pytest.mark.django_db
def test_author_additions_spend_tracking_on_pre_exec_and_exec_errors(
    monkeypatch, settings, organization
):
    from unittest.mock import Mock

    from simulate.services import harness_source_writer as writer

    missing_spend: dict[str, object] = {}
    with pytest.raises(HostedHarnessError) as missing_exc:
        writer.author_additions(
            None,
            {"scenarios.json": b"[]"},
            {},
            [],
            spend_out=missing_spend,
        )
    assert missing_exc.value.code == writer.MISSING_SNAPSHOT
    assert missing_spend == {"executed": False, "spend": None, "model": ""}

    files = {"scenarios.json": b"[]", "manifest.json": b"{}"}
    provider = Mock(name="provider", max_egress_domains=8)
    provider.name = "e2b"
    sandbox = provider.create.return_value
    sandbox.fs.upload_file.side_effect = RuntimeError("upload failed")
    monkeypatch.setattr(
        writer.gateway, "HostedHarnessGateway", lambda: SimpleNamespace(client=provider)
    )
    monkeypatch.setattr(
        writer.gateway,
        "_platform_simulator_material",
        lambda: {"ALK_HARNESS_MODEL": "gemini-3.7-flash"},
    )
    monkeypatch.setattr(writer.gateway, "_alk_source_overlay", lambda: None)
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.example.test"
    owner = SimpleNamespace(
        pk="writer-pre-exec",
        organization_id=organization.id,
        payload={"runtime": {"cpu_units": 2, "memory_mb": 2048}},
    )
    pre_exec_spend: dict[str, object] = {}

    with pytest.raises(RuntimeError, match="upload failed"):
        writer.author_additions(owner, files, {}, [], spend_out=pre_exec_spend)
    assert pre_exec_spend == {
        "executed": False,
        "spend": None,
        "model": "gemini-3.7-flash",
    }
    sandbox.fs.download_file.assert_not_called()
    sandbox.delete.assert_called_once()

    sandbox.fs.upload_file.side_effect = None
    sandbox.process.exec.side_effect = TimeoutError("exec timed out")
    sandbox.fs.download_file.side_effect = SandboxFileNotFoundError(
        writer.WRITER_SPEND_PATH
    )
    exec_err_spend: dict[str, object] = {}

    with pytest.raises(TimeoutError, match="exec timed out"):
        writer.author_additions(owner, files, {}, [], spend_out=exec_err_spend)
    assert exec_err_spend == {
        "executed": True,
        "spend": None,
        "model": "gemini-3.7-flash",
    }
    sandbox.fs.download_file.assert_called_once_with(
        writer.WRITER_SPEND_PATH, writer._WRITER_SPEND_TIMEOUT_SECONDS
    )


def _native_run(organization, workspace, agent_type):
    from simulate.models import AgentDefinition, RunTest

    agent = None
    if agent_type is not None:
        agent = AgentDefinition.objects.create(
            agent_name="Synthetic native agent",
            agent_type=agent_type,
            contact_number="",
            inbound=True,
            description="Synthetic native agent",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
    return RunTest.objects.create(
        name="Synthetic native run",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("agent_type", "expected"),
    [("voice", "voice_call"), ("text", "text_call"), (None, "text_call")],
)
def test_native_call_usage_checks_the_agent_s_rail(
    organization, workspace, required_actions, agent_type, expected
):
    run_test = _native_run(organization, workspace, agent_type)

    harness_usage.require_native_call_usage(run_test)

    assert required_actions == [expected]


@pytest.mark.django_db
def test_native_call_usage_takes_the_rail_from_a_repository_job(
    organization, workspace, required_actions, monkeypatch
):
    run_test = _native_run(organization, workspace, "text")
    job = SimpleNamespace(organization_id=organization.id)
    delegated = []
    monkeypatch.setattr(harness_usage, "require_harness_call_usage", delegated.append)

    harness_usage.require_native_call_usage(run_test, job=job)

    assert delegated == [job]
    assert required_actions == []


@pytest.mark.django_db
def test_native_call_usage_honours_an_explicit_rail(
    organization, workspace, required_actions
):
    run_test = _native_run(organization, workspace, "voice")

    harness_usage.require_native_call_usage(run_test, action="text_call")

    assert required_actions == ["text_call"]


@pytest.mark.django_db
def test_native_call_usage_allows_on_oss(organization, workspace, monkeypatch):
    run_test = _native_run(organization, workspace, "voice")
    monkeypatch.setattr(harness_usage, "is_oss", lambda: True)

    harness_usage.require_native_call_usage(run_test)


@pytest.mark.django_db
@pytest.mark.requires_ee
def test_native_call_usage_refuses_a_paused_paid_org(
    organization, workspace, monkeypatch
):
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    run_test = _native_run(organization, workspace, "voice")
    checked = []

    def paused(org_id, event_type, *args, **kwargs):
        checked.append((org_id, event_type))
        return CheckResult(
            allowed=False,
            error_code="BUDGET_PAUSED",
            dimension="voice_sim_minutes",
            reason="Paused",
        )

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(metering, "check_usage", paused)

    with pytest.raises(UsageLimitExceeded) as raised:
        harness_usage.require_native_call_usage(run_test)

    assert raised.value.check_result.error_code == "BUDGET_PAUSED"
    assert checked == [(str(organization.id), "voice_call")]
