"""Fail-closed Stripe subscription guard for organization hard erasure.

Before deleting an organization's database rows, every Stripe customer linked
to the organization (both live and test mode) must be verified to have zero
non-ended subscriptions. If Stripe cannot be queried while a customer ID is
present, erasure refuses fail-closed unless an operator explicitly passes
``skip_stripe_check=True``.

Cancelling is a separate, last step (``cancel_checked_subscriptions``): it cannot
be undone, so nothing is cancelled for an organization whose erase is refused.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, cast

import structlog
from django.apps import apps
from django.conf import settings

logger = structlog.get_logger(__name__)

ENDED_STRIPE_SUBSCRIPTION_STATUSES: frozenset[str] = frozenset(
    {"canceled", "incomplete_expired"}
)
NON_ENDED_STRIPE_SUBSCRIPTION_STATUSES: frozenset[str] = frozenset(
    {"active", "trialing", "past_due", "unpaid", "incomplete", "paused"}
)

_STRIPE_VERIFIED_ORGS: ContextVar[frozenset[str]] = ContextVar(
    "hard_erase_stripe_verified_orgs",
    default=frozenset(),
)


def is_stripe_checked(org_id: Any) -> bool:
    """Return True if ``org_id`` was already verified/handled in this call frame."""
    return str(org_id) in _STRIPE_VERIFIED_ORGS.get()


@contextmanager
def stripe_check_completed(organization_ids: Iterable[Any]):
    """Mark ``organization_ids`` as already Stripe-checked in this execution scope."""
    current = _STRIPE_VERIFIED_ORGS.get()
    updated = current | frozenset(str(pk) for pk in organization_ids)
    token = _STRIPE_VERIFIED_ORGS.set(updated)
    try:
        yield
    finally:
        _STRIPE_VERIFIED_ORGS.reset(token)


def collect_organization_stripe_customers(
    organization_ids: Iterable[Any], *, using: str = "default"
) -> list[tuple[str, str, str]]:
    """Collect ``(org_id, mode, customer_id)`` tuples for the given organizations.

    Inspects both live and test customer IDs on ``OrganizationSubscription``
    (including soft-deleted rows) and ``OrganizationBillingContract`` when
    ``ee.usage`` is installed. Returns ``[]`` in OSS installs or when no
    Stripe customer IDs are stored on the target organizations.
    """
    org_id_list = list(organization_ids)
    if not org_id_list:
        return []
    if not apps.is_installed("ee.usage"):
        return []

    found: set[tuple[str, str, str]] = set()
    seen_per_org: dict[str, set[str]] = {}

    sub_model: Any = None
    try:
        from ee.usage.models.usage import OrganizationSubscription

        sub_model = OrganizationSubscription
    except (ImportError, LookupError):
        sub_model = None

    if sub_model is not None:
        rows = sub_model._base_manager.using(using).filter(
            organization_id__in=org_id_list
        )
        for org_id, live_cid, test_cid in rows.values_list(
            "organization_id",
            "stripe_customer_id_live",
            "stripe_customer_id_test",
        ):
            org_str = str(org_id)
            live_clean = str(live_cid or "").strip()
            test_clean = str(test_cid or "").strip()
            if live_clean:
                found.add((org_str, "live", live_clean))
                seen_per_org.setdefault(org_str, set()).add(live_clean)
            if test_clean:
                found.add((org_str, "test", test_clean))
                seen_per_org.setdefault(org_str, set()).add(test_clean)

    contract_model: Any = None
    try:
        from ee.usage.models.custom_billing import OrganizationBillingContract

        contract_model = OrganizationBillingContract
    except (ImportError, LookupError):
        contract_model = None

    if contract_model is not None:
        contracts = contract_model._base_manager.using(using).filter(
            organization_id__in=org_id_list
        )
        for org_id, contract_cid in contracts.values_list(
            "organization_id", "stripe_customer_id"
        ):
            org_str = str(org_id)
            cid_clean = str(contract_cid or "").strip()
            if cid_clean and cid_clean not in seen_per_org.get(org_str, ()):
                found.add((org_str, "auto", cid_clean))

    return sorted(found)


def _setting_str(name: str) -> str:
    return str(getattr(settings, name, None) or "").strip()


def _resolve_stripe_api_key(mode: str) -> str | None:
    """Resolve the Stripe server API key matching ``mode`` (live, test, or auto)."""
    from tfc.settings.stripe_billing import stripe_key_mode

    candidates: tuple[str, ...]
    if mode == "live":
        candidates = (
            _setting_str("STRIPE_LIVE_SECRET_KEY"),
            _setting_str("STRIPE_SECRET_KEY_LIVE"),
            _setting_str("STRIPE_SECRET_KEY"),
        )
        for key in candidates:
            if key and stripe_key_mode(key) == "live":
                return key
        return None

    if mode == "test":
        candidates = (
            _setting_str("STRIPE_TEST_SECRET_KEY"),
            _setting_str("STRIPE_SECRET_KEY_TEST"),
            _setting_str("STRIPE_SECRET_KEY"),
        )
        for key in candidates:
            if key and stripe_key_mode(key) == "test":
                return key
        return None

    # Mode-agnostic contract customer ID: use the configured primary key first,
    # then explicit live/test keys if set.
    candidates = (
        _setting_str("STRIPE_SECRET_KEY"),
        _setting_str("STRIPE_LIVE_SECRET_KEY"),
        _setting_str("STRIPE_SECRET_KEY_LIVE"),
        _setting_str("STRIPE_TEST_SECRET_KEY"),
        _setting_str("STRIPE_SECRET_KEY_TEST"),
    )
    for key in candidates:
        if key and stripe_key_mode(key) in {"live", "test"}:
            return key
    return None


def _sub_field(subscription: Any, field: str) -> str:
    if isinstance(subscription, dict):
        return str(subscription.get(field) or "")
    return str(getattr(subscription, field, None) or "")


def _iter_subscriptions(list_response: Any) -> Iterable[Any]:
    auto_iter = getattr(list_response, "auto_paging_iter", None)
    if callable(auto_iter):
        return cast(Iterable[Any], auto_iter())
    data = getattr(list_response, "data", None)
    if data is not None:
        return cast(Iterable[Any], data)
    if isinstance(list_response, dict):
        return cast(Iterable[Any], list_response.get("data") or ())
    return cast(Iterable[Any], list_response or ())


def _list_non_ended_subscriptions(
    client: Any, customer_id: str
) -> list[tuple[str, str]]:
    """Return ``[(subscription_id, status), ...]`` for all non-ended subscriptions."""
    response = client.subscriptions.list(
        params={"customer": customer_id, "status": "all", "limit": 100}
    )
    non_ended: list[tuple[str, str]] = []
    for sub in _iter_subscriptions(response):
        sub_id = _sub_field(sub, "id")
        status = _sub_field(sub, "status").lower()
        if status not in ENDED_STRIPE_SUBSCRIPTION_STATUSES:
            non_ended.append((sub_id or "<unknown>", status or "<unknown>"))
    return non_ended


@dataclass(frozen=True)
class StripeCheck:
    """What a read-only look at Stripe found before an erase.

    The rows with the customer ids are gone when ``cancel_checked_subscriptions``
    runs, so the check keeps the customers and their clients.
    """

    status: str
    customers: tuple[tuple[str, str, str], ...] = ()
    clients: Mapping[tuple[str, str], Any] = field(default_factory=dict)

    def result(self, cancelled: Iterable[dict[str, str]] = ()) -> dict[str, Any]:
        items = list(cancelled)
        return {
            "status": "cancelled" if items else self.status,
            "checked_customers": len(self.customers),
            "cancelled_subscriptions": items,
        }


def check_stripe_before_erase(
    organization_ids: Iterable[Any],
    *,
    using: str = "default",
    will_cancel: bool = False,
    skip_stripe_check: bool = False,
) -> StripeCheck:
    """Read every linked Stripe customer. Changes nothing at Stripe.

    Raises ``HardEraseRefused`` fail-closed if:
    - both ``will_cancel`` and ``skip_stripe_check`` are set;
    - an org has a live or test Stripe customer ID and no matching Stripe API
      key is configured or the Stripe SDK / API call fails;
    - any non-ended subscription exists and ``will_cancel`` is False.

    With ``will_cancel`` the caller must run ``cancel_checked_subscriptions``
    as its last step before the commit.
    """
    from accounts.services.hard_erase import HardEraseRefused

    if will_cancel and skip_stripe_check:
        raise HardEraseRefused(
            "Hard erase refused: cannot combine --cancel-stripe-subscriptions "
            "and --skip-stripe-check"
        )

    org_ids = list(organization_ids)
    if skip_stripe_check:
        logger.warning(
            "hard_erase_stripe_check_skipped",
            organization_ids=[str(pk) for pk in org_ids],
        )
        return StripeCheck("skipped")

    customers = collect_organization_stripe_customers(org_ids, using=using)
    if not customers:
        return StripeCheck("no_stripe_customers")

    try:
        from tfc.stripe_client import stripe_client
    except Exception as exc:
        raise HardEraseRefused(
            "Hard erase refused: Stripe SDK is unavailable while organization has "
            f"Stripe customer(s) ({type(exc).__name__}). Pass --skip-stripe-check "
            "only after manually verifying no active subscriptions remain."
        ) from exc

    clients: dict[tuple[str, str], Any] = {}
    blocking: list[str] = []
    for org_id, mode, customer_id in customers:
        api_key = _resolve_stripe_api_key(mode)
        if not api_key:
            raise HardEraseRefused(
                f"Hard erase refused: organization {org_id} has {mode} Stripe "
                f"customer {customer_id}, but no matching {mode} Stripe API key is "
                "configured to verify active subscriptions. Configure Stripe "
                "credentials or pass --skip-stripe-check only after manual "
                "verification."
            )
        try:
            client = stripe_client(api_key)
            non_ended = _list_non_ended_subscriptions(client, customer_id)
        except Exception as exc:
            raise HardEraseRefused(
                f"Hard erase refused: unable to verify Stripe subscriptions for "
                f"{mode} customer {customer_id} ({type(exc).__name__}). Refusing "
                "to erase organization while billing state is unknown."
            ) from exc
        clients[(mode, customer_id)] = client
        blocking.extend(
            f"{sub_id} ({status}, {mode}, customer={customer_id})"
            for sub_id, status in non_ended
        )

    if blocking and not will_cancel:
        raise HardEraseRefused(
            "Hard erase refused: organization still has non-ended Stripe "
            f"subscription(s): {', '.join(blocking)}. Cancel them first or re-run "
            "with --cancel-stripe-subscriptions."
        )
    return StripeCheck("clear", tuple(customers), clients)


def cancel_checked_subscriptions(check: StripeCheck) -> dict[str, Any]:
    """Cancel what the checked customers still have, and verify that it ended.

    A cancelled subscription does not come back, so call this as the last step
    inside the transaction that erases the rows, after everything that can still
    refuse. When Stripe fails here, ``HardEraseRefused`` rolls the erase back.
    Stripe is asked again: a subscription can have started since the check.
    """
    from accounts.services.hard_erase import HardEraseRefused

    cancelled: list[dict[str, str]] = []

    def refuse(reason: str) -> HardEraseRefused:
        done = ", ".join(item["subscription_id"] for item in cancelled)
        return HardEraseRefused(
            f"Hard erase refused: {reason}. The organization is still there"
            + (
                f", but these subscriptions are already cancelled: {done}"
                if done
                else ""
            )
        )

    for org_id, mode, customer_id in check.customers:
        client = check.clients[(mode, customer_id)]
        where = f"{mode} customer {customer_id}"
        try:
            blocking = _list_non_ended_subscriptions(client, customer_id)
        except Exception as exc:
            raise refuse(
                f"unable to verify Stripe subscriptions for {where} "
                f"({type(exc).__name__})"
            ) from exc
        for sub_id, prior_status in blocking:
            try:
                answer = client.subscriptions.cancel(sub_id)
            except Exception as exc:
                raise refuse(
                    f"failed to cancel Stripe subscription {sub_id} of {where}: "
                    f"{type(exc).__name__}"
                ) from exc
            final_status = _sub_field(answer, "status").lower()
            if final_status not in ENDED_STRIPE_SUBSCRIPTION_STATUSES:
                raise refuse(
                    f"Stripe subscription {sub_id} of {where} reported status "
                    f"{final_status!r} after cancellation instead of an ended status"
                )
            cancelled.append(
                {
                    "org_id": org_id,
                    "mode": mode,
                    "customer_id": customer_id,
                    "subscription_id": sub_id,
                    "previous_status": prior_status,
                    "status": final_status,
                }
            )
        if not blocking:
            continue
        try:
            remaining = _list_non_ended_subscriptions(client, customer_id)
        except Exception as exc:
            raise refuse(
                f"failed to verify Stripe subscription cancellation for {where}: "
                f"{type(exc).__name__}"
            ) from exc
        if remaining:
            left = ", ".join(f"{sub_id} ({status})" for sub_id, status in remaining)
            raise refuse(
                f"non-ended Stripe subscription(s) still remain on {where} after "
                f"cancellation: {left}"
            )

    if cancelled:
        logger.info(
            "hard_erase_stripe_subscriptions_cancelled",
            cancelled_count=len(cancelled),
            subscription_ids=[item["subscription_id"] for item in cancelled],
        )
    return check.result(cancelled)
