"""Limits on code node test runs.

Two request budgets, counted after sign-in: one per organization and one per
user in it (``CODE_NODE_TEST_RUN_ORG_THROTTLE_RATE`` and
``CODE_NODE_TEST_RUN_USER_THROTTLE_RATE``). And at most
``CODE_NODE_TEST_RUN_ORG_CONCURRENCY`` test runs of one organization at a
time. Both refuse with 429; when their store is unavailable the request is
refused rather than admitted unguarded.
"""

from __future__ import annotations

import logging
import math
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from django.conf import settings
from django.core.cache import cache

from agent_playground.templates.code_execution import MAX_TIMEOUT_SECONDS
from model_hub.throttles import (
    ORGANIZATION,
    PlatformFeatureThrottle,
    PlatformFeatureThrottled,
)

logger = logging.getLogger(__name__)

_SLOT_PREFIX: Final = "code_node_test_run:active"
# Longer than the longest run plus the executor call's own margin, so a slot
# left by a crashed request expires on its own.
SLOT_HOLD_SECONDS: Final = MAX_TIMEOUT_SECONDS + 30
CONCURRENCY_MESSAGE: Final = (
    "Your organization already has the most code test runs going at once. "
    "Try again when one finishes."
)


class CodeTestRunThrottle(PlatformFeatureThrottle):
    scope = "agent_playground_code_test_run"
    organization_rate = ("CODE_NODE_TEST_RUN_ORG_THROTTLE_RATE", "60/min")
    user_rate = ("CODE_NODE_TEST_RUN_USER_THROTTLE_RATE", "20/min")

    def refusal(self, wait: float) -> PlatformFeatureThrottled | None:
        if self.refused_by is None:
            return None
        seconds = math.ceil(wait)
        who = (
            "Your organization has"
            if self.budgets[self.refused_by] == ORGANIZATION
            else "You have"
        )
        unit = "second" if seconds == 1 else "seconds"
        return PlatformFeatureThrottled(
            f"{who} run many code tests in a short time. "
            f"Try again in {seconds} {unit}.",
            seconds,
        )


class CodeTestRunSlotsFull(Exception):
    """Every test-run slot of the organization is in use."""


class CodeTestRunGuardUnavailable(Exception):
    """The slot store could not be reached."""


@contextmanager
def code_test_run_slot(organization_id: str) -> Iterator[None]:
    """Hold one of the organization's test-run slots while the body runs."""
    slots = max(1, int(getattr(settings, "CODE_NODE_TEST_RUN_ORG_CONCURRENCY", 3)))
    token = uuid.uuid4().hex
    slot_key = None
    try:
        for index in range(slots):
            key = f"{_SLOT_PREFIX}:{organization_id}:{index}"
            if cache.add(key, token, timeout=SLOT_HOLD_SECONDS):
                slot_key = key
                break
    except Exception as exc:
        raise CodeTestRunGuardUnavailable() from exc
    if slot_key is None:
        raise CodeTestRunSlotsFull()
    try:
        yield
    finally:
        try:
            if cache.get(slot_key) == token:
                cache.delete(slot_key)
        except Exception:
            logger.warning("code_test_run_slot_release_failed", exc_info=True)
