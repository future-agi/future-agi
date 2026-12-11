from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from accounts.models import Organization
from accounts.models.workspace import Workspace
from tfc.utils.base_model import BaseModel

MAX_NAMED_SUITES_PER_ENVIRONMENT = 100
MAX_SUITE_NAME_LENGTH = 120
MAX_SUITE_DESCRIPTION_LENGTH = 500
MAX_SCENARIOS_PER_SUITE = 500
MAX_SCENARIO_KEY_LENGTH = 255


class HarnessNamedSuite(BaseModel):
    """A saved, versioned set of scenarios in an environment, pinned at each member's revision."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="+"
    )
    workspace = models.ForeignKey(
        Workspace, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    environment = models.ForeignKey(
        "simulate.HostedHarnessJob",
        on_delete=models.CASCADE,
        related_name="named_suites",
        db_index=False,
    )
    name = models.CharField(max_length=MAX_SUITE_NAME_LENGTH)
    description = models.CharField(
        max_length=MAX_SUITE_DESCRIPTION_LENGTH, blank=True, default="", db_default=""
    )
    version = models.PositiveIntegerField(default=1, db_default=1)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "simulate_harness_named_suite"
        constraints = [
            models.UniqueConstraint(
                fields=["environment", "name"],
                condition=Q(deleted=False),
                name="uniq_harness_named_suite_name",
            ),
        ]
        indexes = [
            models.Index(
                fields=["environment", "-updated_at"],
                name="idx_hnamed_suite_env_updated",
            ),
        ]


class HarnessNamedSuiteMember(BaseModel):
    """One scenario belonging to a named suite, pinned to a specific revision and digest."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    named_suite = models.ForeignKey(
        HarnessNamedSuite, on_delete=models.CASCADE, related_name="members"
    )
    scenario_key = models.CharField(max_length=MAX_SCENARIO_KEY_LENGTH)
    pinned_suite_version = models.ForeignKey(
        "simulate.HarnessSuiteVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    pinned_revision = models.PositiveIntegerField(null=True, blank=True)
    pinned_digest = models.CharField(
        max_length=71, blank=True, default="", db_default=""
    )

    class Meta:
        db_table = "simulate_harness_named_suite_member"
        constraints = [
            models.UniqueConstraint(
                fields=["named_suite", "scenario_key"],
                condition=Q(deleted=False),
                name="uniq_harness_named_suite_member_key",
            ),
        ]
        indexes = [
            models.Index(
                fields=["scenario_key"],
                name="idx_hnamed_suite_member_key",
            ),
        ]
