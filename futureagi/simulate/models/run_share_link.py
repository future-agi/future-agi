from __future__ import annotations

import secrets
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel


def generate_run_share_token() -> str:
    return secrets.token_urlsafe(32)


class SimulationRunShareLink(BaseModel):
    """Read-only share token resolving a finished simulation TestExecution."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # No DB FK constraint so creating this table takes no SHARE ROW EXCLUSIVE lock on simulate_test_execution.
    test_execution = models.ForeignKey(
        "simulate.TestExecution",
        on_delete=models.CASCADE,
        db_constraint=False,
        related_name="share_links",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="simulation_run_share_links",
    )
    workspace = models.ForeignKey(
        Workspace,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="simulation_run_share_links",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_run_share_token,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_simulation_run_share_links",
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_run_share_link"
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["test_execution"],
                condition=models.Q(is_active=True, deleted=False),
                name="uniq_sim_run_share_active_exec",
            ),
        ]
        indexes = [
            models.Index(
                fields=["test_execution", "is_active"],
                name="idx_sim_run_share_exec_active",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"SimulationRunShareLink({self.test_execution_id}, active={self.is_active})"
        )

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and timezone.now() >= self.expires_at

    @property
    def is_accessible(self) -> bool:
        return self.is_active and not self.deleted and not self.is_expired
