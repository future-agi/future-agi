"""Expected evaluation refusals, available without the optional billing package."""

import json
import math
from datetime import UTC, datetime

from django.utils import timezone as django_timezone

from tfc.constants.api_calls import APICallStatusChoices

DENIAL_CODE_KEY = "denial_code"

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


def raise_if_rate_limited(api_call_log):
    """Only a confirmed denial row is a rate limit; missing/error rows are not."""
    if api_call_log is not None and api_call_log.status == "rate_limited":
        raw_config = getattr(api_call_log, "config", {})
        if isinstance(raw_config, str):
            try:
                raw_config = json.loads(raw_config)
            except (TypeError, ValueError):
                raw_config = {}
        raise EvaluationRateLimited(
            details=raw_config if isinstance(raw_config, dict) else {}
        )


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
