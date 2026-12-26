"""Atomic, idempotent credit settlement for platform-managed MCP tool calls.

Deduction waterfall for every settled ``managed`` / ``managed_vendor`` tool call:
1. BYO credentials (``byok``, ``api_key``, ``oauth2``, ``org``, ``user``, ``none``)
   NEVER incur managed tool resale charges (``charge_state="byo"``, ``charged_micros=0``).
2. Failed upstream calls with ``free_on_failure=True`` charge ``$0``
   (``charge_state="free_on_failure"``).
3. Active live price rate is resolved from ``ManagedToolPriceRate``
   (``(app_id, tool_name)`` -> ``(app_id, "")`` -> ``DEFAULT_MANAGED_TOOL_RATES``).
   Truly unpriced connectors return ``charge_state="price_unknown"`` without guessing.
4. Eligible ``ScopedCreditGrant`` balances (covering ``"mcp"`` / ``"tools"`` /
   ``"gateway_mcp"`` / ``"all"``) are consumed first via ``consume_scoped_credits``
   keyed by ``idempotency_key=f"managed_tool:{event_id}"``.
5. Any remaining uncovered micros are atomically debited from the organization's
   ``ManagedCreditAccount`` wallet via ``managed_credits.settle_spend`` under the
   same idempotency key so retries NEVER double-deduct.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone

from accounts.models.organization import Organization

try:
    from agentcc.services.managed_tool_pricing import (
        ResolvedManagedToolRate,
        resolve_managed_tool_rate,
    )
except ImportError:
    ResolvedManagedToolRate = Any  # type: ignore[misc, assignment]

    def resolve_managed_tool_rate(
        app_id: str,
        tool_name: str = "",
        *,
        at: Any = None,
        now: datetime | None = None,
    ) -> ResolvedManagedToolRate | None:
        del app_id, tool_name, at, now
        raise RuntimeError(
            "Managed tool pricing service is unavailable; refusing to settle at $0."
        )


from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.services import managed_credits
from ee.usage.services.scoped_credits import consume_scoped_credits

MANAGED_CREDENTIAL_TYPES = frozenset({"managed", "managed_vendor"})


@dataclass(frozen=True)
class ToolSettlementResult:
    event_id: str
    app_id: str
    tool_name: str
    charge_state: str
    cost_source: str
    upstream_cost_micros: int
    billed_cost_micros: int
    markup_micros: int
    markup_bps: int
    charged_micros: int
    scoped_applied_micros: int
    wallet_debited_micros: int
    idempotent_replay: bool = False
    wallet_entry_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_app_id(app_id: str) -> str:
    norm = str(app_id or "").strip().lower()
    if norm.startswith("fagi."):
        norm = norm[len("fagi.") :]
    return norm


def _canonical_event_key(event_id: str) -> str:
    """Canonical idempotency key shared with the Go gateway's tool settlement outbox.

    The Go gateway writes ``Settlement{Product: "tool", IdempotencyKey: cc.ToolCallID}``,
    which ``managed_credits.settle_spend`` stores under ``tool:<org>:<key>``.
    Using the exact same key namespace here ensures the outbox drain and the
    Django ingestion backstop NEVER double-charge a managed tool call.
    """
    raw = str(event_id or "").strip()
    if not raw:
        raise ValueError("event_id is required for managed tool credit settlement.")
    cleaned = "".join(ch if (ch.isalnum() or ch in ":_.-") else "_" for ch in raw)
    return cleaned[:128]


def _safe_event_key(event_id: str) -> str:
    """Scoped-credit ledger idempotency key (legacy prefix retained for scoped grants)."""
    cleaned = _canonical_event_key(event_id)
    return f"managed_tool:{cleaned}"[:128]


def settle_managed_tool_call(
    organization,
    *,
    event_id: str,
    gateway_idempotency_key: str = "",
    app_id: str,
    tool_name: str = "",
    credential_type: str = "",
    succeeded: bool = True,
    units: Decimal | int | float = 1,
    reported_upstream_micros: int | None = None,
    reported_billed_micros: int | None = None,
    cost_source: str = "",
    request_id: str = "",
    workspace_id: str | None = None,
    occurred_at: datetime | None = None,
    api_key_id: str = "",
    agent_id: str = "",
    agent_run_id: str = "",
) -> ToolSettlementResult:
    """Atomically price and deduct credits for one managed tool invocation."""
    norm_app = _norm_app_id(app_id)
    norm_tool = str(tool_name or "").strip()
    norm_cred = str(credential_type or "").strip().lower()

    # 1. BYO / OAuth / org-owned keys are NEVER charged managed resale credits.
    if norm_cred not in MANAGED_CREDENTIAL_TYPES:
        return ToolSettlementResult(
            event_id=str(event_id),
            app_id=norm_app,
            tool_name=norm_tool,
            charge_state="byo",
            cost_source="none",
            upstream_cost_micros=0,
            billed_cost_micros=0,
            markup_micros=0,
            markup_bps=0,
            charged_micros=0,
            scoped_applied_micros=0,
            wallet_debited_micros=0,
            idempotent_replay=False,
        )

    # 2. Resolve live rate from ManagedToolPriceRate -> DEFAULT_MANAGED_TOOL_RATES.
    # Only skip rate lookup when an explicit price_table billed amount is already
    # provided on a successful call; otherwise missing pricing MUST fail closed.
    has_explicit_price = (
        succeeded
        and cost_source == "price_table"
        and reported_billed_micros is not None
        and int(reported_billed_micros) >= 0
    )
    if has_explicit_price:
        try:
            rate = resolve_managed_tool_rate(norm_app, norm_tool)
        except RuntimeError:
            rate = None
    else:
        rate = resolve_managed_tool_rate(norm_app, norm_tool)

    # 3. Free on upstream failure when configured (default True).
    if not succeeded:
        if rate is None or rate.free_on_failure:
            return ToolSettlementResult(
                event_id=str(event_id),
                app_id=norm_app,
                tool_name=norm_tool,
                charge_state="free_on_failure",
                cost_source="price_table" if rate is not None else "none",
                upstream_cost_micros=0,
                billed_cost_micros=0,
                markup_micros=0,
                markup_bps=rate.markup_bps if rate is not None else 0,
                charged_micros=0,
                scoped_applied_micros=0,
                wallet_debited_micros=0,
                idempotent_replay=False,
            )

    # 4. Determine exact upstream and billed micros.
    if (
        cost_source == "price_table"
        and reported_billed_micros is not None
        and int(reported_billed_micros) >= 0
    ):
        billed_micros = int(reported_billed_micros)
        upstream_micros = (
            int(reported_upstream_micros)
            if reported_upstream_micros is not None
            and int(reported_upstream_micros) >= 0
            else billed_micros
        )
        markup_micros = max(0, billed_micros - upstream_micros)
        markup_bps = rate.markup_bps if rate is not None else 0
        effective_cost_source = "price_table"
        unit = rate.unit if rate is not None else "call"
    elif rate is not None:
        costs = rate.compute_call_costs(units)
        upstream_micros = costs["upstream_cost_micros"]
        billed_micros = costs["billed_cost_micros"]
        markup_micros = costs["markup_micros"]
        markup_bps = costs["markup_bps"]
        effective_cost_source = "price_table"
        unit = rate.unit
    else:
        return ToolSettlementResult(
            event_id=str(event_id),
            app_id=norm_app,
            tool_name=norm_tool,
            charge_state="price_unknown",
            cost_source="none",
            upstream_cost_micros=0,
            billed_cost_micros=0,
            markup_micros=0,
            markup_bps=0,
            charged_micros=0,
            scoped_applied_micros=0,
            wallet_debited_micros=0,
            idempotent_replay=False,
        )

    if billed_micros <= 0:
        return ToolSettlementResult(
            event_id=str(event_id),
            app_id=norm_app,
            tool_name=norm_tool,
            charge_state="zero_cost",
            cost_source=effective_cost_source,
            upstream_cost_micros=upstream_micros,
            billed_cost_micros=0,
            markup_micros=0,
            markup_bps=markup_bps,
            charged_micros=0,
            scoped_applied_micros=0,
            wallet_debited_micros=0,
            idempotent_replay=False,
        )

    canonical_key = _canonical_event_key(gateway_idempotency_key or event_id)
    scoped_idem_key = _safe_event_key(canonical_key)
    now = occurred_at or timezone.now()
    ts_ms = int(now.timestamp() * 1000)
    unit_dec = units if isinstance(units, Decimal) else Decimal(str(units))
    if unit_dec <= Decimal("0"):
        unit_dec = Decimal("1")
    quantity_str = f"{unit_dec.quantize(Decimal('0.000001')):.6f}".rstrip("0").rstrip(
        "."
    )
    if not quantity_str:
        quantity_str = "1"

    # Match the gateway settlement drain's canonical wallet key namespace
    # (`tool:<org>:<tool_call_id>`) while also recognizing any pre-existing row
    # booked under `tool:<org>:<event_id>` or legacy `tool:<org>:managed_tool:<event_id>`.
    wallet_idem_key = managed_credits._bounded(
        f"tool:{organization.pk}:{canonical_key}"
    )
    candidate_wallet_keys = list(
        dict.fromkeys(
            [
                wallet_idem_key,
                managed_credits._bounded(
                    f"tool:{organization.pk}:{_canonical_event_key(event_id)}"
                ),
                managed_credits._bounded(f"tool:{organization.pk}:{scoped_idem_key}"),
            ]
        )
    )

    with transaction.atomic():
        # Serialize per-org tool settlement across workers even before a wallet row exists.
        if getattr(organization, "pk", None) is not None and isinstance(
            organization, Organization
        ):
            Organization.objects.select_for_update(no_key=True).filter(
                pk=organization.pk
            ).first()
        ManagedCreditAccount.objects.select_for_update().filter(
            organization=organization
        ).first()

        # Idempotency guard BEFORE consuming scoped credits: if this tool call was
        # already settled against the wallet (by either the gateway outbox drain or
        # a prior ingestion attempt), never touch scoped grants or debit again.
        existing_wallet = ManagedCreditEntry.objects.filter(
            idempotency_key__in=candidate_wallet_keys
        ).first()
        if existing_wallet is not None:
            return ToolSettlementResult(
                event_id=str(event_id),
                app_id=norm_app,
                tool_name=norm_tool,
                charge_state=getattr(existing_wallet, "charge_state", None)
                or "settled_wallet",
                cost_source=effective_cost_source,
                upstream_cost_micros=upstream_micros,
                billed_cost_micros=billed_micros,
                markup_micros=markup_micros,
                markup_bps=markup_bps,
                charged_micros=0,
                scoped_applied_micros=0,
                wallet_debited_micros=0,
                idempotent_replay=True,
                wallet_entry_id=str(existing_wallet.pk),
            )

        # Step A: Consume eligible scoped credits ("mcp" -> "gateway_mcp" / "all") first.
        scoped_res = consume_scoped_credits(
            organization,
            category="mcp",
            amount_micros=billed_micros,
            idempotency_key=scoped_idem_key,
            reference_id=str(event_id)[:128],
            metadata={
                "app_id": norm_app,
                "tool_name": norm_tool,
                "upstream_cost_micros": upstream_micros,
                "billed_cost_micros": billed_micros,
                "markup_bps": markup_bps,
            },
            now=now,
        )
        scoped_applied = int(scoped_res["applied_micros"])
        remainder_micros = int(scoped_res["remainder_micros"])
        scoped_replay = bool(scoped_res["idempotent_replay"])

        wallet_debited = 0
        wallet_replay = False
        wallet_entry_id: str | None = None

        # Step B: Debit any uncovered remainder from ManagedCreditAccount wallet
        # under the canonical gateway-aligned key `tool:<org>:<canonical_key>`.
        # Even when scoped credits cover 100% (remainder_micros == 0), record a
        # zero-debit `settled_scoped` marker under the canonical key so a later
        # gateway outbox drain for the same tool call sees it as already settled
        # and cannot double-charge the wallet.
        if remainder_micros > 0 or scoped_applied > 0:
            if remainder_micros > 0:
                wallet_charge_state = (
                    "settled_mixed" if scoped_applied > 0 else "settled_wallet"
                )
                wallet_upstream = min(upstream_micros, remainder_micros)
                wallet_markup = max(0, remainder_micros - wallet_upstream)
            else:
                wallet_charge_state = "settled_scoped"
                wallet_upstream = 0
                wallet_markup = 0
            tool_record: dict[str, Any] = {
                "v": "1",
                "kind": "spend",
                "product": "tool",
                "idempotency_key": canonical_key,
                "request_id": (request_id or str(event_id))[:255],
                "org_id": str(organization.pk),
                "billed_micros": remainder_micros,
                "upstream_cost_micros": wallet_upstream,
                "markup_micros": wallet_markup,
                "markup_bps": markup_bps if remainder_micros > 0 else 0,
                "dimension": (norm_app or "managed_tool")[:30],
                "unit": unit[:32],
                "quantity": quantity_str,
                "vendor": norm_app[:64],
                "sku": (f"{norm_app}:{norm_tool}" if norm_tool else norm_app)[:128],
                "cost_source": effective_cost_source,
                "charge_state": wallet_charge_state,
                "ts_ms": ts_ms,
                "api_key_id": str(api_key_id or "")[:255],
                "agent_id": str(agent_id or "")[:128],
                "agent_run_id": str(agent_run_id or "")[:128],
            }
            entry, created = managed_credits.settle_spend(
                tool_record, workspace_id=workspace_id
            )
            wallet_debited = remainder_micros
            wallet_replay = not created
            wallet_entry_id = str(entry.pk)

        is_replay = (scoped_applied > 0 and scoped_replay) or (
            (remainder_micros > 0 or scoped_applied > 0) and wallet_replay
        )
        if scoped_applied > 0 and wallet_debited > 0:
            charge_state = "settled_mixed"
        elif scoped_applied > 0:
            charge_state = "settled_scoped"
        else:
            charge_state = "settled_wallet"

        return ToolSettlementResult(
            event_id=str(event_id),
            app_id=norm_app,
            tool_name=norm_tool,
            charge_state=charge_state,
            cost_source=effective_cost_source,
            upstream_cost_micros=upstream_micros,
            billed_cost_micros=billed_micros,
            markup_micros=markup_micros,
            markup_bps=markup_bps,
            charged_micros=0 if is_replay else (scoped_applied + wallet_debited),
            scoped_applied_micros=0 if is_replay else scoped_applied,
            wallet_debited_micros=0 if is_replay else wallet_debited,
            idempotent_replay=is_replay,
            wallet_entry_id=wallet_entry_id,
        )


def settle_tool_outbox_spend(
    fields: dict[str, Any],
    *,
    workspace_id: str | None = None,
) -> tuple[ManagedCreditEntry, bool]:
    """Settle a gateway outbox product=tool spend with scoped-credits-first accounting.

    Ensures outbox-first delivery consumes eligible mcp scoped credits before
    debiting the wallet (recording a zero-debit settled_scoped marker when 100%
    covered, or settled_mixed for the uncovered remainder). When an org has no
    eligible scoped credits, or the tool call was already booked, delegates directly
    to managed_credits.settle_spend preserving all validation and replay semantics.
    """
    org_id, billed, parsed_fields = managed_credits._spend_fields(fields)
    try:
        organization = Organization.objects.select_for_update(no_key=True).get(
            pk=org_id
        )
    except (Organization.DoesNotExist, Exception) as exc:
        from django.core.exceptions import ValidationError as DjangoValidationError

        if isinstance(exc, (Organization.DoesNotExist, DjangoValidationError)):
            raise managed_credits.InvalidSettlementRecord(
                f"unknown org_id {org_id!r}"
            ) from exc
        raise

    ManagedCreditAccount.objects.select_for_update().filter(
        organization=organization
    ).first()

    event_key = str(fields["idempotency_key"])
    wallet_idem_key = managed_credits._bounded(f"tool:{organization.pk}:{event_key}")
    if ManagedCreditEntry.objects.filter(idempotency_key=wallet_idem_key).exists():
        return managed_credits.settle_spend(fields, workspace_id=workspace_id)

    if billed <= 0:
        return managed_credits.settle_spend(fields, workspace_id=workspace_id)

    scoped_res = consume_scoped_credits(
        organization,
        category="mcp",
        amount_micros=billed,
        idempotency_key=_safe_event_key(event_key),
        reference_id=str(fields.get("request_id") or event_key)[:128],
        metadata={
            "source": "gateway_outbox",
            "idempotency_key": event_key,
            "vendor": str(fields.get("vendor") or ""),
            "sku": str(fields.get("sku") or ""),
        },
        now=parsed_fields["occurred_at"],
    )
    scoped_applied = int(scoped_res["applied_micros"])
    if scoped_applied <= 0:
        return managed_credits.settle_spend(fields, workspace_id=workspace_id)

    remainder_micros = int(scoped_res["remainder_micros"])
    adjusted: dict[str, Any] = dict(fields)
    adjusted["billed_micros"] = str(remainder_micros)
    orig_upstream = parsed_fields.get("upstream_cost_micros")
    if orig_upstream is not None:
        wallet_upstream = min(int(orig_upstream), remainder_micros)
        adjusted["upstream_cost_micros"] = str(wallet_upstream)
        if "markup_micros" in adjusted and adjusted["markup_micros"] not in (None, ""):
            adjusted["markup_micros"] = str(max(0, remainder_micros - wallet_upstream))
    if remainder_micros == 0:
        adjusted["charge_state"] = "settled_scoped"
        if "markup_bps" in adjusted and adjusted["markup_bps"] not in (None, ""):
            adjusted["markup_bps"] = "0"
    else:
        adjusted["charge_state"] = "settled_mixed"
    return managed_credits.settle_spend(adjusted, workspace_id=workspace_id)
