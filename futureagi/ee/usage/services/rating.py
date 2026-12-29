"""Catalog selection and the phase-2a rater (PLAN 1.4, usage-event-v1 sections 6-8).

**The catalog.** The price catalog (``price-catalog.v<N>.json``) lies in the
folder ``catalog`` of the private package ``ee.cloud``, which counts on Cloud, or
in the folder that ``settings.BILLING_PRICE_CATALOG_DIR`` names. This tree never
holds customer prices:
``LedgerCatalog`` reads only ids, products, units, divisors, settlement
classes, event-type mappings and internal settlement configuration. Which
version a consumer may use is price-catalog-v1 section 1:

- validation (ingest): the approved version in force at ``occurred_at``, else
  the newest of any status;
- stamping and rating: an approved version in force, or, in a test-mode
  deployment started with ``BILLING_CATALOG_ALLOW_UNCONFIRMED``, the newest
  unconfirmed one. The flag is refused (``ImproperlyConfigured``) with an
  ``sk_live_``/``rk_live_`` Stripe key, ``STRIPE_MODE=live`` or a production
  ``ENV_TYPE`` (DT15); ``catalog_in_force`` then ignores it and logs an error.

No catalog directory (OSS, a tree without the private overlay) means no
catalog: the ingest answers 503, so that a producer outside keeps its events, and
stamping writes null. On Cloud the server reports it at its start. The gateway
drain never fails for a missing catalog. A catalog that maps
``gateway_managed_spend`` to a dimension that is not ``prepaid_only`` loses that
one mapping at load, with the named error ``ledger_catalog_guard_d`` (UMP d).

**The phase-2a rater** is the I1 linker. Every ``UsageEventLog`` row ends with
exactly one of ``rated_entry`` and ``not_billable_reason`` on its
``UsageEventRecord``:

- ``managed_spend`` is always the managed-credit ledger: linked to the SPEND
  entry of its request id (usage-event-v1 section 6);
- every other dimension follows the cutover rule by ``occurred_at``: with
  ``cutover_at`` null or later, ``legacy_period`` (FA dimensions) or
  ``legacy_ee`` (agents, sandboxes, deployments). A ledger-path platform event
  is left unrated and counted (``pending_ledger_path``), so I1 fails loudly:
  graduated rating is phase 2b.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import structlog
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction
from django.utils import timezone

logger = structlog.get_logger(__name__)


class NotBillableReason:
    LEGACY_PERIOD = "legacy_period"
    LEGACY_EE = "legacy_ee"
    LEGACY_PERIOD_CLOSED = "legacy_period_closed"
    FAILED_INFRA = "failed_infra"
    MARKETPLACE_DIMENSION_UNMAPPED = "marketplace_dimension_unmapped"


EE_PRODUCTS = frozenset({"agents", "sandboxes", "deployments"})
MANAGED_SPEND_DIMENSION = "managed_spend"
MANAGED_SPEND_EVENT_TYPE = "gateway_managed_spend"
ALLOW_UNCONFIRMED_SETTING = "BILLING_CATALOG_ALLOW_UNCONFIRMED"
CATALOG_FILE = re.compile(r"^price-catalog\.v(0|[1-9][0-9]{0,5})\.json$")
LIVE_KEY_PREFIXES = ("sk_live_", "rk_live_")
PRODUCTION_ENV_TYPES = frozenset({"prod", "production"})


@dataclass(frozen=True)
class CatalogDimension:
    id: str
    product: str
    native_unit: str
    native_to_display_divisor: int
    settlement_class: str  # prepaid_only, wallet_then_invoice or invoice


@dataclass(frozen=True)
class LedgerCatalog:
    """The price-free part of one catalog version."""

    catalog_id: str
    version: int
    status: str  # unconfirmed or approved
    effective_at: datetime | None
    dimensions: Mapping[str, CatalogDimension]
    event_types: Mapping[str, str]  # event_type -> dimension id
    markup_bps: int | None


@dataclass(frozen=True)
class RateResult:
    linked: int  # rated to an entry (managed_spend -> its SPEND)
    not_billable: int  # given a not_billable_reason
    waiting: int  # managed_spend whose SPEND is not written yet
    pending_ledger_path: int  # ledger-path platform events (phase 2b)


# --- the catalog -------------------------------------------------------------

_cache: dict[str, tuple[float, tuple, tuple[LedgerCatalog, ...]]] = {}
# check_usage asks on every billable action: re-list the directory at most
# this often. A new catalog version takes effect within this many seconds.
CATALOG_RECHECK_SECONDS = 60.0


def is_cloud() -> bool:
    return apps.is_installed("ee.cloud.control_plane")


def catalog_dir() -> Path | None:
    """The folder of the price catalog, or None where there is none to look for."""
    configured = getattr(settings, "BILLING_PRICE_CATALOG_DIR", None)
    if configured:
        return Path(configured)
    if not is_cloud():
        return None
    # From this file, not from BASE_DIR: that is the folder of ``tfc``, and the
    # packages lie beside it.
    return Path(__file__).resolve().parents[2] / "cloud" / "catalog"


def check_catalog_at_start() -> None:
    """Report a Cloud server that finds no price catalog. It takes no hosted usage
    then, and nothing else would tell."""
    if not is_cloud() or catalogs():
        return
    from tfc.logging.sentry import capture_message

    logger.error("price_catalog_missing", folder=str(catalog_dir()))
    capture_message(
        "price_catalog_missing",
        level="error",
        tags={"alarm": "price_catalog_missing"},
    )


def reset_catalog_cache() -> None:
    _cache.clear()


def _value(node):
    return node.get("value") if isinstance(node, dict) else node


def _parse_instant(raw) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(UTC)


def _parse(path: Path) -> LedgerCatalog:
    doc = json.loads(path.read_text(encoding="utf-8"))
    dimensions = {}
    for row in doc.get("dimensions") or []:
        dim = CatalogDimension(
            id=str(row["id"]),
            product=str(row["product"]),
            native_unit=str(row["native_unit"]),
            native_to_display_divisor=int(row.get("native_to_display_divisor") or 1),
            settlement_class=str(_value(row.get("settlement_class")) or ""),
        )
        dimensions[dim.id] = dim
    event_types = {}
    for row in doc.get("event_types") or []:
        event_type, dimension = str(row["event_type"]), str(row["dimension"])
        if event_type == MANAGED_SPEND_EVENT_TYPE and (
            dimensions.get(dimension) is None
            or dimensions[dimension].settlement_class != "prepaid_only"
        ):
            # UMP guard (d): never invoiced on top of the ledger debit.
            logger.error(
                "ledger_catalog_guard_d",
                catalog=str(path.name),
                event_type=event_type,
                dimension=dimension,
            )
            continue
        event_types[event_type] = dimension
    markup = _value((doc.get("model_pricing") or {}).get("markup_bps"))
    return LedgerCatalog(
        catalog_id=str(doc["catalog_id"]),
        version=int(doc["version"]),
        status=str(doc.get("status") or "unconfirmed"),
        effective_at=_parse_instant(doc.get("effective_at")),
        dimensions=dimensions,
        event_types=event_types,
        markup_bps=markup
        if isinstance(markup, int) and not isinstance(markup, bool)
        else None,
    )


def catalogs() -> tuple[LedgerCatalog, ...]:
    """Every catalog version in the catalog directory, oldest first (cached)."""
    directory = catalog_dir()
    if directory is None:
        return ()
    now = time.monotonic()
    hit = _cache.get(str(directory))
    if hit and now - hit[0] < CATALOG_RECHECK_SECONDS:
        return hit[2]
    try:
        files = sorted(
            (p for p in directory.iterdir() if CATALOG_FILE.match(p.name)),
            key=lambda p: int(m.group(1)) if (m := CATALOG_FILE.match(p.name)) else 0,
        )
        stamp = tuple((p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in files)
    except OSError as exc:
        if not isinstance(exc, (FileNotFoundError, NotADirectoryError)):
            logger.error(
                "ledger_catalog_unreadable", catalog=str(directory), error=str(exc)
            )
        _cache[str(directory)] = (now, (), ())
        return ()
    if hit and hit[1] == stamp:
        _cache[str(directory)] = (now, stamp, hit[2])
        return hit[2]
    loaded = []
    for path in files:
        try:
            loaded.append(_parse(path))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.error("ledger_catalog_unreadable", catalog=path.name, error=str(exc))
    result = tuple(sorted(loaded, key=lambda c: c.version))
    _cache[str(directory)] = (now, stamp, result)
    return result


def _approved_at(occurred_at: datetime) -> LedgerCatalog | None:
    approved = [
        c
        for c in catalogs()
        if c.status == "approved" and c.effective_at and c.effective_at <= occurred_at
    ]
    return (
        max(approved, key=lambda c: c.effective_at or datetime.min.replace(tzinfo=UTC))
        if approved
        else None
    )


def catalog_for_validation(occurred_at: datetime) -> LedgerCatalog | None:
    """The version that validates an event's ids, products and units."""
    found = _approved_at(occurred_at)
    if found is not None:
        return found
    every = catalogs()
    return every[-1] if every else None


