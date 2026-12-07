"""Workspace webhook endpoints and a transactional outbox for Skills events.

Event rows are written in the same transaction as the domain change that caused
them, so a rolled-back change leaves nothing to deliver. Payloads carry metadata
only: never file bodies, label notes, actor identities or secrets.
"""

import uuid

from django.conf import settings
from django.db import models

from model_hub.models.skills_hub_v11 import ScopedRecord


class HubSkillWebhookEndpoint(ScopedRecord):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Fernet ciphertext of the full destination. Its path or query can carry the
    # receiver's own credential, so it is never stored or returned in clear.
    url_ciphertext = models.TextField()
    # scheme://host[:port] only; never a path, query or credentials.
    url_display = models.CharField(max_length=300)
    # Whether a path or query was hidden from url_display.
    url_redacted = models.BooleanField(default=False)
    description = models.CharField(max_length=200, blank=True)
    event_types = models.JSONField(default=list)
    # Fernet ciphertext of the signing secret; never serialized to clients.
    secret_ciphertext = models.TextField()
    secret_hint = models.CharField(max_length=8)
    enabled = models.BooleanField(default=True)
    disabled_at = models.DateTimeField(null=True)
    revision = models.PositiveBigIntegerField(default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="hub_skill_webhook_endpoints",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["organization", "workspace", "-created_at"],
                name="hub_webhook_ep_scope_idx",
            )
        ]


class HubSkillWebhookEvent(ScopedRecord):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event_type = models.CharField(max_length=64)
    schema_version = models.PositiveSmallIntegerField(default=1)
    skill = models.ForeignKey(
        "model_hub.HubSkill",
        on_delete=models.CASCADE,
        null=True,
        related_name="hub_skill_webhook_events",
    )
    # The domain row that produced this event, e.g. a HubSkillLabelEvent.
    source_id = models.UUIDField(null=True)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event_type", "source_id"], name="hub_webhook_event_source"
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "workspace", "-created_at"],
                name="hub_webhook_evt_scope_idx",
            )
        ]


class HubSkillWebhookDelivery(ScopedRecord):
    """One event to one endpoint. Scope always equals both the event's and the endpoint's."""

    class Status(models.TextChoices):
        PENDING = "pending"
        IN_FLIGHT = "in_flight"
        SUCCEEDED = "succeeded"
        FAILED = "failed"
        CANCELLED = "cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(
        HubSkillWebhookEvent, on_delete=models.CASCADE, related_name="deliveries"
    )
    endpoint = models.ForeignKey(
        HubSkillWebhookEndpoint, on_delete=models.CASCADE, related_name="deliveries"
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    # The endpoint revision when this delivery was enqueued. Disabling or
    # re-enabling bumps the revision, so an older delivery is never sent.
    endpoint_revision = models.PositiveBigIntegerField()
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField()
    lease_until = models.DateTimeField(null=True)
    # Ownership of the current claim: every claim and reclaim issues a new one,
    # and every later transition must present it.
    claim_token = models.UUIDField(null=True)
    # Set once the claimed send has started; a started send records its own
    # outcome and is never cancelled underneath the worker.
    dispatched_at = models.DateTimeField(null=True)
    last_attempt_at = models.DateTimeField(null=True)
    last_status_code = models.PositiveSmallIntegerField(null=True)
    last_error_code = models.CharField(max_length=32, blank=True)
    delivered_at = models.DateTimeField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event", "endpoint"], name="hub_webhook_dlv_unique"
            )
        ]
        indexes = [
            models.Index(
                fields=["status", "next_attempt_at"], name="hub_webhook_dlv_due_idx"
            ),
            models.Index(
                fields=["endpoint", "-created_at"], name="hub_webhook_dlv_ep_idx"
            ),
        ]
