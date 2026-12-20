"""Persistent dataset access and workspace sharing-policy state."""

from django.db import models


class DatasetAccessRecord(models.Model):
    dataset = models.OneToOneField(
        "model_hub.Dataset",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="access_record",
    )
    workspace_level = models.CharField(max_length=20, default="edit_run")
    grants = models.JSONField(default=list)
    requests = models.JSONField(default=list)


class WorkspaceSharingPolicy(models.Model):
    workspace = models.OneToOneField(
        "accounts.Workspace",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="sharing_policy",
    )
    public_links = models.BooleanField(default=False)
    max_days = models.PositiveSmallIntegerField(default=30)
    updated_by = models.JSONField(null=True, default=None)
    updated_at = models.DateTimeField(null=True, default=None)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(max_days__gte=1, max_days__lte=30),
                name="workspace_sharing_max_days_range",
            ),
        ]


class DatasetPublicLink(models.Model):
    # SharedLink owns token/lifetime/tenancy; this row owns only dataset semantics.
    link_id = models.UUIDField(primary_key=True)
    dataset = models.ForeignKey("model_hub.Dataset", on_delete=models.CASCADE)
    payload = models.JSONField(default=dict)
