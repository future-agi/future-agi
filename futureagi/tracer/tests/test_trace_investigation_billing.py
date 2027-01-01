import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings

from agentic_eval.core_evals.run_prompt import model_pricing
from tracer.ee_boundary import TraceInvestigationUsagePricing
from tracer.models.trace_investigation import TraceInvestigationSource
from tracer.services.trace_investigation import (
    canonical_wire_result_digest,
    claim_due_investigations,
    record_trace_notifications,
)
from tracer.services.trace_investigation_billing import (
    _validated_cost,
    charge_trace_investigation,
)
from tracer.tests.test_trace_investigation_control import (
    _configure,
    _delivery,
    _publish,
    _result,
)


def test_gateway_accounting_must_match_reported_cost():
    result = {
        "gateway_accounting": [
            {"model_used": "gemini", "cost": 0.001},
            {"model_used": "gemini", "cost": 0.002},
        ],
        "usage": {"model_calls": 2, "cost_usd": 0.003},
    }
    assert _validated_cost(result) == (Decimal("0.003"), ["gemini"])
    result["usage"]["cost_usd"] = 0.004
    assert _validated_cost(result) is None
    result["usage"]["cost_usd"] = 0.003
    result["gateway_accounting"][0]["cost"] = None
    assert _validated_cost(result) is None
    result["gateway_accounting"] = [{"model_used": "gemini", "cost": 0.003}]
    result["usage"]["model_calls"] = True
    assert _validated_cost(result) is None


def test_charge_uses_existing_emitter_with_stable_tenant_event():
    report = SimpleNamespace(
        id=uuid.uuid4(),
        source=TraceInvestigationSource.OMEGA,
        execution_status="completed",
        is_current=True,
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        workspace_id=None,
        model_calls=1,
        cost_usd=Decimal("0.01"),
        gateway_calls=SimpleNamespace(
            all=lambda: [
                SimpleNamespace(
                    model_used="gemini", cost_usd=Decimal("0.01"), http_status=200
                )
            ]
        ),
    )
    with (
        patch(
            "tracer.services.trace_investigation_billing.price_trace_investigation_usage",
            return_value=TraceInvestigationUsagePricing(True, Decimal("2"), ""),
        ),
        patch(
            "tracer.services.trace_investigation_billing.emit_trace_investigation_usage"
        ) as emit,
    ):
        charge_trace_investigation(report)
        charge_trace_investigation(report)
    first, second = [call.args[0] for call in emit.call_args_list]
    assert first == second
    assert first["org_id"] == str(report.organization_id)
    assert first["amount"] == 2.0
    assert first["properties"]["source_id"] == str(report.id)


def _call(cost, http_status=200, model="gemini"):
    return SimpleNamespace(
        model_used=model,
        cost_usd=None if cost is None else Decimal(cost),
        http_status=http_status,
    )


@pytest.fixture
def charged(monkeypatch):
    """Charges a report of these calls; gives (traces, credits), or None for no event."""
    billing = "tracer.services.trace_investigation_billing"
    # As billing prices it: a cost of 0 is one credit.
    monkeypatch.setattr(
        f"{billing}.price_trace_investigation_usage",
        lambda cost: TraceInvestigationUsagePricing(True, cost * 100 or Decimal(1), ""),
    )
    monkeypatch.setattr(
        model_pricing, "platform_model_cost", lambda model, cost, at=None: cost
    )

    def charge(calls, total, status="completed", is_current=True):
        report = SimpleNamespace(
            id=uuid.uuid4(),
            source=TraceInvestigationSource.OMEGA,
            execution_status=status,
            is_current=is_current,
            organization_id=uuid.uuid4(),
            project_id=uuid.uuid4(),
            workspace_id=None,
            model_calls=len(calls),
            cost_usd=None if total is None else Decimal(total),
            gateway_calls=SimpleNamespace(all=lambda: calls),
        )
        with patch(f"{billing}.emit_trace_investigation_usage") as emit:
            charge_trace_investigation(report)
        if not emit.called:
            return None
        event = emit.call_args.args[0]
        return event["properties"]["traces_scanned"], event["amount"]

    return charge


