"""Non-debiting CreditLedgerPort for calls whose only meter is the gateway.

The transport must call ``mark_sent`` immediately before sending, and link raw
response evidence through ``link_response`` (at first byte for streams). A
claimed dispatch identity is not proof of a send. Only the settlement drain
creates receipts; the reconciler consumes those receipts, never a missing-record
TTL, to close sent calls. The legacy credit-hold reconciler gets no rows here.
"""

from datetime import timedelta
from decimal import Decimal, InvalidOperation

import structlog
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models.workspace import Workspace
from ee.usage.models.managed_reservations import (
    ManagedReservation,
    ManagedSettlementReceipt,
)

logger = structlog.get_logger(__name__)
State = ManagedReservation.State
SENT_STATES = (State.SENT, State.LINKED, State.UNKNOWN)
UNKNOWN_COPY = "This call may have been charged; its outcome is being checked"


def _identity(value):
    return str(getattr(value, "pk", getattr(value, "id", value)))


def reservation_match(*, gateway_request_id="", dispatch_id=""):
    """Always combine with an organization filter; empty identifiers match nothing."""
    query = Q(pk__in=[])
    if gateway_request_id:
        query |= Q(gateway_request_id=gateway_request_id)
    if dispatch_id:
        query |= Q(dispatch_id=dispatch_id)
    return query


def receipt_for(row):
    query = Q(dispatch_id=row.dispatch_id)
    if row.gateway_request_id:
        query |= Q(gateway_request_id=row.gateway_request_id)
    receipts = list(
        ManagedSettlementReceipt.objects.filter(
            query,
            organization_id=row.organization_id,
        ).order_by("created_at")[:2]
    )
    if not receipts:
        return None
    receipt = receipts[0]
    if (
        len(receipts) > 1
        or (receipt.dispatch_id and receipt.dispatch_id != row.dispatch_id)
        or (
            row.gateway_request_id
            and row.gateway_request_id != receipt.gateway_request_id
        )
        or (receipt.workspace_id and receipt.workspace_id != row.workspace_id)
    ):
        raise ValueError("reservation_receipt_identity_conflict")
    return receipt


def close_from_receipt(receipt, *, reservation_id=None):
    """CAS closure; the drain calls this inside the receipt/spend transaction."""
    rows = ManagedReservation.objects.filter(
        reservation_match(
            gateway_request_id=receipt.gateway_request_id,
            dispatch_id=receipt.dispatch_id,
        ),
        organization_id=receipt.organization_id,
        state__in=SENT_STATES,
    )
    if reservation_id is not None:
        rows = rows.filter(pk=reservation_id)
    # Never correlate a reused key against a different response or workspace.
    rows = rows.filter(
        Q(gateway_request_id="") | Q(gateway_request_id=receipt.gateway_request_id)
    )
    if receipt.dispatch_id:
        rows = rows.filter(dispatch_id=receipt.dispatch_id)
    if receipt.workspace_id:
        rows = rows.filter(workspace_id=receipt.workspace_id)
    now = timezone.now()
    return rows.update(
        state=State.CLOSED_SETTLED if receipt.kind == "spend" else State.CLOSED_VOID,
        receipt=receipt,
        gateway_request_id=receipt.gateway_request_id,
        closed_at=now,
        updated_at=now,
    )


