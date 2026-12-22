import hashlib
import hmac
import json
import re
from datetime import timedelta

import requests as http_requests
import structlog
from django.db.models import Q
from django.utils import timezone

from agentcc.models.webhook import AgentccWebhookEvent
from agentcc.services.url_safety import (
    WEBHOOK_PRIVATE_URL_ERROR,
    build_ssrf_safe_session,
    ensure_public_http_url,
)
from agentcc.services.webhook_credential_access import (
    WEBHOOK_CREDENTIALS_UNAVAILABLE,
    read_delivery_material,
)
from agentcc.services.webhook_credential_storage import (
    WebhookCredentialStorageError,
)
from agentcc.services.webhook_hygiene import (
    PENDING_CAP_EXCEEDED_ERROR,
    PENDING_EXPIRED_ERROR,
    expire_stale_pending_events,
    pending_max_age_hours,
)

logger = structlog.get_logger(__name__)


def fixed_webhook_error(exc: Exception) -> str:
    """Map a webhook delivery or validation exception to a fixed error code.

    Never returns raw exception text, which can echo the target URL, query
    string, credentials, or upstream response details.
    """
    if isinstance(exc, http_requests.Timeout):
        return "webhook_request_timeout"
    if isinstance(exc, http_requests.exceptions.SSLError):
        return "webhook_tls_error"
    if isinstance(exc, http_requests.TooManyRedirects):
        return "webhook_too_many_redirects"
    if isinstance(exc, (http_requests.ConnectionError, ConnectionError)):
        return "webhook_connection_error"
    if isinstance(exc, http_requests.RequestException):
        return "webhook_request_error"
    if isinstance(exc, ValueError):
        if str(exc) == WEBHOOK_PRIVATE_URL_ERROR:
            return WEBHOOK_PRIVATE_URL_ERROR
        return "webhook_url_rejected"
    return "webhook_delivery_error"


