import hashlib
import hmac
import json
import re
import time
from collections import Counter, deque
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    as_completed,
    wait,
)
from contextlib import suppress
from datetime import timedelta
from typing import Any
from urllib.parse import urljoin

import requests as http_requests
import structlog
from django.core.cache import cache
from django.db import close_old_connections, connection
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
# A webhook whose last POST failed after at least this long is slow: it takes
# its place for up to TOTAL_POST_SECONDS, in every run. Slow webhooks get at most
# 6 of the 12 places, and 2 of the 4 of one organization, so that many of them
# leave room for the others.
SLOW_POST_SECONDS = 5
MAX_OPEN_POSTS_TO_SLOW = 6
MAX_OPEN_POSTS_TO_SLOW_PER_ORG = 2
# A webhook that gets no event for this long is no longer known as slow. It is
# only known in the cache: when that is away or empty, it is one of the others.
SLOW_FOR_SECONDS = 24 * 60 * 60
# While a POST is open, the run looks for newly due events this often: the next
# scheduled run only starts when this one has ended.
LOOK_AGAIN_SECONDS = 5
# One look reads at most this many events, and this many of one webhook. The
# run looks at a webhook again when it has sent them.
MAX_EVENTS_PER_LOOK = 500
MAX_EVENTS_PER_LOOK_AND_WEBHOOK = 20
# After an error a run tries this long to store the answers it has.
STORE_AGAIN_SECONDS = 10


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


