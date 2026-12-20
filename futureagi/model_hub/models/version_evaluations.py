"""Evaluations of an external agent version on an immutable dataset version.

One ``VersionEvaluation`` drives one ``ExperimentRun`` over every item of the
pinned dataset version and yields exactly one server-computed verdict per case.
Its run credential lives only encrypted on the row and is nulled at terminal.
"""

import uuid

from django.db import models


class VersionEvaluation(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    TERMINAL = frozenset({"completed", "failed", "cancelled"})

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="version_evaluations",
    )
    workspace = models.ForeignKey(
        "accounts.Workspace",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="version_evaluations",
    )
    evaluation_id = models.CharField(max_length=128)
    # The request echo: ids, digests and the evaluator list only.
    target = models.JSONField(default=dict)
    dataset_ref = models.JSONField(default=dict)
    evaluators = models.JSONField(default=list)
    # Per pinned evaluator: templateId, version, versionId, contentHash and the
    # pass rule fields verdicts are computed from. Never returned by a route.
    pinned_evaluators = models.JSONField(default=list)
    request_digest = models.CharField(max_length=64)
    dataset_version = models.ForeignKey(
        "model_hub.DatasetVersion",
        on_delete=models.PROTECT,
        related_name="version_evaluations",
    )
    dataset_content_hash = models.CharField(max_length=64)
    evaluator_digest = models.CharField(max_length=64)
    endpoint_url = models.CharField(max_length=2048)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.QUEUED, db_index=True
    )
    failure_code = models.CharField(max_length=32, blank=True, default="")
    # Fernet ciphertext; nulled the moment the evaluation is terminal or cancelled.
    encrypted_credential = models.BinaryField(null=True, blank=True)
    credential_expires_at = models.DateTimeField()
    run = models.ForeignKey(
        "model_hub.ExperimentRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="version_evaluations",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "model_hub_version_evaluation"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "evaluation_id"],
                name="unique_version_evaluation_per_org",
            ),
        ]

    @property
    def is_terminal(self):
        return self.status in self.TERMINAL


class AgentEndpointOrigin(models.Model):
    """The organization's one registered agent-invoke base origin."""

    organization = models.OneToOneField(
        "accounts.Organization",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="agent_endpoint_origin",
    )
    origin = models.CharField(max_length=300)
    updated_by = models.ForeignKey(
        "accounts.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "model_hub_agent_endpoint_origin"