class GatewayMeteredLedger:
    """Stores identity and lifecycle only. No balance precheck or wallet writes."""

    ledger_kind = "gateway_metered"
    idempotent_settle = True

    def hold(
        self,
        *,
        org,
        workspace,
        amount_estimate,
        idempotency_key,
        purpose,
        metadata=None,
    ):
        try:
            from model_hub.services.credit_ledger_port import (
                ROUTE_OPERATIONS,
                CreditHoldStateError,
            )
        except ImportError:
            ROUTE_OPERATIONS = {
                "dataset_run_prompt": "run_prompt",
                "run_prompt_preview": "run_prompt",
                "prompt_playground": "run_prompt",
                "experiment_prompt": "experiment_prompt",
                "optimizer_teacher": "run_prompt",
                "optimizer_proposal": "run_prompt",
                "optimizer_trial": "run_prompt",
                "legacy_optimizer": "run_prompt",
            }

            class CreditHoldStateError(RuntimeError):  # type: ignore[no-redef]
                code = "CREDIT_HOLD_STATE"

        org_id, workspace_id = _identity(org), _identity(workspace)
        if not Workspace.no_workspace_objects.filter(
            pk=workspace_id, organization_id=org_id
        ).exists():
            raise CreditHoldStateError(
                "managed reservation requires an organization workspace"
            )
        if (
            not isinstance(idempotency_key, str)
            or not idempotency_key.startswith("dsx:")
            or len(idempotency_key) > 200
        ):
            raise CreditHoldStateError("invalid managed dispatch identity")
        metadata = metadata or {}
        fields = {
            "organization_id": org_id,
            "workspace_id": workspace_id,
            "model": metadata.get("model") or "",
            "operation": metadata.get("operation")
            or ROUTE_OPERATIONS.get(purpose, purpose),
            "purpose": purpose,
        }
        row, _ = ManagedReservation.objects.get_or_create(
            dispatch_id=idempotency_key, defaults=fields
        )
        if any(str(getattr(row, name)) != str(value) for name, value in fields.items()):
            raise CreditHoldStateError(
                "managed dispatch identity belongs to another call"
            )
        if row.state != State.OPEN:
            raise CreditHoldStateError("managed dispatch is already consumed")
        return str(row.pk)

    def claim_dispatch_once(self, idempotency_key):
        if connection.in_atomic_block:
            raise RuntimeError("dispatch claims require an independent commit")
        now = timezone.now()
        with transaction.atomic(durable=True):
            changed = ManagedReservation.objects.filter(
                dispatch_id=idempotency_key,
                state=State.OPEN,
                dispatch_claimed_at__isnull=True,
            ).update(dispatch_claimed_at=now, updated_at=now)
        return changed == 1

    def mark_sent(self, hold_id):
        """Transport fence. A lost acknowledgement must prevent a second send."""
        if connection.in_atomic_block:
            raise RuntimeError("send claims require an independent commit")
        now = timezone.now()
        with transaction.atomic(durable=True):
            changed = ManagedReservation.objects.filter(
                pk=hold_id, state=State.OPEN
            ).update(
                state=State.SENT,
                sent_at=now,
                updated_at=now,
            )
        return changed == 1

    def link_response(self, hold_id, *, gateway_request_id, billed_cost_hint=None):
        try:
            from model_hub.services.credit_ledger_port import _checked_gateway_id
        except ImportError:
            import re

            def _checked_gateway_id(value):
                if isinstance(value, str) and re.fullmatch(
                    r"[A-Za-z0-9_.:-]{1,128}", value
                ):
                    return value
                return None

        if _checked_gateway_id(gateway_request_id) is None:
            raise ValueError("gateway_response_identity_missing")
        hint = None
        if billed_cost_hint is not None:
            try:
                value = Decimal(str(billed_cost_hint))
                if value.is_finite() and 0 <= value < Decimal("1000000000000"):
                    hint = value.quantize(Decimal("0.000000000001"))
            except (InvalidOperation, ValueError, TypeError):
                pass  # A malformed price hint never discards a paid response.
        now = timezone.now()
        with transaction.atomic():
            row = ManagedReservation.objects.select_for_update().get(pk=hold_id)
            if row.state == State.OPEN:
                raise RuntimeError("managed_send_not_claimed")
            if row.state not in SENT_STATES:
                return False
            if row.gateway_request_id and row.gateway_request_id != gateway_request_id:
                raise ValueError("gateway_response_identity_conflict")
            changed = ManagedReservation.objects.filter(
                pk=hold_id, state__in=(State.SENT, State.UNKNOWN)
            ).update(
                state=State.LINKED,
                gateway_request_id=gateway_request_id,
                billed_cost_hint=hint,
                linked_at=now,
                updated_at=now,
            )
            row.gateway_request_id = gateway_request_id
            receipt = receipt_for(row)
            if receipt:
                close_from_receipt(receipt, reservation_id=hold_id)
            return changed == 1

    def settle(
        self,
        hold_id,
        actual_amount,
        *,
        source="settle_record",
        gateway_request_id=None,
        excess=Decimal("0"),
    ):
        # Compatibility with the hold protocol; the amount is NOT a final charge
        # and is not a trusted gateway price hint. Never create a wallet entry.
        if gateway_request_id:
            return self.link_response(hold_id, gateway_request_id=gateway_request_id)
        return False

    def adjust_settled(self, hold_id, corrected_amount, *, excess=Decimal("0")):
        return False  # No provisional debit exists to adjust.

    def release(self, hold_id):
        """Called only for an unclaimed call or trusted pre-upstream refusal."""
        now = timezone.now()
        with transaction.atomic():
            released = ManagedReservation.objects.filter(
                pk=hold_id, state=State.OPEN
            ).update(
                state=State.CLOSED_RELEASED,
                closed_at=now,
                updated_at=now,
            )
            if not released:
                ManagedReservation.objects.filter(pk=hold_id, state=State.SENT).update(
                    state=State.CLOSED_REFUSED,
                    closed_at=now,
                    updated_at=now,
                )

    def mark_pending_hold(self, hold_id, *, gateway_request_id=None):
        try:
            from model_hub.services.credit_ledger_port import _checked_gateway_id
        except ImportError:
            import re

            def _checked_gateway_id(value):
                if isinstance(value, str) and re.fullmatch(
                    r"[A-Za-z0-9_.:-]{1,128}", value
                ):
                    return value
                return None

        fields = {"state": State.UNKNOWN, "updated_at": timezone.now()}
        rows = ManagedReservation.objects.filter(
            pk=hold_id, state__in=(State.OPEN, *SENT_STATES)
        )
        if _checked_gateway_id(gateway_request_id) is not None:
            rows = rows.filter(
                Q(gateway_request_id="") | Q(gateway_request_id=gateway_request_id)
            )
            fields["gateway_request_id"] = gateway_request_id
        rows.update(**fields)

    def list_pending_holds(self, older_than):
        # The legacy job releases missing records after 24h. It must never touch
        # gateway-metered reservations; the scheduled receipt reconciler owns them.
        return []

    def get_hold(self, hold_id):
        row = ManagedReservation.objects.get(pk=hold_id)
        return {
            "hold_id": str(row.pk),
            "state": row.state,
            "organization_id": str(row.organization_id),
            "workspace_id": str(row.workspace_id),
            "gateway_request_id": row.gateway_request_id or None,
            "dispatch_id": row.dispatch_id,
            "pending_reconcile": row.state in SENT_STATES,
            "opened_at": row.created_at,
            "message": UNKNOWN_COPY if row.state == State.UNKNOWN else None,
        }


