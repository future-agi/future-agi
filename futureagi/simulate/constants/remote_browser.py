"""Remote cloud browser provider constants and egress domain helpers.

Wave 2 contract stub — implemented by Worker W2-P1.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.db import models

HARD_SESSION_CEILING_S = 1800


class RemoteBrowserProvider(models.TextChoices):
    BROWSERBASE = "browserbase", "Browserbase"
    STEEL = "steel", "Steel"
    ANCHOR = "anchor", "Anchor"
    REMOTE_CDP = "remote_cdp", "Remote CDP"


class BrowserEgressPolicy(models.TextChoices):
    STRICT = "strict", "Strict"
    TOP_LEVEL_AND_SUBRESOURCES = (
        "top_level_and_subresources",
        "Top-level and subresources",
    )
    OPEN_READ_ONLY = "open_read_only", "Open read-only"


def remote_browser_egress_domains(metadata: Mapping[str, Any]) -> frozenset[str]:
    """Return provider API/WSS hostnames required in sandbox egress (implemented by W2-P1)."""
    raise NotImplementedError
