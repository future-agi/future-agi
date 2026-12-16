from __future__ import annotations

import hmac
import os
from pathlib import Path

PUBLIC_HEALTH_PATHS = frozenset({"/", "/health", "/model/v1/health"})


def configured_api_token() -> str:
    """Return the configured bearer token, or an empty string if disabled."""
    token = (os.getenv("MODEL_SERVING_API_TOKEN") or "").strip()
    if token:
        return token

    token_file = (os.getenv("MODEL_SERVING_API_TOKEN_FILE") or "").strip()
    if token_file:
        try:
            return Path(token_file).read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


def is_public_health_request(method: str, path: str) -> bool:
    """Return True for unauthenticated health and liveness probe requests."""
    return method.upper() in ("GET", "HEAD") and path in PUBLIC_HEALTH_PATHS


def is_authorized_bearer(authorization: str | None, expected_token: str) -> bool:
    """Validate an Authorization: Bearer <token> header in constant time."""
    scheme, _, presented = (authorization or "").strip().partition(" ")
    if scheme.lower() != "bearer":
        return False

    presented_token = presented.strip()
    if not presented_token:
        return False

    return hmac.compare_digest(
        presented_token.encode("utf-8", "replace"),
        expected_token.encode("utf-8"),
    )
