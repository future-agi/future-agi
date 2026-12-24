import uuid

from django.db import models

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from agentcc.models.api_key_ownership import (
    apply_api_key_insert_scope_defaults,
    enforce_api_key_ownership_immutable,
)
from tfc.utils.base_model import BaseModel


class AgentccAPIKey(BaseModel):
    ACTIVE = "active"
    REVOKED = "revoked"
    EXPIRED = "expired"

    STATUS_CHOICES = [
        (ACTIVE, "Active"),
        (REVOKED, "Revoked"),
        (EXPIRED, "Expired"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_api_keys",
        blank=False,
        null=False,
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="agentcc_api_keys",
        null=True,
        blank=True,
    )
    project = models.ForeignKey(
        "prism.AgentccProject",
        on_delete=models.SET_NULL,
        related_name="api_keys",
        null=True,
        blank=True,
    )
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name="agentcc_api_keys",
        null=True,
        blank=True,
    )
    gateway_key_id = models.CharField(max_length=255)
    key_prefix = models.CharField(max_length=20, blank=True, default="")
    key_hash = models.CharField(max_length=64, blank=True, default="")
    name = models.CharField(max_length=255)
    owner = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=ACTIVE,
    )
    allowed_models = models.JSONField(default=list, blank=True)
    allowed_providers = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    METADATA_ENFORCEMENT_CHOICES = [
        ("off", "Off"),
        ("log_only", "Log only"),
        ("reject", "Reject"),
    ]
    metadata_enforcement = models.CharField(
        max_length=10,
        choices=METADATA_ENFORCEMENT_CHOICES,
        default="off",
        db_default="off",
    )
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    # Secret rotation (TH-14033). A rotation keeps the key's ID and settings and
    # replaces only key_hash/key_prefix. The secret it replaced keeps working on
    # the gateway until previous_key_expires_at; at most one previous secret is
    # held. Only hashes are stored, never a raw secret.
    previous_key_hash = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )
    previous_key_prefix = models.CharField(
        max_length=20, blank=True, default="", db_default=""
    )
    previous_key_expires_at = models.DateTimeField(null=True, blank=True)
    secret_rotated_at = models.DateTimeField(null=True, blank=True)
    is_platform_key = models.BooleanField(default=False, db_default=False)
    encrypted_raw_key = models.BinaryField(null=True, blank=True)
    # The key's version as the gateway loads it. A database trigger owns it
    # (migration 0057): a change to any column the gateway loads, or to
    # whether it serves the key at all, raises it in the same statement,
    # above every version any row with this gateway_key_id has had, and
    # nothing lowers it. Writers never set it, except to raise it on purpose
    # with F("sync_version") + 1.
    sync_version = models.BigIntegerField(default=1, db_default=1)
    # The highest sync_version the gateway confirmed for this row. A row whose
    # sync_version is above it is still to be sent (see
    # key_notices.sweep_gateway_key_notices). The trigger never lets a change
    # mark itself confirmed; only a write of the confirmation alone raises it.
    gateway_notified_version = models.BigIntegerField(default=0, db_default=0)

    class Meta:
        db_table = "agentcc_api_key"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["gateway_key_id"],
                condition=models.Q(deleted=False),
                name="unique_agentcc_api_key_id",
            ),
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(
                    is_platform_key=True, status="active", deleted=False
                ),
                name="unique_agentcc_org_platform_key",
            ),
        ]
        indexes = [
            models.Index(fields=["organization"]),
            models.Index(fields=["gateway_key_id"]),
            models.Index(fields=["key_hash"]),
            models.Index(fields=["status"]),
            models.Index(
                fields=["id"],
                include=["expires_at", "key_hash"],
                condition=models.Q(status="active", deleted=False),
                name="agentcc_apikey_live_id_idx",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.key_prefix}...)"

    def save(self, *args, **kwargs):
        force_insert = kwargs.get("force_insert", False)
        force_update = kwargs.get("force_update", False)
        using = kwargs.get("using")
        update_fields = kwargs.get("update_fields")
        if len(args) >= 1:
            force_insert = args[0]
        if len(args) >= 2:
            force_update = args[1]
        if len(args) >= 3:
            using = args[2]
        if len(args) >= 4:
            update_fields = args[3]
        is_insert = bool(force_insert) or (
            self._state.adding and not bool(force_update)
        )
        if is_insert:
            apply_api_key_insert_scope_defaults(self)
        enforce_api_key_ownership_immutable(
            self,
            force_insert=bool(force_insert),
            force_update=bool(force_update),
            using=using,
            update_fields=update_fields,
        )
        return super().save(*args, **kwargs)

    def previous_secret_active(self, now=None):
        """Whether the secret a rotation replaced still authenticates."""
        from django.utils import timezone

        if not self.previous_key_hash or self.previous_key_expires_at is None:
            return False
        return self.previous_key_expires_at > (now or timezone.now())
