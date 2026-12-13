"""Durable encrypted Postgres backing for Connected Accounts & OAuth app configs.

Persists Fernet-encrypted account-pool credentials, OAuth client app configs,
and workspace routing policies so Django can re-hydrate the gateway after
restarts and enforce defense-in-depth authorization checks.
"""

import uuid

from django.db import models

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class AgentccAccountPoolOAuthConfig(BaseModel):
    """Durable, Fernet-encrypted OAuth client app config for Connected Accounts."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_account_pool_oauth_configs",
    )
    provider = models.CharField(max_length=100)
    client_id = models.CharField(max_length=255)
    encrypted_client_secret = models.BinaryField(blank=True, default=b"")
    redirect_uri = models.CharField(max_length=500, blank=True, default="")
    auth_url = models.CharField(max_length=500, blank=True, default="")
    token_url = models.CharField(max_length=500, blank=True, default="")
    scopes = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "agentcc_account_pool_oauth_config"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "provider"],
                condition=models.Q(deleted=False),
                name="unique_account_pool_oauth_config_per_org",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "provider"],
                name="agentcc_acc_organiz_9a4d51_idx",
            ),
        ]

    def __str__(self):
        return f"OAuthConfig({self.provider}, org={self.organization_id})"


class AgentccAccountPoolRecord(BaseModel):
    """Durable, Fernet-encrypted Connected Account record for gateway rehydration."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_account_pool_records",
    )
    gateway_account_id = models.CharField(max_length=128, db_index=True)
    owner_user_id = models.CharField(max_length=128, blank=True, default="")
    provider = models.CharField(max_length=100)
    label = models.CharField(max_length=255, blank=True, default="")
    auth_type = models.CharField(max_length=32, default="oauth")
    scope = models.CharField(max_length=32, default="personal")
    encrypted_credentials = models.BinaryField(blank=True, default=b"")
    base_url = models.CharField(max_length=500, blank=True, default="")
    models_list = models.JSONField(default=list, blank=True)
    user_models = models.JSONField(default=list, db_default=[], blank=True)
    discovered_models = models.JSONField(default=list, db_default=[], blank=True)
    models_verified = models.BooleanField(default=False, db_default=False)
    priority = models.IntegerField(default=0)
    weight = models.IntegerField(default=1)
    daily_token_cap = models.BigIntegerField(default=0)
    monthly_usd_cap = models.FloatField(default=0.0)
    strategy = models.CharField(max_length=64, blank=True, default="")
    paused = models.BooleanField(default=False)
    oauth_provider = models.CharField(max_length=100, blank=True, default="")
    oauth_scopes = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "agentcc_account_pool_record"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "gateway_account_id"],
                condition=models.Q(deleted=False),
                name="unique_account_pool_record_per_org",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "gateway_account_id"],
                name="agentcc_acc_organiz_31d2fa_idx",
            ),
        ]

    def __str__(self):
        return f"AccountPoolRecord({self.gateway_account_id}, {self.provider})"


class AgentccAccountPoolPolicy(BaseModel):
    """Durable Connected Account workspace routing policy for gateway rehydration."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_account_pool_policy",
    )
    policy_config = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "agentcc_account_pool_policy"

    def __str__(self):
        return f"AccountPoolPolicy(org={self.organization_id})"