def _next_events(queryset, of_one_webhook):
    """The next MAX_EVENTS_PER_LOOK events: each webhook's oldest one, then each
    one's second oldest, and so on up to ``of_one_webhook``, so a webhook with
    many events holds back no other.

    The order between webhooks is random, so none is always the last."""
    ids = list(
        queryset.annotate(
            turn=Window(
                RowNumber(),
                partition_by=[F("webhook_id")],
                order_by=[F("created_at").asc(), F("pk").asc()],
            )
        )
        .filter(turn__lte=of_one_webhook)
        .order_by("turn", Random())
        .values_list("pk", flat=True)[:MAX_EVENTS_PER_LOOK]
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


def _slow_key(webhook_id):
    return f"agentcc_webhook_slow:{webhook_id}"


def _known_as_slow(webhook_ids):
    """Those of the webhooks whose last POST failed slowly."""
    keys = {_slow_key(webhook_id): webhook_id for webhook_id in webhook_ids}
    try:
        return {keys[key] for key in cache.get_many(keys)}
    except Exception as exc:  # noqa: BLE001 - it only decides who goes first
        logger.warning("webhook_slow_state_unavailable", error=str(exc))
        return set()


def _keep_as_slow(webhook_id, slow):
    try:
        if slow:
            cache.set(_slow_key(webhook_id), 1, SLOW_FOR_SECONDS)
        else:
            cache.delete(_slow_key(webhook_id))
    except Exception as exc:  # noqa: BLE001 - it only decides who goes first
        logger.warning("webhook_slow_state_unavailable", error=str(exc))


class _Senders:
    """Posts the due events of one ``deliver_webhook_events`` call side by side.

    Only the POSTs run on the pool's threads. Every database read and write
    stays on the calling thread."""

    def __init__(self, pool, queryset, limit):
        self._pool = pool
        self._queryset = queryset
        self._limit = limit
        self._looked_at: float | None = None
        # Each webhook's events, oldest first. The webhook that waited longest
        # is first; after a POST it goes to the end.
        self._waiting: dict[Any, deque] = {}
        # The webhooks that had several events due when last looked at: there
        # may be more than were read.
        self._had_several: set[Any] = set()
        # How many events of each webhook this call has claimed.
        self._claimed: Counter = Counter()
        self._open: dict[Future, tuple[AgentccWebhookEvent, Any]] = {}
        self._opened_at: dict[Future, float] = {}
        # The attempts that ended and are not stored yet, and after an error
        # those that could not be stored.
        self._ended: deque[tuple[AgentccWebhookEvent, Any]] = deque()
        self._not_stored: deque[tuple[AgentccWebhookEvent, Any]] = deque()
        # Webhooks whose URL did not answer, did not resolve or was refused in
        # this call: their other events wait for the next one.
        self._unreachable: set[Any] = set()
        # Webhooks whose last POST failed slowly.
        self._slow: set[Any] = set()
        self.delivered = 0
        self.failed = 0

    @property
    def posting(self):
        return bool(self._open)

    @property
    def claimed(self):
        return self._claimed.total()

    def _busy(self):
        """The webhooks for which no more events are needed now."""
        open_ids = {event.webhook_id for event, _ in self._open.values()}
        at_limit = {pk for pk, count in self._claimed.items() if count >= self._limit}
        return open_ids | self._waiting.keys() | self._unreachable | at_limit

    def look(self):
        """Read the next due events. True when events are waiting for a POST.

        It looks at every webhook that is not busy, but only every
        LOOK_AGAIN_SECONDS and when there is nothing left to do. In between it
        looks at the webhooks that had several events and have sent those."""
        due = self._queryset.filter(
            Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=timezone.now())
        )
        now = time.monotonic()
        look_at_all = (
            self._looked_at is None or now - self._looked_at >= LOOK_AGAIN_SECONDS
        )
        if not look_at_all:
            sent_all = self._had_several - self._busy()
            if sent_all:
                self._read(due.filter(webhook_id__in=sent_all))
        if look_at_all or not (self._open or self._waiting):
            self._looked_at = now
            self._read(due.exclude(webhook_id__in=self._busy()))
            self._slow |= _known_as_slow(self._waiting)
        return bool(self._waiting)

    def _read(self, due):
        events = _next_events(due, min(MAX_EVENTS_PER_LOOK_AND_WEBHOOK, self._limit))
        self._had_several &= self._busy()
        for event in events:
            waiting = self._waiting.setdefault(event.webhook_id, deque())
            if waiting:
                self._had_several.add(event.webhook_id)
            if self._claimed[event.webhook_id] + len(waiting) < self._limit:
                waiting.append(event)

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
        if any(event.webhook_id == webhook_id for event in open_events):
            return False
        of_org = [event for event in open_events if event.organization_id == org_id]
        if len(of_org) >= MAX_OPEN_POSTS_PER_ORG:
            return False
        return webhook_id not in self._slow or (
            self._slow_among(open_events) < MAX_OPEN_POSTS_TO_SLOW
            and self._slow_among(of_org) < MAX_OPEN_POSTS_TO_SLOW_PER_ORG
        )

    def _slow_among(self, events):
        return sum(event.webhook_id in self._slow for event in events)

    def _open_post(self, event):
        """Claim ``event`` and open its POST. False when it gets none."""
        lease = _claim(event)
        if lease is None:
            return False
        self._claimed[event.webhook_id] += 1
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
            self._failed_with(event, exc)
            self._store(event, lease)
            return False
        # The pool takes nothing more once the process stops: the error ends the
        # run, and the event is due again when its claim ends.
        opened_at = time.monotonic()
        post = self._pool.submit(_post, webhook.url, body, headers)
        self._open[post] = event, lease
        self._opened_at[post] = opened_at
        return True

    def _failed_with(self, event, exc):
        if _failed_with(event, exc):
            self._unreachable.add(event.webhook_id)
            self._waiting.pop(event.webhook_id, None)

    def finish_some(self):
        """Wait until a POST ends, or LOOK_AGAIN_SECONDS, and store what ended."""
        done, _ = wait(
            self._open, timeout=LOOK_AGAIN_SECONDS, return_when=FIRST_COMPLETED
        )
        for post in done:
            self._end(post)
        while self._ended:
            self._store(*self._ended[0])
            self._ended.popleft()

    def _end(self, post):
        event, lease = self._open.pop(post)
        seconds = time.monotonic() - self._opened_at.pop(post)
        try:
            _answered_with(event, post.result())
        except Exception as exc:  # noqa: BLE001 - one event never ends the run
            self._failed_with(event, exc)
        self._ended.append((event, lease))
        slow = (
            event.status != AgentccWebhookEvent.DELIVERED
            and seconds >= SLOW_POST_SECONDS
        )
        if slow:
            self._slow.add(event.webhook_id)
            _keep_as_slow(event.webhook_id, True)
        elif event.webhook_id in self._slow:
            self._slow.discard(event.webhook_id)
            _keep_as_slow(event.webhook_id, False)

    def _store(self, event, lease):
        _record_attempt(event, lease)
        if event.status == AgentccWebhookEvent.DELIVERED:
            self.delivered += 1
        else:
            self.failed += 1

    def finish_after_error(self):
        """Store the result of every POST that ended or is still open. An event
        without a stored result is sent again, though its receiver has it."""
        self._store_what_can_be_stored()
        for post in as_completed(list(self._open)):
            # The first error is the one that is passed on.
            with suppress(BaseException):
                self._end(post)
            self._store_what_can_be_stored()
        give_up = time.monotonic() + STORE_AGAIN_SECONDS
        while self._not_stored and time.monotonic() < give_up:
            time.sleep(1)
            for _ in range(len(self._not_stored)):
                self._ended.append(self._not_stored.popleft())
                self._store_what_can_be_stored()
                if time.monotonic() >= give_up:
                    break
        for event, _ in self._not_stored:
            logger.error("webhook_event_result_not_stored", event_id=str(event.id))

    def _store_what_can_be_stored(self):
        while self._ended:
            event, lease = self._ended.popleft()
            try:
                # The error may have been the end of the database connection.
                if not connection.in_atomic_block:
                    close_old_connections()
                self._store(event, lease)
            except Exception as exc:  # noqa: BLE001 - the first error is passed on
                logger.warning(
                    "webhook_event_result_waits", event_id=str(event.id), error=str(exc)
                )
                self._not_stored.append((event, lease))


def deliver_webhook_events(event_ids=None, org_id=None, limit=100, max_seconds=None):
    """Send the events that are due, at most ``limit`` of each webhook: its
    oldest first, one after another, and the webhooks side by side. Every sender
    claims an event just before its POST, so overlapping calls never send one
    twice. Past ``max_seconds`` no further event is started."""
    started = time.monotonic()
    # Its receiver would take old news for new.
    expire_stale_pending_events(now=timezone.now(), org_id=org_id, event_ids=event_ids)
    queryset = _pending_events()
    if event_ids:
        queryset = queryset.filter(id__in=event_ids)
    if org_id:
        queryset = queryset.filter(organization_id=org_id)

    with ThreadPoolExecutor(MAX_OPEN_POSTS, thread_name_prefix="webhook-post") as pool:
        senders = _Senders(pool, queryset, limit)
        try:
            while True:
                found = False
                if max_seconds is None or time.monotonic() - started <= max_seconds:
                    found = senders.look()
                    senders.start()
                if senders.posting:
                    senders.finish_some()
                elif not found:
                    break
        except BaseException:
            senders.finish_after_error()
            raise

    logger.info(
        "webhook_events_processed",
        delivered=senders.delivered,
        failed=senders.failed,
        total=senders.claimed,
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
