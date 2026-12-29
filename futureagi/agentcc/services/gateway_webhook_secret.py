"""Shared-secret check of the endpoints the LLM gateway posts its batches to."""

import hmac
import os
from pathlib import Path

import structlog
from django.conf import settings
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

# Marks a view module that sets no secret of its own.
UNSET: object = object()


def _read_secret_file(path: str) -> str:
    """Return the stripped secret from ``path``, or ``""`` if there is none."""
    try:
        secret = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        logger.warning("webhook_secret_file_unreadable", error_type=type(exc).__name__)
        return ""
    if not secret:
        logger.warning("webhook_secret_file_empty")
    return secret


def resolve_webhook_secret(override: object = UNSET) -> str:
    """Resolve the webhook shared secret at request time.

    ``override`` (when set) and the Django setting come first. Then
    ``AGENTCC_WEBHOOK_SECRET_FILE``, when set, is the only source: a file that
    cannot be read or is empty leaves the webhook unconfigured, also when
    ``AGENTCC_WEBHOOK_SECRET`` has a value.
    """
    if override is not UNSET:
        return str(override or "")
    configured = getattr(settings, "AGENTCC_WEBHOOK_SECRET", None)
    if configured is not None:
        return str(configured)
    secret_file = os.environ.get("AGENTCC_WEBHOOK_SECRET_FILE", "").strip()
    if secret_file:
        return _read_secret_file(secret_file)
    return os.environ.get("AGENTCC_WEBHOOK_SECRET", "")


def webhook_secret_refusal(
    request: Request, override: object = UNSET
) -> Response | None:
    """The answer to a request that may not post a batch, or None if it may.

    503 tells the gateway that the batch was not taken and can be sent again.
    """
    expected = resolve_webhook_secret(override)
    if not expected:
        unavailable: Response = GeneralMethods().custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Webhook secret not configured",
            code="webhook_not_configured",
        )
        return unavailable
    provided = request.headers.get("X-Webhook-Secret", "")
    # Compared as bytes: compare_digest refuses non-ASCII str input.
    if not hmac.compare_digest(provided.encode(), expected.encode()):
        unauthorized: Response = GeneralMethods().custom_error_response(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid webhook secret",
            code="invalid_webhook_secret",
        )
        return unauthorized
    return None
