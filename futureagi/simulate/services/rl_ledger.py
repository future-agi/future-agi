"""Managed-credit ledger writer for Simulate RL sandbox and episode usage.

Writes idempotent ``ManagedCreditEntry`` (``kind="usage_debit"``) rows via
``ee.usage.services.managed_credits.debit_usage`` whenever an organization has
a ``ManagedCreditAccount`` and active catalog/billing-config pricing, so
``GET /usage/ledger/v1/entries/`` and ``GET /usage/ledger/v1/balance/`` stay
reconciled across RL sandbox runtime and episode settlement.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import structlog
from django.db import DatabaseError
from django.utils import timezone

from tfc.ee_gating import is_oss

logger = structlog.get_logger(__name__)

_MICROS_PER_USD = Decimal(1_000_000)
_SECONDS_PER_HOUR = Decimal(3600)
_SANDBOX_RATE_DIMENSIONS: tuple[tuple[str, str, str], ...] = (
    ("sandbox_vcpu_seconds", "sandbox_vcpu_hours", "vcpu_seconds"),
    ("sandbox_ram_gib_seconds", "sandbox_ram_gib_hours", "gib_seconds"),
)
_CHANNEL_TO_FUNDING: dict[str, str] = {
    "stripe_invoiced": "invoice",
    "gcp_marketplace": "marketplace",
    "aws_marketplace": "marketplace",
}


def _deterministic_seq(session_id: Any, dimension: str) -> int:
    """Derive a collision-free, non-negative 63-bit integer seq per (session, dimension)."""
    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"rl-ledger:{session_id}:{dimension}").bytes
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)


def _usd_to_micros(usd: Decimal) -> int:
    if usd <= 0:
        return 0
    raw = int((usd * _MICROS_PER_USD).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(1, raw)


def _ensure_utc(instant: datetime) -> datetime:
    if timezone.is_naive(instant):
        return timezone.make_aware(instant, UTC)
    return instant.astimezone(UTC)


def _period_of(instant: datetime) -> str:
    return _ensure_utc(instant).strftime("%Y-%m")


def _resolve_occurred_at(
    session: Any,
    occurred_at: datetime | None,
    *,
    prefer_sandbox: bool = False,
) -> datetime:
    if occurred_at is not None:
        return _ensure_utc(occurred_at)
    attrs = (
        (
            "sandbox_deleted_at",
            "ended_at",
            "finished_at",
            "metering_settled_at",
            "boot_started_at",
            "created_at",
        )
        if prefer_sandbox
        else (
            "metering_settled_at",
            "ended_at",
            "finished_at",
            "sandbox_deleted_at",
            "boot_started_at",
            "created_at",
        )
    )
    for attr in attrs:
        candidate = getattr(session, attr, None)
        if isinstance(candidate, datetime):
            return _ensure_utc(candidate)
    return _ensure_utc(timezone.now())


def _catalog_version(occurred_at: datetime) -> str:
    try:
        from ee.usage.services import rating

        version = rating.catalog_version_at(occurred_at)
        if version:
            return version
    except Exception:  # noqa: BLE001 - fall back to billing_config tag when catalog dir absent
        logger.debug("rl_ledger_catalog_version_unavailable", exc_info=True)
    return "billing_config"


def _resolve_account_and_funding(org_id: Any, *, occurred_at: datetime):
    """Return ``(org, funding_source)`` for ledger-cutover orgs at ``occurred_at``, else None.

    Mirrors ``ee.usage.services.rating._outcome`` so legacy/pre-cutover orgs
    are never double-billed on both the legacy invoice and managed-credit
    wallet, and derives ``funding_source`` from ``billing_channel`` so invoiced
    and marketplace orgs record unfunded rows instead of creating wallet debt.
    """
    from ee.usage.models.managed_credits import ManagedCreditAccount
    from ee.usage.services import managed_credits

    try:
        account = (
            ManagedCreditAccount.objects.select_related("organization")
            .filter(organization_id=org_id)
            .first()
        )
    except (DatabaseError, RuntimeError):
        return None
    if account is None:
        return None
    profile = managed_credits.billing_profile_for_account(account, org_id=org_id)
    billing_path = str(profile.get("billing_path") or "").strip().lower()
    cutover_at = profile.get("cutover_at")
    if (
        billing_path != "ledger"
        or cutover_at is None
        or _ensure_utc(occurred_at) < _ensure_utc(cutover_at)
    ):
        return None
    billing_channel = str(profile.get("billing_channel") or "").strip().lower()
    funding_source = _CHANNEL_TO_FUNDING.get(
        billing_channel, managed_credits.WALLET_FUNDING
    )
    return account.organization, funding_source


def _workspace_id_of(session: Any) -> str | None:
    ws_id = getattr(session, "workspace_id", None)
    return str(ws_id) if ws_id else None


def _debit_one(
    *,
    org,
    funding_source: str,
    session_id: Any,
    workspace_id: str | None,
    product: str,
    dimension: str,
    unit: str,
    quantity: Decimal,
    amount_micros: int,
    occurred_at: datetime,
    purpose: str,
) -> list[Any]:
    from ee.usage.services import managed_credits

    if amount_micros <= 0:
        return []
    rows, _created = managed_credits.debit_usage(
        org,
        dimension=dimension,
        product=product,
        unit=unit,
        quantity=quantity.quantize(Decimal("0.000001")),
        amount_micros=amount_micros,
        period=_period_of(occurred_at),
        seq=_deterministic_seq(session_id, dimension),
        funding_source=funding_source,
        occurred_at=occurred_at,
        price_catalog_version=_catalog_version(occurred_at),
        workspace_id=workspace_id,
        source_kind="rl_session",
        source_ref=str(session_id),
        purpose=purpose,
    )
    return rows


def record_rl_sandbox_ledger_debits(
    session: Any,
    *,
    vcpu_seconds: float,
    ram_gib_seconds: float,
    occurred_at: datetime | None = None,
) -> list[Any]:
    """Write idempotent ``usage_debit`` ledger rows for an RL session's sandbox runtime."""
    if is_oss():
        return []
    if getattr(session, "test_evaluation_id", None) is not None:
        return []
    org_id = getattr(session, "organization_id", None)
    session_id = getattr(session, "id", None)
    if not org_id or not session_id:
        return []

    ts = _resolve_occurred_at(session, occurred_at, prefer_sandbox=True)
    resolved = _resolve_account_and_funding(org_id, occurred_at=ts)
    if resolved is None:
        return []
    org, funding_source = resolved

    from simulate.services import harness_usage

    workspace_id = _workspace_id_of(session)
    quantities = {
        "sandbox_vcpu_seconds": Decimal(str(vcpu_seconds)),
        "sandbox_ram_gib_seconds": Decimal(str(ram_gib_seconds)),
    }
    written: list[Any] = []
    for dimension, hour_dimension, unit in _SANDBOX_RATE_DIMENSIONS:
        qty = quantities[dimension]
        if qty <= 0:
            continue
        try:
            hour_usd = harness_usage.dimension_unit_usd(
                hour_dimension, org_id=str(org_id)
            )
        except Exception:  # noqa: BLE001 - never fail sandbox deletion on pricing lookup error
            logger.warning(
                "rl_sandbox_ledger_rate_lookup_failed",
                session_id=str(session_id),
                dimension=dimension,
                exc_info=True,
            )
            continue
        if hour_usd <= 0:
            continue
        usd = (qty / _SECONDS_PER_HOUR) * hour_usd
        amount_micros = _usd_to_micros(usd)
        try:
            written.extend(
                _debit_one(
                    org=org,
                    funding_source=funding_source,
                    session_id=session_id,
                    workspace_id=workspace_id,
                    product="sandboxes",
                    dimension=dimension,
                    unit=unit,
                    quantity=qty,
                    amount_micros=amount_micros,
                    occurred_at=ts,
                    purpose="rl_sandbox",
                )
            )
        except Exception:  # noqa: BLE001 - best-effort ledger write must not block sandbox cleanup
            logger.warning(
                "rl_sandbox_ledger_debit_failed",
                session_id=str(session_id),
                dimension=dimension,
                exc_info=True,
            )
    return written


