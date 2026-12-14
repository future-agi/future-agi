"""Reasons a settled hosted simulation run can leave calls unfinished."""

from __future__ import annotations

from django.db import models


class UnfinishedReason(models.TextChoices):
    STOPPED = "stopped", "Stopped"
    TIMED_OUT = "timed_out", "Timed out"
    USAGE_LIMIT = "usage_limit", "Usage limit"
    PLATFORM_ERROR = "platform_error", "Platform error"
    COULD_NOT_START = "could_not_start", "Could not start"
    NOT_STARTED = "not_started", "Not started"
    OTHER = "other", "Other"


RUN_STATUS_REASONS: tuple[UnfinishedReason, ...] = (
    UnfinishedReason.STOPPED,
    UnfinishedReason.TIMED_OUT,
    UnfinishedReason.USAGE_LIMIT,
    UnfinishedReason.PLATFORM_ERROR,
    UnfinishedReason.COULD_NOT_START,
)
RUN_STATUS_REASON_CHOICES: list[tuple[str, str]] = [
    (reason.value, reason.label) for reason in RUN_STATUS_REASONS
]
