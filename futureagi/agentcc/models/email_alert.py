import uuid

from django.db import models

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class AgentccEmailAlert(BaseModel):
    """Email alert configuration for gateway event notifications."""

    PROVIDER_CHOICES = [
        ("sendgrid", "SendGrid"),
        ("resend", "Resend"),
        ("smtp", "SMTP"),
    ]

    EVENT_CHOICES = [
        ("budget.exceeded", "Budget Exceeded"),
        ("budget.warning", "Budget Warning"),
        ("error.occurred", "Error Occurred"),
        ("error.rate_spike", "Error Rate Spike"),
        ("guardrail.triggered", "Guardrail Triggered"),
        ("latency.spike", "Latency Spike"),
        ("cost.threshold", "Cost Threshold"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_email_alerts",
    )
    name = models.CharField(max_length=255)
    recipients = models.JSONField(default=list, blank=True)
    events = models.JSONField(default=list, blank=True)
    thresholds = models.JSONField(default=dict, blank=True)
    provider = models.CharField(
        max_length=20, choices=PROVIDER_CHOICES, default="sendgrid"
    )
    encrypted_config = models.BinaryField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    cooldown_minutes = models.IntegerField(default=5)
    # Which requests' events the alert emails about: api_keys, metadata and
    # status_classes (agentcc.services.notification_filters). Empty: all.
    filters = models.JSONField(default=dict, db_default={}, blank=True)
    # The last real send (agentcc.services.alert_dispatcher); Send test never sets it.
    last_triggered_at = models.DateTimeField(null=True, blank=True)
    # Dispatcher state, never shown: the events waiting for the next send
    # ({"pending": {event: {count, first_at, last_at, context}}}), the
    # budget.exceeded keys already recorded ({"budget_keys": {key: expires_at}}),
    # the wait after a failed send ({"retry": {failures, at}}) and the events of
    # the last email ({"last_sent": [event]}).
    dispatch_state = models.JSONField(default=dict, blank=True, db_default={})
    # Why the last event email was not sent (it could not be queued, or the
    # provider refused it), cleared when one is sent. Never holds credentials.
    last_error = models.TextField(null=True, blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "agentcc_email_alert"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"],
                condition=models.Q(deleted=False),
                name="unique_agentcc_email_alert_name_per_org",
            ),
        ]

    def __str__(self):
        return f"EmailAlert({self.name})"
