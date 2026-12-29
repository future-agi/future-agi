"""Django admin: the wallet amount of a subscription is read-only on every form, a credit is
given once, and the notes of the billing service are not offered as rights."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.contrib import admin
from django.test import RequestFactory

from accounts.models.organization import Organization
from accounts.models.user import User
from ee.usage.admin_managed_credits import CreditGrantForm
from ee.usage.models.managed_credits import ManagedCreditEntry
from ee.usage.models.usage import (
    CreditBalance,
    OrganizationSubscription,
    PlanEntitlement,
    SubscriptionTier,
)
from ee.usage.services.staff_credits import issue_credit

pytestmark = pytest.mark.django_db


@pytest.fixture
def request_of_staff():
    request = RequestFactory().get("/admin/")
    request.user = User.objects.create(
        email="finance@example.com", name="F", is_staff=True, is_superuser=True
    )
    return request


def test_no_form_of_any_admin_can_write_the_wallet_amount(request_of_staff):
    """Also one that is added later, or an inline of another model."""
    shown = []
    for model, model_admin in admin.site._registry.items():
        if model is OrganizationSubscription:
            shown.append(model_admin)
            assert "wallet_balance" not in getattr(model_admin, "list_editable", ())
        for inline in model_admin.get_inline_instances(request_of_staff):
            if inline.model is OrganizationSubscription:
                shown.append(inline)
    assert shown
    for one in shown:
        assert "wallet_balance" in one.get_readonly_fields(request_of_staff)
        form = (
            one.get_form(request_of_staff)
            if hasattr(one, "get_form")
            else one.get_formset(request_of_staff).form
        )
        assert "wallet_balance" not in form.base_fields


@pytest.mark.parametrize("plan", ["free", "payg"])
def test_a_request_that_is_sent_again_says_what_was_given(request_of_staff, plan):
    """A wallet for the one plan, an older credit row for the other."""
    org = Organization.objects.create(name=f"acme-{plan}")
    tier, _ = SubscriptionTier.objects.get_or_create(
        name="free", defaults={"wallet_refill_amount": 0}
    )
    OrganizationSubscription.objects.filter(organization=org).delete()
    sub = OrganizationSubscription.objects.create(
        organization=org, subscription_tier=tier, plan=plan
    )
    last_day = datetime.now(UTC).replace(microsecond=0) + timedelta(days=90)
    said = {
        "amount_usd": Decimal("25"),
        "reason": "Outage credit",
        "expires_at": last_day,
        "request_id": str(uuid.uuid4()),
        "actor": request_of_staff.user,
    }
    first = issue_credit(sub, **said)
    assert (first.is_new, first.is_other) == (True, False)
    assert first.record.startswith(
        f"$25.00 credit until {last_day:%Y-%m-%d}. Reason: Out"
    )

    again = issue_credit(sub, **said)
    assert (again.is_new, again.is_other, again.record) == (False, False, first.record)

    for changed in (
        {"amount_usd": Decimal("250")},
        {"expires_at": last_day + timedelta(days=1)},
    ):
        other = issue_credit(sub, **{**said, **changed})
        assert (other.is_new, other.is_other, other.record) == (
            False,
            True,
            first.record,
        )

    given = sum(
        CreditBalance.objects.filter(organization=org).values_list(
            "original_amount", flat=True
        )
    ) + sum(
        Decimal(one.amount_micros) / 1_000_000
        for one in ManagedCreditEntry.objects.filter(
            organization=org, idempotency_key__contains="staff_credit"
        )
    )
    assert given == 25


@pytest.mark.parametrize(
    "feature", ["plan_move:payg_opt_out", "new_products_item:2026-12"]
)
def test_notes_of_the_billing_service_are_no_rights(request_of_staff, feature):
    """Without them a company that said no would be charged."""
    org = Organization.objects.create(name="acme-notes")
    note = PlanEntitlement.objects.create(
        organization=org, feature=feature, plan="custom", value_int=1
    )
    right = PlanEntitlement.objects.create(
        organization=org, feature="workspaces", plan="custom", value_int=9
    )
    page = admin.site._registry[PlanEntitlement]
    shown = page.get_queryset(request_of_staff).filter(organization=org)
    assert [one.pk for one in shown] == [right.pk]
    assert page.get_object(request_of_staff, str(note.pk)) is None
    form = page.get_form(request_of_staff)(
        {"organization": org.pk, "feature": feature, "plan": "custom", "value_int": 0}
    )
    assert not form.is_valid() and "note of the billing service" in str(form.errors)


def test_every_new_page_has_a_request_id_of_its_own():
    first, second = CreditGrantForm(), CreditGrantForm()
    assert first["request_id"].value() != second["request_id"].value()