def _flag_problem() -> str | None:
    key = str(getattr(settings, "STRIPE_SECRET_KEY", "") or "")
    if key.startswith(LIVE_KEY_PREFIXES):
        return "a live Stripe key is configured"
    mode = str(getattr(settings, "STRIPE_MODE", "") or os.getenv("STRIPE_MODE", ""))
    if mode.lower() == "live":
        return "STRIPE_MODE is live"
    if str(getattr(settings, "ENV_TYPE", "")).lower() in PRODUCTION_ENV_TYPES:
        return "this is a production deployment"
    return None


def check_unconfirmed_flag() -> None:
    """Raise ``ImproperlyConfigured`` when the allow-unconfirmed flag is set
    with a live Stripe key, ``STRIPE_MODE=live`` or in production (DT15)."""
    if not getattr(settings, ALLOW_UNCONFIRMED_SETTING, False):
        return
    problem = _flag_problem()
    if problem:
        raise ImproperlyConfigured(
            f"{ALLOW_UNCONFIRMED_SETTING} is refused: {problem}. An unconfirmed "
            "price catalog may only rate usage in a test-mode deployment."
        )


def _flag_on() -> bool:
    if not getattr(settings, ALLOW_UNCONFIRMED_SETTING, False):
        return False
    problem = _flag_problem()
    if problem:
        logger.error("ledger_catalog_flag_refused", reason=problem)
        return False
    return True