def test_an_analyzed_trace_counts_whatever_its_cost(charged):
    assert charged([_call("0.01"), _call("0.02")], "0.03") == (1, 3.0)
    # Answered from the cache.
    assert charged([_call("0")], "0") == (1, 0.0)
    # A call whose cost nobody knows: the trace counts, and no cost is guessed.
    assert charged([_call("0.01"), _call(None)], None) == (1, 0.0)
    assert charged([_call("0.01")], "0.05") == (1, 0.0)


def test_a_call_that_was_refused_for_the_rate_limit_costs_nothing(charged):
    refused = _call(None, http_status=429)
    assert charged([refused, refused, _call("0.02")], None) == (1, 2.0)
    assert charged([refused, _call("0.02")], "0.02") == (1, 2.0)
    assert charged([refused, _call("0.02")], "0.05") == (1, 0.0)
    assert charged([refused], None, status="failed") is None


def test_an_attempt_without_a_result_is_no_analyzed_trace(charged):
    assert charged([_call("0.01")], "0.01", status="failed") == (0, 1.0)
    assert charged([_call(None)], None, status="failed") is None
    # It ended after a later attempt of the same trace had begun.
    assert charged([_call("0.01")], "0.01", is_current=False) == (0, 1.0)


HELD = datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)


@pytest.mark.parametrize(("held", "expected"), [(HELD, "0.025"), (None, "0.03")])
def test_charge_keeps_the_held_price_of_each_model(
    settings, monkeypatch, held, expected
):
    """The gateway doubles Gemini 3.8 Flash on 1 January 2027 and gpt-4o-mini
    not; PLATFORM_AI_PRICES_AT keeps the price of 2026 for the first."""
    settings.PLATFORM_AI_PRICES_AT = held
    monkeypatch.setattr(
        model_pricing, "_utcnow", lambda: datetime(2027, 1, 2, tzinfo=UTC)
    )
    calls = [
        _call("0.01", model="gemini-3.8-flash"),
        _call("0.02", model="gpt-4o-mini"),
    ]
    report = SimpleNamespace(
        id=uuid.uuid4(),
        source=TraceInvestigationSource.OMEGA,
        execution_status="completed",
        is_current=True,
        organization_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        workspace_id=None,
        model_calls=2,
        cost_usd=Decimal("0.03"),
        gateway_calls=SimpleNamespace(all=lambda: calls),
    )
    billing = "tracer.services.trace_investigation_billing"
    with (
        patch(
            f"{billing}.price_trace_investigation_usage",
            return_value=TraceInvestigationUsagePricing(True, Decimal("2"), ""),
        ) as price,
        patch(f"{billing}.emit_trace_investigation_usage") as emit,
    ):
        charge_trace_investigation(report)
    price.assert_called_once_with(Decimal(expected))
    properties = emit.call_args.args[0]["properties"]
    assert Decimal(properties["raw_cost_usd"]) == Decimal(expected)


@pytest.mark.django_db
@override_settings(ERROR_FEED_OMEGA_DELAY_SECONDS=0)
def test_publish_and_duplicate_schedule_same_billing_event(
    observe_project, django_capture_on_commit_callbacks
):
    _configure(observe_project)
    record_trace_notifications(deliveries=[_delivery(observe_project)])
    claim = claim_due_investigations(
        worker_id="billing-test", engine_version="omega-v1", limit=1
    )["claims"][0]
    result = _result(claim)
    result["gateway_accounting"][0]["cost"] = 0.01
    result["usage"]["cost_usd"] = 0.01
    result["usage"]["cost_status"] = "priced"
    result["result_digest"] = canonical_wire_result_digest(result)
    with (
        patch(
            "tracer.services.trace_investigation_billing.price_trace_investigation_usage",
            return_value=TraceInvestigationUsagePricing(True, Decimal("2"), ""),
        ),
        patch(
            "tracer.services.trace_investigation_billing.emit_trace_investigation_usage"
        ) as emit,
        django_capture_on_commit_callbacks(execute=True),
    ):
        accepted = _publish(
            idempotency_key="billing-report",
            lease_token=claim["lease_token"],
            result=result,
        )
        duplicate = _publish(
            idempotency_key="billing-report",
            lease_token=claim["lease_token"],
            result=result,
        )
    assert accepted["status"] == "accepted"
    assert duplicate["status"] == "duplicate"
    assert emit.call_count == 2
    assert (
        emit.call_args_list[0].args[0]["event_id"]
        == emit.call_args_list[1].args[0]["event_id"]
    )
