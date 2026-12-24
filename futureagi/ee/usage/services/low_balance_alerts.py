"""Decide and deliver the one low-balance mail of each low period."""

from decimal import Decimal

import structlog

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from ee.usage.models.managed_credits import ManagedCreditAccount
from ee.usage.services.auto_topup import auto_topup_will_charge
from tfc.constants.levels import Level
from tfc.temporal.drop_in import temporal_activity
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


def review_low_balance(
    account: ManagedCreditAccount, before: int, after: int
) -> tuple[int | None, list[str]]:
    """The level to mail about after one ledger write, or None, and the fields
    it changed on ``account``. Call with the row locked, and save the fields.

    A low period gets one mail. It starts with the first debit that ends below
    the level. A balance back at the level ends it, and so does a write while
    the mail is off.
    """
    changed = []
    is_default = account.low_balance_threshold_micros is None
    if (
        is_default
        and account.low_balance_alert_enabled
        and account.last_credit_micros is None
    ):
        account.last_credit_micros = account.find_last_credit_micros()
        changed.append("last_credit_micros")
    level = alert_level_micros(account)
    send = False
    alerted = account.low_balance_alerted
    if level is None or after >= level:
        alerted = False
    elif after < before:
        # A mark from another level says nothing about a crossing of this one.
        crossed = before >= level
        alerted = alerted and not crossed
        if not alerted and not (
            is_default and _reload_expected(account, after, crossed)
        ):
            send = alerted = True
    if alerted != account.low_balance_alerted:
        account.low_balance_alerted = alerted
        changed.append("low_balance_alerted")
    return (level if send else None), changed


def _reload_expected(
    account: ManagedCreditAccount, balance: int, crossed: bool
) -> bool:
    """Whether the default level can leave this debit to automatic top-up.

    20% of a top-up can lie above the balance at which the next one is charged,
    so every ordinary cycle would send a mail. A working top-up charges at its
    threshold: a balance at half of that means that something stopped it.
    """
    threshold = account.autoreload_threshold_micros
    if not account.autoreload_enabled or threshold is None or balance * 2 <= threshold:
        return False
    # The answer costs queries, so only a crossing asks.
    return not crossed or auto_topup_will_charge(account)


def queue_low_balance_alert(
    org_id: str, balance_micros: int, threshold_micros: int, is_default: bool
) -> None:
    """Start the mail after the ledger write committed.

    No later debit of this low period sends one, so when the start fails, this
    sends the mail itself. It never raises: the ledger write already stands.
    """
    args = (org_id, balance_micros, threshold_micros, is_default)
    try:
        send_low_balance_alert.apply_async(args=args, dispatch_timeout_seconds=5)
        return
    except Exception as exc:  # noqa: BLE001 - dispatch boundary; the mail still goes out
        logger.warning(
            "managed_credit_alert_dispatch_failed",
            org_id=org_id,
            exception_type=type(exc).__name__,
        )
    try:
        _deliver(*args)
    except Exception as exc:  # noqa: BLE001 - an email must not fail a settled call
        logger.error(
            "managed_credit_alert_failed",
            org_id=org_id,
            exception_type=type(exc).__name__,
        )


@temporal_activity(max_retries=10, retry_delay=60, time_limit=120, queue="default")
def send_low_balance_alert(
    org_id: str, balance_micros: int, threshold_micros: int, is_default: bool
) -> None:
    """The mail as a job: retried through a short outage or a worker rollout."""
    _deliver(org_id, balance_micros, threshold_micros, is_default)


def _deliver(
    org_id: str, balance_micros: int, threshold_micros: int, is_default: bool
) -> None:
    """Only active organization billing admins, never workspace-only admins."""
    org = Organization.objects.filter(pk=org_id).first()
    if org is None:
        logger.warning(
            "managed_credit_alert_unavailable",
            org_id=org_id,
            reason="organization_gone",
        )
        return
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