def catalog_in_force(occurred_at: datetime) -> LedgerCatalog | None:
    """The version that stamps and rates usage at ``occurred_at``, or None."""
    if _flag_on():
        unconfirmed = [c for c in catalogs() if c.status == "unconfirmed"]
        if unconfirmed:
            return unconfirmed[-1]
    return _approved_at(occurred_at)


def catalog_version_at(occurred_at: datetime) -> str:
    """The ``catalog_id`` in force at ``occurred_at``, or "" when none is."""
    catalog = catalog_in_force(occurred_at)
    return catalog.catalog_id if catalog else ""


# --- the phase-2a rater ------------------------------------------------------


def _period_of(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m")


def _product_of(log) -> str:
    catalog = catalog_for_validation(log.timestamp)
    if catalog is not None and log.dimension in catalog.dimensions:
        return catalog.dimensions[log.dimension].product
    if log.dimension == MANAGED_SPEND_DIMENSION:
        return "gateway"
    return ""


def _outcome(record, cutover_cache: dict) -> tuple[str, object]:
    """("link", entry) | ("reason", text) | ("wait", None) | ("ledger", None)."""
    from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry

    if record.event.dimension == MANAGED_SPEND_DIMENSION:
        request_id = record.request_id or record.source_ref
        spend = (
            ManagedCreditEntry.objects.filter(
                organization_id=record.organization_id,
                kind=ManagedCreditEntry.Kind.SPEND,
                request_id=request_id,
            )
            # A managed tool call shares its request id; it rates its own event.
            .exclude(source_kind="tool_call")
            .first()
            if request_id
            else None
        )
        return ("link", spend) if spend is not None else ("wait", None)
    org_id = record.organization_id
    if org_id not in cutover_cache:
        cutover_cache[org_id] = (
            ManagedCreditAccount.objects.filter(organization_id=org_id)
            .values_list("cutover_at", flat=True)
            .first()
        )
    cutover_at = cutover_cache[org_id]
    if cutover_at is None or record.occurred_at < cutover_at:
        if record.product in EE_PRODUCTS:
            return "reason", NotBillableReason.LEGACY_EE
        return "reason", NotBillableReason.LEGACY_PERIOD
    return "ledger", None


def _ensure_records(limit: int) -> None:
    from ee.usage.models.billing_ledger import UsageEventRecord
    from ee.usage.models.usage import UsageEventLog

    missing = UsageEventLog.objects.filter(ledger_record__isnull=True).order_by("id")[
        :limit
    ]
    for log in missing:
        props = log.properties or {}
        record = UsageEventRecord(
            event=log,
            organization_id=log.organization_id,
            event_uuid=log.event_id,
            product=_product_of(log),
            source_system=str(props.get("source") or "")[:32],
            source_ref=str(props.get("source_id") or "")[:255],
            request_id=str(props.get("request_id") or "")[:255],
            received_at=log.created_at,
            occurred_at=log.timestamp,
            period=log.period or _period_of(log.timestamp),
        )
        try:
            with transaction.atomic():
                record.save(force_insert=True)
        except IntegrityError:
            pass  # another rater created it


def rate_pending(*, limit: int = 1000, now: datetime | None = None) -> RateResult:
    """Link or mark up to ``limit`` unrated events; a re-run writes nothing new."""
    from ee.usage.models.billing_ledger import UsageEventRecord

    now = now or timezone.now()
    _ensure_records(limit)
    pending = (
        UsageEventRecord.objects.select_related("event")
        .filter(rated_entry__isnull=True, not_billable_reason="")
        .order_by("received_at", "event_id")[:limit]
    )
    linked = not_billable = waiting = ledger_path = 0
    cutover_cache: dict = {}
    for record in pending:
        kind, value = _outcome(record, cutover_cache)
        unrated = UsageEventRecord.objects.filter(
            pk=record.pk, rated_entry__isnull=True, not_billable_reason=""
        )
        if kind == "link":
            if unrated.update(
                rated_entry=value, booked_period=record.period, rated_at=now
            ):
                linked += 1
        elif kind == "reason":
            if unrated.update(not_billable_reason=value, rated_at=now):
                not_billable += 1
        elif kind == "wait":
            waiting += 1
        else:
            ledger_path += 1
    if ledger_path:
        logger.error("ledger_rater_ledger_path_pending", count=ledger_path)
    return RateResult(linked, not_billable, waiting, ledger_path)


def rated_through(now: datetime | None = None) -> datetime | None:
    """The I1 watermark: every event received at or before it is rated or marked."""
    from ee.usage.models.billing_ledger import UsageEventRecord
    from ee.usage.models.usage import UsageEventLog

    now = now or timezone.now()
    oldest = []
    unrecorded = (
        UsageEventLog.objects.filter(ledger_record__isnull=True)
        .order_by("created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    if unrecorded is not None:
        oldest.append(unrecorded)
    unrated = (
        UsageEventRecord.objects.filter(
            rated_entry__isnull=True, not_billable_reason=""
        )
        .order_by("received_at")
        .values_list("received_at", flat=True)
        .first()
    )
    if unrated is not None:
        oldest.append(unrated)
    if not oldest:
        return now
    return min(oldest) - timedelta(microseconds=1)


# --- category-scoped credit deduction for product rating & invoices (P0-3) ---

PRODUCT_TO_CREDIT_CATEGORY: dict[str, str] = {
    # Observe (Tracing, Logs, Spans, Retention)
    "observe": "observe",
    "observability": "observe",
    "tracing": "observe",
    "traces": "observe",
    "spans": "observe",
    "logs": "observe",
    "retention": "observe",
    "otel": "observe",
    # Evaluate (Evals, Judges, Experiments)
    "evaluate": "evaluate",
    "evals": "evaluate",
    "eval": "evaluate",
    "evaluation": "evaluate",
    "judges": "evaluate",
    "experiment": "evaluate",
    "experiments": "evaluate",
    # Protect (Guardrails)
    "protect": "protect",
    "guardrails": "protect",
    # Simulate (RL Environments)
    "simulate": "simulate",
    "simulation": "simulate",
    "rl": "simulate",
    # Living Memory
    "memory": "memory",
    "living_memory": "memory",
    # Sandboxes, GPUs & Kept Files
    "sandboxes": "sandboxes",
    "sandbox": "sandboxes",
    "gpu": "sandboxes",
    "gpus": "sandboxes",
    "kept_files": "sandboxes",
    "kept_files_gb_month": "sandboxes",
    # AI Gateway, Managed MCP, Triggers & Pass-Through
    "gateway_mcp": "gateway_mcp",
    "gateway": "gateway_mcp",
    "mcp": "gateway_mcp",
    "tools": "gateway_mcp",
    "tool": "gateway_mcp",
    "managed_spend": "gateway_mcp",
    "trigger": "gateway_mcp",
    "triggers": "gateway_mcp",
    "trigger_events": "gateway_mcp",
    "model_passthrough": "gateway_mcp",
    "model_passthrough_usd": "gateway_mcp",
    "paid_tool": "gateway_mcp",
    "paid_tool_upstream_usd": "gateway_mcp",
    # Hosted Deployments & Managed State (Postgres, KV, Object Storage)
    "deployments": "deployments",
    "deployment": "deployments",
    "agents": "deployments",
    "agent": "deployments",
    "managed_state": "deployments",
    "postgres": "deployments",
    "postgres_cu_hours": "deployments",
    "postgres_storage_gb_month": "deployments",
    "kv": "deployments",
    "kv_commands": "deployments",
    "kv_storage_gb_month": "deployments",
    "object_storage": "deployments",
    "object_storage_gb_month": "deployments",
    # Platform-wide AI features (covered by "all" grants only, never narrow scopes)
    "platform": "all",
    "ai_feature": "all",
    "ai_feature_usd": "all",
}


def product_to_credit_category(product_or_dimension: str) -> str | None:
    """Map a billing product or dimension name to a canonical scoped-credit category."""
    key = str(product_or_dimension or "").strip().lower()
    if not key:
        return None
    if key in PRODUCT_TO_CREDIT_CATEGORY:
        return PRODUCT_TO_CREDIT_CATEGORY[key]
    for prefix, category in (
        ("observe", "observe"),
        ("trace", "observe"),
        ("span", "observe"),
        ("eval", "evaluate"),
        ("protect", "protect"),
        ("guardrail", "protect"),
        ("simulat", "simulate"),
        ("memory", "memory"),
        ("sandbox", "sandboxes"),
        ("gpu", "sandboxes"),
        ("kept_files", "sandboxes"),
        ("mcp", "gateway_mcp"),
        ("gateway", "gateway_mcp"),
        ("trigger", "gateway_mcp"),
        ("model_passthrough", "gateway_mcp"),
        ("paid_tool", "gateway_mcp"),
        ("deploy", "deployments"),
        ("postgres", "deployments"),
        ("kv_", "deployments"),
        ("object_storage", "deployments"),
        ("ai_feature", "all"),
    ):
        if key.startswith(prefix):
            return category
    return None


def _to_decimal_usd(value: Decimal | int | float | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def apply_scoped_credits_to_product_charge(
    organization,
    *,
    product: str,
    amount_usd: Decimal | int | float | str,
    idempotency_key: str,
    reference_id: str = "",
    metadata: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply eligible scoped credits to a single rated product charge.

    - Startup Plan grants scoped to ``["observe", "evaluate"]`` automatically reduce
      Observability and Evaluate charges while leaving unallowed categories
      (e.g. ``mcp``, ``sandboxes``, ``deployments``) untouched at full gross amount.
    - Strictly idempotent on ``idempotency_key``.
    """
    from ee.usage.services.scoped_credits import consume_scoped_credits

    gross = _to_decimal_usd(amount_usd)
    category = product_to_credit_category(product)
    if gross <= Decimal("0") or category is None:
        return {
            "category": category,
            "gross_amount_usd": gross,
            "scoped_credits_applied_usd": Decimal("0.00"),
            "net_amount_usd": max(Decimal("0.00"), gross),
            "applied_micros": 0,
            "remainder_micros": int(
                (max(Decimal("0.00"), gross) * Decimal("1000000")).to_integral_value()
            ),
            "grants_used": [],
            "idempotent_replay": False,
        }

    res = consume_scoped_credits(
        organization,
        category=category,
        amount_usd=gross,
        idempotency_key=idempotency_key,
        reference_id=reference_id,
        metadata={"product": str(product), **(metadata or {})},
        now=now,
    )
    return {
        "category": category,
        "gross_amount_usd": gross,
        "scoped_credits_applied_usd": res["applied_usd"],
        "net_amount_usd": res["remainder_to_bill_usd"],
        "applied_micros": res["applied_micros"],
        "remainder_micros": res["remainder_micros"],
        "grants_used": res["grants_used"],
        "idempotent_replay": res["idempotent_replay"],
    }


def apply_scoped_credits_to_invoice_lines(
    organization,
    line_items: list[dict[str, Any]],
    *,
    invoice_period: str,
    idempotency_prefix: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply category-scoped credits across rated invoice line items before billing.

    Each line item dict may specify ``category``, ``product``, or ``dimension``
    and ``amount_usd`` or ``amount``. Returns updated line items with
    ``gross_amount_usd``, ``scoped_credits_applied_usd``, and ``net_amount_usd``,
    plus invoice-level totals.
    """
    prefix = (
        idempotency_prefix or f"invoice:{organization.pk}:{invoice_period}"
    ).strip()
    rated_lines: list[dict[str, Any]] = []
    gross_total = Decimal("0.00")
    credits_total = Decimal("0.00")
    net_total = Decimal("0.00")

    for idx, item in enumerate(line_items or []):
        line = dict(item)
        raw_amount = line.get("amount_usd")
        if raw_amount is None:
            raw_amount = line.get("amount", Decimal("0.00"))
        gross = _to_decimal_usd(raw_amount)
        product_hint = (
            line.get("category") or line.get("product") or line.get("dimension") or ""
        )
        line_key = str(
            line.get("idempotency_key") or f"{prefix}:line:{idx}:{product_hint}"
        )[:255]

        deduction = apply_scoped_credits_to_product_charge(
            organization,
            product=str(product_hint),
            amount_usd=gross,
            idempotency_key=line_key,
            reference_id=str(line.get("reference_id") or invoice_period)[:128],
            metadata={"invoice_period": invoice_period, "line_index": idx},
            now=now,
        )
        applied = deduction["scoped_credits_applied_usd"]
        net = deduction["net_amount_usd"]

        line["credit_category"] = deduction["category"]
        line["gross_amount_usd"] = gross
        line["scoped_credits_applied_usd"] = applied
        line["net_amount_usd"] = net
        line["amount"] = net
        line["grants_used"] = deduction["grants_used"]
        line["idempotent_replay"] = deduction["idempotent_replay"]
        rated_lines.append(line)

        gross_total += gross
        credits_total += applied
        net_total += net

    return {
        "invoice_period": invoice_period,
        "line_items": rated_lines,
        "gross_total_usd": gross_total,
        "scoped_credits_applied_usd": credits_total,
        "net_total_usd": net_total,
    }
