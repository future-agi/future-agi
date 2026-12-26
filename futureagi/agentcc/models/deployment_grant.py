"""A per-deployment gateway grant, minted only from EE's deployment start (FA-1).

Omega EE holds one agent key per workspace (``AgentccEEAgentKey``). When EE
starts a deployment it exchanges that parent key for a grant: a gateway key of
its own, scoped to the model endpoints (``scopes=models``), capped in spend,
short lived (7 days at most) and bound to the deployment that asked for it.
Revoking the grant, or revoking or rotating the parent, ends it.

The row is the authority for what the answer says: the mint answers from the
stored row, never from the request. It also holds the idempotency record of
the mint: a SHA-256 of the Idempotency-Key and one of the full input identity,
never the key itself.
"""

import re
import uuid

from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from agentcc.models.api_key import AgentccAPIKey

DEPLOYMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:/-]{1,200}$")

# The reserved ``scopes`` metadata a grant's gateway key carries.
GRANT_SCOPES = "models"


class AgentccDeploymentGrant(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # The grant's own gateway key.
    api_key = models.OneToOneField(
        AgentccAPIKey, on_delete=models.CASCADE, related_name="deployment_grant"
    )
    parent_key = models.ForeignKey(
        AgentccAPIKey, on_delete=models.CASCADE, related_name="deployment_grants"
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="+")
    deployment_id = models.CharField(
        max_length=200,
        validators=[
            RegexValidator(
                DEPLOYMENT_ID_PATTERN, "Use letters, digits and . _ : / - only."
            )
        ],
    )
    revision = models.PositiveIntegerField(null=True, blank=True)
    spend_cap_micros = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    # Why it was revoked (FA-5): one of EE's five closed reasons, or an
    # internal one EE never sends (a cascade). Null while live.
    revoked_reason = models.CharField(max_length=40, null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    # The idempotency record: SHA-256 of the Idempotency-Key, and of the
    # mint's full input identity (parent, deployment, revision, requested cap
    # and requested lifetime).
    idempotency_key_sha256 = models.CharField(max_length=64)
    request_sha256 = models.CharField(max_length=64)

    class Meta:
        db_table = "agentcc_deployment_grant"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key_sha256"],
                name="agentcc_one_grant_per_idempotency_key",
            ),
            models.CheckConstraint(
                condition=models.Q(spend_cap_micros__gt=0),
                name="agentcc_deployment_grant_cap_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(deployment_id__regex=r"^[A-Za-z0-9._:/-]{1,200}$"),
                name="agentcc_deployment_grant_deployment_form",
            ),
            models.CheckConstraint(
                condition=models.Q(revision__isnull=True) | models.Q(revision__gt=0),
                name="agentcc_deployment_grant_revision_positive",
            ),
        ]
        indexes = [
            models.Index(
                fields=["parent_key", "created_at"], name="agentcc_grant_parent"
            ),
        ]

    def __str__(self):
        return f"Deployment grant {self.id} for {self.deployment_id}"
