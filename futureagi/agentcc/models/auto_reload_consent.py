"""One receipt for each enabled auto-reload settings save."""

import uuid

from django.conf import settings
from django.db import models

from accounts.models import Organization


class AgentccAutoReloadConsent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_auto_reload_consents",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="agentcc_auto_reload_consents",
    )
    # Retain the original identifier even if the user is deleted.
    actor_identifier = models.UUIDField(editable=False)
    consent_version = models.CharField(max_length=64)
    accepted_at = models.DateTimeField()
    threshold_micros = models.BigIntegerField()
    amount_micros = models.BigIntegerField()
    payment_method_id = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        db_table = "agentcc_auto_reload_consent"
        indexes = [
            models.Index(
                fields=["organization", "accepted_at"],
                name="agentcc_ar_consent_org_at",
            ),
        ]
