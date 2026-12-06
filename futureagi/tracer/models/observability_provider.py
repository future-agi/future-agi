import uuid

from django.db import models
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel
from tracer.models.project import Project


class ProviderChoices(models.TextChoices):
    VAPI = "vapi", "Vapi"
    ELEVEN_LABS = "eleven_labs", "Eleven Labs"
    RETELL = "retell", "Retell"
    LIVEKIT = "livekit", "LiveKit"
    OTHERS = "others", "Others"
    BLAND = "bland", "Bland.ai"
    TWILIO = "twilio", "Twilio"


class ObservabilityProvider(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="observability_providers",
    )
    provider = models.CharField(
        max_length=255,
        choices=ProviderChoices.choices,
    )
    enabled = models.BooleanField(default=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="observability_providers",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="observability_providers",
    )
    last_fetched_at = models.DateTimeField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True, null=True)
    poll_state = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "tracer_observability_provider"
        indexes = [
            models.Index(
                fields=[
                    "project",
                    "last_fetched_at",
                    "enabled",
                    "organization",
                    "workspace",
                ]
            ),
        ]

    def mark_poll_start(self):
        """Record a Retell activation or reset without replacing its checkpoint."""
        if self.provider == ProviderChoices.RETELL:
            state = self.poll_state if isinstance(self.poll_state, dict) else {}
            self.poll_state = {**state, "retell_started_at": timezone.now().isoformat()}

    def set_enabled(self, enabled):
        """Apply the switch to a locked row and return the fields to persist."""
        fields = ["enabled", "updated_at"]
        if enabled and not self.enabled and self.provider == ProviderChoices.RETELL:
            self.mark_poll_start()
            fields.append("poll_state")
        self.enabled = enabled
        return fields

    def __str__(self):
        return f"{self.provider} for {self.project.name}"
