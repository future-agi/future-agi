"""Workspace-level simulation run credit policy."""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel

# Upper bound matching Postgres 32-bit PositiveIntegerField.
MAX_RUN_CREDITS = 2_147_483_647


class SimulationRunPolicy(BaseModel):
    """Per-workspace ceiling on credits a single simulation run may spend at list rates.

    Absence of a row, or a null ``max_run_credits``, means no workspace ceiling is set.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="simulation_run_policies",
    )
    workspace = models.OneToOneField(
        Workspace,
        on_delete=models.CASCADE,
        related_name="simulation_run_policy",
    )
    max_run_credits = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
    )
    credit_unit_migrated = models.BooleanField(
        default=True,
        db_default=False,
        help_text="True once max_run_credits is stored in $1.00 dollar-credit units (OME-1975).",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_run_policy"
