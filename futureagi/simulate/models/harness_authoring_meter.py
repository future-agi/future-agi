"""Platform-owned identities and usage evidence for hosted authoring."""

import uuid

from django.db import models

from tfc.utils.base_model import BaseModel


class HarnessAuthoringKey(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey("simulate.HostedHarnessJob", on_delete=models.CASCADE)
    attempt = models.ForeignKey(
        "simulate.HostedHarnessAttempt", on_delete=models.CASCADE, null=True, blank=True
    )
    scope = models.CharField(max_length=255, unique=True)
    key_hash = models.CharField(max_length=64)
    encrypted_key = models.TextField()
    allowed_models = models.JSONField(default=list)
    billable = models.BooleanField(default=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_authoring_key"
        indexes = [
            models.Index(
                fields=["revocation_confirmed_at"], name="idx_hauthor_key_revoke"
            )
        ]


class HarnessAuthoringRequest(BaseModel):
    """One gateway-observed request; never contains prompts or credentials."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key = models.ForeignKey(HarnessAuthoringKey, on_delete=models.CASCADE)
    request_id = models.CharField(max_length=255)
    model = models.CharField(max_length=255)
    tokens_in = models.PositiveBigIntegerField(default=0)
    tokens_out = models.PositiveBigIntegerField(default=0)
    tokens_cached = models.PositiveBigIntegerField(default=0)
    observed_at = models.DateTimeField()
    report = models.JSONField(null=True, blank=True)
    pricing_error = models.CharField(max_length=64, default="", blank=True)
    billed_at = models.DateTimeField(null=True, blank=True)
    last_emitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_authoring_request"
        indexes = [
            models.Index(
                fields=["billed_at", "last_emitted_at"],
                name="idx_hauthor_request_pending",
            )
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["key", "request_id"], name="uniq_harness_gateway_request"
            )
        ]
