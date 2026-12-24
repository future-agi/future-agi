"""A pending SSO step-up: one row per OAuth ``state`` nonce, consumed once.

Single use has to hold across replicas, so the nonce lives in the database (a
primary key removed in one transaction), not in a per-replica or evictable
cache. Rows live for ``SSO_STATE_TTL_SECONDS`` and expired ones are purged
whenever a new step-up starts.
"""

from django.conf import settings
from django.db import models


class SsoStepUpState(models.Model):
    nonce = models.CharField(max_length=64, primary_key=True)
    # The browser session (ACCESS token id) that started the step-up, and the
    # only one the callback may stamp.
    sid = models.UUIDField()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    provider = models.CharField(max_length=32)
    reason = models.CharField(max_length=64, null=True, blank=True)
    started_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    # SHA-256 (hex) of the random binding the starting browser holds in an
    # HttpOnly cookie scoped to the callback path. Only the hash is stored.
    binding_hash = models.CharField(max_length=64)

    class Meta:
        db_table = "accounts_sso_step_up_state"
