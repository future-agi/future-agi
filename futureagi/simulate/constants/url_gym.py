"""URL-to-Gym constants shared across Platform serializers, models, and services."""

from __future__ import annotations

from django.db import models


class UrlGymMode(models.TextChoices):
    AUTO = "auto", "Auto"
    REPLAY = "replay", "Replay"
    HYBRID = "hybrid", "Hybrid"
    CLONE = "clone", "Clone"


class UrlGymTrack(models.TextChoices):
    REPLAY = "replay", "Replay"
    HYBRID = "hybrid", "Hybrid"
    CLONE = "clone", "Clone"


class CaptureWritePolicy(models.TextChoices):
    BLOCK = "block", "Block writes during capture"
    SANDBOX_TENANT = "sandbox_tenant", "Allow writes to attested test tenant"


MAX_URL_GYM_EXTRA_ORIGINS = 10
MIN_URL_GYM_MAX_STATES = 5
MAX_URL_GYM_MAX_STATES = 50
MAX_URL_GYM_OPENAPI_BYTES = 1_048_576
URL_GYM_PROVENANCE_FILENAME = "url-gym-provenance.json"

__all__ = [
    "CaptureWritePolicy",
    "MAX_URL_GYM_EXTRA_ORIGINS",
    "MAX_URL_GYM_MAX_STATES",
    "MAX_URL_GYM_OPENAPI_BYTES",
    "MIN_URL_GYM_MAX_STATES",
    "URL_GYM_PROVENANCE_FILENAME",
    "UrlGymMode",
    "UrlGymTrack",
]
