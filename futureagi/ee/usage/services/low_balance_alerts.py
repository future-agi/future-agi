"""Deliver committed wallet threshold crossings through the existing mail path."""

from decimal import Decimal

import structlog

from accounts.models.organization_membership import OrganizationMembership
from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.services.auto_topup import auto_topup_will_charge
from tfc.constants.levels import Level
from tfc.utils.email import email_delivery_configured, email_helper

logger = structlog.get_logger(__name__)


def alert_level_micros(account: ManagedCreditAccount) -> int | None:
    """The balance below which ``account`` gets the mail; None sends none.

    An admin's own level wins over the default.
    """
    if not account.low_balance_alert_enabled:
        return None
    if account.low_balance_threshold_micros is not None:
        return account.low_balance_threshold_micros
    return account.low_balance_default_micros


def default_is_silent(account: ManagedCreditAccount) -> bool:
    """Whether the default level sends nothing because a top-up will come.

    20% of a top-up can lie above the balance at which the next one is charged,
    so every ordinary cycle would send a mail. Ask only at a crossing: the
    answer costs queries.
    """
    return account.low_balance_threshold_micros is None and auto_topup_will_charge(
        account
    )


def send_low_balance_alert(
    org, balance_micros: int, threshold_micros: int, *, is_default: bool = False
) -> None:
    """Only active organization billing admins, never workspace-only admins.

    The locked ledger write decides the crossing and registers this on commit
    only for a newly inserted entry. Replays, further below-threshold spends
    and rolled-back writes therefore do not send another alert. Funding back
    above the threshold naturally arms the next downward crossing.
    """
    if not email_delivery_configured():
        logger.warning(
            "managed_credit_alert_unavailable",
            org_id=str(org.pk),
            reason="email_unconfigured",
        )
        return
    memberships = OrganizationMembership.no_workspace_objects.select_related(
        "user"
    ).filter(
        organization=org,
        is_active=True,
        user__is_active=True,
    )
    recipients = sorted(
        {
            membership.user.email
            for membership in memberships
            if membership.level_or_legacy >= Level.ADMIN and membership.user.email
        }
    )
    if not recipients:
        logger.warning(
            "managed_credit_alert_unavailable",
            org_id=str(org.pk),
            reason="no_billing_admin",
        )
        return
    email_helper(
        "AI Gateway credit balance is low",
        "usage/email/low_balance.html",
        {
            "organization_name": org.name,
            "balance_usd": f"{Decimal(balance_micros) / 1_000_000:.2f}",
            "threshold_usd": f"{Decimal(threshold_micros) / 1_000_000:.2f}",
            "is_default": is_default,
        },
        recipients,
    )
