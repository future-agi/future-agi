"""Durable per-workspace notification state for plan-blocked continuous evals."""

import uuid

from django.db import models

from accounts.models.workspace import Workspace


class EvalBlockCause(models.TextChoices):
    RATE_LIMIT = "rate_limit", "Rate limit"
    INSUFFICIENT_CREDITS = "insufficient_credits", "Insufficient credits"


class WorkspaceEvalBlockNotification(models.Model):
    """Durable dedupe state for continuous-eval plan-block emails.

    Tracks the last confirmed notification timestamp per (workspace, cause)
    so repeated 15-minute sweeps do not spam admins, separate causes notify
    independently, and a 7-day reminder fires only when new blocked evals
    occurred after ``last_notified_at``.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="eval_block_notifications",
    )
    cause = models.CharField(max_length=32, choices=EvalBlockCause.choices)
    last_notified_at = models.DateTimeField(null=True, blank=True)
    # Preserves the earliest blocked eval timestamp when a first delivery fails
    # (recipient lookup or send error) so the next 15-minute tick retries those
    # evals instead of aging them out of the first-run lookback window.
    pending_since = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "cause"],
                name="uniq_workspace_eval_block_notification_cause",
            ),
        ]

    def __str__(self) -> str:
        return f"EvalBlockNotification({self.workspace_id}, {self.cause})"
