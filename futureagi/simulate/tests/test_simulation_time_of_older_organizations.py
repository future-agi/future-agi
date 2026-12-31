"""The machine time of a simulation has no price for an organization that was there before
Pricing V2: its invoice does not name it, so no page and no spending limit does."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

existing_companies = pytest.importorskip("ee.cloud.billing.existing_companies")

from django.utils import timezone  # noqa: E402

from accounts.models.organization import Organization  # noqa: E402
from ee.usage.models.managed_credits import (  # noqa: E402
    ManagedCreditAccount,
    ManagedCreditEntry,
)
from ee.usage.models.usage import (  # noqa: E402
    OrganizationSubscription,
    PlanEntitlement,
    SubscriptionTier,
)
from ee.usage.services import managed_credits  # noqa: E402
from simulate.services import harness_usage, rl_ledger  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.django_db, pytest.mark.requires_ee]

HOURS = {
    "sandbox_seconds": Decimal(36_000),
    "sandbox_vcpu_hours": Decimal(20),
    "sandbox_ram_gib_hours": Decimal(40),
}
CALLS = {"text_sim_tokens": Decimal(0), "voice_sim_minutes": Decimal(0)}


def _organization(plan="free", *, before):
    org = Organization.objects.create(name=f"organization-{uuid4()}")
    PlanEntitlement.objects.update_or_create(
        organization=org,
        feature=existing_companies.MARKER_FEATURE,
        plan=existing_companies.MARKER_PLAN,
        defaults={"value_bool": before},
    )
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.filter(organization=org).delete()
    OrganizationSubscription.objects.create(
        organization=org,
        subscription_tier=tier,
        plan=plan,
        stripe_subscription_id="sub_older" if plan == "scale" else None,
    )
    return org


def _priced(org):
    """A run of ten hours without a call: alone, and in a list of runs."""
    job = SimpleNamespace(
        id=uuid4(), organization_id=org.id, workspace_id=None, fix_run_id=None
    )
    with (
        patch.object(harness_usage, "sandbox_compute_usage", return_value=HOURS),
        patch.object(harness_usage, "provisional_sim_usage", return_value=CALLS),
        patch.object(
            harness_usage,
            "provisional_sim_usage_batch",
            return_value={job.id: {**CALLS, **HOURS}},
        ),
    ):
        alone, usage = harness_usage.provisional_sim_usd(job)
        listed, _ = harness_usage.provisional_sim_usd_batch([job])[job.id]
    assert usage["sandbox_vcpu_hours"] == HOURS["sandbox_vcpu_hours"]
    assert alone == listed
    return alone


@pytest.mark.parametrize("plan", ["free", "startup", "scale"])
def test_it_has_no_price(plan):
    assert _priced(_organization(plan, before=True)) == 0


@pytest.mark.parametrize("plan", ["free", "startup"])
def test_a_new_organization_sees_its_price(plan):
    assert _priced(_organization(plan, before=False)) > 0


def test_the_price_is_shown_when_the_plan_cannot_be_read():
    # The Startup plan is on the new names, so only this lookup makes its time free.
    org = _organization("startup", before=True)
    with patch.object(
        existing_companies.Companies,
        "has_simulation_time_free",
        side_effect=RuntimeError,
    ):
        assert _priced(org) > 0


@pytest.mark.parametrize("before", [True, False])
def test_the_credit_ledger_takes_nothing_for_a_training_session(before):
    org = _organization(before=before)
    managed_credits.grant(
        org, 50_000_000, idempotency_key=f"seed-{org.pk}", actor=None, note="seed"
    )
    ManagedCreditAccount.objects.filter(organization=org).update(
        billing_path="ledger", cutover_at=timezone.now() - timedelta(days=1)
    )
    session = SimpleNamespace(id=uuid4(), organization_id=org.pk, workspace_id=None)

    rl_ledger.record_rl_sandbox_ledger_debits(
        session, vcpu_seconds=57_600, ram_gib_seconds=115_200
    )

    taken = ManagedCreditEntry.objects.filter(
        organization=org, kind=ManagedCreditEntry.Kind.USAGE_DEBIT
    )
    assert taken.exists() != before


def _counted_for_a_call(org):
    """A call that costs half a dollar, reported by the simulation of this organization."""
    emitted = []
    call = {
        "id": str(uuid4()),
        "action": "text_call",
        "scenario_key": "s1",
        "amount": 1000,
        "occurred_at": timezone.now().isoformat(),
        "funding": "platform",
        "provider_cost_usd": 0.5,
    }
    job = SimpleNamespace(
        id=uuid4(), organization_id=org.id, workspace_id=None, test_execution_id=None
    )
    with (
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
        patch.object(
            harness_usage, "_expected_harness_call_action", return_value="text_call"
        ),
        patch.object(
            harness_usage,
            "_billable_records_with_receipts",
            return_value=[(call, None)],
        ),
        patch.object(
            harness_usage, "_bounded_usage_timestamp", side_effect=lambda _a, at: at
        ),
    ):
        harness_usage.emit_harness_usage(
            SimpleNamespace(id=uuid4(), job=job), {"records": [call]}
        )
    return [event.event_type for event in emitted]


@pytest.mark.parametrize("plan", ["free", "scale"])
def test_an_older_organization_counts_the_call_and_a_new_one_its_cost(plan):
    """Staff can put a new organization on an older plan."""
    older = _organization(plan, before=True)
    new = _organization(plan, before=False)

    assert _counted_for_a_call(older) == ["text_call"]
    assert _counted_for_a_call(new) == ["rl_environment_model_micros"]


def test_pre_v2_lookup_error_propagates_instead_of_misclassifying():
    org = _organization("scale", before=False)
    with (
        patch.object(
            existing_companies, "is_from_before", side_effect=RuntimeError("db down")
        ),
        pytest.raises(RuntimeError, match="db down"),
    ):
        _counted_for_a_call(org)


def test_v2_pricing_lookup_error_propagates_instead_of_failing_open():
    org = _organization("scale", before=True)
    with (
        patch(
            "ee.cloud.billing.consumer.org_uses_v2_first",
            side_effect=RuntimeError("db down"),
        ),
        pytest.raises(RuntimeError, match="db down"),
    ):
        harness_usage._org_uses_v2_pricing(str(org.id))
