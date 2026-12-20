"""Public key registry for agent service deployments calling the console-run signer.

Rows are managed exclusively through ``manage.py agentcc_console_run_signer_keys``,
never via an HTTP route or default Django admin form. Each deployment may have at
most two active keys to support zero-downtime key rotation, and every add or revoke
is audit-logged. Each row stores only the raw 32-byte Ed25519 public key; no
private key material passes through the control plane. Revoking a key refuses its
next client assertion immediately without a redeploy.
"""

from django.db import models

KID_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
DEPLOYMENT_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
MAX_ACTIVE_PER_DEPLOYMENT = 2


class AgentccConsoleRunSignerKey(models.Model):
    kid = models.CharField(max_length=64, primary_key=True)
    deployment = models.CharField(max_length=64, db_index=True)
    public_key = models.BinaryField(max_length=32)
    created_by = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        db_table = "agentcc_console_run_signer_key"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kid__regex=KID_PATTERN),
                name="console_run_signer_key_kid",
            ),
            models.CheckConstraint(
                condition=models.Q(deployment__regex=DEPLOYMENT_PATTERN),
                name="console_run_signer_key_deployment",
            ),
        ]
