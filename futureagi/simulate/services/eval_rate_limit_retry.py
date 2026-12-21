"""Bounded in-process retry of short evaluation rate-limit refusals.

A simulation judge call refused by the evaluation rate limiter is retried in
the same task only when the refusal says its window resets soon. The limiter
refuses before anything is sent to a model or charged, so a retry never bills
twice. When the reset is unknown or too far away, or the attempts run out, the
original refusal is raised unchanged, so the caller records the same denial
(with its reset time) it records today. Nothing is left pending and the task
itself is never re-run, so graded sibling evaluations are not graded again.
"""

import random
import time
from collections.abc import Callable
from datetime import datetime
from typing import TypeVar

import structlog
from django.utils import timezone

from tfc.utils.evaluation_denials import EvaluationRateLimited, _parse_reset_at

logger = structlog.get_logger(__name__)

T = TypeVar("T")

# Total judge calls for one evaluation, the first one included.
MAX_ATTEMPTS = 3
# A refusal whose window resets later than this is recorded at once: waiting
# would hold the worker and its grading slot for a call that is refused again.
MAX_WAIT_SECONDS = 30.0
_MIN_WAIT_SECONDS = 1.0
_MAX_JITTER_SECONDS = 1.0


def rate_limit_retry_delay(
    denial: EvaluationRateLimited, *, now: datetime | None = None
) -> float | None:
    """Seconds to wait before retrying ``denial``, or None when not worth it."""
    reset_at = _parse_reset_at(denial.details.get("reset_at"))
    if reset_at is None:
        return None
    wait: float = (reset_at - (now or timezone.now())).total_seconds()
    if wait > MAX_WAIT_SECONDS:
        return None
    # Jitter spreads the calls of one organization that wait on the same reset.
    return max(wait, _MIN_WAIT_SECONDS) + random.uniform(0.0, _MAX_JITTER_SECONDS)


def run_with_rate_limit_retry(
    run_once: Callable[[], T],
    *,
    before_retry: Callable[[], bool] | None = None,
    sleep: Callable[[float], object] | None = None,
    **log_context: object,
) -> T:
    """Call ``run_once``, retrying short rate-limit refusals a bounded number of times.

    ``before_retry`` runs after each wait; returning False stops retrying and
    raises the last refusal (for example when the call was reset or cancelled
    meanwhile). Every other exception propagates on its first occurrence.
    """
    attempt = 1
    while True:
        try:
            return run_once()
        except EvaluationRateLimited as denial:
            delay = rate_limit_retry_delay(denial)
            if delay is None or attempt >= MAX_ATTEMPTS:
                raise
            logger.warning(
                "simulate_eval_rate_limited_retrying",
                attempt=attempt,
                max_attempts=MAX_ATTEMPTS,
                delay_seconds=round(delay, 3),
                **log_context,
            )
            (sleep or time.sleep)(delay)
            if before_retry is not None and not before_retry():
                raise
            attempt += 1
