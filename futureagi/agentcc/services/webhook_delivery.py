import hashlib
import hmac
import json
import re
import time
from datetime import timedelta
from typing import Any
from urllib.parse import urljoin

import requests as http_requests
import structlog
from django.db.models import F, Q, Window
from django.db.models.functions import Random, RowNumber
from django.utils import timezone

from agentcc.models.webhook import AgentccWebhookEvent
from agentcc.services.url_safety import (
    WEBHOOK_PRIVATE_URL_ERROR,
    build_ssrf_safe_session,
    ensure_public_http_url,
    look_up_before_deadline,
)
from agentcc.services.webhook_credential_access import (
    WEBHOOK_CREDENTIALS_UNAVAILABLE,
    read_delivery_material,
)
from agentcc.services.webhook_credential_storage import (
    WebhookCredentialStorageError,
)

logger = structlog.get_logger(__name__)

DELIVER_EVENT_ACTIVITY = "deliver_agentcc_webhook_event_activity"
# The request thread waits at most this long for Temporal to accept the start.
START_TIMEOUT_SECONDS = 2

# How long a claimed event stays with the sender that claimed it: well above
# TOTAL_POST_SECONDS. An event whose sender died is due again when it ends.
DELIVERY_LEASE = timedelta(seconds=60)
# To connect, and between two bytes of the answer.
POST_TIMEOUT_SECONDS = 10
# For one event: name lookup, connection, answer and every redirect.
TOTAL_POST_SECONDS = 20
MAX_REDIRECTS = 3
REDIRECT_STATUSES = (301, 302, 303, 307, 308)

# An event that was last due longer ago than this is not sent any more: its
# receiver would take old news for new.
MAX_EVENT_AGE = timedelta(hours=24)
# Too-old events marked failed in one call; the rest wait for the next one.
STALE_EVENTS_PER_CALL = 1000


def fixed_webhook_error(exc: Exception) -> str:
    """Map a webhook delivery or validation exception to a fixed error code.

    Never returns raw exception text, which can echo the target URL, query
    string, credentials, or upstream response details.
    """
    if isinstance(exc, (http_requests.Timeout, TimeoutError)):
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


def fail_stale_webhook_events():
    """Mark pending events that were last due over MAX_EVENT_AGE ago as failed,
    at most STALE_EVENTS_PER_CALL of them. Try again still sends such an event.
    Returns how many were marked."""
    now = timezone.now()
    oldest = now - MAX_EVENT_AGE
    stale = _pending_events().filter(
        Q(next_retry_at__isnull=True, created_at__lt=oldest)
        | Q(next_retry_at__lt=oldest)
    )
    ids = list(stale.order_by().values_list("pk", flat=True)[:STALE_EVENTS_PER_CALL])
    if not ids:
        return 0
    marked = stale.filter(pk__in=ids).update(
        status=AgentccWebhookEvent.FAILED,
        last_error=WEBHOOK_TOO_OLD,
        next_retry_at=None,
        updated_at=now,
    )
    logger.info("webhook_events_too_old", failed=marked)
    return marked


def retry_webhook_event(event):
    """Make ``event`` due now with its attempts reset, and start its delivery.
    Returns False when it is already delivered.

    A pending event that is due within DELIVERY_LEASE is left as it is: a
    sender may be posting it right now, and it is sent by then in any case."""
    now = timezone.now()
    events = AgentccWebhookEvent.no_workspace_objects.filter(pk=event.pk)
    changed = (
        events.exclude(status=AgentccWebhookEvent.DELIVERED)
        .exclude(
            status=AgentccWebhookEvent.PENDING,
            next_retry_at__gt=now,
            next_retry_at__lte=now + DELIVERY_LEASE,
        )
        .update(
            status=AgentccWebhookEvent.PENDING,
            attempts=0,
            next_retry_at=now,
            last_error="",
            updated_at=now,
        )
    )
    event.refresh_from_db()
    if changed:
        _start_delivery(event.pk)
    return event.status != AgentccWebhookEvent.DELIVERED


