from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone

from accounts.models import Organization
from tfc.utils.base_model import BaseModel


class SandboxSlot(BaseModel):
    class Kind(models.TextChoices):
        HOSTED_JOB = "hosted_job", "Hosted job"
        AGENT_FIX = "agent_fix", "Agent fix"
        AGENT_READING = "agent_reading", "Agent reading"
        CHAT = "chat", "Chat"
        RL_SESSION = "rl_session", "RL session"
        SOURCE_HELPER = "source_helper", "Source helper"

    class State(models.TextChoices):
        WAITING = "waiting", "Waiting"
        ACQUIRING = "acquiring", "Acquiring"
        ACTIVE = "active", "Active"
        RELEASED = "released", "Released"

    class WaitReason(models.TextChoices):
        NONE = "", "None"
        PLATFORM_CAPACITY = "platform_capacity", "Platform capacity"
        ORG_CAPACITY = "org_capacity", "Organization capacity"
        PROVIDER_RATE_LIMITED = "provider_rate_limited", "Provider rate limited"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        db_index=False,
        related_name="sandbox_slots",
    )
    kind = models.CharField(max_length=24, choices=Kind.choices)
    owner_id = models.CharField(max_length=96)
    is_fix_check_run = models.BooleanField(default=False, db_default=False)
    provider_ref = models.CharField(
        max_length=255, blank=True, default="", db_default=""
    )
    state = models.CharField(max_length=16, choices=State.choices)
    wait_reason = models.CharField(
        max_length=32,
        choices=WaitReason.choices,
        blank=True,
        default="",
        db_default="",
    )
    enqueued_at = models.DateTimeField(default=timezone.now)
    wait_heartbeat_at = models.DateTimeField(null=True, blank=True)
    max_wait_alerted_at = models.DateTimeField(null=True, blank=True)
    # The heartbeat this row had when the stopped-polling alert for it was sent.
    # A new heartbeat makes it differ, so a row that dies twice alerts twice.
    stale_wait_alerted_for = models.DateTimeField(null=True, blank=True)
    retry_after_at = models.DateTimeField(null=True, blank=True)
    acquired_at = models.DateTimeField(null=True, blank=True)
    worker_heartbeat_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(
        max_length=64, blank=True, default="", db_default=""
    )

    class Meta:
        db_table = "simulate_sandbox_slot"
        constraints = [
            # Exclude ACTIVE so transient provider delete failures never block retries or restarts.
            models.UniqueConstraint(
                fields=["kind", "owner_id"],
                condition=Q(deleted=False, state__in=("waiting", "acquiring")),
                name="uniq_sandbox_slot_pending_owner",
            ),
        ]
        indexes = [
            models.Index(
                fields=["state", "kind", "organization", "enqueued_at"],
                condition=Q(
                    deleted=False, state__in=("waiting", "acquiring", "active")
                ),
                name="idx_sandbox_slot_live",
            ),
            models.Index(
                fields=["provider_ref"],
                condition=Q(deleted=False, state__in=("acquiring", "active"))
                & ~Q(provider_ref=""),
                name="idx_sandbox_slot_provider_ref",
            ),
            # The newest released row of one job: the lapsed-lease carry reads it on
            # every first-time admission, under the admission lock.
            models.Index(
                fields=["kind", "owner_id", "-released_at"],
                condition=Q(deleted=False, state="released"),
                name="idx_sandbox_slot_released_owner",
            ),
            models.Index(
                fields=["lease_expires_at"],
                condition=Q(deleted=False, state__in=("acquiring", "active")),
                name="idx_sandbox_slot_lease_exp",
            ),
        ]
