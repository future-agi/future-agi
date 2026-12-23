import hashlib
import hmac
import json
import re
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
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
from agentcc.services.webhook_hygiene import (
    DELIVERY_LEASE,
    PENDING_CAP_EXCEEDED_ERROR,
    PENDING_EXPIRED_ERROR,
    expire_stale_pending_events,
    may_be_in_a_send,
)

logger = structlog.get_logger(__name__)

DELIVER_EVENT_ACTIVITY = "deliver_agentcc_webhook_event_activity"
# The request thread waits at most this long for Temporal to accept the start.
START_TIMEOUT_SECONDS = 2

# To connect, and between two bytes of the answer.
POST_TIMEOUT_SECONDS = 10
# For one event: name lookup, connection, answer and every redirect.
TOTAL_POST_SECONDS = 20
MAX_REDIRECTS = 3
REDIRECT_STATUSES = (301, 302, 303, 307, 308)

# A background run starts no new POST after this long, so slow receivers do not
# take it past its 120 second limit.
RUN_SEND_SECONDS = 90

# The POSTs that one run has open at the same time: at most one for each
# webhook, so a slow receiver delays its own events only. At most 4 of the 12
# are for one organization, so its slow receivers leave room for the others.
MAX_OPEN_POSTS = 12
MAX_OPEN_POSTS_PER_ORG = 4
# While a POST is open, the run looks for newly due events this often: the next
# scheduled run only starts when this one has ended.
LOOK_AGAIN_SECONDS = 5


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


