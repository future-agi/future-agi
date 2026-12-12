"""The pending SSO step-up: one row per OAuth `state` nonce, consumed once.

Single use has to hold across replicas, so it lives in the database (a unique nonce and one
DELETE), not in a per-replica or evictable cache. Rows are short lived (`expires_at`) and are
purged when a new step-up starts.
"""

from django.conf import settings
from django.db import models


class SsoStepUpState(models.Model):
    nonce = models.CharField(max_length=64, primary_key=True)
    # The session (ACCESS token id) that started the step-up.
    sid = models.UUIDField()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    started_at = models.DateTimeField()
    provider = models.CharField(max_length=32)
    reason = models.CharField(max_length=64, null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    # SHA-256 (hex) of the random binding the initiating browser holds in a cookie scoped to the
    # callback path. Only the hash is stored; "" (a row from before the binding) is never redeemed.
    binding_hash = models.CharField(max_length=64, default="", blank=True)

    class Meta:
        db_table = "accounts_sso_step_up_state"