def reconcile_managed_reservations(*, now=None):
    """Every 15 min: recover SENT/LINKED/UNKNOWN, release only never-sent OPEN."""
    now = now or timezone.now()
    cutoff = now - timedelta(hours=1)
    counts = {"closed": 0, "released": 0, "alerted": 0, "errors": 0}
    rows = ManagedReservation.objects.filter(
        state__in=(State.OPEN, *SENT_STATES),
        created_at__lt=cutoff,
    ).order_by("created_at", "pk")
    for row in rows.iterator(chunk_size=500):
        try:
            with transaction.atomic():
                receipt = receipt_for(row)
                if receipt:
                    counts["closed"] += close_from_receipt(
                        receipt, reservation_id=row.pk
                    )
                elif row.state == State.OPEN and row.sent_at is None:
                    counts["released"] += ManagedReservation.objects.filter(
                        pk=row.pk,
                        state=State.OPEN,
                        sent_at__isnull=True,
                    ).update(state=State.CLOSED_RELEASED, closed_at=now, updated_at=now)
                elif row.created_at < now - timedelta(hours=24):
                    logger.error(
                        "managed_reservation_outcome_overdue",
                        reservation_id=str(row.pk),
                        organization_id=str(row.organization_id),
                    )
                    counts["alerted"] += 1
        except Exception:
            # Reader/storage failure is not proof of no charge. Leave it open.
            counts["errors"] += 1
            logger.exception(
                "managed_reservation_reconcile_failed", reservation_id=str(row.pk)
            )
    return counts
