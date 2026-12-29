"""The tag budgets that hold every request with their tag, by an organization's choice.

A tag budget from before tags were counted in every form waits until somebody saves it
again. That somebody did is written here and not into the budget: an app or a gateway of
the release before refuses a budget with a field it does not know, and with it all
settings of the organization. The row stands apart from the config versions on purpose,
as AgentccSavedLogRetention does: whatever copies, restores or seeds a version neither
starts a budget nor stops one.
"""

from django.db import models

from accounts.models import Organization


class AgentccHeldRequestTags(models.Model):
    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="agentcc_held_request_tags",
    )
    # The keys of budgets.tags, such as "season:winter": first those that were removed
    # since, which an older version of the settings can bring back.
    tags = models.JSONField(default=list, blank=True)
    saved_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "agentcc_held_request_tags"
