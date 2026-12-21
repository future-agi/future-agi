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


# The providers a voice call root can name, in the order the ClickHouse
# voice-provider rule lists them. ``ObservabilityService.resolve_voice_provider``
# and ``voice_provider_expression`` both read this tuple.
VOICE_CALL_PROVIDERS = (
    ProviderChoices.VAPI,
    ProviderChoices.RETELL,
    ProviderChoices.ELEVEN_LABS,
    ProviderChoices.BLAND,
    ProviderChoices.TWILIO,
)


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

    def clear_sync_backoff(self) -> bool:
        """Clear backoff state in ``poll_state['sync_health']`` if present."""
        if not isinstance(self.poll_state, dict) or not isinstance(
            self.poll_state.get("sync_health"), dict
        ):
            return False
        health = dict(self.poll_state["sync_health"])
        if (
            health.get("next_retry_at") is None
            and health.get("consecutive_failures") == 0
        ):
            return False
        health["next_retry_at"] = None
        health["consecutive_failures"] = 0
        self.poll_state = {**self.poll_state, "sync_health": health}
        return True

    def set_enabled(self, enabled):
        """Apply the switch to a locked row and return the fields to persist."""
        fields = ["enabled", "updated_at"]
        if enabled and not self.enabled and self.provider == ProviderChoices.RETELL:
            self.mark_poll_start()
            fields.append("poll_state")
        if enabled and not self.enabled and self.clear_sync_backoff():
            if "poll_state" not in fields:
                fields.append("poll_state")
        self.enabled = enabled
        return fields

    def __str__(self):
        return f"{self.provider} for {self.project.name}"
