"""Durable dispatch bookkeeping, not wallet holds or a second billing ledger."""

import uuid

from django.db import models
from django.utils import timezone


class ManagedSettlementReceipt(models.Model):
    """Authenticated outbox evidence, committed before acknowledgement (including voids)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT)
    workspace = models.ForeignKey(
        "accounts.Workspace", on_delete=models.PROTECT, null=True
    )
    gateway_request_id = models.CharField(max_length=255)
    dispatch_id = models.CharField(max_length=200, blank=True, default="")
    kind = models.CharField(
        max_length=8, choices=[("spend", "Spend"), ("void", "Void")]
    )
    amount_micros = models.BigIntegerField()
    entry = models.OneToOneField(
        "usage.ManagedCreditEntry",
        on_delete=models.PROTECT,
        null=True,
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "gateway_request_id"],
                name="mr_receipt_org_request_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(amount_micros__gte=0),
                name="mr_receipt_amount_nonneg",
            ),
            models.CheckConstraint(
                condition=models.Q(kind="spend")
                | models.Q(kind="void", amount_micros=0, entry__isnull=True),
                name="mr_receipt_void_no_spend",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "dispatch_id"],
                name="mr_receipt_org_dispatch_idx",
            )
        ]


class ManagedReservation(models.Model):
    class State(models.TextChoices):
        OPEN = "OPEN"
        SENT = "SENT"
        LINKED = "LINKED"
        UNKNOWN = "UNKNOWN"
        CLOSED_SETTLED = "CLOSED_SETTLED"
        CLOSED_VOID = "CLOSED_VOID"
        CLOSED_REFUSED = "CLOSED_REFUSED"
        CLOSED_RELEASED = "CLOSED_RELEASED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT)
    workspace = models.ForeignKey("accounts.Workspace", on_delete=models.PROTECT)
    model = models.CharField(max_length=255)
    operation = models.CharField(max_length=64)
    purpose = models.CharField(max_length=64)
    # The existing CreditLedgerPort claim method takes only a dispatch key.
    # Keep it globally unique and reject a different org's colliding hold.
    dispatch_id = models.CharField(max_length=200, unique=True)
    gateway_request_id = models.CharField(max_length=255, blank=True, default="")
    billed_cost_hint = models.DecimalField(max_digits=24, decimal_places=12, null=True)
    state = models.CharField(max_length=24, choices=State.choices, default=State.OPEN)
    receipt = models.ForeignKey(
        ManagedSettlementReceipt, on_delete=models.PROTECT, null=True
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)
    dispatch_claimed_at = models.DateTimeField(null=True)
    sent_at = models.DateTimeField(null=True)
    linked_at = models.DateTimeField(null=True)
    closed_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [
            models.Index(fields=["state", "created_at"], name="mr_state_created_idx"),
            models.Index(
                fields=["organization", "gateway_request_id"], name="mr_org_request_idx"
            ),
        ]