def deliver_webhook_events(event_ids=None, org_id=None, limit=100):
    now = timezone.now()
    max_age_hours = pending_max_age_hours()
    if max_age_hours > 0 and not event_ids:
        expire_stale_pending_events(now=now, org_id=org_id, max_age_hours=max_age_hours)

    queryset = AgentccWebhookEvent.no_workspace_objects.filter(
        status=AgentccWebhookEvent.PENDING,
        deleted=False,
    ).filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))

    if max_age_hours > 0:
        cutoff = now - timedelta(hours=max_age_hours)
        if event_ids:
            expired_qs = queryset.filter(id__in=event_ids, created_at__lt=cutoff)
            if org_id:
                expired_qs = expired_qs.filter(organization_id=org_id)
            expired_qs.update(
                status=AgentccWebhookEvent.DEAD_LETTER,
                next_retry_at=None,
                last_error=PENDING_EXPIRED_ERROR,
                updated_at=now,
            )
        queryset = queryset.filter(created_at__gte=cutoff)

    if event_ids:
        queryset = queryset.filter(id__in=event_ids)
    if org_id:
        queryset = queryset.filter(organization_id=org_id)

    all_events = list(queryset.select_related("webhook")[:limit])
    delivered = 0
    failed = 0

    for event in all_events:
        webhook = event.webhook
        if not webhook or not webhook.is_active or webhook.deleted:
            event.status = AgentccWebhookEvent.DEAD_LETTER
            event.last_error = "Webhook is inactive or deleted"
            event.save(update_fields=["status", "last_error", "updated_at"])
            continue

        try:
            material = read_delivery_material(webhook)
        except WebhookCredentialStorageError:
            event.attempts += 1
            event.last_attempt_at = timezone.now()
            event.last_error = WEBHOOK_CREDENTIALS_UNAVAILABLE
            if event.attempts >= event.max_attempts:
                event.status = AgentccWebhookEvent.DEAD_LETTER
            else:
                backoff = timedelta(minutes=2**event.attempts)
                event.next_retry_at = timezone.now() + backoff
            event.save(
                update_fields=[
                    "status",
                    "last_attempt_at",
                    "attempts",
                    "last_error",
                    "next_retry_at",
                    "updated_at",
                ]
            )
            failed += 1
            continue

        body = json.dumps(event.payload)
        headers = {"Content-Type": "application/json"}
        headers.update(material.headers or {})

        if material.secret:
            sig = hmac.new(
                material.secret.encode(),
                body.encode(),
                hashlib.sha256,
            ).hexdigest()
            headers["X-Agentcc-Signature"] = f"sha256={sig}"

        try:
            ensure_public_http_url(webhook.url, WEBHOOK_PRIVATE_URL_ERROR)
            http = build_ssrf_safe_session(WEBHOOK_PRIVATE_URL_ERROR)
            try:
                resp = http.post(
                    webhook.url,
                    data=body,
                    headers=headers,
                    timeout=10,
                )
            finally:
                http.close()

            event.last_response_code = resp.status_code
            event.last_attempt_at = timezone.now()
            event.attempts += 1

            if 200 <= resp.status_code < 300:
                event.status = AgentccWebhookEvent.DELIVERED
                event.last_error = ""
                event.next_retry_at = None
                event.save(
                    update_fields=[
                        "status",
                        "last_response_code",
                        "last_attempt_at",
                        "attempts",
                        "last_error",
                        "next_retry_at",
                        "updated_at",
                    ]
                )
                delivered += 1
            else:
                event.last_error = f"HTTP {resp.status_code}"
                if event.attempts >= event.max_attempts:
                    event.status = AgentccWebhookEvent.DEAD_LETTER
                    event.next_retry_at = None
                else:
                    event.status = AgentccWebhookEvent.PENDING
                    backoff = timedelta(seconds=30 * (2 ** (event.attempts - 1)))
                    event.next_retry_at = timezone.now() + backoff
                event.save(
                    update_fields=[
                        "status",
                        "last_response_code",
                        "last_attempt_at",
                        "attempts",
                        "last_error",
                        "next_retry_at",
                        "updated_at",
                    ]
                )
                failed += 1

        except (http_requests.RequestException, ConnectionError, ValueError) as e:
            event.last_attempt_at = timezone.now()
            event.attempts += 1
            event.last_error = fixed_webhook_error(e)
            if event.attempts >= event.max_attempts:
                event.status = AgentccWebhookEvent.DEAD_LETTER
                event.next_retry_at = None
            else:
                event.status = AgentccWebhookEvent.PENDING
                backoff = timedelta(seconds=30 * (2 ** (event.attempts - 1)))
                event.next_retry_at = timezone.now() + backoff
            event.save(
                update_fields=[
                    "status",
                    "last_attempt_at",
                    "attempts",
                    "last_error",
                    "next_retry_at",
                    "updated_at",
                ]
            )
            failed += 1
        except Exception as e:
            logger.exception(
                "webhook_event_delivery_error",
                event_id=str(event.id),
                error=str(e),
            )
            failed += 1

    logger.info(
        "webhook_events_processed",
        delivered=delivered,
        failed=failed,
        total=len(all_events),
        immediate=bool(event_ids),
    )
    return {"delivered": delivered, "failed": failed}


# --- Gateway V2 additive helpers ---


WEBHOOK_INACTIVE = "Webhook is inactive or deleted"

WEBHOOK_TIMEOUT = "The webhook URL did not answer in time."

WEBHOOK_UNREACHABLE = "Could not connect to the webhook URL."

WEBHOOK_FAILED = "The request to the webhook URL failed."

WEBHOOK_HEADERS_INVALID = (
    "The webhook's saved headers are not a JSON object: enter them again."
)

WEBHOOK_REDIRECTED = "The webhook URL answered with a redirect. Save the final URL."

_PUBLIC_ERRORS = frozenset(
    {
        WEBHOOK_INACTIVE,
        WEBHOOK_TIMEOUT,
        WEBHOOK_UNREACHABLE,
        WEBHOOK_FAILED,
        WEBHOOK_HEADERS_INVALID,
        WEBHOOK_REDIRECTED,
        WEBHOOK_CREDENTIALS_UNAVAILABLE,
        WEBHOOK_PRIVATE_URL_ERROR,
        PENDING_EXPIRED_ERROR,
        PENDING_CAP_EXCEEDED_ERROR,
    }
)

_HTTP_STATUS = re.compile(r"HTTP (\d{3})\b")


def http_status_error(status_code):
    """What a non-2xx answer records: the status code, never the body."""
    return f"HTTP {int(status_code)}"


def shown_delivery_error(text):
    """``last_error`` as a read shows it: a fixed message as saved; a value
    saved before ALERT-ACCESS-1 round 2 as "HTTP <status>" when it began with
    one (the receiver's body dropped), else WEBHOOK_FAILED. Empty stays
    empty."""
    if not text or text in _PUBLIC_ERRORS:
        return text
    status = _HTTP_STATUS.match(text)
    return http_status_error(status.group(1)) if status else WEBHOOK_FAILED
