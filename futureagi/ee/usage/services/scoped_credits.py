"""Atomic scoped-credit consumption, cadence refill, Startup Plan preset,
bank-transfer invoice controls, and customer-safe billing summary engine.
"""

from __future__ import annotations

import calendar
import hashlib
import os
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import structlog
from django.apps import apps
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from ee.usage.models.custom_billing import (
    BUNDLE_CREDIT_SCOPES,
    CADENCE_TO_MONTHS,
    CREDIT_SCOPE_LABELS,
    GRANT_CADENCE_TO_MONTHS,
    VALID_CREDIT_SCOPES,
    ContractBillingCadenceChoices,
    ContractInvoiceStatusChoices,
    ContractPaymentRailChoices,
    ContractPlanKeyChoices,
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditEntryTypeChoices,
    ScopedCreditGrant,
    ScopedCreditGrantCadenceChoices,
    ScopedCreditLedgerEntry,
    is_bank_transfer_rail,
    normalize_credit_scope,
    validate_eligible_categories,
)
from ee.usage.services.config import BillingConfig

logger = structlog.get_logger(__name__)

BUNDLE_SCOPE_OSS = "oss_bundle"
BUNDLE_SCOPE_ALL_MODELS = "all_models_bundle"

OSS_MODEL_CLASSES = frozenset({"oss", "oss_flash", "oss_flagship", "oss_premium"})
FRONTIER_MODEL_CLASSES = frozenset({"frontier", "frontier_bundle"})
EXCLUDED_MODEL_CLASSES = frozenset(
    {
        "excluded",
        "excluded_from_bundle",
        "video",
        "image",
        "audio",
        "realtime_audio",
        "deep_research",
    }
)


