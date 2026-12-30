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
    wait,
)
from contextlib import suppress
from datetime import timedelta
from functools import partial
from typing import Any
from urllib.parse import urljoin

import requests as http_requests
import structlog
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.db.models import F, Q, Window
from django.db.models.functions import Random, RowNumber
from django.utils import timezone
from urllib3.util import parse_url

from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.services.url_safety import (
    WEBHOOK_PRIVATE_URL_ERROR,
    WEBHOOK_UNRESOLVABLE_URL_ERROR,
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
# A POST that fails after at least this long is a slow failure: it held its place
# for up to TOTAL_POST_SECONDS and brought nothing.
SLOW_POST_SECONDS = 5
# The most POSTs that are open to the slow webhooks, and to those with this many slow
# failures in a row or more. So the webhooks that work keep half of the places, and
# URLs that never answer leave some of the other half to those that work again.
# In one organization the row alone decides, from the first failure on.
SLOW_LIMITS = (
    # in a row, open, open for one organization
    (1, 6, 3),
    (5, 4, 2),
)
# A slow webhook is one with a slow failure in SLOW_LATELY_SECONDS and one in
# SLOW_ONE_IN or more among its last SLOW_LOOKS_BACK POSTs.
SLOW_LOOKS_BACK = 16
SLOW_ONE_IN = 4
SLOW_LATELY_SECONDS = 10 * 60
# The slow failures of a webhook that gets no event for this long are forgotten.
# They are only kept in the cache: without it a run knows those it saw itself.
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


REQUEST_TIMEOUT_ERROR = "webhook_request_timeout"


def fixed_webhook_error(exc: Exception) -> str:
    """Map a webhook delivery or validation exception to a fixed error code.

    Never returns raw exception text, which can echo the target URL, query
    string, credentials, or upstream response details.
    """
    if str(exc) == WEBHOOK_UNRESOLVABLE_URL_ERROR:
        return WEBHOOK_UNRESOLVABLE_URL_ERROR
    if isinstance(exc, (http_requests.Timeout, TimeoutError)):
        return REQUEST_TIMEOUT_ERROR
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
            return str(exc)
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


# What a delivered request event keeps for an organization that stores no
# gateway logs.
_UNSTORED_EVENT_FIELDS = ("event", "request_id")


class _DeliveredPayloads:
    """Cuts the payload of a delivered event down to what is kept of it.

    An organization whose gateway log storage is off gets its webhooks, but the
    details of its requests are kept only until they are delivered: the event
    then keeps its type, the request ID, its status and its times. An event that
    could not be delivered keeps them, since it can be sent again from the
    console.
    """

    def __init__(self):
        self._stores_logs = {}

    def cut(self, event):
        if (
            event.status == AgentccWebhookEvent.DELIVERED
            and isinstance(event.payload, dict)
            and "request_id" in event.payload
            and not self._org_stores_logs(event.organization_id)
        ):
            event.payload = {
                field: event.payload[field]
                for field in _UNSTORED_EVENT_FIELDS
                if field in event.payload
            }

    def _org_stores_logs(self, org_id):
        if org_id not in self._stores_logs:
            from agentcc.services.config_push import resolve_org_log_storage_mode

            self._stores_logs[org_id] = resolve_org_log_storage_mode(org_id) != "off"
        return self._stores_logs[org_id]


def _record_attempt(event, lease):
    """Store the outcome of a claimed event's attempt. Nothing is stored when
    the claim ran out and another sender took the event."""
    changes = {
        "status": event.status,
        "attempts": event.attempts,
        "last_attempt_at": event.last_attempt_at,
        "last_response_code": event.last_response_code,
        "last_error": event.last_error,
        "next_retry_at": event.next_retry_at,
        "updated_at": timezone.now(),
    }
    if event.status == AgentccWebhookEvent.DELIVERED:
        # _DeliveredPayloads may have cut it.
        changes["payload"] = event.payload
    _pending_events().filter(pk=event.pk, next_retry_at=lease).update(**changes)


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


def _origin(url: str) -> tuple[str, str, int] | None:
    """The scheme, host and port of ``url``, or None when it has no http(s) origin.

    urllib3 reads the URL because requests connects to the host it finds:
    ``urlsplit`` finds another one in ``https://a.example\\@b.example/``."""
    try:
        parsed = parse_url(url)
    except ValueError:
        return None
    # parse_url has put the scheme and the host in lower case.
    default_port = {"http": 80, "https": 443}.get(parsed.scheme or "")
    if not parsed.scheme or not parsed.host or default_port is None:
        return None
    port = default_port if parsed.port is None else parsed.port
    return parsed.scheme, parsed.host, port


def _same_origin(url: str, target: str) -> bool:
    """Whether both have the same scheme, host and port. A URL without an origin
    is never the same, and http to https is another origin."""
    origin = _origin(url)
    return origin is not None and origin == _origin(target)


def post_to_webhook(http: Any, url, body, headers, timeout):
    """POST over ``http``, a build_ssrf_safe_session, which checks the address of
    every hop, and return the final status code.

    Only 307 and 308 redirects are followed: they repeat the POST. The others
    turn it into a GET without a body, which would look delivered."""
    # Without a target requests follows nothing and reads no redirect body.
    http.get_redirect_target = lambda resp: None
    for _ in range(MAX_REDIRECTS + 1):
        resp = http.post(
            url,
            data=body,
            headers=headers,
            timeout=timeout,
            # Only the status is used, so the body is never read.
            stream=True,
        )
        resp.close()
        if resp.status_code not in (307, 308) or not resp.headers.get("Location"):
            break
        target = urljoin(url, resp.headers["Location"])
        if _same_origin(url, target):
            # As requests does: a cookie is for the first URL only.
            headers = {k: v for k, v in headers.items() if k.lower() != "cookie"}
        else:
            # The saved headers and the signature are for the webhook's own
            # origin: any of them can be a credential, whatever its name.
            headers = {k: v for k, v in headers.items() if k.lower() == "content-type"}
        url = target
    return resp.status_code


def _post(url, body, headers):
    """POST and return the final status code, within TOTAL_POST_SECONDS."""
    deadline = time.monotonic() + TOTAL_POST_SECONDS
    look_up_before_deadline(
        partial(
            ensure_public_http_url,
            unresolvable_message=WEBHOOK_UNRESOLVABLE_URL_ERROR,
        ),
        (url, WEBHOOK_PRIVATE_URL_ERROR),
        deadline,
    )
    http: Any = build_ssrf_safe_session(
        WEBHOOK_PRIVATE_URL_ERROR,
        deadline=deadline,
        unresolvable_message=WEBHOOK_UNRESOLVABLE_URL_ERROR,
    )
    try:
        return post_to_webhook(http, url, body, headers, POST_TIMEOUT_SECONDS)
    finally:
        http.close()


def _timed_post(url, body, headers):
    """What _post returned or raised, and the seconds it took."""
    started = time.monotonic()
    try:
        answer = _post(url, body, headers)
    except Exception as exc:  # noqa: BLE001 - the run's own thread looks at it
        answer = exc
    return answer, time.monotonic() - started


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
    return f"agentcc_webhook_slow_failures:{webhook_id}"


class _SlowFailures:
    """Which of each webhook's last SLOW_LOOKS_BACK POSTs were slow failures, and
    when the last one was.

    A webhook that ends one request late now and then is not a slow one, however
    often it gets events: a quarter of its last POSTs have to be. The runs share this
    in the cache. It only decides who goes first: after an error of the cache a run
    goes on with what it saw and asks no more."""

    _SLOW, _OTHER = "x", "."

    def __init__(self):
        # By webhook: a letter for each POST, the newest last, and when the last
        # slow failure ended.
        self._known: dict[Any, tuple[str, float]] = {}
        self._changed: set[Any] = set()
        self.cache_is_away = False

    def in_a_row(self, webhook_id):
        posts, _ = self._known.get(webhook_id, ("", 0))
        return len(posts) - len(posts.rstrip(self._SLOW))

    def of(self, webhook_id):
        """Those in a row when they are many, else 1 for a slow webhook and 0 for
        any other."""
        in_a_row = self.in_a_row(webhook_id)
        if in_a_row >= SLOW_LIMITS[-1][0]:
            return in_a_row
        posts, last = self._known.get(webhook_id, ("", 0))
        often = 0 < len(posts) <= posts.count(self._SLOW) * SLOW_ONE_IN
        lately = timezone.now().timestamp() - last < SLOW_LATELY_SECONDS
        return int(often and lately)

    def count(self, webhook_id, slow_failure):
        known = posts, last = self._known.get(webhook_id, ("", 0))
        posts += self._SLOW if slow_failure else self._OTHER
        if slow_failure:
            last = timezone.now().timestamp()
        self._known[webhook_id] = posts[-SLOW_LOOKS_BACK:], last
        # So one that always works is written to the cache a few times only.
        if self._known[webhook_id] != known:
            self._changed.add(webhook_id)

    def read(self, webhook_ids):
        keys = {pk: _slow_key(pk) for pk in webhook_ids}
        kept = self._ask("get_many", keys.values())
        if kept is not None:
            for pk, key in keys.items():
                self._known[pk] = tuple(kept.get(key, ("", 0)))

    def assume(self, webhook_ids):
        """Take webhooks of which nothing is known for slow ones."""
        for pk in webhook_ids:
            if pk not in self._known:
                self._known[pk] = self._SLOW, timezone.now().timestamp()

    def keep(self):
        changed = {_slow_key(pk): self._known[pk] for pk in self._changed}
        self._changed.clear()
        if changed:
            self._ask("set_many", changed, SLOW_FOR_SECONDS)

    def _ask(self, call, *args):
        if self.cache_is_away:
            return None
        try:
            return getattr(cache, call)(*args)
        except Exception as exc:  # noqa: BLE001 - it only decides who goes first
            self.cache_is_away = True
            logger.warning("webhook_slow_failures_unavailable", error=str(exc))
            return None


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
        # The seconds that the POSTs of each webhook took in this call.
        self._used: Counter = Counter()
        # The webhooks that had several events due when last looked at: there
        # may be more than were read.
        self._had_several: set[Any] = set()
        # How many events of each webhook this call has claimed.
        self._claimed: Counter = Counter()
        self._open: dict[Future, tuple[AgentccWebhookEvent, Any]] = {}
        # The attempts that ended and are not stored yet, and after an error
        # those that could not be stored.
        self._ended: deque[tuple[AgentccWebhookEvent, Any]] = deque()
        self._not_stored: deque[tuple[AgentccWebhookEvent, Any]] = deque()
        # Webhooks whose URL did not answer, did not resolve or was refused in
        # this call: their other events wait for the next one.
        self._unreachable: set[Any] = set()
        self._slow_failures = _SlowFailures()
        self._payloads = _DeliveredPayloads()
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
            self._slow_failures.read(self._waiting)
            if self._slow_failures.cache_is_away:
                self._slow_failures.assume(
                    self._queryset.filter(
                        webhook_id__in=list(self._waiting),
                        last_error=REQUEST_TIMEOUT_ERROR,
                    )
                    .order_by()
                    .values_list("webhook_id", flat=True)
                    .distinct()
                )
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
        """Open a POST for every waiting webhook that may have one now.

        The one whose POSTs took the least time so far goes first, and of several
        the one that waited longest. In turn, a receiver that needs almost five
        seconds would get fifty times the time of a quick one, and the events of
        the quick one would pile up behind a dozen of them."""
        may_open = self._who_may_open()
        for webhook_id in sorted(self._waiting, key=self._used.__getitem__):
            if len(self._open) >= MAX_OPEN_POSTS:
                return
            if not may_open(webhook_id):
                continue
            events = self._waiting.pop(webhook_id)
            while events and webhook_id not in self._unreachable:
                if self._open_post(events.popleft()):
                    may_open = self._who_may_open()
                    break
            if events and webhook_id not in self._unreachable:
                self._waiting[webhook_id] = events

    def _who_may_open(self):
        """Says of a waiting webhook whether it may have a POST beside those that are
        open now. They are counted once: many webhooks can wait."""
        of, in_a_row = self._slow_failures.of, self._slow_failures.in_a_row
        open_ids: set[Any] = set()
        of_org: Counter = Counter()
        slow: Counter = Counter()
        slow_of_org: Counter = Counter()
        for event, _ in self._open.values():
            pk, org_id = event.webhook_id, event.organization_id
            open_ids.add(pk)
            of_org[org_id] += 1
            for at_least, _limit, _limit_of_org in SLOW_LIMITS:
                slow[at_least] += of(pk) >= at_least
                slow_of_org[org_id, at_least] += in_a_row(pk) >= at_least

        def may_open(webhook_id):
            org_id = self._waiting[webhook_id][0].organization_id
            if webhook_id in open_ids or of_org[org_id] >= MAX_OPEN_POSTS_PER_ORG:
                return False
            many, row = of(webhook_id), in_a_row(webhook_id)
            return all(
                (many < at_least or slow[at_least] < limit)
                and (row < at_least or slow_of_org[org_id, at_least] < limit_of_org)
                for at_least, limit, limit_of_org in SLOW_LIMITS
            )

        return may_open

    def _open_post(self, event):
        """Claim ``event`` and open its POST. False when it gets none."""
        lease = _claim(event)
        if lease is None:
            return False
        self._claimed[event.webhook_id] += 1
        # Re-read the webhook row from DB so a disable or soft-delete mid-run
        # stops queued events from being posted using stale look() state.
        webhook = (
            AgentccWebhook.no_workspace_objects.filter(pk=event.webhook_id).first()
            if event.webhook_id
            else None
        )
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
        post = self._pool.submit(_timed_post, webhook.url, body, headers)
        self._open[post] = event, lease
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
        self._slow_failures.keep()

    def _end(self, post):
        event, lease = self._open.pop(post)
        answer, seconds = post.result()
        self._used[event.webhook_id] += seconds
        try:
            if isinstance(answer, Exception):
                raise answer
            _answered_with(event, answer)
        except Exception as exc:  # noqa: BLE001 - one event never ends the run
            self._failed_with(event, exc)
        self._ended.append((event, lease))
        failed = event.status != AgentccWebhookEvent.DELIVERED
        self._slow_failures.count(
            event.webhook_id, failed and seconds >= SLOW_POST_SECONDS
        )

    def _store(self, event, lease):
        self._payloads.cut(event)
        _record_attempt(event, lease)
        if event.status == AgentccWebhookEvent.DELIVERED:
            self.delivered += 1
        else:
            self.failed += 1

    def finish_after_error(self):
        """Store the result of every POST that ended or is still open. An event
        without a stored result is sent again, though its receiver has it."""
        self._store_what_can_be_stored()
        while self._open:
            done, _ = wait(self._open, return_when=FIRST_COMPLETED)
            for post in done:
                # The first error is the one that is passed on.
                with suppress(BaseException):
                    self._end(post)
            self._store_what_can_be_stored()
        give_up = time.monotonic() + STORE_AGAIN_SECONDS
        while self._not_stored and time.monotonic() < give_up:
            time.sleep(1)
            self._store_what_can_be_stored()
        for event, _ in self._not_stored:
            logger.error("webhook_event_result_not_stored", event_id=str(event.id))

    def _store_what_can_be_stored(self):
        """Try once to store each answer, those that were refused before last.
        After a second the others wait for the next time: the database may hang."""
        until = time.monotonic() + 1
        self._ended.extend(self._not_stored)
        self._not_stored.clear()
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
            if time.monotonic() >= until:
                self._not_stored.extendleft(reversed(self._ended))
                self._ended.clear()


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

    oldest_pending_at = (
        queryset.order_by("created_at").values_list("created_at", flat=True).first()
    )
    oldest_pending_age_seconds = (
        max(0.0, round((timezone.now() - oldest_pending_at).total_seconds(), 3))
        if oldest_pending_at is not None
        else None
    )

    logger.info(
        "webhook_events_processed",
        delivered=senders.delivered,
        failed=senders.failed,
        total=senders.claimed,
        immediate=bool(event_ids),
        oldest_pending_age_seconds=oldest_pending_age_seconds,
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
    REQUEST_TIMEOUT_ERROR: WEBHOOK_TIMEOUT,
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
        WEBHOOK_UNRESOLVABLE_URL_ERROR,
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
