"""HTTP transport for deployment telemetry.

Owns the request, timeout, retry, payload-size guard, and HMAC signing —
the concerns that were previously inlined in ``sender.py`` alongside the
registration state machine. Keeping them here gives heartbeat signing a
single home and lets ``sender.py`` focus on orchestration.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import requests
import structlog

from tfc.deployment_telemetry.config import (
    get_telemetry_timeout_seconds,
    get_telemetry_url,
    telemetry_is_disabled,
)
from tfc.deployment_telemetry.schema import MAX_PAYLOAD_BYTES

logger = structlog.get_logger(__name__)

# Must match the receiver's ee.cloud.telemetry.deployment_telemetry.SIGNATURE_HEADER
# (request.META "HTTP_X_FAGI_TELEMETRY_SIGNATURE"). A contract test asserts
# the two sides compute the same signature for the same body+secret.
SIGNATURE_HEADER = "X-FAGI-Telemetry-Signature"

_MAX_ATTEMPTS = 3
_RETRY_DELAYS_SECONDS = (0.2, 0.5)
# A 4xx means the receiver rejected this request; sending it again gets the
# same answer. Only a timeout (408) or a rate limit (429) is worth retrying.
_RETRYABLE_CLIENT_ERRORS = frozenset({408, 429})


def is_final_rejection(status_code: int | None) -> bool:
    return (
        status_code is not None
        and 400 <= status_code < 500
        and status_code not in _RETRYABLE_CLIENT_ERRORS
    )


def compute_signature(secret: str, body: bytes) -> str:
    """HMAC-SHA256 of ``body`` keyed by ``secret``, hex-encoded."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (seconds or HTTP-date) into seconds."""
    if not header_value:
        return None
    raw = str(header_value).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        return max(0.0, (target - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class TelemetryResponse:
    ok: bool
    status_code: int | None = None
    data: dict | None = None
    retry_after: float | None = None


def _encode(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


class TelemetryClient:
    """Posts telemetry payloads, optionally HMAC-signing the body."""

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float | None = None,
        secret: str | None = None,
    ) -> None:
        self._base_url = (base_url or get_telemetry_url()).rstrip("/")
        self._timeout = timeout or get_telemetry_timeout_seconds()
        self._secret = secret or ""

    def post(self, path: str, payload: Mapping[str, Any]) -> TelemetryResponse:
        """POST a payload. Signs the body when a secret is configured.

        Returns ``TelemetryResponse(ok=...)``; ``data`` is the parsed JSON
        response body on success (used to read the issued instance secret
        off a registration response).
        """
        if telemetry_is_disabled():
            # Last check before any network call: off means nothing is sent.
            return TelemetryResponse(ok=False)
        body = _encode(payload)
        if len(body) > MAX_PAYLOAD_BYTES:
            logger.warning("deployment_telemetry_payload_too_large", endpoint=path)
            return TelemetryResponse(ok=False)

        headers = {"Content-Type": "application/json"}
        if self._secret:
            headers[SIGNATURE_HEADER] = compute_signature(self._secret, body)

        url = f"{self._base_url}{path}"
        last_status_code: int | None = None
        last_retry_after: float | None = None
        for attempt in range(_MAX_ATTEMPTS):
            if telemetry_is_disabled():
                return TelemetryResponse(ok=False)
            try:
                response = requests.post(
                    url, data=body, headers=headers, timeout=self._timeout
                )
                last_status_code = response.status_code
                headers_obj = getattr(response, "headers", None) or {}
                last_retry_after = (
                    _parse_retry_after(headers_obj.get("Retry-After"))
                    if response.status_code == 429
                    else None
                )
                if 200 <= response.status_code < 300:
                    data = None
                    try:
                        data = response.json()
                    except ValueError:
                        pass
                    return TelemetryResponse(
                        ok=True,
                        status_code=response.status_code,
                        data=data if isinstance(data, dict) else None,
                    )
                logger.warning(
                    "deployment_telemetry_request_failed",
                    endpoint=path,
                    status_code=response.status_code,
                    attempt=attempt + 1,
                )
                if is_final_rejection(response.status_code) or (
                    response.status_code == 429 and last_retry_after is not None
                ):
                    return TelemetryResponse(
                        ok=False,
                        status_code=response.status_code,
                        retry_after=last_retry_after,
                    )
            except requests.RequestException:
                last_status_code = None
                last_retry_after = None
                logger.warning(
                    "deployment_telemetry_request_unreachable",
                    endpoint=path,
                    attempt=attempt + 1,
                    exc_info=True,
                )

            if attempt < len(_RETRY_DELAYS_SECONDS):
                time.sleep(_RETRY_DELAYS_SECONDS[attempt])
        return TelemetryResponse(
            ok=False,
            status_code=last_status_code,
            retry_after=last_retry_after,
        )
