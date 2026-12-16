"""Atomic scoped-credit consumption, monthly refill, Startup Plan preset,
Mercury bank transfer invoice activation, and customer-safe billing summary engine.
"""

from __future__ import annotations

import calendar
import uuid
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal

import structlog
from django.apps import apps
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from ee.usage.models.custom_billing import (
    CREDIT_SCOPE_LABELS,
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
    ScopedCreditLedgerEntry,
    normalize_credit_scope,
    validate_eligible_categories,
)

logger = structlog.get_logger(__name__)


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
        out_q = _MICRO_Q
    else:
        if amount_usd is None:
            raise ValueError("amount_usd or amount_micros is required.")
        req_amount = _to_decimal(amount_usd)
        if req_amount <= Decimal("0"):
            raise ValueError("amount_usd must be positive.")
        # Preserve cent quantization for whole-cent callers; keep micro precision for sub-cent calls.
        out_q = _CENT_Q if req_amount == req_amount.quantize(_CENT_Q) else _MICRO_Q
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

            Organization.objects.select_for_update().filter(pk=org_pk).first()

        # Check idempotent replay first (handles both single-grant and split multi-grant keys)
        existing_entries = list(
            ScopedCreditLedgerEntry.objects.select_related("grant")
            .filter(
                organization=organization,
                entry_type=ScopedCreditEntryTypeChoices.CONSUME,
                idempotency_key__startswith=idem,
            )
            .order_by("id")
        )
        matched_entries = [
            e
            for e in existing_entries
            if e.idempotency_key == idem or e.idempotency_key.startswith(f"{idem}#g")
        ]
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
                    "applied_usd": abs(e.amount_usd).quantize(out_q),
                    "applied_micros": _usd_to_micros(abs(e.amount_usd)),
                    "balance_after_usd": e.balance_after_usd.quantize(out_q),
                }
                for e in matched_entries
            ]
            return {
                "applied_usd": applied.quantize(out_q),
                "remainder_to_bill_usd": remainder.quantize(out_q),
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

            entry_key = idem if entry_index == 0 else f"{idem}#g{grant.id}"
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
                    "request_idempotency_key": idem,
                    "requested_amount_usd": str(req_amount),
                },
            )

            total_applied += deduct
            remaining_to_cover -= deduct
            grants_used.append(
                {
                    "grant_id": grant.id,
                    "grant_name": grant.name,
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
            "grants_used": grants_used,
            "idempotent_replay": False,
        }


def refill_monthly_scoped_credits(
    grant: ScopedCreditGrant,
    *,
    actor=None,
    now: datetime | None = None,
) -> dict:
    """Refill a monthly scoped credit grant idempotently for ``now``'s YYYY-MM cycle.

    Respects ``active``, ``expires_at``, and ``total_months``.
    - ``rollover_unused=False``: resets ``remaining_balance_usd = monthly_amount_usd``.
    - ``rollover_unused=True``: adds ``monthly_amount_usd`` to ``remaining_balance_usd``.
    """
    now = now or timezone.now()

    with transaction.atomic():
        # Match mark_contract_invoice_paid / apply_startup_plan_preset lock order:
        # read contract_id without a lock, lock OrganizationBillingContract first,
        # then lock ScopedCreditGrant and re-check contract_id.
        raw_contract_id = (
            ScopedCreditGrant.objects.filter(pk=grant.pk)
            .values_list("contract_id", flat=True)
            .first()
        )
        if isinstance(raw_contract_id, (int, str, uuid.UUID)):
            unlocked_contract_id = raw_contract_id
        elif raw_contract_id is None:
            unlocked_contract_id = None
        else:
            fallback_contract_id = getattr(grant, "contract_id", None)
            unlocked_contract_id = (
                fallback_contract_id
                if isinstance(fallback_contract_id, (int, str, uuid.UUID))
                else None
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
        if (
            locked.total_months is not None
            and locked.months_granted >= locked.total_months
        ):
            return {
                "refilled": False,
                "reason": "total_months_reached",
                "grant_id": locked.id,
                "balance_after_usd": locked.remaining_balance_usd,
                "months_granted": locked.months_granted,
            }

        month_token = now.strftime("%Y-%m")
        idem_key = f"refill:{locked.id}:{month_token}"
        if ScopedCreditLedgerEntry.objects.filter(idempotency_key=idem_key).exists():
            return {
                "refilled": False,
                "reason": "already_refilled_for_month",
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
        locked.months_granted = locked.months_granted + 1
        locked.last_refilled_at = now
        locked.next_refill_at = _add_months_dt(now, 1)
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
            entry_type=ScopedCreditEntryTypeChoices.REFILL,
            category="",
            amount_usd=locked.monthly_amount_usd,
            balance_after_usd=new_balance,
            idempotency_key=idem_key,
            reference_id=month_token,
            metadata={
                "billing_month": month_token,
                "rollover_unused": locked.rollover_unused,
                "previous_balance_usd": str(prev_balance),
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


def apply_startup_plan_preset(
    organization,
    *,
    monthly_credit_usd: Decimal | int | float | str = Decimal("1000.00"),
    eligible_categories: Iterable[str] = ("observe", "evaluate"),
    duration_months: int = 12,
    actor=None,
    now: datetime | None = None,
) -> dict:
    """One-call helper to enroll ``organization`` on the Startup Plan ($0/mo +
    $1,000/mo scoped credits on Observe + Evaluate, self-serve add-ons & plan
    upgrades enabled) and immediately fund Month 1.
    """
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
    now = now or timezone.now()
    credit_amount = _to_decimal(monthly_credit_usd).quantize(Decimal("0.01"))
    categories = validate_eligible_categories(list(eligible_categories))
    end_date = (
        _add_months_date(now.date(), duration_months) if duration_months else None
    )
    expires_at = _add_months_dt(now, duration_months) if duration_months else None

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
            },
        )

        grant_name = "Startup Plan Monthly Credits"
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
                monthly_amount_usd=credit_amount,
                remaining_balance_usd=Decimal("0.00"),
                rollover_unused=False,
                total_months=duration_months,
                starts_at=now,
                expires_at=expires_at,
                active=True,
                created_by=actor,
            )
        else:
            grant.eligible_categories = categories
            grant.monthly_amount_usd = credit_amount
            grant.total_months = duration_months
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
        if legacy_sub is not None:
            try:
                from ee.usage.models.usage import OrganizationSubscription, PlanChoices

                OrganizationSubscription.objects.filter(pk=legacy_sub.pk).update(
                    plan=PlanChoices.STARTUP
                )
            except Exception:  # noqa: BLE001 - best-effort legacy subscription sync
                logger.debug("startup_plan_subscription_sync_failed", exc_info=True)

        return {
            "contract": contract,
            "grant": grant,
            "refill": refill_result,
            "applied": True,
            "skipped_reason": "",
            "active_stripe_subscription_id": "",
            "stripe_cancel_scheduled": False,
        }


def mark_contract_invoice_paid(
    invoice: CustomContractInvoice,
    *,
    mercury_reference: str = "",
    actor=None,
    now: datetime | None = None,
) -> dict:
    """Atomically mark a CustomContractInvoice paid (Stripe or Mercury Bank Transfer),
    ensure parent contract is active, and trigger any due scoped-credit refills.
    """
    now = now or timezone.now()

    with transaction.atomic():
        locked_inv = (
            CustomContractInvoice.objects.select_for_update()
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

        locked_inv.status = ContractInvoiceStatusChoices.PAID
        if not locked_inv.paid_at:
            locked_inv.paid_at = now
        if mercury_reference:
            locked_inv.mercury_transfer_reference = mercury_reference
        if actor is not None:
            locked_inv.recorded_by = actor
        locked_inv.save(
            update_fields=[
                "status",
                "paid_at",
                "mercury_transfer_reference",
                "recorded_by",
                "updated_at",
            ]
        )

        if locked_contract.status != ContractStatusChoices.ACTIVE:
            locked_contract.status = ContractStatusChoices.ACTIVE
            if actor is not None:
                locked_contract.updated_by = actor
            locked_contract.save(update_fields=["status", "updated_by", "updated_at"])

        # Trigger due scoped-credit refills for this contract/org, respecting starts_at
        due_grants = list(
            ScopedCreditGrant.objects.filter(
                organization_id=locked_contract.organization_id,
                active=True,
            )
            .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
            .order_by("id")
        )
        refills = []
        for grant in due_grants:
            if grant.next_refill_at is None or grant.next_refill_at <= now:
                refills.append(
                    refill_monthly_scoped_credits(grant, actor=actor, now=now)
                )

        # Keep caller's instances fresh
        invoice.status = locked_inv.status
        invoice.paid_at = locked_inv.paid_at
        invoice.mercury_transfer_reference = locked_inv.mercury_transfer_reference
        invoice.recorded_by = locked_inv.recorded_by

        return {
            "invoice": locked_inv,
            "contract": locked_contract,
            "refills": refills,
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
                    "payment_rail_label": inv.get_payment_rail_display(),
                    "status": inv.status,
                    "paid_at": inv.paid_at.isoformat() if inv.paid_at else None,
                    "mercury_transfer_reference": inv.mercury_transfer_reference,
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
            "payment_rail_label": contract.get_payment_rail_display(),
            "wire_instructions": contract.wire_instructions,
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
