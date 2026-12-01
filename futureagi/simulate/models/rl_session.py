"""An outside trainer's session on a locked environment, served from a sandbox of its own.

Not CDC-mirrored. One row per Open Reward Standard session: the trainer's organization,
the lock it plays, the API key that opened it and the sandbox serving it.
"""

from __future__ import annotations

import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class RlSession(BaseModel):
    class State(models.TextChoices):
        # Opened, no sandbox yet: listing tasks needs none, and an episode starts one.
        OPEN = "open", "Open"
        STARTING = "starting", "Starting"
        READY = "ready", "Ready"
        # Terminal. Each keeps its outcome whatever the sandbox's deletion does.
        CLOSED = "closed", "Closed"
        EXPIRED = "expired", "Expired"
        FAILED = "failed", "Failed"

    # The public session id a trainer sends as X-Session-ID.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Its environment and suite versions never change, so the session serves exactly them.
    locked_version = models.ForeignKey(
        "simulate.HarnessLockedVersion", on_delete=models.CASCADE, related_name="+"
    )
    api_key = models.ForeignKey(
        OrgApiKey, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    state = models.CharField(max_length=16, choices=State.choices, default=State.OPEN)
    provider_ref = models.CharField(max_length=255, blank=True, default="")
    # The bearer the sandbox's server checks, encrypted at rest like other sandbox secrets.
    sandbox_token = models.TextField()
    # The sandbox's own id for this session, sent upstream in place of ours.
    sandbox_session_id = models.CharField(max_length=64, blank=True, default="")
    # A public code and message only: never a provider's or the sandbox's text.
    failure = models.JSONField(null=True, blank=True)
    last_seen_at = models.DateTimeField()
    # When the first episode claimed the boot: a session still starting past the boot's own
    # limit has lost its boot, and the sweep fails it.
    boot_started_at = models.DateTimeField(null=True, blank=True)
    # Idle deadline: every call moves it forward, up to the session's hard cap.
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    # Cleanup is its own fact, so a failed delete never rewrites the outcome above.
    sandbox_deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "simulate_harness_rl_session"
        indexes = [
            models.Index(fields=["state", "expires_at"], name="idx_hrlsession_expiry"),
        ]

    def save(self, *args, **kwargs):
        from agentcc.services.credential_manager import encrypt_token

        if self.sandbox_token and not self.sandbox_token.startswith("enc::"):
            self.sandbox_token = encrypt_token(self.sandbox_token)
        super().save(*args, **kwargs)

    def bearer(self) -> str:
        from agentcc.services.credential_manager import decrypt_token

        return decrypt_token(self.sandbox_token)
