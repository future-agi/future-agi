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
    # None for a ready environment trained on straight from the catalogue: no lock of the
    # organization's own, the releases below and their own stable split instead.
    locked_version = models.ForeignKey(
        "simulate.HarnessLockedVersion",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="+",
    )
    # The sealed releases it serves; set for every session opened since this field existed.
    environment_release = models.ForeignKey(
        "simulate.HarnessEnvironmentRelease",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    suite_release = models.ForeignKey(
        "simulate.HarnessSuiteRelease",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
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
    # The sweep's last failed delete, so one that keeps failing goes to the back of the queue.
    sandbox_delete_tried_at = models.DateTimeField(null=True, blank=True)

    # --- the episode's record, kept after the sandbox is gone -------------------------------
    # The train task the episode played (its scenario key), once the episode started.
    task = models.CharField(max_length=255, blank=True, default="")
    split = models.CharField(max_length=16, blank=True, default="train")
    # The sealed releases it ran: {"environment": {"name", "digest"}, "suite": {...}}.
    release = models.JSONField(null=True, blank=True)
    # Set when the episode finished and was graded or failed to grade.
    finished_at = models.DateTimeField(null=True, blank=True)
    reward = models.FloatField(null=True, blank=True)
    # The futureagi_grading block the trainer received: graded, status, reward_definition,
    # how it ended, sub-goal observations. Never a hidden check or a test answer.
    grading = models.JSONField(null=True, blank=True)
    # Each move as the trainer saw it: tool, arguments, ok, error and reason, output (cut short).
    moves = models.JSONField(default=list, blank=True)
    moves_truncated = models.BooleanField(default=False, db_default=False)
    # The release's speech tool name ("say", or "say_" if the environment already has "say").
    speech_tool = models.CharField(max_length=64, blank=True, default="", db_default="")
    # The customer's opening message from /prompt, kept once per session.
    first_message = models.TextField(blank=True, default="", db_default="")
    # Object storage key for the episode's sandbox log (JSONL), and whether it hit the 256 KB cap.
    log_key = models.CharField(max_length=512, blank=True, default="", db_default="")
    log_truncated = models.BooleanField(default=False, db_default=False)
    log_error_count = models.PositiveIntegerField(default=0, db_default=0)
    # Why a session that never finished stopped: closed, expired, key_revoked, unlocked,
    # sandbox_lost, boot_failed.
    cancel_reason = models.CharField(max_length=32, blank=True, default="")
    # Set only on a session a blind test evaluation opened for one of its trials. Such a
    # session plays a test task, so every trainer-facing reader leaves it out. CASCADE, never
    # SET_NULL: a null here would turn it into a session those readers show.
    test_evaluation = models.ForeignKey(
        "simulate.RlEvaluation",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="test_sessions",
    )

    # The session's own AgentCC key in the platform's organization: the gateway logs its
    # simulator, harness and judge calls under this id, and the episode is settled from what
    # was logged on that key under its minting organization. Kept after revoke for settle.
    # "" when the session plays on the shared platform key.
    metering_gateway_key_id = models.CharField(
        max_length=255, blank=True, default="", db_default=""
    )
    metering_gateway_organization_id = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    # When the finished episode's metered charge was settled, so a settle that runs twice
    # charges once.
    metering_settled_at = models.DateTimeField(null=True, blank=True)
    # Optional trainer labels from create_session headers.
    training_run = models.ForeignKey(
        "simulate.RlTrainingRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sessions",
    )
    round = models.IntegerField(null=True, blank=True)
    checkpoint = models.CharField(max_length=128, blank=True, default="", db_default="")
    # The optional weighted reward the trainer asked for when it opened the session: its definition id, "" for none.
    weighted_reward = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )

    @property
    def outcome(self) -> str:
        """Complete, step limit, grading error, cancelled, running or not started."""
        if self.finished_at is not None:
            grading = self.grading or {}
            if not grading.get("graded"):
                return "grading_error"
            return "step_limit" if grading.get("ended") == "step_limit" else "complete"
        if self.state in (self.State.OPEN, self.State.STARTING, self.State.READY):
            return "running" if self.task else "not_started"
        return "cancelled" if self.task else "not_started"

    class Meta:
        db_table = "simulate_harness_rl_session"
        indexes = [
            models.Index(fields=["state", "expires_at"], name="idx_hrlsession_expiry"),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        from agentcc.services.credential_manager import mark_loaded_ciphertexts

        instance = super().from_db(db, field_names, values)
        mark_loaded_ciphertexts(instance, field_names, ("sandbox_token",))
        return instance

    def save(self, *args, **kwargs):
        from agentcc.services.credential_manager import save_with_encrypted_fields

        save_with_encrypted_fields(self, ("sandbox_token",), super().save, args, kwargs)

    def bearer(self) -> str:
        from agentcc.services.credential_manager import decrypt_token

        return decrypt_token(self.sandbox_token)
