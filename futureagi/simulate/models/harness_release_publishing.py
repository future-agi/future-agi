"""Pinned installs of organization-published environment releases.

An install pins one exact release (version N of an environment name) into a workspace.
Each version is a separate install, so version N and N+1 can be installed side by side.
"""

from __future__ import annotations

import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.db.models.signals import pre_save
from django.dispatch import receiver

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from simulate.models.harness_release import (
    PUBLISHED_VISIBILITIES,
    HarnessEnvironmentRelease,
)
from tfc.utils.base_model import BaseModel


class HarnessEnvironmentInstall(BaseModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="harness_environment_installs",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        related_name="harness_environment_installs",
    )
    release = models.ForeignKey(
        HarnessEnvironmentRelease,
        on_delete=models.PROTECT,
        related_name="installs",
    )
    name = models.CharField(max_length=255)
    version_number = models.PositiveIntegerField()
    installed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="harness_environment_installs",
    )

    class Meta:
        db_table = "simulate_harness_environment_install"
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "release"],
                condition=Q(deleted=False),
                name="harness_env_install_workspace_release",
            ),
        ]
        indexes = [models.Index(fields=["workspace", "name"])]

    def __str__(self) -> str:
        return f"{self.name} v{self.version_number}"


# A published release is immutable: once shared, none of its content or its visibility may
# change through any save path.
_FROZEN_FIELDS = (
    "organization_id",
    "workspace_id",
    "digest",
    "name",
    "parent_id",
    "object_key",
    "manifest",
    "tools",
    "policy",
    "visibility",
    "published_at",
    "published_by_id",
    "deleted",
)


@receiver(pre_save, sender=HarnessEnvironmentRelease)
def _refuse_published_release_change(sender, instance, raw=False, **kwargs):
    if raw or instance._state.adding:
        return
    stored = (
        HarnessEnvironmentRelease._base_manager.filter(pk=instance.pk)
        .values(*_FROZEN_FIELDS)
        .first()
    )
    if stored is None:
        return
    if stored["organization_id"] is None and (
        instance.visibility in PUBLISHED_VISIBILITIES
        or instance.published_at is not None
    ):
        raise ValidationError("A system release cannot be published.")
    if stored["visibility"] not in PUBLISHED_VISIBILITIES:
        return
    changed = [
        field for field in _FROZEN_FIELDS if getattr(instance, field) != stored[field]
    ]
    if changed:
        raise ValidationError("A published release cannot be changed.")