def _resolve_episode_dimension_and_micros(
    org_id: str, record: Mapping[str, Any]
) -> tuple[str, str, Decimal, int] | None:
    """Resolve ``(dimension, unit, quantity, amount_micros)`` for an RL episode usage record."""
    from ee.usage.services.config import BillingConfig
    from simulate.services import harness_usage

    action = str(record.get("action") or "text_call").strip()
    raw_provider_cost = record.get("provider_cost_usd")
    if raw_provider_cost is not None:
        try:
            provider_usd = Decimal(str(raw_provider_cost))
        except InvalidOperation:
            provider_usd = Decimal(0)
        if provider_usd > 0:
            rate = harness_usage.dimension_unit_usd(
                "rl_environment_model_usd", org_id=org_id
            )
            effective_usd = provider_usd * rate if rate > 0 else provider_usd
            micros = _usd_to_micros(effective_usd)
            if micros > 0:
                return ("rl_environment_model_usd", "usd", provider_usd, micros)

    try:
        amount = Decimal(str(record.get("amount") or 0))
    except InvalidOperation:
        return None
    if amount <= 0:
        return None

    if action == "rl_environment_model_micros":
        provider_usd = amount / _MICROS_PER_USD
        rate = harness_usage.dimension_unit_usd(
            "rl_environment_model_usd", org_id=org_id
        )
        effective_usd = provider_usd * rate if rate > 0 else provider_usd
        micros = _usd_to_micros(effective_usd)
        if micros <= 0:
            return None
        return ("rl_environment_model_usd", "usd", provider_usd, micros)

    dimension = BillingConfig.event_type_dimension(action) or "text_sim_tokens"
    divisor = Decimal(1)
    unit = "tokens"
    try:
        dim_cfg = BillingConfig.get().get_dimension(dimension)
        divisor = Decimal(dim_cfg.native_to_display_divisor)
        unit = dim_cfg.native_unit
    except Exception:  # noqa: BLE001 - fall back to token divisor when billing.yaml absent
        if "token" in dimension:
            divisor = Decimal(1_000_000)
            unit = "tokens"

    unit_usd = harness_usage.dimension_unit_usd(dimension, org_id=org_id)
    if unit_usd <= 0:
        return None
    display_qty = amount / divisor
    usd = display_qty * unit_usd
    micros = _usd_to_micros(usd)
    if micros <= 0:
        return None
    return (dimension, unit, amount, micros)


