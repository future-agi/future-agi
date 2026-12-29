"""A credit that staff gives a company, put where its next invoice takes it from.

The two price lists read different places. A company on a plan of Pricing V2, on the free
plan or on the Startup Plan has its wallet (``ManagedCreditAccount``). An older plan that
Stripe does not bill reads ``CreditBalance``. An older plan with a Stripe subscription
reads neither: Stripe charges the whole usage, so a credit here would only look like one,
and it is refused.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from django.db import transaction

from accounts.models.organization import Organization
from ee.usage.models.usage import (
    CreditBalance,
    OrganizationSubscription,
    PlanChoices,
    PlanEntitlement,
)
from ee.usage.services import managed_credits
from ee.usage.services.funding import Bucket

_PLANS_WITH_A_WALLET = (PlanChoices.FREE, PlanChoices.STARTUP)


class CreditNotIssued(Exception):
    """Nothing was given, and the text says why."""


@dataclass(frozen=True)
class IssuedCredit:
    """What stands in the books. For a request that is sent again that is the credit of
    the first time, whatever the second one asks for."""

    record: str
    is_new: bool
    # The request came before with another amount or end.
    is_other: bool = False


def _reads_the_wallet(sub: OrganizationSubscription) -> bool:
    if sub.plan in _PLANS_WITH_A_WALLET:
        return True
    # Team and Business are stored like the older Pay-as-you-go. This row tells them apart.
    return PlanEntitlement.objects.filter(
        organization_id=sub.organization_id,
        feature="pricing_v2_subscription",
        value_bool=True,
        deleted=False,
    ).exists()


def _issued(
    *,
    asked: tuple[Decimal, datetime],
    given: tuple[Decimal, datetime | None],
    reason: str,
    request_id: str,
    is_new: bool,
) -> IssuedCredit:
    amount_usd, expires_at = given
    until = f" until {expires_at:%Y-%m-%d}" if expires_at else ""
    return IssuedCredit(
        f"${amount_usd:,.2f} credit{until}. Reason: {reason} (request {request_id})",
        is_new,
        is_other=not is_new and asked != given,
    )


def issue_credit(
    sub: OrganizationSubscription,
    *,
    amount_usd: Decimal,
    reason: str,
    expires_at: datetime,
    request_id: str,
    actor,
) -> IssuedCredit:
    """Give ``amount_usd`` once for each ``request_id`` and company. Sent again it gives
    nothing, and says what was given the first time."""
    if sub.is_marketplace_billed:
        raise CreditNotIssued("not given: its marketplace sends the invoices.")
    asked = (Decimal(amount_usd), expires_at)
    if _reads_the_wallet(sub):
        try:
            entry, is_new = managed_credits.grant(
                sub.organization,
                int(amount_usd * 1_000_000),
                idempotency_key=f"staff_credit:{request_id}",
                actor=actor,
                note=reason,
                bucket=Bucket.PROMO,
                expires_at=expires_at,
                staff_authorized=True,
            )
        except managed_credits.ManagedCreditError as exc:
            raise CreditNotIssued(f"not given: {exc}") from exc
        return _issued(
            asked=asked,
            given=(Decimal(entry.amount_micros) / 1_000_000, entry.expires_at),
            reason=entry.note or reason,
            request_id=request_id,
            is_new=is_new,
        )
    if sub.stripe_subscription_id:
        raise CreditNotIssued(
            "not given: Stripe bills this older plan and reads no credit from here. "
            "Put it on the customer balance at Stripe, or move the company to a new plan "
            "first."
        )
    with transaction.atomic():
        Organization.objects.select_for_update(no_key=True).get(pk=sub.organization_id)
        credit, is_new = CreditBalance.objects.get_or_create(
            organization_id=sub.organization_id,
            issued_by=f"staff:{request_id}",
            defaults={
                "credit_type": "goodwill",
                "original_amount": amount_usd,
                "remaining_amount": amount_usd,
                "expires_at": expires_at,
                "description": reason,
            },
        )
    return _issued(
        asked=asked,
        given=(Decimal(credit.original_amount), credit.expires_at),
        reason=credit.description or reason,
        request_id=request_id,
        is_new=is_new,
    )
