"""Launch waitlist: one entry per gated signup, the runtime switch row and the outbox."""

from __future__ import annotations

import uuid

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import models, transaction
from django.db.models import Q

logger = structlog.get_logger(__name__)

WAITLIST_SETTINGS_CACHE_KEY = "waitlist:settings:v1"
WAITLIST_SETTINGS_CACHE_TTL = 30


class WaitlistStatus(models.TextChoices):
    WAITLISTED = "waitlisted"
    PRIORITY_REVIEW = "priority_review"
    GRANTED = "granted"


class WaitlistStage(models.TextChoices):
    EXPLORING = "exploring"
    PROTOTYPE = "prototype"
    PRODUCTION = "production"


class WaitlistNeededBy(models.TextChoices):
    THIS_WEEK = "this_week"
    THIS_MONTH = "this_month"
    EXPLORING = "exploring"


class WaitlistRejectionReason(models.TextChoices):
    POST_UNAVAILABLE = "post_unavailable", "Post deleted or not public"
    OFF_TOPIC = "off_topic", "Not about what you're building"
    OTHER = "other", "Other"


class WaitlistGrantReason(models.TextChoices):
    ADMIN = "admin"
    WAITLIST_DISABLED = "waitlist_disabled"


class WaitlistEntry(models.Model):
    """Every field is server-written; no serializer exposes this model."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="waitlist_entry",
    )
    organization = models.OneToOneField(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="waitlist_entry",
    )
    status = models.CharField(
        max_length=32,
        choices=WaitlistStatus.choices,
        default=WaitlistStatus.WAITLISTED,
    )
    # +1 on every status change; keys the once-per-change notifications.
    status_version = models.PositiveIntegerField(default=0)
    work_email = models.BooleanField(default=False)
    building = models.CharField(max_length=200, blank=True, default="")
    stage = models.CharField(
        max_length=16, choices=WaitlistStage.choices, blank=True, default=""
    )
    needed_by = models.CharField(
        max_length=16, choices=WaitlistNeededBy.choices, blank=True, default=""
    )
    profiled_at = models.DateTimeField(null=True, blank=True)
    fit_score = models.SmallIntegerField(default=0)
    # Canonical link only, rebuilt from the parsed handle and post id.
    post_url = models.CharField(max_length=64, blank=True, default="")
    # The post's identity: X serves one post under any handle.
    post_status_id = models.CharField(max_length=20, null=True, blank=True)
    post_submitted_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(
        max_length=32,
        choices=WaitlistRejectionReason.choices,
        blank=True,
        default="",
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    granted_at = models.DateTimeField(null=True, blank=True)
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    granted_reason = models.CharField(
        max_length=32,
        choices=WaitlistGrantReason.choices,
        blank=True,
        default="",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "waitlist entries"
        constraints = [
            models.UniqueConstraint(
                fields=["post_status_id"],
                condition=Q(post_status_id__isnull=False),
                name="unique_waitlist_post_status_id",
            )
        ]
        indexes = [
            models.Index(
                fields=["status", "-fit_score", "created_at"],
                name="waitlist_queue_order",
            )
        ]
        permissions = [
            (
                "manage_waitlist",
                "Can grant access and reject posts on the launch waitlist",
            )
        ]

    def __str__(self) -> str:
        return f"Waitlist entry {self.id} ({self.status})"


class WaitlistSettings(models.Model):
    """Single row (pk=1). ``enabled`` is the runtime switch, effective only with the env on."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    # Off until staff turn it on, so an env-on deploy gates nobody by itself.
    enabled = models.BooleanField(default=False)
    book_call_url = models.URLField(blank=True, default="")
    # Lowercase IDNA domains, exact match.
    allowed_domains = models.JSONField(default=list, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        verbose_name_plural = "waitlist settings"
        constraints = [
            models.CheckConstraint(
                condition=Q(id=1), name="waitlist_settings_single_row"
            )
        ]

    def __str__(self) -> str:
        return "Waitlist settings"

    def save(self, *args, **kwargs) -> None:
        super().save(*args, **kwargs)
        # Now for this process, and again on commit for readers that refilled it meanwhile.
        _drop_settings_cache()
        transaction.on_commit(_drop_settings_cache, using=self._state.db)

    @classmethod
    def load(cls) -> WaitlistSettings:
        """Cached (30 s) row; a cache error falls back to the DB, a DB error propagates."""
        try:
            cached = cache.get(WAITLIST_SETTINGS_CACHE_KEY)
        except Exception:  # noqa: BLE001 - cache backend errors fall back to the DB
            logger.warning("waitlist_settings_cache_unavailable", op="get")
            cached = None
        if isinstance(cached, cls):
            return cached
        row, _ = cls.objects.get_or_create(pk=1)
        try:
            cache.set(WAITLIST_SETTINGS_CACHE_KEY, row, WAITLIST_SETTINGS_CACHE_TTL)
        except Exception:  # noqa: BLE001 - cache backend errors fall back to the DB
            logger.warning("waitlist_settings_cache_unavailable", op="set")
        return row


def _drop_settings_cache() -> None:
    try:
        cache.delete(WAITLIST_SETTINGS_CACHE_KEY)
    except Exception:  # noqa: BLE001 - cache backend errors fall back to the DB
        logger.warning("waitlist_settings_cache_unavailable", op="delete")


class WaitlistNotification(models.Model):
    """Durable intent to send one email or Slack alert per status change."""

    class Kind(models.TextChoices):
        ON_LIST = "on_list"
        POST_RECEIVED = "post_received"
        SPOT_READY = "spot_ready"
        POST_NOT_FOUND = "post_not_found"
        SLACK_PRIORITY = "slack_priority"

    entry = models.ForeignKey(
        WaitlistEntry, on_delete=models.CASCADE, related_name="notifications"
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)
    # entry.status_version when queued.
    version = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "kind", "version"],
                name="unique_waitlist_notification",
            )
        ]
        indexes = [
            models.Index(
                fields=["created_at"],
                condition=Q(sent_at__isnull=True),
                name="waitlist_notification_pending",
            )
        ]