def record_rl_episode_ledger_debit(
    session: Any,
    *,
    record: Mapping[str, Any],
    occurred_at: datetime | None = None,
) -> list[Any]:
    """Write idempotent ``usage_debit`` ledger rows for an RL episode's model/turn usage."""
    if is_oss():
        return []
    if getattr(session, "test_evaluation_id", None) is not None:
        return []
    org_id = getattr(session, "organization_id", None)
    session_id = getattr(session, "id", None)
    if not org_id or not session_id:
        return []

    ts = _resolve_occurred_at(session, occurred_at, prefer_sandbox=False)
    resolved = _resolve_account_and_funding(org_id, occurred_at=ts)
    if resolved is None:
        return []
    org, funding_source = resolved

    try:
        rated = _resolve_episode_dimension_and_micros(str(org_id), record)
    except Exception:  # noqa: BLE001 - never fail episode emission on pricing lookup error
        logger.warning(
            "rl_episode_ledger_rate_lookup_failed",
            session_id=str(session_id),
            exc_info=True,
        )
        return []
    if rated is None:
        return []

    dimension, unit, quantity, amount_micros = rated
    workspace_id = _workspace_id_of(session)
    try:
        return _debit_one(
            org=org,
            funding_source=funding_source,
            session_id=session_id,
            workspace_id=workspace_id,
            product="simulate",
            dimension=dimension,
            unit=unit,
            quantity=quantity,
            amount_micros=amount_micros,
            occurred_at=ts,
            purpose="rl_episode",
        )
    except Exception:  # noqa: BLE001 - best-effort ledger write must not drop UsageEvent emission
        logger.warning(
            "rl_episode_ledger_debit_failed",
            session_id=str(session_id),
            dimension=dimension,
            exc_info=True,
        )
        return []
