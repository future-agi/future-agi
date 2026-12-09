"""URL-to-Gym constants shared across Platform serializers, models, and services."""

from __future__ import annotations

from django.db import models

from simulate.constants.remote_browser import (
    PROVIDER_EGRESS_DOMAINS,
    RemoteBrowserProvider,
)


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
URL_GYM_DEFAULT_MAX_STATES = MAX_URL_GYM_MAX_STATES
MAX_URL_GYM_OPENAPI_BYTES = 1_048_576
URL_GYM_MAX_URL_LENGTH = 2048
URL_GYM_PROVENANCE_FILENAME = "url-gym-provenance.json"
URL_GYM_PROVENANCE_REL_PATH = f"generic-harness/{URL_GYM_PROVENANCE_FILENAME}"
URL_GYM_PROVENANCE_SANDBOX_PATH = f"/work/authoring/{URL_GYM_PROVENANCE_REL_PATH}"
URL_GYM_PROVENANCE_STAGE_OUTPUT_ID = "00000000-0000-0000-0000-00000000000d"

# Default cloud browser provider API/WSS domains used when a website build
# does not explicitly pin a single remote_browser provider block yet.
URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS: frozenset[str] = (
    PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.STEEL]
    | PROVIDER_EGRESS_DOMAINS[RemoteBrowserProvider.BROWSERBASE]
)

__all__ = [
    "CaptureWritePolicy",
    "MAX_URL_GYM_EXTRA_ORIGINS",
    "MAX_URL_GYM_MAX_STATES",
    "MAX_URL_GYM_OPENAPI_BYTES",
    "MIN_URL_GYM_MAX_STATES",
    "URL_GYM_DEFAULT_MAX_STATES",
    "URL_GYM_DEFAULT_PROVIDER_EGRESS_DOMAINS",
    "URL_GYM_MAX_URL_LENGTH",
    "URL_GYM_PROVENANCE_FILENAME",
    "URL_GYM_PROVENANCE_REL_PATH",
    "URL_GYM_PROVENANCE_SANDBOX_PATH",
    "URL_GYM_PROVENANCE_STAGE_OUTPUT_ID",
    "UrlGymMode",
    "UrlGymTrack",
]
