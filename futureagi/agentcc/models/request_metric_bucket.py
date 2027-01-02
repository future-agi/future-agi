import uuid

from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


class AgentccRequestMetricBucket(BaseModel):
    """Per-minute request totals for requests whose log is not stored.

    When an organization turns Gateway log storage off, the gateway's requests
    leave no request-log row, but the analytics overview and usage charts must
    still count them. Each row sums one minute of such requests for one key,
    model and provider. It holds counters only: no request id, user, session,
    metadata, headers or bodies.

    The workspace column stays empty, as it does on ingested request-log rows,
    so the analytics views scope both tables the same way.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="agentcc_request_metric_buckets",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="agentcc_request_metric_buckets",
        null=True,
        blank=True,
    )
    bucket_start = models.DateTimeField()
    api_key_id = models.CharField(max_length=255, blank=True, default="", db_default="")
    model = models.CharField(max_length=255, blank=True, default="", db_default="")
    provider = models.CharField(max_length=255, blank=True, default="", db_default="")
    request_count = models.BigIntegerField(default=0, db_default=0)
    unpriced_request_count = models.BigIntegerField(default=0, db_default=0)
    error_count = models.BigIntegerField(default=0, db_default=0)
    cache_hit_count = models.BigIntegerField(default=0, db_default=0)
    input_tokens = models.BigIntegerField(default=0, db_default=0)
    output_tokens = models.BigIntegerField(default=0, db_default=0)
    total_tokens = models.BigIntegerField(default=0, db_default=0)
    cost = models.DecimalField(max_digits=18, decimal_places=6, default=0, db_default=0)
    latency_ms_sum = models.BigIntegerField(default=0, db_default=0)

    class Meta:
        db_table = "agentcc_request_metric_bucket"
        constraints = [
            models.UniqueConstraint(
                fields=[
                    "organization",
                    "bucket_start",
                    "api_key_id",
                    "model",
                    "provider",
                ],
                name="agentcc_metric_bucket_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "bucket_start"],
                name="agentcc_metric_bucket_org_ts",
            ),
        ]

    def __str__(self):
        return f"{self.organization_id} {self.bucket_start} {self.model}: {self.request_count}"
