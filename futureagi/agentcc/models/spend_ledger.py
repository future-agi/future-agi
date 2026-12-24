import uuid

from django.db import models

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class AgentccSpendLedger(BaseModel):
    """Durable daily gateway spend totals preserved across request-log retention.

    When request-log retention deletes expired ``AgentccRequestLog`` rows, their
    billable spend is rolled up into these UTC daily buckets inside the same
    database transaction. ``SpendSummaryView`` sums live request logs, unstored
    metric buckets, and these durable daily buckets so restarts and mid-period
    budget reseeds keep exact spend totals after logs age out.

    Rows hold aggregated spend counters and attribution keys only: no prompts,
    responses, headers, or request payloads.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_spend_ledger_entries",
    )
    spend_date = models.DateField()
    api_key_id = models.CharField(max_length=255, blank=True, default="", db_default="")
    key_name = models.CharField(max_length=255, blank=True, default="", db_default="")
    user_id = models.CharField(max_length=255, blank=True, default="", db_default="")
    model = models.CharField(max_length=255, blank=True, default="", db_default="")
    request_count = models.BigIntegerField(default=0, db_default=0)
    cost = models.DecimalField(max_digits=18, decimal_places=6, default=0, db_default=0)

    class Meta:
        db_table = "agentcc_spend_ledger"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "spend_date",
                    "api_key_id",
                    "key_name",
                    "user_id",
                    "model",
                ],
                name="agentcc_spend_ledger_bucket_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "spend_date"],
                name="agentcc_spend_ledger_org_date",
            ),
        ]

    def __str__(self):
        return f"{self.organization_id} {self.spend_date} {self.model}: {self.cost}"
