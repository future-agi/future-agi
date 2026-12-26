"""The keep times for gateway records that somebody saved since records are deleted by them.

Up to release 1.68.2 the days could be entered and nothing was deleted. A value from
then has no row here, so the nightly job leaves it alone until somebody saves it again.
The row stands apart from the config versions on purpose: whatever copies, restores or
seeds a version cannot start a deletion.
"""

from django.conf import settings
from django.db import models

from accounts.models import Organization


class AgentccSavedLogRetention(models.Model):
    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="agentcc_saved_log_retention",
    )
    request_log_days = models.PositiveIntegerField(null=True, blank=True)
    attempt_days = models.PositiveIntegerField(null=True, blank=True)
    saved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    saved_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agentcc_saved_log_retention"