def _add_months_date(d: date, months: int) -> date:
    """Add ``months`` calendar months to ``d``, clamping day to month end."""
    total_months = (d.year * 12 + (d.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _add_months_dt(dt: datetime, months: int) -> datetime:
    """Add ``months`` calendar months to ``dt``, preserving time & tzinfo."""
    target_date = _add_months_date(dt.date(), months)
    return dt.replace(
        year=target_date.year, month=target_date.month, day=target_date.day
    )


def _to_decimal(val: Decimal | int | float | str) -> Decimal:
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


_MICROS_PER_USD = Decimal("1000000")
_MICRO_Q = Decimal("0.000001")
_CENT_Q = Decimal("0.01")


def _usd_to_micros(val: Decimal) -> int:
    return int((val * _MICROS_PER_USD).to_integral_value())


def _exact_usd(usd: Decimal) -> Decimal:
    """``usd`` in cents when it is whole cents, else in micros. Never another amount: an
    invoice that takes more off than the ledger did would lose the difference."""
    cents = usd.quantize(_CENT_Q)
    return cents if cents == usd else usd.quantize(_MICRO_Q)


def _micros_to_usd_text(micros: int) -> str:
    return str(_exact_usd(Decimal(micros) / _MICROS_PER_USD))


def _org_namespaced_idempotency_key(organization, idem: str) -> str:
    """Build a collision-free, exact org-namespaced idempotency key (<= 80 chars).

    Fixed-length SHA-256 digest guarantees that distinct caller keys (e.g.
    ``"req-1"`` vs ``"req-10"`` vs ``"req-1#g2"``) and identical keys across
    different organizations can never prefix-collide or match ambiguously.
    """
    org_ns = str(getattr(organization, "pk", "") or "").strip()
    digest = hashlib.sha256(f"{org_ns}\x00{idem}".encode()).hexdigest()[:40]
    if org_ns:
        return f"sc:{org_ns[:36]}:{digest}"
    return f"sc:global:{digest}"


def _lookup_exact_consume_entries(
    organization, scoped_idem: str, raw_idem: str = ""
) -> list:
    """Look up existing consume ledger rows by exact org-namespaced key (or legacy fallback)."""
    org_grant_ids = [
        g.id for g in ScopedCreditGrant.objects.filter(organization=organization)
    ]
    scoped_keys = [scoped_idem, *(f"{scoped_idem}#g{gid}" for gid in org_grant_ids)]
    scoped_rows = list(
        ScopedCreditLedgerEntry.objects.select_related("grant")
        .filter(
            organization=organization,
            entry_type=ScopedCreditEntryTypeChoices.CONSUME,
            idempotency_key__in=scoped_keys,
        )
        .order_by("id")
    )
    if scoped_rows:
        return scoped_rows

    if not raw_idem or raw_idem == scoped_idem:
        return []

    legacy_keys = [raw_idem, *(f"{raw_idem}#g{gid}" for gid in org_grant_ids)]
    legacy_rows = list(
        ScopedCreditLedgerEntry.objects.select_related("grant")
        .filter(
            organization=organization,
            entry_type=ScopedCreditEntryTypeChoices.CONSUME,
            idempotency_key__in=legacy_keys,
        )
        .order_by("id")
    )
    filtered: list = []
    for row in legacy_rows:
        meta = row.metadata or {}
        req_key = meta.get("request_idempotency_key")
        if req_key is not None and req_key not in (scoped_idem, raw_idem):
            continue
        raw_key = meta.get("raw_idempotency_key")
        if raw_key is not None and raw_key != raw_idem:
            continue
        filtered.append(row)
    # A legacy split debit for raw_idem always wrote the base row with idempotency_key == raw_idem.
    if not any(e.idempotency_key == raw_idem for e in filtered):
        return []
    return filtered


def consume_scoped_credits(
    organization,
    category: str,
    amount_usd: Decimal | int | float | str | None = None,
    *,
    amount_micros: int | None = None,
    idempotency_key: str,
    reference_id: str = "",
    metadata: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Atomically apply eligible scoped credits for ``organization`` and ``category``.

    - Accepts either ``amount_usd`` (Decimal/float/str) or ``amount_micros`` (int).
    - Strictly idempotent on ``idempotency_key`` (replays return the original result
      without double-deducting).
    - Uses ``transaction.atomic()`` + ``select_for_update()`` ordered by earliest
      ``expires_at`` first.
    - When ``category`` is NOT covered by any active grant, returns
      ``applied_usd = Decimal("0.00")`` (``applied_micros = 0``) and
      ``remainder_to_bill_usd = amount_usd`` (``remainder_micros = amount_micros``)
      so normal wallet/Stripe billing proceeds without ever blocking.
    """
    norm_category = normalize_credit_scope(category)
    if norm_category not in VALID_CREDIT_SCOPES:
        raise ValueError(
            f"Invalid credit category '{category}'. Allowed: {', '.join(sorted(VALID_CREDIT_SCOPES))}."
        )
    if amount_micros is not None:
        if int(amount_micros) <= 0:
            raise ValueError("amount_micros must be positive.")
        req_amount = (Decimal(int(amount_micros)) / _MICROS_PER_USD).quantize(_MICRO_Q)
    else:
        if amount_usd is None:
            raise ValueError("amount_usd or amount_micros is required.")
        req_amount = _to_decimal(amount_usd)
        if req_amount <= Decimal("0"):
            raise ValueError("amount_usd must be positive.")
        req_amount = req_amount.quantize(_MICRO_Q)

    idem = str(idempotency_key or "").strip()
    if not idem:
        raise ValueError("idempotency_key is required.")

    now = now or timezone.now()
    extra_meta = dict(metadata or {})

    with transaction.atomic():
        # Serialize concurrent retries for the same organization before reading
        # existing idempotency rows so two callers with the same idempotency_key
        # cannot both miss existing_entries and double-bill the uncovered share.
        org_pk = getattr(organization, "pk", None)
        if org_pk is not None:
            from accounts.models.organization import Organization

            Organization.objects.select_for_update(no_key=True).filter(
                pk=org_pk
            ).first()

        # Check idempotent replay first via exact org-namespaced key match
        # (no startswith prefix scan or cross-org key collision).
        scoped_idem = _org_namespaced_idempotency_key(organization, idem)
        matched_entries = _lookup_exact_consume_entries(
            organization, scoped_idem, raw_idem=idem
        )
        if matched_entries:
            applied = sum(
                (abs(e.amount_usd) for e in matched_entries), Decimal("0.000000")
            )
            orig_req = _to_decimal(
                matched_entries[0].metadata.get("requested_amount_usd", req_amount)
            )
            remainder = max(Decimal("0.000000"), orig_req - applied)
            grants_used = [
                {
                    "grant_id": e.grant_id,
                    "grant_name": e.grant.name,
                    "applied_usd": _exact_usd(abs(e.amount_usd)),
                    "applied_micros": _usd_to_micros(abs(e.amount_usd)),
                    "balance_after_usd": _exact_usd(e.balance_after_usd),
                }
                for e in matched_entries
            ]
            return {
                "applied_usd": _exact_usd(applied),
                "remainder_to_bill_usd": _exact_usd(remainder),
                "applied_micros": _usd_to_micros(applied),
                "remainder_micros": _usd_to_micros(remainder),
                "grants_used": grants_used,
                "idempotent_replay": True,
            }

        # Lock active grants for this org ordered by earliest expiry first (NULLs last)
        grants = list(
            ScopedCreditGrant.objects.select_for_update()
            .filter(organization=organization, active=True, remaining_balance_usd__gt=0)
            .order_by(F("expires_at").asc(nulls_last=True), "created_at", "id")
        )

        remaining_to_cover = req_amount
        total_applied = Decimal("0.000000")
        grants_used = []
        entry_index = 0

        for grant in grants:
            if remaining_to_cover <= Decimal("0.000000"):
                break
            if not grant.is_active_at(now):
                continue
            if not grant.applies_to(norm_category):
                continue
            available = grant.remaining_balance_usd.quantize(_MICRO_Q)
            if available <= Decimal("0.000000"):
                continue

            deduct = min(available, remaining_to_cover).quantize(_MICRO_Q)
            new_balance = (available - deduct).quantize(_MICRO_Q)
            grant.remaining_balance_usd = new_balance
            grant.save(update_fields=["remaining_balance_usd", "updated_at"])

            entry_key = (
                scoped_idem if entry_index == 0 else f"{scoped_idem}#g{grant.id}"
            )
            entry_index += 1

            ScopedCreditLedgerEntry.objects.create(
                grant=grant,
                organization=organization,
                entry_type=ScopedCreditEntryTypeChoices.CONSUME,
                category=norm_category,
                amount_usd=-deduct,
                balance_after_usd=new_balance,
                idempotency_key=entry_key,
                reference_id=str(reference_id or ""),
                metadata={
                    **extra_meta,
                    "request_idempotency_key": scoped_idem,
                    "raw_idempotency_key": idem,
                    "requested_amount_usd": str(req_amount),
                },
            )

            total_applied += deduct
            remaining_to_cover -= deduct
            grants_used.append(
                {
                    "grant_id": grant.id,
                    "grant_name": grant.name,
                    "applied_usd": _exact_usd(deduct),
                    "applied_micros": _usd_to_micros(deduct),
                    "balance_after_usd": _exact_usd(new_balance),
                }
            )

        remainder = max(Decimal("0.000000"), remaining_to_cover)
        return {
            "applied_usd": _exact_usd(total_applied),
            "remainder_to_bill_usd": _exact_usd(remainder),
            "applied_micros": _usd_to_micros(total_applied),
            "remainder_micros": _usd_to_micros(remainder),
            "grants_used": grants_used,
            "idempotent_replay": False,
        }


def refill_monthly_scoped_credits(
    grant: ScopedCreditGrant,
    *,
    actor=None,
    now: datetime | None = None,
    paid_invoice: CustomContractInvoice | None = None,
) -> dict:
    """Refill a monthly scoped credit grant idempotently for ``now``'s YYYY-MM cycle.

    Respects ``active``, ``expires_at``, and ``total_months``.
    - ``rollover_unused=False``: resets ``remaining_balance_usd = monthly_amount_usd``.
    - ``rollover_unused=True``: adds ``monthly_amount_usd`` to ``remaining_balance_usd``.

    ``paid_invoice`` is the contract invoice whose payment caused this refill. The
    ledger entry names it, so that the refill can be taken back with the payment.
    """
    now = now or timezone.now()

    with transaction.atomic():
        # Match mark_contract_invoice_paid / apply_startup_plan_preset lock order:
        # read contract_id without a lock, lock OrganizationBillingContract first,
        # then lock ScopedCreditGrant and re-check contract_id.
        unlocked_contract_id = (
            ScopedCreditGrant.objects.filter(pk=grant.pk)
            .values_list("contract_id", flat=True)
            .first()
        )
        contract = None
        if unlocked_contract_id is not None:
            contract = (
                OrganizationBillingContract.objects.select_for_update()
                .filter(pk=unlocked_contract_id)
                .first()
            )
        locked = ScopedCreditGrant.objects.select_for_update().get(pk=grant.pk)
        contract_id = getattr(locked, "contract_id", None)
        if contract_id is not None:
            if contract_id != unlocked_contract_id:
                contract = OrganizationBillingContract.objects.filter(
                    pk=contract_id
                ).first()
            if (
                contract is None
                or contract.deleted
                or contract.organization_id != locked.organization_id
                or contract.status != ContractStatusChoices.ACTIVE
            ):
                return {
                    "refilled": False,
                    "reason": "contract_inactive",
                    "grant_id": locked.id,
                    "balance_after_usd": locked.remaining_balance_usd,
                    "months_granted": locked.months_granted,
                }
            today = now.date()
            if (
                contract.contract_start_date and today < contract.contract_start_date
            ) or (contract.contract_end_date and today > contract.contract_end_date):
                return {
                    "refilled": False,
                    "reason": "contract_out_of_window",
                    "grant_id": locked.id,
                    "balance_after_usd": locked.remaining_balance_usd,
                    "months_granted": locked.months_granted,
                }
        if not locked.active:
            return {
                "refilled": False,
                "reason": "inactive",
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }
        if locked.expires_at and now >= locked.expires_at:
            return {
                "refilled": False,
                "reason": "expired",
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }
        cadence = (
            getattr(locked, "grant_cadence", None)
            or ScopedCreditGrantCadenceChoices.MONTHLY
        )
        is_one_time = cadence == ScopedCreditGrantCadenceChoices.ONE_TIME
        cadence_months = 1 if is_one_time else GRANT_CADENCE_TO_MONTHS.get(cadence, 1)

        if is_one_time and locked.months_granted >= 1:
            return {
                "refilled": False,
                "reason": "already_granted_one_time",
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }
        if (
            not is_one_time
            and locked.total_months is not None
            and locked.months_granted >= locked.total_months
        ):
            return {
                "refilled": False,
                "reason": "total_months_reached",
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }
        if (
            not is_one_time
            and cadence_months > 1
            and locked.next_refill_at is not None
            and now < locked.next_refill_at
        ):
            return {
                "refilled": False,
                "reason": "not_due_yet",
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }

        month_token = now.strftime("%Y-%m")
        idem_key = (
            f"refill:{locked.id}:one_time"
            if is_one_time
            else f"refill:{locked.id}:{month_token}"
        )
        if ScopedCreditLedgerEntry.objects.filter(idempotency_key=idem_key).exists():
            return {
                "refilled": False,
                "reason": (
                    "already_granted_one_time"
                    if is_one_time
                    else "already_refilled_for_month"
                ),
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }

        prev_balance = locked.remaining_balance_usd
        if locked.rollover_unused:
            new_balance = (prev_balance + locked.monthly_amount_usd).quantize(_MICRO_Q)
        else:
            new_balance = locked.monthly_amount_usd.quantize(_MICRO_Q)

        locked.remaining_balance_usd = new_balance
        locked.months_granted = locked.months_granted + cadence_months
        locked.last_refilled_at = now
        locked.next_refill_at = (
            None if is_one_time else _add_months_dt(now, cadence_months)
        )
        locked.save(
            update_fields=[
                "remaining_balance_usd",
                "months_granted",
                "last_refilled_at",
                "next_refill_at",
                "updated_at",
            ]
        )

        ScopedCreditLedgerEntry.objects.create(
            grant=locked,
            organization=locked.organization,
            entry_type=(
                ScopedCreditEntryTypeChoices.GRANT
                if is_one_time
                else ScopedCreditEntryTypeChoices.REFILL
            ),
            category="",
            amount_usd=locked.monthly_amount_usd,
            balance_after_usd=new_balance,
            idempotency_key=idem_key,
            reference_id="one_time" if is_one_time else month_token,
            metadata={
                "billing_month": month_token,
                "grant_cadence": cadence,
                "rollover_unused": locked.rollover_unused,
                "previous_balance_usd": str(prev_balance),
                "refilled_on": now.date().isoformat(),
                **({"paid_invoice_id": str(paid_invoice.pk)} if paid_invoice else {}),
            },
            actor=actor,
        )

        # Keep caller's in-memory instance fresh
        grant.remaining_balance_usd = locked.remaining_balance_usd
        grant.months_granted = locked.months_granted
        grant.last_refilled_at = locked.last_refilled_at
        grant.next_refill_at = locked.next_refill_at

        return {
            "refilled": True,
            "grant_id": locked.id,
            "amount_usd": locked.monthly_amount_usd,
            "balance_after_usd": new_balance,
            "months_granted": locked.months_granted,
            "next_refill_at": locked.next_refill_at,
        }


refill_scoped_credits = refill_monthly_scoped_credits


def refill_due_monthly_scoped_credits(
    *,
    now: datetime | None = None,
    actor=None,
) -> dict:
    """Batch-refill every active scoped credit grant whose ``next_refill_at`` is due.

    Safe to call from scheduled Temporal activities or Celery beat: each grant is
    locked via ``select_for_update()`` and deduplicated per ``YYYY-MM`` cycle by
    ``refill_monthly_scoped_credits``.
    """
    now = now or timezone.now()
    today = now.date()
    due_grants = list(
        ScopedCreditGrant.objects.filter(active=True)
        .filter(
            Q(contract__isnull=True)
            | (
                Q(contract__deleted=False)
                & Q(contract__status=ContractStatusChoices.ACTIVE)
                & Q(contract__organization_id=F("organization_id"))
                & (
                    Q(contract__contract_start_date__isnull=True)
                    | Q(contract__contract_start_date__lte=today)
                )
                & (
                    Q(contract__contract_end_date__isnull=True)
                    | Q(contract__contract_end_date__gte=today)
                )
            )
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
        .filter(Q(next_refill_at__isnull=True) | Q(next_refill_at__lte=now))
        .exclude(
            grant_cadence=ScopedCreditGrantCadenceChoices.ONE_TIME,
            months_granted__gte=1,
        )
        .order_by("id")
    )
    checked = 0
    refilled = 0
    skipped = 0
    errors = 0
    results: list[dict] = []
    for grant in due_grants:
        checked += 1
        try:
            res = refill_monthly_scoped_credits(grant, actor=actor, now=now)
            results.append(res)
            if res.get("refilled"):
                refilled += 1
            else:
                skipped += 1
        except Exception as exc:  # noqa: BLE001 - isolate per-grant refill failures
            errors += 1
            results.append(
                {
                    "refilled": False,
                    "reason": "error",
                    "grant_id": grant.id,
                    "error": str(exc),
                }
            )
    return {
        "checked": checked,
        "refilled": refilled,
        "skipped": skipped,
        "errors": errors,
        "results": results,
    }


def scoped_credit_netting_available() -> bool:
    """True only when the Cloud invoice/overview path that nets scoped credits exists.

    Self-hosted deployments (no ``ee.cloud.control_plane``) have no invoice path that
    applies scoped credits, so grants must not be surfaced to customers there.
    """
    return apps.is_installed("ee.cloud.control_plane")


def _lock_legacy_subscription(organization):
    """Return ``(legacy_subscription_or_None, paid_stripe_subscription_id)``.

    A subscription is *paid* when it carries a Stripe subscription id (metered or
    platform-fee) and its plan is not already the comped ``startup`` plan.
    Must be called inside ``transaction.atomic()`` (row is locked).
    """
    try:
        from ee.usage.models.usage import OrganizationSubscription, PlanChoices
    except Exception:  # noqa: BLE001 - legacy subscription model is optional
        return None, ""
    sub = (
        OrganizationSubscription.objects.select_for_update()
        .filter(organization=organization)
        .first()
    )
    if sub is None:
        return None, ""
    if sub.plan == PlanChoices.STARTUP:
        return sub, ""
    for attr in ("stripe_subscription_id", "stripe_fee_subscription_id"):
        value = str(getattr(sub, attr, "") or "").strip()
        if value:
            return sub, value
    return sub, ""


def startup_credit_label() -> str:
    """What the Startup Plan gives, for staff: "$1,000/mo Observe + Evaluate · 12 mo"."""
    preset = BillingConfig.get().startup_credit()
    amount = f"{preset.amount_usd:,.2f}".removesuffix(".00")
    kinds = " + ".join(category.capitalize() for category in preset.categories)
    return f"${amount}/mo {kinds} · {preset.months} mo"


def apply_startup_plan_preset(
    organization,
    *,
    monthly_credit_usd: Decimal | int | float | str | None = None,
    eligible_categories: Iterable[str] | None = None,
    duration_months: int | None = None,
    grant_mode: str = "monthly",
    end_date: date | None = None,
    credit_expires_at: datetime | None = None,
    hard_spend_cap_usd: Decimal | None = None,
    actor=None,
    now: datetime | None = None,
) -> dict:
    """One-call helper to enroll ``organization`` on the Startup Plan ($0/mo +
    monthly scoped credits, self-serve add-ons & plan upgrades enabled) and
    immediately fund Month 1.

    The amount, the kinds of use and the number of months that the caller does not
    name are those of ``plans.startup.monthly_credit`` in billing.yaml.
    ``duration_months=0`` gives a credit without an end.

    ``grant_mode="once"`` gives the amount one time for the whole programme and not each
    month. ``end_date`` is the last day of the programme, in place of a number of months.
    The credit then lasts until ``credit_expires_at``, which can be later: the usage of
    the last month is billed after it. ``hard_spend_cap_usd`` is the most that the company
    can choose as its monthly spend limit.
    """
    if grant_mode not in ("monthly", "once"):
        raise ValueError(f"grant_mode is monthly or once, not {grant_mode!r}")
    if not scoped_credit_netting_available():
        logger.warning(
            "startup_plan_skipped_cloud_billing_unavailable",
            organization_id=str(getattr(organization, "id", "")),
        )
        return {
            "contract": None,
            "grant": None,
            "refill": None,
            "applied": False,
            "skipped_reason": "cloud_billing_unavailable",
            "stripe_cancel_scheduled": False,
        }
    preset = BillingConfig.get().startup_credit()
    if monthly_credit_usd is None:
        monthly_credit_usd = preset.amount_usd
    if eligible_categories is None:
        eligible_categories = preset.categories
    if duration_months is None:
        duration_months = preset.months
    now = now or timezone.now()
    credit_amount = _to_decimal(monthly_credit_usd).quantize(Decimal("0.01"))
    categories = validate_eligible_categories(list(eligible_categories))
    total_months: int | None = duration_months
    expires_at: datetime | None
    if end_date is not None:
        total_months = None  # the dates end it
        expires_at = credit_expires_at or datetime.combine(
            end_date + timedelta(days=1), time(), tzinfo=UTC
        )
    else:
        end_date = (
            _add_months_date(now.date(), duration_months) if duration_months else None
        )
        expires_at = _add_months_dt(now, duration_months) if duration_months else None
    is_once = grant_mode == "once"
    if is_once:
        total_months = None

    with transaction.atomic():
        legacy_sub, paid_stripe_sub_id = _lock_legacy_subscription(organization)
        if paid_stripe_sub_id:
            # Never cancel a paid Stripe subscription or overwrite its plan with the
            # comped Startup preset: ops must cancel/migrate the paid sub explicitly.
            logger.warning(
                "startup_plan_skipped_active_paid_subscription",
                organization_id=str(getattr(organization, "id", "")),
                stripe_subscription_id=paid_stripe_sub_id,
            )
            return {
                "contract": None,
                "grant": None,
                "refill": None,
                "applied": False,
                "skipped_reason": "active_paid_stripe_subscription",
                "active_stripe_subscription_id": paid_stripe_sub_id,
                "stripe_cancel_scheduled": False,
            }

        contract, _ = OrganizationBillingContract.objects.update_or_create(
            organization=organization,
            defaults={
                "plan_key": ContractPlanKeyChoices.STARTUP,
                "plan_display_name": "Startup Plan",
                "status": ContractStatusChoices.ACTIVE,
                "billing_cadence": ContractBillingCadenceChoices.MONTHLY,
                "billing_cycle_months": 1,
                "contract_price_usd": Decimal("0.00"),
                "payment_rail": ContractPaymentRailChoices.COMPED,
                "contract_start_date": now.date(),
                "contract_end_date": end_date,
                "allow_self_serve_addons": True,
                "allow_plan_change": True,
                "updated_by": actor,
                **(
                    {"hard_spend_cap_usd": hard_spend_cap_usd}
                    if hard_spend_cap_usd is not None
                    else {}
                ),
            },
        )

        grant_name = (
            "Startup Plan Credits" if is_once else "Startup Plan Monthly Credits"
        )
        grant = (
            ScopedCreditGrant.objects.filter(
                organization=organization,
                contract=contract,
                name=grant_name,
            )
            .order_by("id")
            .first()
        )
        if grant is None:
            grant = ScopedCreditGrant.objects.create(
                organization=organization,
                contract=contract,
                name=grant_name,
                eligible_categories=categories,
                grant_cadence=(
                    ScopedCreditGrantCadenceChoices.ONE_TIME
                    if is_once
                    else ScopedCreditGrantCadenceChoices.MONTHLY
                ),
                monthly_amount_usd=credit_amount,
                remaining_balance_usd=Decimal("0.00"),
                rollover_unused=False,
                total_months=total_months,
                starts_at=now,
                expires_at=expires_at,
                active=True,
                created_by=actor,
            )
        else:
            grant.eligible_categories = categories
            grant.monthly_amount_usd = credit_amount
            grant.total_months = total_months
            grant.expires_at = expires_at
            grant.active = True
            grant.save(
                update_fields=[
                    "eligible_categories",
                    "monthly_amount_usd",
                    "total_months",
                    "expires_at",
                    "active",
                    "updated_at",
                ]
            )

        refill_result = refill_monthly_scoped_credits(grant, actor=actor, now=now)

        # Orgs without a paid Stripe subscription keep the legacy plan row in
        # lockstep with the comped Startup contract. (Paid orgs returned early.)
        # A failure ends the transaction: with the contract and the credit alone, the
        # usage would still be charged by the plan before.
        if legacy_sub is not None:
            from ee.usage.models.usage import OrganizationSubscription, PlanChoices

            stored = OrganizationSubscription.objects.filter(pk=legacy_sub.pk).update(
                plan=PlanChoices.STARTUP
            )
            if stored != 1:
                raise RuntimeError("The Startup Plan was not stored on the plan row.")

        return {
            "contract": contract,
            "grant": grant,
            "refill": refill_result,
            "applied": True,
            "skipped_reason": "",
            "active_stripe_subscription_id": "",
            "stripe_cancel_scheduled": False,
        }


def _append_invoice_audit(
    invoice: CustomContractInvoice,
    event_type: str,
    *,
    previous_status: str,
    new_status: str,
    actor=None,
    now: datetime,
    reason: str = "",
    transfer_reference: str = "",
    paid_at: datetime | None = None,
    extra: dict | None = None,
) -> None:
    """Append an immutable audit record onto ``invoice.audit_log``."""
    entries = list(invoice.audit_log or [])
    entry = {
        "event_type": event_type,
        "at": now.isoformat(),
        "actor_id": str(getattr(actor, "pk", "") or ""),
        "actor_email": str(getattr(actor, "email", "") or ""),
        "previous_status": previous_status,
        "new_status": new_status,
        "reason": reason,
        "transfer_reference": transfer_reference,
        "paid_at": paid_at.isoformat() if paid_at else None,
    }
    if extra:
        entry.update(extra)
    entries.append(entry)
    invoice.audit_log = entries


def _commit_credit_expiry(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
) -> datetime | None:
    """Derive optional UTC expiry for contract wallet commit credits."""
    end_date = invoice.period_end or contract.contract_end_date
    if end_date is None:
        return None
    return datetime.combine(end_date, time(23, 59, 59), tzinfo=UTC)


def _commit_number(invoice: CustomContractInvoice) -> str:
    """The name under which this invoice's wallet commit stands in the ledger: the number
    it had when its payment was first recorded. Staff can correct the number later, and
    can then use the old one for another invoice, which gets a name of its own."""

    def recorded(one: CustomContractInvoice) -> str:
        for entry in one.audit_log or []:
            if entry.get("event_type") == "marked_paid" and entry.get("commit_number"):
                return str(entry["commit_number"])
        return ""

    known = recorded(invoice)
    if known:
        return known
    others = CustomContractInvoice.objects.filter(
        organization_id=invoice.organization_id
    ).exclude(pk=invoice.pk)
    if any(recorded(one) == invoice.invoice_number for one in others):
        return f"{invoice.invoice_number}:{invoice.pk}"
    return invoice.invoice_number


def _wallet_commit_history(
    invoice: CustomContractInvoice, contract: OrganizationBillingContract
) -> tuple[int, int, int]:
    """``(net_micros, grants, times_taken_back)`` of this invoice's wallet commit, from
    the ledger. The first grant has the key ``contract_commit:<invoice number>``; one
    after a payment was taken back and recorded again adds ``:again:<n>``, and what was
    taken back is an adjustment ``...:taken_back:<n>``."""
    from ee.usage.models.managed_credits import ManagedCreditEntry

    org_id = contract.organization_id
    number = _commit_number(invoice)
    granted = f"grant:{org_id}:contract_commit:{number}"
    taken = f"adjustment:{org_id}:contract_commit:{number}:taken_back:"
    rows = ManagedCreditEntry.objects.filter(organization_id=org_id).filter(
        Q(idempotency_key=granted)
        | Q(idempotency_key__startswith=f"{granted}:again:")
        | Q(idempotency_key__startswith=taken)
    )
    amounts = list(rows.values_list("amount_micros", flat=True))
    grants = sum(1 for amount in amounts if amount > 0)
    return sum(amounts), grants, len(amounts) - grants


def _take_back_wallet_commit(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    *,
    reason: str,
    actor=None,
) -> dict | None:
    """Take the unspent part of this invoice's wallet commit back. None when it has
    none. What was spent stays spent and is reported as ``shortfall_usd``: finance
    settles that with the customer, the wallet never goes below zero for it."""
    net, grants, times_taken = _wallet_commit_history(invoice, contract)
    if net <= 0 or times_taken >= grants:
        return None
    from ee.usage.services import managed_credits
    from ee.usage.services.funding import Bucket

    entry, _created = managed_credits.take_back(
        contract.organization,
        net,
        bucket=Bucket.COMMIT,
        idempotency_key=(
            f"contract_commit:{_commit_number(invoice)}:taken_back:{times_taken + 1}"
        ),
        reason=(
            f"Contract commit credits of invoice {invoice.invoice_number} taken back"
            + (f": {reason}" if reason else "")
        ),
        actor=actor,
    )
    taken = -entry.amount_micros if entry is not None else 0
    return {
        "entry_id": str(entry.id) if entry is not None else None,
        "granted_usd": _micros_to_usd_text(net),
        "taken_back_usd": _micros_to_usd_text(taken),
        "shortfall_usd": _micros_to_usd_text(net - taken),
    }


def _days_paid_for(
    invoice: CustomContractInvoice, contract: OrganizationBillingContract
) -> tuple[date, date]:
    """The first and the last day that a payment of ``invoice`` pays for. Without a period
    it is the month of the payment and the ones after it, as long as its cycle."""
    start = invoice.period_start
    if start is None:
        paid = [e.get("paid_at") for e in invoice.audit_log or [] if e.get("paid_at")]
        if invoice.paid_at is not None:
            start = invoice.paid_at.date().replace(day=1)
        elif paid:
            start = datetime.fromisoformat(paid[-1]).date().replace(day=1)
        else:
            start = invoice.created_at.date().replace(day=1)
    if invoice.period_end is not None:
        return start, invoice.period_end
    months = CADENCE_TO_MONTHS.get(invoice.billing_cadence)
    months = months or contract.billing_cycle_months or 1
    return start, _add_months_date(start, months) - timedelta(days=1)


def _is_same_period(one: CustomContractInvoice, period_start: str) -> bool:
    return one.period_start is not None and str(one.period_start) == period_start


def _is_paid_by(
    refill: ScopedCreditLedgerEntry,
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    *,
    also_later_days: bool = False,
) -> bool:
    """Whether a payment of ``invoice`` pays for this refill: it caused it, or its period
    has the day of the refill. ``also_later_days`` counts every day for which the refill
    has to last: a quarter's credit is paid for while any month of the quarter is."""
    said = refill.metadata or {}
    if said.get("paid_invoice_id") == str(invoice.pk):
        return True
    day = refill.created_at.date()
    if said.get("refilled_on"):
        day = date.fromisoformat(said["refilled_on"])
    until = day
    if also_later_days:
        if refill.entry_type == ScopedCreditEntryTypeChoices.GRANT:
            return True  # given once, for the whole contract
        months = GRANT_CADENCE_TO_MONTHS.get(said.get("grant_cadence") or "", 1)
        if months > 1:
            until = _add_months_date(day, months) - timedelta(days=1)
    first, last = _days_paid_for(invoice, contract)
    return first <= until and day <= last


def _refills_of(grant: ScopedCreditGrant) -> list[ScopedCreditLedgerEntry]:
    """The refills that can still be in the balance, the latest first. Without rollover
    each refill replaces the one before."""
    refills = list(
        ScopedCreditLedgerEntry.objects.filter(
            grant=grant,
            entry_type__in=(
                ScopedCreditEntryTypeChoices.REFILL,
                ScopedCreditEntryTypeChoices.GRANT,
            ),
        ).order_by("-created_at", "-id")
    )
    return refills if grant.rollover_unused else refills[:1]


def _taken_and_not_given_back(
    contract: OrganizationBillingContract,
) -> list[ScopedCreditLedgerEntry]:
    entries = list(
        ScopedCreditLedgerEntry.objects.filter(
            grant__contract=contract,
            grant__deleted=False,
            entry_type=ScopedCreditEntryTypeChoices.ADJUST,
            idempotency_key__startswith="taken_back:",
        ).order_by("created_at", "id")
    )
    done = set(
        ScopedCreditLedgerEntry.objects.filter(
            idempotency_key__in=[f"given_back:{entry.pk}" for entry in entries]
        ).values_list("idempotency_key", flat=True)
    )
    return [entry for entry in entries if f"given_back:{entry.pk}" not in done]


def _paid_invoices(
    contract: OrganizationBillingContract,
) -> list[CustomContractInvoice]:
    return list(
        CustomContractInvoice.objects.filter(
            contract=contract, status=ContractInvoiceStatusChoices.PAID
        )
    )


def _lock_organization(contract: OrganizationBillingContract) -> None:
    """Before any grant or wallet is locked: ``consume_scoped_credits`` and the tool
    settlement begin with this lock too, so nobody waits for the other in a circle."""
    from accounts.models.organization import Organization

    Organization.objects.select_for_update(no_key=True).filter(
        pk=contract.organization_id
    ).first()


def _parts_paid_by(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    grant: ScopedCreditGrant,
    paid: list[CustomContractInvoice],
    taken_before: dict[str, Decimal],
) -> list[tuple[ScopedCreditLedgerEntry, Decimal]]:
    """The refills that only ``invoice`` paid for, while ``paid`` still pay for the
    contract, and what is not taken of each."""
    period = str(invoice.period_start or "")
    return [
        (refill, refill.amount_usd - taken_before.get(str(refill.pk), Decimal("0")))
        for refill in _refills_of(grant)
        if _is_paid_by(refill, invoice, contract)
        and not any(
            _is_same_period(other, period)
            or _is_paid_by(refill, other, contract, also_later_days=True)
            for other in paid
        )
    ]


def _take_back_scoped_credits(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    *,
    paid: list[CustomContractInvoice],
    whole_contract: bool,
    reason: str,
    actor=None,
) -> list[dict]:
    """Stop the contract's scoped credits that nobody has paid for.

    With ``whole_contract`` no payment is left. The balance of each grant is put aside and
    nothing else changes: its refill dates and counters go on as if it were there, and the
    next payment for the contract brings it back (``_give_scoped_credits_back``).

    Otherwise the ``paid`` invoices carry the contract on. Only refills that nobody but
    ``invoice`` paid for are taken.
    """
    if contract.payment_rail == ContractPaymentRailChoices.COMPED:
        return []  # these credits never depended on a payment
    taken: list[dict] = []
    taken_before: dict[str, Decimal] = {}
    for entry in _taken_and_not_given_back(contract):
        refill_id = (entry.metadata or {}).get("refill_entry_id") or ""
        taken_before[refill_id] = (
            taken_before.get(refill_id, Decimal("0")) - entry.amount_usd
        )
    grants = list(
        ScopedCreditGrant.objects.select_for_update()
        .filter(
            contract=contract, organization_id=contract.organization_id, active=True
        )
        .order_by("id")
    )
    for grant in grants:
        balance = grant.remaining_balance_usd.quantize(_MICRO_Q)
        parts: list[tuple[ScopedCreditLedgerEntry | None, Decimal]]
        if whole_contract:
            refills = _refills_of(grant)
            granted = sum((one.amount_usd for one in refills), Decimal("0"))
            granted -= sum(
                (taken_before.get(str(one.pk), Decimal("0")) for one in refills),
                Decimal("0"),
            )
            granted = max(granted, balance)
            parts = [(None, balance)]
        else:
            own = _parts_paid_by(invoice, contract, grant, paid, taken_before)
            granted = sum((max(Decimal("0"), left) for _, left in own), Decimal("0"))
            parts, rest = [], balance
            for refill, left in own:
                amount = max(Decimal("0"), min(rest, left)).quantize(_MICRO_Q)
                parts.append((refill, amount))
                rest -= amount
        if granted <= 0:
            continue
        gone = Decimal("0")
        for source, amount in parts:
            if amount <= 0:
                continue
            gone += amount
            prefix = f"taken_back:{grant.pk}:{invoice.pk}:"
            times = ScopedCreditLedgerEntry.objects.filter(
                idempotency_key__startswith=prefix
            ).count()
            ScopedCreditLedgerEntry.objects.create(
                grant=grant,
                organization_id=grant.organization_id,
                entry_type=ScopedCreditEntryTypeChoices.ADJUST,
                category="",
                amount_usd=-amount,
                balance_after_usd=balance - gone,
                idempotency_key=f"{prefix}{times + 1}",
                reference_id=invoice.invoice_number,
                metadata={
                    "reason": reason,
                    "invoice_id": str(invoice.pk),
                    "period_start": str(invoice.period_start or ""),
                    "refill_entry_id": str(source.pk) if source else None,
                    "whole_contract": whole_contract,
                },
                actor=actor,
            )
        grant.remaining_balance_usd = balance - gone
        grant.save(update_fields=["remaining_balance_usd", "updated_at"])
        taken.append(
            {
                "grant_id": str(grant.id),
                "granted_usd": str(_exact_usd(granted)),
                "taken_back_usd": str(_exact_usd(gone)),
                "shortfall_usd": str(_exact_usd(granted - gone)),
            }
        )
    return taken


def _is_refill_due(grant: ScopedCreditGrant, now: datetime) -> bool:
    if grant.grant_cadence == ScopedCreditGrantCadenceChoices.ONE_TIME:
        return grant.months_granted < 1
    if grant.total_months is not None and grant.months_granted >= grant.total_months:
        return False
    return grant.next_refill_at is None or grant.next_refill_at <= now


def _give_scoped_credits_back(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    *,
    now: datetime,
    only_own: bool = False,
    actor=None,
) -> list[dict]:
    """Bring back what ``_take_back_scoped_credits`` took, now that ``invoice`` is paid.

    A payment always brings back what was taken with it, or with an invoice for the same
    period that it replaces. When it takes over a contract that nobody paid for, it pays
    for one refill: for the one that is due now, or else for the running one, whose
    balance was put aside. Without rollover nothing of an older refill comes back after a
    newer one, because it would have been replaced."""
    given: list[dict] = []
    waiting: dict[int, list[ScopedCreditLedgerEntry]] = {}
    for entry in _taken_and_not_given_back(contract):
        waiting.setdefault(entry.grant_id, []).append(entry)
    for grant_id in sorted(waiting):
        grant = ScopedCreditGrant.objects.select_for_update().get(pk=grant_id)
        own, others = [], []
        for entry in waiting[grant_id]:
            said = entry.metadata or {}
            is_own = said.get("invoice_id") == str(invoice.pk) or _is_same_period(
                invoice, said.get("period_start") or ""
            )
            if is_own:
                own.append(entry)
            elif said.get("whole_contract"):
                others.append(entry)
        back = [(entry, -entry.amount_usd) for entry in own]
        if others and not own and not only_own:
            if not _is_refill_due(grant, now):
                back = [(others[-1], -others[-1].amount_usd)]
            elif not grant.rollover_unused:
                # The refill that comes now replaces it. Nobody paid for that month.
                back = [(entry, Decimal("0")) for entry in others]
                months = GRANT_CADENCE_TO_MONTHS.get(grant.grant_cadence, 1)
                grant.months_granted = max(0, grant.months_granted - months)
        latest = next(iter(_refills_of(grant)), None)
        for entry, amount in back:
            if (
                not grant.rollover_unused
                and latest is not None
                and latest.created_at > entry.created_at
            ):
                amount = Decimal("0")
            grant.remaining_balance_usd = (
                grant.remaining_balance_usd + amount
            ).quantize(_MICRO_Q)
            ScopedCreditLedgerEntry.objects.create(
                grant=grant,
                organization_id=grant.organization_id,
                entry_type=ScopedCreditEntryTypeChoices.ADJUST,
                category="",
                amount_usd=amount,
                balance_after_usd=grant.remaining_balance_usd,
                idempotency_key=f"given_back:{entry.pk}",
                reference_id=invoice.invoice_number,
                metadata={"invoice_id": str(invoice.pk), "gives_back": str(entry.pk)},
                actor=actor,
            )
            given.append(
                {"grant_id": str(grant.id), "given_back_usd": str(_exact_usd(amount))}
            )
        if back:
            grant.save(
                update_fields=["remaining_balance_usd", "months_granted", "updated_at"]
            )
    return given


def _payment_gave_credits(invoice: CustomContractInvoice) -> bool | None:
    """Whether the last recorded payment gave credits that were not taken back since.
    None when no payment is on record."""
    for entry in reversed(invoice.audit_log or []):
        if "credits_taken_back" in entry:
            return False
        if entry.get("event_type") == "marked_paid":
            return bool(entry.get("gave_credits", True))
    return None


def _is_over(contract: OrganizationBillingContract, now: datetime) -> str:
    """Why a payment does not switch this contract on, or ""."""
    if contract.status == ContractStatusChoices.CANCELED:
        return "contract_canceled"
    has_ended = (
        contract.contract_end_date is not None
        and contract.contract_end_date < now.date()
    )
    if contract.status == ContractStatusChoices.EXPIRED or has_ended:
        return "contract_expired"
    return ""


def _was_over_when_taken_back(invoice: CustomContractInvoice) -> bool:
    """The contract was over already when this payment was taken back. The credits are
    from the time before, so the same payment brings them back all the same."""
    for entry in reversed(invoice.audit_log or []):
        if "credits_taken_back" in entry:
            return bool(entry["credits_taken_back"].get("contract_was_over"))
    return False


def _take_credits_back(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    *,
    reason: str,
    now: datetime,
    actor=None,
) -> dict:
    """Take back what the payment of ``invoice`` gave. Call it with the invoice, the
    contract and the organization locked, after the status of both is set."""
    paid = [one for one in _paid_invoices(contract) if one.pk != invoice.pk]
    # Grants before the wallet, as when a payment is recorded.
    scoped = _take_back_scoped_credits(
        invoice,
        contract,
        paid=paid,
        whole_contract=not paid and contract.status != ContractStatusChoices.ACTIVE,
        reason=reason,
        actor=actor,
    )
    wallet = _take_back_wallet_commit(invoice, contract, reason=reason, actor=actor)
    for part in [*scoped, *([wallet] if wallet else [])]:
        if Decimal(part["shortfall_usd"]) > 0:
            logger.warning(
                "contract_credits_spent_before_payment_was_taken_back",
                organization_id=str(contract.organization_id),
                invoice_number=invoice.invoice_number,
                shortfall_usd=part["shortfall_usd"],
            )
    return {
        "wallet_commit": wallet,
        "scoped_credits": scoped,
        "contract_was_over": bool(_is_over(contract, now)),
    }


def _fund_contract_wallet_commit(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
    *,
    actor=None,
) -> dict | None:
    """Grant configured contract wallet commit credits idempotently upon payment.

    Recording the same payment again grants nothing. After the commit was taken back a
    new payment fills it up again: what the customer had spent by then was never taken,
    so it is not granted a second time.
    """
    commit_usd = getattr(contract, "included_wallet_commit_usd", None)
    if commit_usd is None:
        return None
    commit_dec = _to_decimal(commit_usd)
    if commit_dec <= Decimal("0"):
        return None
    from ee.usage.services import managed_credits
    from ee.usage.services.funding import Bucket

    amount_micros = _usd_to_micros(commit_dec)
    key = f"contract_commit:{_commit_number(invoice)}"
    net, grants, times_taken = _wallet_commit_history(invoice, contract)
    if times_taken and times_taken >= grants:
        amount_micros -= net
        if amount_micros <= 0:
            return None
        key = f"{key}:again:{grants}"
    elif grants > 1:
        key = f"{key}:again:{grants - 1}"
    expires_at = _commit_credit_expiry(invoice, contract)
    entry, created = managed_credits.grant(
        contract.organization,
        amount_micros,
        idempotency_key=key,
        actor=actor,
        note=f"Contract commit credits for invoice {invoice.invoice_number}",
        bucket=Bucket.COMMIT,
        expires_at=expires_at,
        staff_authorized=True,
    )
    return {
        "entry_id": str(entry.id),
        "created": created,
        "bucket": Bucket.COMMIT.value,
        "amount_usd": _micros_to_usd_text(entry.amount_micros),
        "amount_micros": entry.amount_micros,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


def _send_contract_invoice_email(
    invoice: CustomContractInvoice,
    contract: OrganizationBillingContract,
) -> bool:
    """Best-effort send of wire/invoice instructions email via Cloud NotificationService."""
    try:
        from ee.cloud.billing.notifications import NotificationService
    except ImportError:
        logger.info(
            "contract_invoice_notification_service_unavailable",
            invoice_number=invoice.invoice_number,
        )
        return False

    wire_instructions = str(getattr(contract, "wire_instructions", "") or "").strip()
    try:
        sent = NotificationService.send_contract_invoice_issued(
            org_id=str(invoice.organization_id),
            invoice_number=invoice.invoice_number,
            amount_usd=str(invoice.amount_usd.quantize(_CENT_Q)),
            due_date=invoice.due_date.isoformat() if invoice.due_date else "",
            payment_rail=invoice.payment_rail,
            period_start=invoice.period_start.isoformat()
            if invoice.period_start
            else "",
            period_end=invoice.period_end.isoformat() if invoice.period_end else "",
            wire_instructions=wire_instructions,
        )
        return sent is not False
    except Exception:  # noqa: BLE001 - email failure must not roll back status update
        logger.warning(
            "contract_invoice_issued_notification_failed",
            org_id=str(invoice.organization_id),
            invoice_number=invoice.invoice_number,
            exc_info=True,
        )
        return False


def mark_contract_invoice_sent(
    invoice: CustomContractInvoice,
    *,
    note: str = "",
    actor=None,
    now: datetime | None = None,
    send_email: bool = True,
) -> dict:
    """Transition a ``draft`` contract invoice to ``pending_transfer`` (bank transfer)
    or ``sent`` (other rails), record an audit entry, and send wire instructions email.
    """
    now = now or timezone.now()
    note_clean = str(note or "").strip()

    with transaction.atomic():
        locked_inv = (
            CustomContractInvoice.objects.select_for_update(of=("self",))
            .select_related("contract", "organization")
            .get(pk=invoice.pk)
        )
        locked_contract = OrganizationBillingContract.objects.select_for_update().get(
            pk=locked_inv.contract_id
        )
        if locked_inv.organization_id != locked_contract.organization_id:
            raise ValueError(
                "Invoice organization does not match parent contract organization."
            )
        if locked_inv.status != ContractInvoiceStatusChoices.DRAFT:
            raise ValueError(
                f"Only draft contract invoices can be marked sent / pending transfer "
                f"(current status: {locked_inv.status})."
            )

        previous_status = locked_inv.status
        target_status = (
            ContractInvoiceStatusChoices.PENDING_TRANSFER
            if is_bank_transfer_rail(locked_inv.payment_rail)
            else ContractInvoiceStatusChoices.SENT
        )
        locked_inv.status = target_status
        if locked_inv.recorded_by_id is None and actor is not None:
            locked_inv.recorded_by = actor
        _append_invoice_audit(
            locked_inv,
            "marked_sent_pending_transfer",
            previous_status=previous_status,
            new_status=target_status,
            actor=actor,
            now=now,
            reason=note_clean,
            transfer_reference=locked_inv.bank_transfer_reference,
        )
        locked_inv.save(
            update_fields=["status", "recorded_by", "audit_log", "updated_at"]
        )

    notification_sent = (
        _send_contract_invoice_email(locked_inv, locked_contract)
        if send_email
        else False
    )

    invoice.status = locked_inv.status
    invoice.recorded_by = locked_inv.recorded_by
    invoice.audit_log = locked_inv.audit_log
    return {
        "invoice": locked_inv,
        "contract": locked_contract,
        "previous_status": previous_status,
        "status": locked_inv.status,
        "notification_sent": notification_sent,
    }


def mark_contract_invoice_paid(
    invoice: CustomContractInvoice,
    *,
    transfer_reference: str = "",
    mercury_reference: str = "",
    paid_at: datetime | None = None,
    payment_note: str = "",
    actor=None,
    now: datetime | None = None,
) -> dict:
    """Atomically mark a CustomContractInvoice paid (Stripe or Bank Transfer),
    activate eligible contracts, trigger due scoped-credit refills, and fund any
    configured contract commit-wallet credits.

    Guards:
    - Refuses ``void`` invoices (raises ``ValueError``).
    - Refuses deleted contracts (raises ``ValueError``).
    - Never auto-reactivates ``canceled`` or ``expired`` (including past end-date)
      contracts, and skips credit grants/refills when activation is blocked.
    """
    now = now or timezone.now()
    ref = str(transfer_reference or mercury_reference or "").strip()
    note_clean = str(payment_note or "").strip()

    with transaction.atomic():
        locked_inv = (
            CustomContractInvoice.objects.select_for_update(of=("self",))
            .select_related("contract", "organization")
            .get(pk=invoice.pk)
        )
        locked_contract = OrganizationBillingContract.objects.select_for_update().get(
            pk=locked_inv.contract_id
        )
        if locked_inv.organization_id != locked_contract.organization_id:
            raise ValueError(
                "Invoice organization does not match parent contract organization."
            )
        if locked_inv.status == ContractInvoiceStatusChoices.VOID:
            raise ValueError("Cannot mark a void contract invoice as paid.")
        if getattr(locked_contract, "deleted", False):
            raise ValueError("Cannot mark invoice paid for a deleted contract.")

        _lock_organization(locked_contract)
        activation_blocked_reason = _is_over(locked_contract, now)
        gives_back_only = bool(activation_blocked_reason) and _was_over_when_taken_back(
            locked_inv
        )

        previous_status = locked_inv.status
        prior_paid_at = locked_inv.paid_at
        locked_inv.status = ContractInvoiceStatusChoices.PAID
        if paid_at is not None:
            locked_inv.paid_at = paid_at
        elif not locked_inv.paid_at:
            locked_inv.paid_at = now
        if ref:
            locked_inv.bank_transfer_reference = ref
        if note_clean:
            prefix = f"{locked_inv.notes}\n" if locked_inv.notes else ""
            locked_inv.notes = f"{prefix}[Payment note] {note_clean}"
        if locked_inv.recorded_by_id is None and actor is not None:
            locked_inv.recorded_by = actor

        _append_invoice_audit(
            locked_inv,
            "marked_paid",
            previous_status=previous_status,
            new_status=ContractInvoiceStatusChoices.PAID,
            actor=actor,
            now=now,
            reason=note_clean,
            transfer_reference=locked_inv.bank_transfer_reference,
            paid_at=locked_inv.paid_at,
            extra={
                "prior_paid_at": prior_paid_at.isoformat() if prior_paid_at else None,
                "commit_number": _commit_number(locked_inv),
                "gave_credits": (
                    not activation_blocked_reason
                    or gives_back_only
                    or _payment_gave_credits(locked_inv) is True
                ),
            },
        )
        locked_inv.save(
            update_fields=[
                "status",
                "paid_at",
                "bank_transfer_reference",
                "notes",
                "recorded_by",
                "audit_log",
                "updated_at",
            ]
        )

        contract_activated = False
        if (
            not activation_blocked_reason
            and locked_contract.status != ContractStatusChoices.ACTIVE
        ):
            locked_contract.status = ContractStatusChoices.ACTIVE
            if actor is not None:
                locked_contract.updated_by = actor
            locked_contract.save(update_fields=["status", "updated_by", "updated_at"])
            contract_activated = True

        refills: list[dict] = []
        given_back: list[dict] = []
        wallet_commit_grant: dict | None = None
        if (
            not activation_blocked_reason
            and locked_contract.status == ContractStatusChoices.ACTIVE
        ):
            given_back = _give_scoped_credits_back(
                locked_inv, locked_contract, now=now, actor=actor
            )
            due_grants = list(
                ScopedCreditGrant.objects.filter(
                    organization_id=locked_contract.organization_id,
                    active=True,
                )
                .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
                .order_by("id")
            )
            for grant in due_grants:
                if grant.next_refill_at is None or grant.next_refill_at <= now:
                    refills.append(
                        refill_monthly_scoped_credits(
                            grant, actor=actor, now=now, paid_invoice=locked_inv
                        )
                    )
            wallet_commit_grant = _fund_contract_wallet_commit(
                locked_inv, locked_contract, actor=actor
            )
        elif gives_back_only:
            given_back = _give_scoped_credits_back(
                locked_inv, locked_contract, now=now, only_own=True, actor=actor
            )
            if _wallet_commit_history(locked_inv, locked_contract)[1]:
                wallet_commit_grant = _fund_contract_wallet_commit(
                    locked_inv, locked_contract, actor=actor
                )

        invoice.status = locked_inv.status
        invoice.paid_at = locked_inv.paid_at
        invoice.bank_transfer_reference = locked_inv.bank_transfer_reference
        invoice.notes = locked_inv.notes
        invoice.recorded_by = locked_inv.recorded_by
        invoice.audit_log = locked_inv.audit_log

        return {
            "invoice": locked_inv,
            "contract": locked_contract,
            "contract_activated": contract_activated,
            "activation_blocked_reason": activation_blocked_reason,
            "refills": refills,
            "scoped_credits_given_back": given_back,
            "scoped_credits_still_put_aside_usd": str(
                _exact_usd(
                    -sum(
                        (
                            entry.amount_usd
                            for entry in _taken_and_not_given_back(locked_contract)
                        ),
                        Decimal("0"),
                    )
                )
            ),
            "wallet_commit_grant": wallet_commit_grant,
        }


def revert_contract_invoice_to_unpaid(
    invoice: CustomContractInvoice,
    *,
    reason: str = "",
    actor=None,
    now: datetime | None = None,
) -> dict:
    """Safely revert a misclicked ``paid`` or bounced bank-transfer invoice back to
    ``pending_transfer`` (or ``sent`` / ``overdue``) with a full audit trail entry.

    If the parent contract has no other paid invoices and is currently ``active``
    (non-comped), reverts the contract status to ``pending_payment``.

    What the payment gave goes with it, in the same transaction: the unspent wallet
    commit and the scoped credits (``_take_credits_back``). ``audit_log`` keeps the
    amounts, also what had been spent already.
    """
    now = now or timezone.now()
    reason_clean = str(reason or "").strip()

    with transaction.atomic():
        locked_inv = (
            CustomContractInvoice.objects.select_for_update(of=("self",))
            .select_related("contract", "organization")
            .get(pk=invoice.pk)
        )
        locked_contract = OrganizationBillingContract.objects.select_for_update().get(
            pk=locked_inv.contract_id
        )
        if locked_inv.status != ContractInvoiceStatusChoices.PAID:
            raise ValueError(
                f"Only paid contract invoices can be reverted to unpaid "
                f"(current status: {locked_inv.status})."
            )

        _lock_organization(locked_contract)
        prior_paid_at = locked_inv.paid_at
        prior_ref = locked_inv.bank_transfer_reference
        if locked_inv.due_date is not None and locked_inv.due_date < now.date():
            target_status = ContractInvoiceStatusChoices.OVERDUE
        elif is_bank_transfer_rail(locked_inv.payment_rail):
            target_status = ContractInvoiceStatusChoices.PENDING_TRANSFER
        else:
            target_status = ContractInvoiceStatusChoices.SENT

        locked_inv.status = target_status
        locked_inv.paid_at = None

        contract_reverted = False
        has_other_paid = (
            CustomContractInvoice.objects.filter(
                contract=locked_contract,
                status=ContractInvoiceStatusChoices.PAID,
            )
            .exclude(pk=locked_inv.pk)
            .exists()
        )
        if (
            locked_contract.status == ContractStatusChoices.ACTIVE
            and not has_other_paid
            and locked_contract.payment_rail != ContractPaymentRailChoices.COMPED
        ):
            locked_contract.status = ContractStatusChoices.PENDING_PAYMENT
            if actor is not None:
                locked_contract.updated_by = actor
            locked_contract.save(update_fields=["status", "updated_by", "updated_at"])
            contract_reverted = True

        taken_back: dict[str, Any] = {"wallet_commit": None, "scoped_credits": []}
        if _payment_gave_credits(locked_inv) is not False:
            taken_back = _take_credits_back(
                locked_inv, locked_contract, reason=reason_clean, now=now, actor=actor
            )
        _append_invoice_audit(
            locked_inv,
            "reverted_to_unpaid",
            previous_status=ContractInvoiceStatusChoices.PAID,
            new_status=target_status,
            actor=actor,
            now=now,
            reason=reason_clean,
            transfer_reference=prior_ref,
            paid_at=None,
            extra={
                "prior_paid_at": prior_paid_at.isoformat() if prior_paid_at else None,
                "credits_taken_back": taken_back,
            },
        )
        locked_inv.save(update_fields=["status", "paid_at", "audit_log", "updated_at"])

        invoice.status = locked_inv.status
        invoice.paid_at = locked_inv.paid_at
        invoice.audit_log = locked_inv.audit_log
        return {
            "invoice": locked_inv,
            "contract": locked_contract,
            "previous_status": ContractInvoiceStatusChoices.PAID,
            "status": target_status,
            "contract_reverted": contract_reverted,
            "credits_taken_back": taken_back,
        }


def void_contract_invoice(
    invoice: CustomContractInvoice,
    *,
    reason: str = "",
    actor=None,
    now: datetime | None = None,
) -> dict:
    """Void a ``draft``, ``sent``, ``pending_transfer``, or ``overdue`` invoice
    with an audit log entry. Refuses already-paid invoices.

    A payment of it that was taken back by an earlier version left its credits in place;
    they are taken back here, also when the invoice is void already.
    """
    now = now or timezone.now()
    reason_clean = str(reason or "").strip()

    with transaction.atomic():
        locked_inv = (
            CustomContractInvoice.objects.select_for_update(of=("self",))
            .select_related("contract", "organization")
            .get(pk=invoice.pk)
        )
        if locked_inv.status == ContractInvoiceStatusChoices.PAID:
            raise ValueError(
                "Cannot void a paid contract invoice; revert it to unpaid first."
            )
        locked_contract = OrganizationBillingContract.objects.select_for_update().get(
            pk=locked_inv.contract_id
        )
        _lock_organization(locked_contract)
        taken_back = (
            _take_credits_back(
                locked_inv, locked_contract, reason=reason_clean, now=now, actor=actor
            )
            if _payment_gave_credits(locked_inv)
            else None
        )
        previous_status = locked_inv.status
        was_void = previous_status == ContractInvoiceStatusChoices.VOID
        if was_void and taken_back is None:
            return {
                "invoice": locked_inv,
                "voided": False,
                "previous_status": ContractInvoiceStatusChoices.VOID,
                "status": ContractInvoiceStatusChoices.VOID,
                "credits_taken_back": None,
            }

        locked_inv.status = ContractInvoiceStatusChoices.VOID
        _append_invoice_audit(
            locked_inv,
            "credits_taken_back" if was_void else "voided",
            previous_status=previous_status,
            new_status=ContractInvoiceStatusChoices.VOID,
            actor=actor,
            now=now,
            reason=reason_clean,
            transfer_reference=locked_inv.bank_transfer_reference,
            extra={"credits_taken_back": taken_back} if taken_back else None,
        )
        locked_inv.save(update_fields=["status", "audit_log", "updated_at"])

        invoice.status = locked_inv.status
        invoice.audit_log = locked_inv.audit_log
        return {
            "invoice": locked_inv,
            "voided": not was_void,
            "previous_status": previous_status,
            "status": ContractInvoiceStatusChoices.VOID,
            "credits_taken_back": taken_back,
        }


def get_org_custom_billing_summary(
    organization,
    *,
    now: datetime | None = None,
) -> dict:
    """Return customer-safe custom contract + scoped credits summary for ``organization``.

    SECURITY INVARIANT: ``internal_notes`` is NEVER exposed in the returned dict.
    """
    now = now or timezone.now()

    contract = (
        OrganizationBillingContract.objects.filter(organization=organization)
        .prefetch_related("invoices")
        .first()
    )

    custom_contract_payload = None
    if contract is not None:
        recent_invoices = []
        for inv in contract.invoices.all().order_by("-created_at")[:10]:
            recent_invoices.append(
                {
                    "invoice_number": inv.invoice_number,
                    "po_number": inv.po_number,
                    "amount_usd": float(inv.amount_usd),
                    "billing_cadence": inv.billing_cadence,
                    "period_start": inv.period_start.isoformat()
                    if inv.period_start
                    else None,
                    "period_end": inv.period_end.isoformat()
                    if inv.period_end
                    else None,
                    "due_date": inv.due_date.isoformat() if inv.due_date else None,
                    "payment_rail": inv.payment_rail,
                    "payment_rail_label": (
                        "Bank Transfer"
                        if is_bank_transfer_rail(inv.payment_rail)
                        else inv.get_payment_rail_display()
                    ),
                    "status": inv.status,
                    "paid_at": inv.paid_at.isoformat() if inv.paid_at else None,
                    "bank_transfer_reference": inv.bank_transfer_reference,
                    "mercury_transfer_reference": inv.bank_transfer_reference,
                }
            )

        is_expired = (
            contract.contract_end_date is not None
            and contract.contract_end_date < now.date()
        )
        is_active = contract.status == ContractStatusChoices.ACTIVE and not is_expired
        effective_status = (
            ContractStatusChoices.EXPIRED
            if is_expired and contract.status == ContractStatusChoices.ACTIVE
            else contract.status
        )
        custom_contract_payload = {
            "active": is_active,
            "expired": is_expired,
            "plan_key": contract.plan_key,
            "plan_display_name": contract.plan_display_name,
            "status": effective_status,
            "billing_cadence": contract.billing_cadence,
            "billing_cycle_months": contract.billing_cycle_months,
            "contract_price_usd": float(contract.contract_price_usd),
            "payment_rail": contract.payment_rail,
            "payment_rail_label": (
                "Bank Transfer"
                if is_bank_transfer_rail(contract.payment_rail)
                else contract.get_payment_rail_display()
            ),
            "wire_instructions": contract.wire_instructions,
            "included_wallet_commit_usd": (
                float(contract.included_wallet_commit_usd)
                if contract.included_wallet_commit_usd is not None
                else 0.0
            ),
            "contract_start_date": (
                contract.contract_start_date.isoformat()
                if contract.contract_start_date
                else None
            ),
            "contract_end_date": (
                contract.contract_end_date.isoformat()
                if contract.contract_end_date
                else None
            ),
            "next_invoice_date": (
                contract.next_invoice_date.isoformat()
                if contract.next_invoice_date
                else None
            ),
            "custom_limits": contract.effective_custom_limits() if is_active else {},
            "allow_self_serve_addons": bool(contract.allow_self_serve_addons),
            "allow_plan_change": bool(contract.allow_plan_change),
            "recent_invoices": recent_invoices,
        }

    netting_available = scoped_credit_netting_available()
    # Without the Cloud invoice path nothing nets scoped credits against usage, so
    # showing grants (e.g. Startup $1,000/mo) would advertise credits that can never
    # be applied. Hide them on self-hosted deployments.
    active_grants = (
        [
            g
            for g in ScopedCreditGrant.objects.filter(
                organization=organization, active=True
            ).order_by(F("expires_at").asc(nulls_last=True), "created_at", "id")
            if g.is_active_at(now)
        ]
        if netting_available
        else []
    )

    total_remaining = sum(
        (g.remaining_balance_usd for g in active_grants), Decimal("0.00")
    )
    total_monthly = sum((g.monthly_amount_usd for g in active_grants), Decimal("0.00"))

    grants_payload = [
        {
            "id": g.id,
            "name": g.name,
            "eligible_categories": list(g.eligible_categories or []),
            "eligible_category_labels": [
                CREDIT_SCOPE_LABELS.get(c, c) for c in (g.eligible_categories or [])
            ],
            "grant_cadence": (
                getattr(g, "grant_cadence", None)
                or ScopedCreditGrantCadenceChoices.MONTHLY
            ),
            "grant_amount_usd": float(g.monthly_amount_usd),
            "monthly_amount_usd": float(g.monthly_amount_usd),
            "remaining_balance_usd": float(g.remaining_balance_usd),
            "rollover_unused": bool(g.rollover_unused),
            "months_granted": g.months_granted,
            "total_months": g.total_months,
            "next_refill_at": g.next_refill_at.isoformat()
            if g.next_refill_at
            else None,
            "expires_at": g.expires_at.isoformat() if g.expires_at else None,
        }
        for g in active_grants
    ]

    return {
        "custom_contract": custom_contract_payload,
        "scoped_credits": {
            "total_remaining_usd": float(total_remaining),
            "total_monthly_usd": float(total_monthly),
            "grants": grants_payload,
            "netting_available": netting_available,
        },
    }


# ── Model Bundle Scoped Credits (Zero-Debt, Deterministic Draw Order, Config-Driven Expiry) ──


def configured_bundle_promo_expire_at() -> datetime | None:
    """Return configured bundle promo expiry timestamp, or ``None`` if unset.

    100% config-driven (reads ``BUNDLE_PROMO_EXPIRE_AT`` or ``PROMO_EXPIRE_AT``
    from Django settings / environment); no commercial promo dates are hardcoded
    in this open/EE module.
    """
    raw = (
        getattr(settings, "BUNDLE_PROMO_EXPIRE_AT", None)
        or os.environ.get("BUNDLE_PROMO_EXPIRE_AT")
        or getattr(settings, "PROMO_EXPIRE_AT", None)
        or os.environ.get("PROMO_EXPIRE_AT")
        or ""
    )
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def bundle_draw_order_for_model_class(
    model_class: str,
    *,
    allow_all_models_fallback_for_oss: bool = True,
) -> tuple[str, ...]:
    """Return the strict deterministic bundle credit draw order for ``model_class``.

    - OSS models (``oss``, ``oss_flash``, ``oss_flagship``, ``oss_premium``):
      draw ``oss_bundle`` FIRST, optionally followed by ``all_models_bundle``
      (for multi-pool accounts after their OSS pool is exhausted).
    - Frontier models (``frontier``, ``frontier_bundle``):
      draw ``all_models_bundle`` ONLY — NEVER draws ``oss_bundle``.
    - Excluded models (video, image, realtime audio, deep-research):
      empty tuple — ZERO bundle credit applied.
    """
    norm = str(model_class or "").strip().lower()
    if norm in OSS_MODEL_CLASSES:
        if allow_all_models_fallback_for_oss:
            return (BUNDLE_SCOPE_OSS, BUNDLE_SCOPE_ALL_MODELS)
        return (BUNDLE_SCOPE_OSS,)
    if norm in FRONTIER_MODEL_CLASSES:
        return (BUNDLE_SCOPE_ALL_MODELS,)
    if norm in EXCLUDED_MODEL_CLASSES:
        return ()
    raise ValueError(
        f"Unknown model_class '{model_class}'. Expected OSS, Frontier, or Excluded class."
    )


_PROMO_GRANT_NAME_MARKERS: tuple[str, ...] = (
    "promo",
    "promotional",
    "complimentary",
    "free ",
    "free_",
    "free-",
)


def _grant_is_promo(grant: ScopedCreditGrant) -> bool:
    """True only for explicitly promotional/free bundle grants (never paid grants)."""
    if bool(getattr(grant, "is_promo", False)):
        return True
    name = str(getattr(grant, "name", "") or "").lower()
    return any(marker in name for marker in _PROMO_GRANT_NAME_MARKERS)


def consume_bundle_scoped_credits(
    organization,
    *,
    model_class: str,
    amount_usd: Decimal | int | float | str | None = None,
    amount_micros: int | None = None,
    idempotency_key: str,
    reference_id: str = "",
    metadata: dict | None = None,
    now: datetime | None = None,
    billing_mode: str = "bundle_only",
    is_promo_request: bool = False,
    allow_all_models_fallback_for_oss: bool = True,
    redis_client=None,
) -> dict:
    """Atomically draw model-bundle scoped credits with strict zero-debt isolation.

    Security & financial invariants:
    1. **Zero-debt invariant**: ``remaining_balance_usd`` NEVER goes below
       ``0.000000``, NEVER writes debt, and NEVER touches general ``PROMO`` in
       ``ee.usage.services.funding`` (``ManagedCreditAccount``).
    2. **Deterministic draw order**: ``oss_bundle`` is drawn FIRST on OSS models
       (before ``all_models_bundle``); Frontier models draw ``all_models_bundle``
       ONLY (NEVER ``oss_bundle``).
    3. **Kill-switch**: when ``FREEZE_OSS_BUNDLE_PROMO`` is active, promo
       requests and promo-tagged bundle grants are immediately blocked.
    4. **Idempotent**: replays on ``idempotency_key`` return the exact recorded
       breakdown without double-deducting.
    """
    from ee.usage.services.money_freeze import (
        OSS_BUNDLE_PROMO_FROZEN,
        is_oss_bundle_promo_frozen,
    )

    draw_order = bundle_draw_order_for_model_class(
        model_class,
        allow_all_models_fallback_for_oss=allow_all_models_fallback_for_oss,
    )
    if amount_micros is not None:
        if int(amount_micros) <= 0:
            raise ValueError("amount_micros must be positive.")
        req_amount = (Decimal(int(amount_micros)) / _MICROS_PER_USD).quantize(_MICRO_Q)
        out_q = _MICRO_Q
    else:
        if amount_usd is None:
            raise ValueError("amount_usd or amount_micros is required.")
        req_amount = _to_decimal(amount_usd)
        if req_amount <= Decimal("0"):
            raise ValueError("amount_usd must be positive.")
        out_q = _CENT_Q if req_amount == req_amount.quantize(_CENT_Q) else _MICRO_Q
        req_amount = req_amount.quantize(_MICRO_Q)

    idem = str(idempotency_key or "").strip()
    if not idem:
        raise ValueError("idempotency_key is required.")

    now = now or timezone.now()
    # Fail closed on Redis errors by default so a Redis outage never bypasses
    # an active promo kill-switch.
    promo_frozen = is_oss_bundle_promo_frozen(
        redis_client=redis_client,
        fail_closed_on_redis_error=True,
    )

    if is_promo_request and promo_frozen:
        return {
            "applied_usd": Decimal("0").quantize(out_q),
            "remainder_to_bill_usd": req_amount.quantize(out_q),
            "applied_micros": 0,
            "remainder_micros": _usd_to_micros(req_amount),
            "draw_order": list(draw_order),
            "scopes_used": [],
            "grants_used": [],
            "billing_mode": billing_mode,
            "hard_stopped": True,
            "frozen": True,
            "freeze_reason": OSS_BUNDLE_PROMO_FROZEN,
            "idempotent_replay": False,
        }

    if not draw_order:
        return {
            "applied_usd": Decimal("0").quantize(out_q),
            "remainder_to_bill_usd": req_amount.quantize(out_q),
            "applied_micros": 0,
            "remainder_micros": _usd_to_micros(req_amount),
            "draw_order": [],
            "scopes_used": [],
            "grants_used": [],
            "billing_mode": billing_mode,
            "hard_stopped": billing_mode == "bundle_only",
            "frozen": False,
            "freeze_reason": "",
            "idempotent_replay": False,
        }

    extra_meta = dict(metadata or {})

    with transaction.atomic():
        org_pk = getattr(organization, "pk", None)
        if org_pk is not None:
            from accounts.models.organization import Organization

            Organization.objects.select_for_update().filter(pk=org_pk).first()

        scoped_idem = _org_namespaced_idempotency_key(organization, idem)
        matched_entries = _lookup_exact_consume_entries(
            organization, scoped_idem, raw_idem=idem
        )
        if matched_entries:
            applied = sum(
                (abs(e.amount_usd) for e in matched_entries), Decimal("0.000000")
            )
            orig_req = _to_decimal(
                matched_entries[0].metadata.get("requested_amount_usd", req_amount)
            )
            remainder = max(Decimal("0.000000"), orig_req - applied)
            grants_used = [
                {
                    "grant_id": e.grant_id,
                    "grant_name": e.grant.name,
                    "scope": e.category,
                    "applied_usd": abs(e.amount_usd).quantize(out_q),
                    "applied_micros": _usd_to_micros(abs(e.amount_usd)),
                    "balance_after_usd": e.balance_after_usd.quantize(out_q),
                }
                for e in matched_entries
            ]
            scopes_used = [g["scope"] for g in grants_used]
            return {
                "applied_usd": applied.quantize(out_q),
                "remainder_to_bill_usd": remainder.quantize(out_q),
                "applied_micros": _usd_to_micros(applied),
                "remainder_micros": _usd_to_micros(remainder),
                "draw_order": list(draw_order),
                "scopes_used": scopes_used,
                "grants_used": grants_used,
                "billing_mode": billing_mode,
                "hard_stopped": remainder > Decimal("0")
                and billing_mode == "bundle_only",
                "frozen": False,
                "freeze_reason": "",
                "idempotent_replay": True,
            }

        locked_grants = list(
            ScopedCreditGrant.objects.select_for_update()
            .filter(organization=organization, active=True, remaining_balance_usd__gt=0)
            .order_by(F("expires_at").asc(nulls_last=True), "created_at", "id")
        )

        remaining_to_cover = req_amount
        total_applied = Decimal("0.000000")
        grants_used = []
        scopes_used = []
        seen_grant_ids: set[int] = set()
        entry_index = 0
        skipped_frozen_promo = False

        # Deterministic scope-priority pass: oss_bundle first on OSS, all_models_bundle on Frontier.
        for scope in draw_order:
            if remaining_to_cover <= Decimal("0.000000"):
                break
            for grant in locked_grants:
                if remaining_to_cover <= Decimal("0.000000"):
                    break
                if grant.id in seen_grant_ids:
                    continue
                if not grant.is_active_at(now):
                    continue
                if not grant.applies_to(scope):
                    continue
                if promo_frozen and _grant_is_promo(grant):
                    skipped_frozen_promo = True
                    continue

                available = grant.remaining_balance_usd.quantize(_MICRO_Q)
                if available <= Decimal("0.000000"):
                    continue

                # Strict zero-debt clamp: never deduct more than available balance.
                deduct = min(available, remaining_to_cover).quantize(_MICRO_Q)
                new_balance = (available - deduct).quantize(_MICRO_Q)
                if new_balance < Decimal(
                    "0.000000"
                ):  # pragma: no cover - defensive guard
                    raise ValueError(
                        "Zero-debt invariant violated on bundle scoped credit."
                    )

                grant.remaining_balance_usd = new_balance
                grant.save(update_fields=["remaining_balance_usd", "updated_at"])
                seen_grant_ids.add(grant.id)

                entry_key = (
                    scoped_idem if entry_index == 0 else f"{scoped_idem}#g{grant.id}"
                )
                entry_index += 1

                ScopedCreditLedgerEntry.objects.create(
                    grant=grant,
                    organization=organization,
                    entry_type=ScopedCreditEntryTypeChoices.CONSUME,
                    category=scope,
                    amount_usd=-deduct,
                    balance_after_usd=new_balance,
                    idempotency_key=entry_key,
                    reference_id=str(reference_id or ""),
                    metadata={
                        **extra_meta,
                        "model_class": model_class,
                        "billing_mode": billing_mode,
                        "request_idempotency_key": scoped_idem,
                        "raw_idempotency_key": idem,
                        "requested_amount_usd": str(req_amount),
                    },
                )

                total_applied += deduct
                remaining_to_cover -= deduct
                scopes_used.append(scope)
                grants_used.append(
                    {
                        "grant_id": grant.id,
                        "grant_name": grant.name,
                        "scope": scope,
                        "applied_usd": deduct.quantize(out_q),
                        "applied_micros": _usd_to_micros(deduct),
                        "balance_after_usd": new_balance.quantize(out_q),
                    }
                )

        remainder = max(Decimal("0.000000"), remaining_to_cover)
        return {
            "applied_usd": total_applied.quantize(out_q),
            "remainder_to_bill_usd": remainder.quantize(out_q),
            "applied_micros": _usd_to_micros(total_applied),
            "remainder_micros": _usd_to_micros(remainder),
            "draw_order": list(draw_order),
            "scopes_used": scopes_used,
            "grants_used": grants_used,
            "billing_mode": billing_mode,
            "hard_stopped": remainder > Decimal("0") and billing_mode == "bundle_only",
            "frozen": skipped_frozen_promo and total_applied == Decimal("0.000000"),
            "freeze_reason": (
                OSS_BUNDLE_PROMO_FROZEN
                if (skipped_frozen_promo and total_applied == Decimal("0.000000"))
                else ""
            ),
            "idempotent_replay": False,
        }


def expire_bundle_scoped_credits(
    *,
    now: datetime | None = None,
    scopes: Iterable[str] = BUNDLE_CREDIT_SCOPES,
    actor=None,
) -> dict:
    """Idempotent expiry sweep for expired bundle scoped credits.

    - Sweeps only grants whose ``eligible_categories`` intersect ``scopes``
      (``oss_bundle`` / ``all_models_bundle``) and whose ``expires_at <= now``.
    - Strictly idempotent via unique ``expire:<grant_id>:<expires_at>`` ledger
      keys: running the sweep repeatedly writes ZERO duplicate entries.
    - Enforces zero-debt invariant (balance clamped to ``0.000000``) and NEVER
      triggers auto-charge or touches non-bundle grants / ``funding.py``.
    """
    sweep_at = now or timezone.now()
    target_scopes = {normalize_credit_scope(s) for s in scopes}

    candidates = list(
        ScopedCreditGrant.objects.filter(
            active=True,
            expires_at__isnull=False,
            expires_at__lte=sweep_at,
        ).order_by("id")
    )

    checked = 0
    expired_count = 0
    already_expired = 0
    total_expired_usd = Decimal("0.000000")
    expired_grant_ids: list[int] = []

    for candidate in candidates:
        grant_scopes = {
            normalize_credit_scope(c) for c in (candidate.eligible_categories or [])
        }
        if not (grant_scopes & target_scopes):
            continue
        checked += 1
        with transaction.atomic():
            locked = ScopedCreditGrant.objects.select_for_update().get(pk=candidate.pk)
            if (
                not locked.active
                or locked.expires_at is None
                or locked.expires_at > sweep_at
            ):
                continue

            idem_key = f"expire:{locked.id}:{locked.expires_at.isoformat()}"
            prior_entry = ScopedCreditLedgerEntry.objects.filter(
                idempotency_key=idem_key
            ).first()
            if prior_entry is not None:
                locked.remaining_balance_usd = Decimal("0.000000")
                locked.active = False
                locked.save(
                    update_fields=["remaining_balance_usd", "active", "updated_at"]
                )
                already_expired += 1
                continue

            forfeited = max(
                Decimal("0.000000"), locked.remaining_balance_usd.quantize(_MICRO_Q)
            )
            locked.remaining_balance_usd = Decimal("0.000000")
            locked.active = False
            locked.save(update_fields=["remaining_balance_usd", "active", "updated_at"])

            primary_scope = sorted(grant_scopes & target_scopes)[0]
            ScopedCreditLedgerEntry.objects.create(
                grant=locked,
                organization=locked.organization,
                entry_type=ScopedCreditEntryTypeChoices.EXPIRE,
                category=primary_scope,
                amount_usd=-forfeited,
                balance_after_usd=Decimal("0.000000"),
                idempotency_key=idem_key,
                reference_id=locked.expires_at.isoformat(),
                metadata={
                    "reason": "bundle_expiry_sweep",
                    "swept_at": sweep_at.isoformat(),
                    "auto_charged": False,
                },
                actor=actor,
            )

            expired_count += 1
            total_expired_usd += forfeited
            expired_grant_ids.append(locked.id)

    return {
        "swept_at": sweep_at.isoformat(),
        "checked": checked,
        "expired_count": expired_count,
        "already_expired": already_expired,
        "total_expired_usd": total_expired_usd.quantize(_MICRO_Q),
        "expired_grant_ids": expired_grant_ids,
        "auto_charged": False,
    }


def revoke_org_bundle_grants(
    organization,
    *,
    reason: str = "dispute",
    reference_id: str = "",
    actor=None,
    now: datetime | None = None,
) -> dict:
    """Instantly revoke active ``oss_bundle`` / ``all_models_bundle`` grants for an org."""
    ts = now or timezone.now()
    ref = str(reference_id or reason or "revoke").strip()
    candidates = list(
        ScopedCreditGrant.objects.filter(
            organization=organization,
            active=True,
        ).order_by("id")
    )

    revoked_count = 0
    revoked_usd = Decimal("0.000000")
    revoked_ids: list[int] = []

    for candidate in candidates:
        grant_scopes = {
            normalize_credit_scope(c) for c in (candidate.eligible_categories or [])
        }
        if not (grant_scopes & BUNDLE_CREDIT_SCOPES):
            continue
        with transaction.atomic():
            locked = ScopedCreditGrant.objects.select_for_update().get(pk=candidate.pk)
            if not locked.active:
                continue
            idem_key = f"revoke:{locked.id}:{ref}"
            forfeited = max(
                Decimal("0.000000"), locked.remaining_balance_usd.quantize(_MICRO_Q)
            )
            locked.remaining_balance_usd = Decimal("0.000000")
            locked.active = False
            locked.save(update_fields=["remaining_balance_usd", "active", "updated_at"])

            if not ScopedCreditLedgerEntry.objects.filter(
                idempotency_key=idem_key
            ).exists():
                primary_scope = sorted(grant_scopes & BUNDLE_CREDIT_SCOPES)[0]
                ScopedCreditLedgerEntry.objects.create(
                    grant=locked,
                    organization=locked.organization,
                    entry_type=ScopedCreditEntryTypeChoices.EXPIRE,
                    category=primary_scope,
                    amount_usd=-forfeited,
                    balance_after_usd=Decimal("0.000000"),
                    idempotency_key=idem_key,
                    reference_id=ref,
                    metadata={
                        "reason": str(reason),
                        "revoked_at": ts.isoformat(),
                    },
                    actor=actor,
                )
            revoked_count += 1
            revoked_usd += forfeited
            revoked_ids.append(locked.id)

    return {
        "revoked_count": revoked_count,
        "revoked_usd": revoked_usd.quantize(_MICRO_Q),
        "revoked_grant_ids": revoked_ids,
        "reason": str(reason),
    }


# ── Model Bundle Eval Per-Run Fee Waiver (Config-Driven, Atomic Redis Counter) ──

_EVAL_WAIVER_KEY_PREFIX = "bundle:eval_waiver:"
_EVAL_WAIVER_IDEM_PREFIX = "bundle:eval_waiver_idem:"
_EVAL_WAIVER_TTL_SECONDS = 45 * 86_400

_EVAL_WAIVER_CONSUME_LUA = """
local count_key = KEYS[1]
local idem_key  = KEYS[2]
local limit     = tonumber(ARGV[1])
local delta     = tonumber(ARGV[2])
local ttl       = tonumber(ARGV[3])
local idem      = ARGV[4]

if idem ~= "" then
  local prev = redis.call("HGET", idem_key, idem)
  if prev then
    return tonumber(prev)
  end
end

local cur = tonumber(redis.call("GET", count_key) or "0")
if cur + delta <= limit then
  redis.call("INCRBY", count_key, delta)
  redis.call("EXPIRE", count_key, ttl)
  if idem ~= "" then
    redis.call("HSET", idem_key, idem, "1")
    redis.call("EXPIRE", idem_key, ttl)
  end
  return 1
end

if idem ~= "" then
  redis.call("HSET", idem_key, idem, "0")
  redis.call("EXPIRE", idem_key, ttl)
end
return 0
"""


def _resolve_cloud_eval_fee_waiver_limit(org_id: str) -> int:
    """Read monthly waived eval runs for ``org_id`` from ``ee.cloud``, or ``0`` in CE."""
    try:
        if not apps.ready or not apps.is_installed("ee.cloud.control_plane"):
            return 0
        from ee.cloud.billing.packs import get_org_eval_fee_waiver
    except (ImportError, LookupError):
        return 0
    try:
        info = get_org_eval_fee_waiver(org_id=org_id)
        return max(0, int((info or {}).get("waived_eval_runs_monthly") or 0))
    except Exception:  # noqa: BLE001 - best-effort cloud waiver boundary
        logger.warning(
            "cloud_eval_fee_waiver_lookup_failed", org_id=org_id, exc_info=True
        )
        return 0


def resolve_eval_per_run_fee_for_org(
    org_id: str | int | None,
    base_fee: float | Decimal | int,
    *,
    run_count: int = 1,
    idempotency_key: str = "",
    now: datetime | None = None,
    redis_client: Any = None,
) -> tuple[float, bool]:
    """Return ``(effective_fee_usd, waived)`` applying any active bundle eval-fee waiver.

    - Clean cloud-only hook: reads the org's monthly waived eval run allowance
      via ``ee.cloud.billing.packs.get_org_eval_fee_waiver`` when ``ee.cloud``
      is installed; strictly returns ``(float(base_fee), False)`` in CE /
      self-hosted installs or when no bundle waiver is configured.
    - Enforces the monthly cap atomically in Redis via Lua (with optional
      ``idempotency_key`` deduplication so retries never double-consume a
      waived run).
    - Fails safe on Redis/DB errors by returning ``(float(base_fee), False)``
      so eval execution is never disrupted and waivers never become unbounded.
    """
    fee_val = float(base_fee or 0.0)
    oid = str(org_id or "").strip()
    delta = max(1, int(run_count))
    if fee_val <= 0 or not oid:
        return fee_val, False

    waiver_limit = _resolve_cloud_eval_fee_waiver_limit(oid)
    if waiver_limit <= 0:
        return fee_val, False

    ts = now or timezone.now()
    ts = ts.astimezone(UTC) if ts.tzinfo else ts.replace(tzinfo=UTC)
    cycle_key = ts.strftime("%Y-%m")

    client = redis_client
    if client is None:
        try:
            from ee.usage.services import emitter

            client = emitter.get_redis()
        except Exception:  # noqa: BLE001 - fail-safe Redis boundary
            logger.warning(
                "eval_fee_waiver_redis_unavailable", org_id=oid, exc_info=True
            )
            return fee_val, False
    if client is None:
        return fee_val, False

    try:
        count_key = f"{_EVAL_WAIVER_KEY_PREFIX}{{{oid}}}:{cycle_key}"
        idem_hash_key = f"{_EVAL_WAIVER_IDEM_PREFIX}{{{oid}}}:{cycle_key}"
        try:
            waived_flag = client.eval(
                _EVAL_WAIVER_CONSUME_LUA,
                2,
                count_key,
                idem_hash_key,
                str(waiver_limit),
                str(delta),
                str(_EVAL_WAIVER_TTL_SECONDS),
                str(idempotency_key or ""),
            )
            if int(waived_flag or 0) == 1:
                return 0.0, True
            return fee_val, False
        except Exception as eval_exc:
            msg = str(eval_exc).lower()
            if "lupa" not in msg and "unknown command" not in msg:
                raise
            # In-memory Redis test doubles (e.g., fakeredis without optional
            # lupa) lack EVAL; emulate the exact atomic cap + idempotency logic
            # using standard Redis HGET/HSET/INCRBY/DECRBY commands.
            idem = str(idempotency_key or "")
            if idem:
                prev = client.hget(idem_hash_key, idem)
                if prev is not None:
                    prev_str = (
                        prev.decode("utf-8", errors="ignore")
                        if isinstance(prev, bytes)
                        else str(prev)
                    )
                    return (0.0, True) if prev_str == "1" else (fee_val, False)
            new_val = int(client.incrby(count_key, delta))
            client.expire(count_key, _EVAL_WAIVER_TTL_SECONDS)
            if new_val <= waiver_limit:
                if idem:
                    client.hset(idem_hash_key, idem, "1")
                    client.expire(idem_hash_key, _EVAL_WAIVER_TTL_SECONDS)
                return 0.0, True
            client.decrby(count_key, delta)
            if idem:
                client.hset(idem_hash_key, idem, "0")
                client.expire(idem_hash_key, _EVAL_WAIVER_TTL_SECONDS)
            return fee_val, False
    except Exception:  # noqa: BLE001 - fail-safe Redis boundary
        logger.warning("eval_fee_waiver_redis_failed", org_id=oid, exc_info=True)
        return fee_val, False
