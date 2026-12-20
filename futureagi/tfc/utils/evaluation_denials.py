"""Expected evaluation refusals, available without the optional billing package."""

import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from django.core.cache import cache
from django.utils import timezone as django_timezone

from tfc.constants.api_calls import APICallStatusChoices

logger = structlog.get_logger(__name__)

DENIAL_CODE_KEY = "denial_code"

# Emit a structured warning when an organization hits sustained evaluation
# 429 rate-limit denials within a rolling window, gated by a cooldown key
# so operators can alert on stuck orgs without log flooding.
SUSTAINED_RATE_LIMIT_WINDOW_SECONDS = 3600
SUSTAINED_RATE_LIMIT_THRESHOLD = 50
SUSTAINED_RATE_LIMIT_ALERT_COOLDOWN_SECONDS = 3600
_RATE_LIMIT_COUNTER_KEY_PREFIX = "eval_rate_limit_denials"
_RATE_LIMIT_COOLDOWN_KEY_PREFIX = "eval_rate_limit_sustained_alert"

_PLAN_REFUSAL_STATUSES = frozenset(
    {
        APICallStatusChoices.RATE_LIMITED.value,
        APICallStatusChoices.INSUFFICIENT_CREDITS.value,
    }
)


class EvaluationDenied(Exception):
    """A policy refusal, not an evaluator or billing infrastructure failure."""

    code = "rate_limited"

    def __init__(self, message, *, code=None, details=None):
        super().__init__(message)
        if code is not None:
            self.code = code
        self.details = details or {}
        self.completed_results = None
        self.failed_index = None

    def as_dict(self):
        return {**self.details, "code": self.code, "message": str(self)}

    def _response(self, general_methods):
        # Default for a bare EvaluationDenied (raise_if_evaluation_denied),
        # which has no subclass-specific response: a generic typed refusal
        # carrying the denial's own code and message.
        return general_methods.custom_error_response(403, str(self), code=self.code)

    def response(self, general_methods):
        response = self._response(general_methods)
        if self.completed_results is not None:
            # Earlier items have already executed and may have been charged.
            # Callers must resume at failed_index, not retry the entire batch.
            response.data.update(
                completed_results=self.completed_results,
                failed_index=self.failed_index,
                message=f"{self} Retry only items at or after failed_index.",
            )
        return response


# Retry-After is only sent for a short verified wait on a short window.
_RETRY_AFTER_WINDOWS = frozenset({"minute", "hour"})
_MAX_RETRY_AFTER_SECONDS = 60


class EvaluationRateLimited(EvaluationDenied):
    """A rolling-window rate limit refusal with optional reset metadata."""

    def __init__(self, *, details=None):
        allowed = {"window", "limit", "reset_at"}
        safe_details = {
            key: value for key, value in (details or {}).items() if key in allowed
        }
        super().__init__(
            "Evaluation rate limit reached. Wait for the usage window to reset "
            "before retrying.",
            details=safe_details,
        )

    def _response(self, general_methods):
        response = general_methods.too_many_requests(str(self))
        for key in ("window", "limit", "reset_at"):
            if key in self.details:
                response.data[key] = self.details[key]

        reset_at = _parse_reset_at(self.details.get("reset_at"))
        if (
            reset_at is not None
            and not self.completed_results
            and self.details.get("window") in _RETRY_AFTER_WINDOWS
        ):
            wait_seconds = math.ceil((reset_at - django_timezone.now()).total_seconds())
            # Only advertise a short, database-derived wait. Day and month
            # limits and longer waits keep the 429 but do not invite clients to
            # retry at a time that is likely to be refused again.
            if 0 <= wait_seconds <= _MAX_RETRY_AFTER_SECONDS:
                response["Retry-After"] = str(wait_seconds)
        return response


def _parse_reset_at(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _extract_organization_id(api_call_log: object) -> str | None:
    org_id = getattr(api_call_log, "organization_id", None)
    if org_id is None:
        org = getattr(api_call_log, "organization", None)
        org_id = getattr(org, "id", None)
    return str(org_id) if org_id is not None else None


def _increment_rate_limit_counter(counter_key: str) -> int | None:
    try:
        added = cache.add(
            counter_key,
            1,
            timeout=SUSTAINED_RATE_LIMIT_WINDOW_SECONDS,
        )
        if added:
            return 1
        incremented = cache.incr(counter_key)
        return int(incremented)
    except ValueError:
        try:
            cache.add(
                counter_key,
                1,
                timeout=SUSTAINED_RATE_LIMIT_WINDOW_SECONDS,
            )
            return 1
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None


def _record_rate_limit_denial(
    api_call_log: object,
    details: Mapping[str, Any],
) -> None:
    organization_id = _extract_organization_id(api_call_log)
    if organization_id is None:
        return

    raw_window = details.get("window")
    window = raw_window if isinstance(raw_window, str) and raw_window else "unknown"
    counter_key = f"{_RATE_LIMIT_COUNTER_KEY_PREFIX}:{organization_id}:{window}"
    denial_count = _increment_rate_limit_counter(counter_key)
    if denial_count is None or denial_count < SUSTAINED_RATE_LIMIT_THRESHOLD:
        return

    cooldown_key = f"{_RATE_LIMIT_COOLDOWN_KEY_PREFIX}:{organization_id}:{window}"
    try:
        should_warn = bool(
            cache.add(
                cooldown_key,
                1,
                timeout=SUSTAINED_RATE_LIMIT_ALERT_COOLDOWN_SECONDS,
            )
        )
    except Exception:  # noqa: BLE001
        return

    if should_warn:
        logger.warning(
            "evaluation_rate_limit_sustained",
            organization_id=organization_id,
            window=window,
            limit=details.get("limit"),
            reset_at=details.get("reset_at"),
            denial_count=denial_count,
            window_seconds=SUSTAINED_RATE_LIMIT_WINDOW_SECONDS,
        )


def raise_if_rate_limited(api_call_log):
    """Only a confirmed denial row is a rate limit; missing/error rows are not."""
    if api_call_log is not None and api_call_log.status == "rate_limited":
        raw_config = getattr(api_call_log, "config", {})
        if isinstance(raw_config, str):
            try:
                raw_config = json.loads(raw_config)
            except (TypeError, ValueError):
                raw_config = {}
        details = raw_config if isinstance(raw_config, dict) else {}
        _record_rate_limit_denial(api_call_log, details)
        raise EvaluationRateLimited(details=details)


def api_call_refusal_status(error: BaseException) -> str | None:
    """The plan refusal status of an ``API call not allowed`` error, or None."""
    if (
        isinstance(error, ValueError)
        and len(error.args) > 1
        and isinstance(error.args[0], str)
        and error.args[0].startswith("API call not allowed")
    ):
        status = str(error.args[1]).lower()
        if status in _PLAN_REFUSAL_STATUSES:
            return status
    return None


def raise_if_evaluation_denied(result):
    """Reconstitute a scoreless refusal before adapting a serialized result."""
    denial = result.get("denial")
    if isinstance(denial, dict):
        raise EvaluationDenied(denial["message"], code=denial["code"], details=denial)


class NothingMeasured(EvaluationDenied):
    """A run whose whole dataset was refused before anything was sent.

    Each row's refusal is a not-measured row, not an error. Only when the
    baseline measured no row at all does the run stop, with the row
    refusal's code and message, and it is not retried: every retry would be
    refused the same way.
    """

    def __init__(self, message, *, code):
        super().__init__(message, code=code)

    def _response(self, general_methods):
        return general_methods.bad_request(str(self))
