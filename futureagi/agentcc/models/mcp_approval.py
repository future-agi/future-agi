import hashlib

from django.conf import settings
from django.db import models

from accounts.models import Organization
from agentcc.models.mcp_credential import URL_MAX_LENGTH


class AgentccMCPApproval(models.Model):
    """The audit row of one gateway tool-call approval.

    Redis remains authorization authority. The background reconciler and
    decision bridge project creation, decisions, consumption and logical expiry.
    The full opaque ID is retained; its digest, not its length, bounds the index.
    """

    class Status(models.TextChoices):
        PENDING = "pending"
        APPROVED = "approved"
        DENIED = "denied"
        EXPIRED = "expired"
        USED = "used"

    approval_id = models.TextField()
    approval_digest = models.CharField(max_length=64, unique=True)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_mcp_approvals",
    )
    virtual_server_id = models.CharField(max_length=64)
    tool = models.CharField(max_length=255)
    args_hash = models.CharField(max_length=64)
    agent_run_id = models.CharField(max_length=128, blank=True, default="")
    # The requesting principal, whole, as the gateway's record names it: the
    # stored call an approve is checked against must be this principal's.
    # A row projected before the principal was recorded has an empty
    # principal_kind (every gateway principal has a kind) and is never
    # approved until a refresh records it.
    principal_kind = models.CharField(
        max_length=16, blank=True, default="", db_default=""
    )
    api_key_id = models.CharField(max_length=255, blank=True, default="")
    user_id = models.CharField(max_length=255, blank=True, default="", db_default="")
    # An OAuth principal's client_id, sized as AgentccToolCall.client_id.
    client_id = models.CharField(
        max_length=URL_MAX_LENGTH, blank=True, default="", db_default=""
    )
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    requested_at = models.DateTimeField()
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True, default="")

    class Meta:
        db_table = "agentcc_mcp_approval"
        ordering = ["-requested_at"]

    def save(self, *args, **kwargs):
        self.approval_digest = hashlib.sha256(self.approval_id.encode()).hexdigest()
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {"approval_digest"}
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.approval_id} {self.tool} ({self.status})"
