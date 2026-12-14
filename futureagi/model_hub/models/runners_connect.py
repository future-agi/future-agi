"""Durable workspace machine registrations and cooperative local run bindings.

Registration/heartbeats are trusted worker integration points, not user-editable
run metadata. These models do not claim to terminate a remote process.
"""

import uuid

from django.core.exceptions import ValidationError
from django.db import models


class ConnectedMachine(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE)
    workspace = models.ForeignKey("accounts.Workspace", on_delete=models.CASCADE)
    owner = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=255)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)
    allow_teammates = models.BooleanField(default=False)

    class Meta:
        ordering = ("name", "id")
        indexes = [
            models.Index(
                fields=("organization", "workspace", "active"),
                name="runner_machine_scope_idx",
            )
        ]

    def clean(self):
        super().clean()
        if self.workspace_id and self.workspace.organization_id != self.organization_id:
            raise ValidationError("Machine workspace must belong to its organization.")


class LocalRun(models.Model):
    run = models.OneToOneField(
        "model_hub.ExperimentRun", primary_key=True, on_delete=models.CASCADE
    )
    machine = models.ForeignKey(ConnectedMachine, on_delete=models.PROTECT)
    stopped = models.BooleanField(default=False)
    slots = models.PositiveSmallIntegerField(default=1)
    sha = models.CharField(max_length=64, blank=True, default="")

    def clean(self):
        super().clean()
        if not 1 <= self.slots <= 100:
            raise ValidationError("Slots must be between 1 and 100.")
        if self.run_id and self.machine_id:
            dataset = self.run.dataset_version.dataset
            if (dataset.organization_id, dataset.workspace_id) != (
                self.machine.organization_id,
                self.machine.workspace_id,
            ):
                raise ValidationError(
                    "Run and machine must belong to the same workspace."
                )
            if self.run.task_kind != "external":
                raise ValidationError(
                    "Only external runs can bind a connected machine."
                )