def _start_delivery(event_id):
    """Start one event's delivery on Temporal; on failure the schedule sends it."""
    try:
        from tfc.temporal.drop_in import runner

        runner.start_activity(
            DELIVER_EVENT_ACTIVITY,
            args=(str(event_id),),
            queue="default",
            dispatch_timeout_seconds=START_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - boundary exception handling
        logger.warning(
            "webhook_event_delivery_start_failed",
            event_id=str(event_id),
            error=str(exc),
        )


def _pending_events():
    return AgentccWebhookEvent.no_workspace_objects.filter(
        status=AgentccWebhookEvent.PENDING, deleted=False
    )


def _claim(event):
    """Take ``event`` for one POST: the time the claim ends, or None when
    another sender has it. The claim moves next_retry_at, so it only succeeds
    while the row still has the next_retry_at this sender read."""
    now = timezone.now()
    lease = now + DELIVERY_LEASE
    claimed = (
        _pending_events()
        .filter(pk=event.pk, next_retry_at=event.next_retry_at)
        .update(next_retry_at=lease, updated_at=now)
    )
    return lease if claimed else None


def _record_attempt(event, lease):
    """Store the outcome of a claimed event's attempt. Nothing is stored when
    the claim ran out and another sender took the event."""
    _pending_events().filter(pk=event.pk, next_retry_at=lease).update(
        status=event.status,
        attempts=event.attempts,
        last_attempt_at=event.last_attempt_at,
        last_response_code=event.last_response_code,
        last_error=event.last_error,
        next_retry_at=event.next_retry_at,
        updated_at=timezone.now(),
    )


def _next_events(queryset, limit):
    """The next ``limit`` events: each webhook's oldest one, then each one's
    second oldest, and so on, so a webhook with many events holds back no other.

    The order between webhooks is random. With a fixed order the same few
    receivers that never answer would use up every scheduled run."""
    ids = list(
        queryset.annotate(
            turn=Window(
                RowNumber(),
                partition_by=[F("webhook_id")],
                order_by=[F("created_at").asc(), F("pk").asc()],
            )
        )
        .order_by("turn", Random())
        .values_list("pk", flat=True)[:limit]
    )
    # Still only the due ones: another sender may have claimed one since.
    events = queryset.select_related("webhook").in_bulk(ids)
    return [events[pk] for pk in ids if pk in events]


def _signed_request(event, material):
    """The body and headers of an event's POST."""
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
    return body, headers


def _post(url, body, headers):
    """POST and return the final status code, within TOTAL_POST_SECONDS.

    Only 307 and 308 redirects are followed: they repeat the POST. The others
    turn it into a GET without a body, which would look delivered."""
    deadline = time.monotonic() + TOTAL_POST_SECONDS
    look_up_before_deadline(
        ensure_public_http_url, (url, WEBHOOK_PRIVATE_URL_ERROR), deadline
    )
    http: Any = build_ssrf_safe_session(WEBHOOK_PRIVATE_URL_ERROR, deadline=deadline)
    # Without a target requests follows nothing and reads no redirect body.
    http.get_redirect_target = lambda resp: None
    try:
        for _ in range(MAX_REDIRECTS + 1):
            resp = http.post(
                url,
                data=body,
                headers=headers,
                timeout=POST_TIMEOUT_SECONDS,
                # Only the status is used, so the body is never read.
                stream=True,
            )
            resp.close()
            if resp.status_code not in (307, 308) or not resp.headers.get("Location"):
                break
            target = urljoin(url, resp.headers["Location"])
            # As requests does: a cookie is for the first URL only, and the
            # credentials stay on their host.
            dropped = {"cookie"}
            if http.should_strip_auth(url, target):
                dropped.add("authorization")
            headers = {k: v for k, v in headers.items() if k.lower() not in dropped}
            url = target
        return resp.status_code
    finally:
        http.close()


def _failed_attempt(event, error, backoff):
    """Count a failed attempt: due again after ``backoff``, or given up."""
    event.attempts += 1
    event.last_attempt_at = timezone.now()
    event.last_error = error
    if event.attempts >= event.max_attempts:
        event.status = AgentccWebhookEvent.DEAD_LETTER
        event.next_retry_at = None
    else:
        event.next_retry_at = timezone.now() + backoff


def deliver_webhook_events(event_ids=None, org_id=None, limit=100, max_seconds=None):
    """Send the events that are due, each webhook's oldest first. Every sender
    claims an event just before its POST, so overlapping calls never send one
    twice. Past ``max_seconds`` no further event is started."""
    started = time.monotonic()
    now = timezone.now()
    oldest = now - MAX_EVENT_AGE
    queryset = _pending_events().filter(
        Q(next_retry_at__isnull=True, created_at__gte=oldest)
        | Q(next_retry_at__gte=oldest, next_retry_at__lte=now)
    )

    if event_ids:
        queryset = queryset.filter(id__in=event_ids)
    if org_id:
        queryset = queryset.filter(organization_id=org_id)

    all_events = _next_events(queryset, limit)
    delivered = 0
    failed = 0
    # Webhooks whose URL did not answer, did not resolve or was refused in this
    # call: their other events wait.
    unreachable = set()

    for event in all_events:
        if max_seconds is not None and time.monotonic() - started > max_seconds:
            break
        if event.webhook_id in unreachable:
            continue
        lease = _claim(event)
        if lease is None:
            continue
        webhook = event.webhook
        if not webhook or not webhook.is_active or webhook.deleted:
            event.status = AgentccWebhookEvent.DEAD_LETTER
            event.last_error = WEBHOOK_INACTIVE
            event.next_retry_at = None
            _record_attempt(event, lease)
            continue

        backoff = timedelta(seconds=30 * 2**event.attempts)
        try:
            body, headers = _signed_request(event, read_delivery_material(webhook))
            status_code = _post(webhook.url, body, headers)
        except WebhookCredentialStorageError:
            _failed_attempt(
                event,
                WEBHOOK_CREDENTIALS_UNAVAILABLE,
                timedelta(minutes=2 ** (event.attempts + 1)),
            )
        except (http_requests.RequestException, OSError, ValueError) as e:
            unreachable.add(event.webhook_id)
            _failed_attempt(event, fixed_webhook_error(e), backoff)
        except Exception as e:  # noqa: BLE001 - one event never ends the run
            logger.exception(
                "webhook_event_delivery_error",
                event_id=str(event.id),
                error=str(e),
            )
            _failed_attempt(event, fixed_webhook_error(e), backoff)
        else:
            event.last_response_code = status_code
            if 200 <= status_code < 300:
                event.attempts += 1
                event.last_attempt_at = timezone.now()
                event.status = AgentccWebhookEvent.DELIVERED
                event.last_error = ""
                event.next_retry_at = None
            else:
                _failed_attempt(event, http_status_error(status_code), backoff)
                if status_code in REDIRECT_STATUSES:
                    # The same URL redirects the next time too.
                    event.status = AgentccWebhookEvent.FAILED
                    event.last_error = WEBHOOK_REDIRECTED
                    event.next_retry_at = None

        _record_attempt(event, lease)
        if event.status == AgentccWebhookEvent.DELIVERED:
            delivered += 1
        else:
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

WEBHOOK_TOO_OLD = "Not sent: the delivery was due more than 24 hours ago."

WEBHOOK_REDIRECTED = "The webhook URL answered with a redirect. Save the final URL."

_PUBLIC_ERRORS = frozenset(
    {
        WEBHOOK_INACTIVE,
        WEBHOOK_TOO_OLD,
        WEBHOOK_TIMEOUT,
        WEBHOOK_UNREACHABLE,
        WEBHOOK_FAILED,
        WEBHOOK_HEADERS_INVALID,
        WEBHOOK_REDIRECTED,
        WEBHOOK_CREDENTIALS_UNAVAILABLE,
        WEBHOOK_PRIVATE_URL_ERROR,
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