def retry_webhook_event(event):
    """Make ``event`` due now with its attempts reset, and start its delivery.
    Returns False when it is already delivered.

    A pending event that a sender may be posting right now is left as it is: it
    is due again soon in any case."""
    now = timezone.now()
    events = AgentccWebhookEvent.no_workspace_objects.filter(pk=event.pk)
    changed = (
        events.exclude(status=AgentccWebhookEvent.DELIVERED)
        .exclude(may_be_in_a_send())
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


def _failed_with(event, exc):
    """Count an attempt that ended in ``exc``. True when the URL did not
    answer, did not resolve or was refused."""
    if isinstance(exc, WebhookCredentialStorageError):
        _failed_attempt(
            event,
            WEBHOOK_CREDENTIALS_UNAVAILABLE,
            timedelta(minutes=2 ** (event.attempts + 1)),
        )
        return False
    _failed_attempt(event, fixed_webhook_error(exc), _backoff(event))
    if isinstance(exc, (http_requests.RequestException, OSError, ValueError)):
        return True
    logger.error(
        "webhook_event_delivery_error",
        event_id=str(event.id),
        error=str(exc),
        exc_info=exc,
    )
    return False


def _answered_with(event, status_code):
    """Count an attempt that the receiver answered with ``status_code``."""
    event.last_response_code = status_code
    if 200 <= status_code < 300:
        event.attempts += 1
        event.last_attempt_at = timezone.now()
        event.status = AgentccWebhookEvent.DELIVERED
        event.last_error = ""
        event.next_retry_at = None
        return
    _failed_attempt(event, http_status_error(status_code), _backoff(event))
    if status_code in REDIRECT_STATUSES:
        # The same URL redirects the next time too.
        event.status = AgentccWebhookEvent.FAILED
        event.last_error = WEBHOOK_REDIRECTED
        event.next_retry_at = None


def _backoff(event):
    return timedelta(seconds=30 * 2**event.attempts)


class _Senders:
    """Posts the events of one ``deliver_webhook_events`` call side by side.

    Only the POSTs run on the pool's threads. Every database read and write
    stays on the calling thread."""

    def __init__(self, pool):
        self._pool = pool
        # Each webhook's events, oldest first. The webhook that waited longest
        # is first; after a POST it goes to the end.
        self._waiting: dict[Any, deque] = {}
        self._open: dict[Future, tuple[AgentccWebhookEvent, Any]] = {}
        # Webhooks whose URL did not answer, did not resolve or was refused in
        # this call: their other events wait for the next one.
        self._unreachable: set[Any] = set()
        self.delivered = 0
        self.failed = 0

    @property
    def busy(self):
        """The webhooks for which no more events are needed now."""
        open_ids = {event.webhook_id for event, _ in self._open.values()}
        return open_ids | self._waiting.keys() | self._unreachable

    def add(self, events):
        for event in events:
            self._waiting.setdefault(event.webhook_id, deque()).append(event)

    def start(self):
        """Open a POST for every waiting webhook that may have one now."""
        for webhook_id in list(self._waiting):
            if len(self._open) >= MAX_OPEN_POSTS:
                return
            if not self._may_open(webhook_id):
                continue
            events = self._waiting.pop(webhook_id)
            while events and webhook_id not in self._unreachable:
                if self._open_post(events.popleft()):
                    break
            if events and webhook_id not in self._unreachable:
                self._waiting[webhook_id] = events

    def _may_open(self, webhook_id):
        org_id = self._waiting[webhook_id][0].organization_id
        open_events = [event for event, _ in self._open.values()]
        of_org = sum(event.organization_id == org_id for event in open_events)
        return of_org < MAX_OPEN_POSTS_PER_ORG and all(
            event.webhook_id != webhook_id for event in open_events
        )

    def _open_post(self, event):
        """Claim ``event`` and open its POST. False when it gets none."""
        lease = _claim(event)
        if lease is None:
            return False
        webhook = event.webhook
        if not webhook or not webhook.is_active or webhook.deleted:
            event.status = AgentccWebhookEvent.DEAD_LETTER
            event.last_error = WEBHOOK_INACTIVE
            event.next_retry_at = None
            _record_attempt(event, lease)
            return False
        try:
            body, headers = _signed_request(event, read_delivery_material(webhook))
        except Exception as exc:  # noqa: BLE001 - one event never ends the run
            self._store(event, lease, unreachable=_failed_with(event, exc))
            return False
        self._open[self._pool.submit(_post, webhook.url, body, headers)] = event, lease
        return True

    def finish_some(self):
        """Wait until a POST ends, or LOOK_AGAIN_SECONDS, and store what ended.
        False when no POST is open."""
        if not self._open:
            return False
        done, _ = wait(
            self._open, timeout=LOOK_AGAIN_SECONDS, return_when=FIRST_COMPLETED
        )
        for post in done:
            event, lease = self._open.pop(post)
            unreachable = False
            try:
                _answered_with(event, post.result())
            except Exception as exc:  # noqa: BLE001 - one event never ends the run
                unreachable = _failed_with(event, exc)
            self._store(event, lease, unreachable=unreachable)
        return True

    def _store(self, event, lease, *, unreachable):
        if unreachable:
            self._unreachable.add(event.webhook_id)
            self._waiting.pop(event.webhook_id, None)
        _record_attempt(event, lease)
        if event.status == AgentccWebhookEvent.DELIVERED:
            self.delivered += 1
        else:
            self.failed += 1


def deliver_webhook_events(event_ids=None, org_id=None, limit=100, max_seconds=None):
    """Send up to ``limit`` events that are due: each webhook's oldest first,
    one after another, and the webhooks side by side. Every sender claims an
    event just before its POST, so overlapping calls never send one twice. Past
    ``max_seconds`` no further event is started."""
    started = time.monotonic()
    # Its receiver would take old news for new.
    expire_stale_pending_events(now=timezone.now(), org_id=org_id, event_ids=event_ids)
    queryset = _pending_events()
    if event_ids:
        queryset = queryset.filter(id__in=event_ids)
    if org_id:
        queryset = queryset.filter(organization_id=org_id)

    total = 0
    looked_at = None
    with ThreadPoolExecutor(MAX_OPEN_POSTS, thread_name_prefix="webhook-post") as pool:
        senders = _Senders(pool)
        while True:
            now = time.monotonic()
            if max_seconds is None or now - started <= max_seconds:
                if total < limit and (
                    looked_at is None or now - looked_at >= LOOK_AGAIN_SECONDS
                ):
                    looked_at = now
                    due = queryset.filter(
                        Q(next_retry_at__isnull=True)
                        | Q(next_retry_at__lte=timezone.now())
                    ).exclude(webhook_id__in=senders.busy)
                    events = _next_events(due, limit - total)
                    total += len(events)
                    senders.add(events)
                senders.start()
            if not senders.finish_some():
                break

    logger.info(
        "webhook_events_processed",
        delivered=senders.delivered,
        failed=senders.failed,
        total=total,
        immediate=bool(event_ids),
    )
    return {"delivered": senders.delivered, "failed": senders.failed}


# --- Gateway V2 additive helpers ---


WEBHOOK_INACTIVE = "Webhook is inactive or deleted"

WEBHOOK_TIMEOUT = "The webhook URL did not answer in time."

WEBHOOK_UNREACHABLE = "Could not connect to the webhook URL."

WEBHOOK_FAILED = "The request to the webhook URL failed."

WEBHOOK_HEADERS_INVALID = (
    "The webhook's saved headers are not a JSON object: enter them again."
)

WEBHOOK_REDIRECTED = "The webhook URL answered with a redirect. Save the final URL."

WEBHOOK_TLS_FAILED = "Could not make a secure (TLS) connection to the webhook URL."

# The words for each code that fixed_webhook_error saves; every other code of
# it reads as WEBHOOK_FAILED.
_CODE_MESSAGES = {
    "webhook_request_timeout": WEBHOOK_TIMEOUT,
    "webhook_connection_error": WEBHOOK_UNREACHABLE,
    "webhook_tls_error": WEBHOOK_TLS_FAILED,
    "webhook_too_many_redirects": WEBHOOK_REDIRECTED,
}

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
    """``last_error`` as a read shows it: a fixed message as saved; a code in
    words; a value saved before ALERT-ACCESS-1 round 2 as "HTTP <status>" when
    it began with one (the receiver's body dropped), else WEBHOOK_FAILED.
    Empty stays empty."""
    if not text or text in _PUBLIC_ERRORS:
        return text
    if text in _CODE_MESSAGES:
        return _CODE_MESSAGES[text]
    status = _HTTP_STATUS.match(text)
    return http_status_error(status.group(1)) if status else WEBHOOK_FAILED
