"""Settlement drain: the gateway's per-org outbox into the managed credit ledger.

Every 30 seconds (``tfc/temporal/schedules/agentcc_managed.py``) the drain
reads each org's ``mc:{<org>}:outbox`` stream through the consumer group
``django-settlement`` and handles each ``managed-settlement-v1`` or ``-v2``
record, and each managed tool call's settlement (a spend with ``product=tool``):

- ``spend``: one ledger entry through BL-LEDGER-2A's
  ``settle_spend(record, workspace_id=...)``, keyed ``spend:<request_id>``, so
  a redelivered record writes nothing. Workspace attribution prefers the
  record, then the org-scoped reservation, then the request log. A managed capability call
  settles one record per attempt (``<request_id>.<n>``), passed on as sent. A
  spend whose ``markup_bps`` is not the catalog markup
  (``expected_markup_bps``, invariant I10) is still settled, because the
  gateway already charged it, and is logged as an error and counted.
- every model spend is keyed ``spend:<request_id>`` whatever its label (the
  gateway labels all records v1 and puts the v2 fields on them): one request id
  is one dispatch, so the same request id twice books once, and a redelivery
  with another amount is a conflict (dead-lettered). An internal-service
  idempotency key is never a merge key: two request ids under one key are two
  billable calls, flagged ``managed_settlement_same_key_new_dispatch``.
- a tool spend: keyed ``tool:<org>:<idempotency_key>``, ``source_kind=tool_call``
  with its own product, dimension, quantity and unit, beside its request's model
  call. ``charge_state`` and ``platform_loss_micros`` are kept as compact JSON in
  the entry's ``note``. A tool call has no FA reservation or settlement receipt.
- ``void``: a durable receipt, never a wallet entry. Both kinds close any
  matching SENT/LINKED/UNKNOWN reservation in the same transaction before ack.
- anything else (a ``product=tool`` record that is not a spend, a tool record without ``ts_ms``;
  a model spend replayed without ``ts_ms`` books at its stream-entry time), or a spend the ledger refuses for any
  reason: moved to ``mc:{<org>}:dead`` with a reason code (never record values),
  so it never holds back the org's later spends. A database that is unreachable is not the record's fault: the run
  stops and the entry stays pending.

The spend's usage event is the ledger's, not the drain's: ``settle_spend``
writes the ``gateway_managed_spend`` ``UsageEventLog`` row in the same
transaction as the entry (event id ``uuid5(NAMESPACE_URL, "agentcc:spend:" +
request_id)``, already rated to the entry, I1), so the drain never emits one.

An entry is acknowledged only after its ledger write committed. One left
pending by a crash or a transient failure is retried once its backoff has
passed (``retry_backoff_ms`` of its delivery count: 30 s, doubling, at most 15
minutes). At the start of each run every org's outbox lag and dead-letter
stream are checked (``managed_settlement_lag_exceeded``,
``managed_settlement_dead_letter``: one alarm per org per run), and an evicting
Redis raises ``managed_settlement_redis_evictable``. A dedicated billing Redis
(``AGENTCC_BILLING_REDIS_URL``, or ``AGENTCC_BILLING_REDIS_REQUIRED``) that
evicts stops the run (``BillingRedisEvictableError``); the shared ``REDIS_URL``
fallback of a single-host install, whose Redis also holds caches, is alarmed
about (at most once per ``ALARM_TTL_S``) and still drained. After
each org's pass its stream is trimmed to about 7 days, never past an entry that
is pending or not yet delivered. Last, every org the gateway found without an
account hash (``mc:needs_push``) is re-pushed, after this run's spend is in the
ledger so the pushed floor includes it. Money never depends on the request log.

Operator note (dead stream and the pushed floor): the floor pushed to the
gateway is the booked spend plus the billed amount of every spend record parked
in ``mc:{<org>}:dead`` (``dead_lettered_spend_micros``). A record parked as
permanently invalid (for example ``workspace_missing`` or ``ts_ms_required``)
can never be booked and keeps counting in the floor until an operator deletes
it from the dead stream. That is the safe direction: the floor is higher than
the booked spend by that record, so the org's cap is never passed. Retry
(``retry_managed_dead_letter``) the records that can be booked and delete the
ones that cannot, to release their amount.
"""

import os
import random
import re
import time
import uuid
from dataclasses import asdict, dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import redis
import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DataError, InterfaceError, OperationalError, transaction

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from ee.usage.models.managed_credits import ManagedCreditAccount, ManagedCreditEntry
from ee.usage.models.managed_reservations import (
    ManagedReservation,
    ManagedSettlementReceipt,
)
from ee.usage.services.gateway_metered_ledger import (
    close_from_receipt,
    reservation_match,
)
from ee.usage.services.managed_credits import (
    SHAPE_TOOL,
    InvalidSettlementRecord,
    ManagedCreditError,
    _record_int,
    ensure_account_pushed,
    settle_spend,
    settlement_shape,
)
from tfc.ee_loader import is_cloud_env
from tfc.logging.sentry import capture_message

logger = structlog.get_logger(__name__)

# Set once this process has said that its self-hosted install has no billing
# Redis (_report_shared_fallback).
_shared_fallback_warned = False

GROUP = "django-settlement"
CONSUMER = "django-drain"
OUTBOX_ORGS = "mc:outbox_orgs"
NEEDS_PUSH = "mc:needs_push"
BATCH = 500
# Retry backoff of a pending entry, from its delivery count: 30 s after the
# first delivery, doubling, at most 15 minutes. A transient failure (database
# or Redis unreachable) leaves the entry pending, and it is reclaimed only once
# it has been idle that long; only a ledger refusal dead-letters a record.
RETRY_BASE_MS = 30_000
RETRY_CAP_MS = 900_000
# An entry idle this long is past its backoff for its first four deliveries
# (kept for callers that age an entry past the reclaim threshold).
CLAIM_IDLE_MS = 300_000
# Alarms, checked for every org at the start of each run (ids and counts only).
LAG_ALERT_S = 900
DEAD_ALERT_AGE_S = 900
DEAD_ALERT_DEPTH = 50
# One alarm per org and kind per window (SET NX EX), so a standing condition
# does not page every 30 s run.
ALARM_TTL_S = 900
# Dead-letter reasons are codes: the ledger's refusal texts echo record values.
_REASON_CODES = frozenset(
    {
        "workspace_missing",
        "workspace_invalid",
        "request_identity_invalid",
        "dispatch_identity_invalid",
        "reservation_identity_conflict",
        "settlement_receipt_conflict",
        "void_has_billed_amount",
    }
)
RETAIN_MS = 7 * 24 * 3600 * 1000
PUSH_BATCH = 100
# The schedule fires every 30 s and skips a run while one is still going.
RUN_DEADLINE_S = 25.0
# Fields a dead-lettered record gains; managed-settlement-v1 has neither.
DEAD_ERROR = "drain_error"
DEAD_SOURCE = "outbox_id"
_ERROR_CHARS = 500
# Gateway managed model usage is pass-through (0% = 0 bps); any nonzero gateway
# markup is flagged as drift unless explicitly configured via
# AGENTCC_MANAGED_MARKUP_BPS.
DEFAULT_MARKUP_BPS = 0
# A managed capability attempt's request id is <request_id>.<n>.
_ATTEMPT_SUFFIX = re.compile(r"^(?P<base>.+)\.\d+$")
# The database is down or the connection was lost: retry the record later.
_DATABASE_UNAVAILABLE = (OperationalError, InterfaceError)
# Record-level refusals: malformed or conflicting record payloads that can never
# succeed on retry. Other DB errors (e.g. IntegrityError, ProgrammingError,
# InternalError) and unexpected exceptions leave the entry pending.
_RECORD_REFUSALS = (
    ManagedCreditError,
    ValidationError,
    DataError,
    OverflowError,
    ValueError,
)


def outbox_key(org_id: str) -> str:
    return f"mc:{{{org_id}}}:outbox"


def dead_key(org_id: str) -> str:
    return f"mc:{{{org_id}}}:dead"


def retry_backoff_ms(times_delivered: int) -> int:
    """How long an entry delivered ``times_delivered`` times waits before a retry."""
    exponent = min(max(int(times_delivered), 1) - 1, 16)
    return min(RETRY_BASE_MS << exponent, RETRY_CAP_MS)


def booked_idempotency_keys(org_id: str, keys) -> set[str]:
    """The subset of ``keys`` (settlement event keys) already booked as a spend
    in ``org_id``: a tool call's ``source_ref``, or a v2 model spend's key. Never
    another org's keys."""
    keys = {key for key in keys if isinstance(key, str) and key}
    if not keys:
        return set()
    try:
        org_id = str(uuid.UUID(str(org_id)))
    except ValueError:
        return set()
    spends = ManagedCreditEntry.objects.filter(
        organization_id=org_id, kind=ManagedCreditEntry.Kind.SPEND
    )
    tools = spends.filter(source_kind="tool_call", source_ref__in=keys).values_list(
        "source_ref", flat=True
    )
    # A model spend is keyed by its request id; the gateway's internal-service
    # key of a settled call rides on its receipt (dispatch_id).
    models = ManagedSettlementReceipt.objects.filter(
        organization_id=org_id,
        dispatch_id__in=keys,
        kind="spend",
        entry__isnull=False,
    ).values_list("dispatch_id", flat=True)
    return set(tools) | set(models)


def expected_markup_bps() -> int:
    """The markup every gateway SPEND entry must carry (invariant I10)."""
    return int(getattr(settings, "AGENTCC_MANAGED_MARKUP_BPS", DEFAULT_MARKUP_BPS))


def _workspace_id(org_id: str, record) -> str | None:
    """Trusted record, org-scoped reservation, then the org-scoped request log."""
    from agentcc.models.request_log import AgentccRequestLog

    fields = record if isinstance(record, dict) else {"request_id": record}
    request_id = fields.get("request_id")
    workspace_id = fields.get("workspace_id")
    reservation = ManagedReservation.objects.filter(
        reservation_match(
            gateway_request_id=request_id, dispatch_id=fields.get("idempotency_key")
        ),
        organization_id=org_id,
    ).first()
    if workspace_id:
        # The gateway only syntax-checks this hint. Use it when it is one of the
        # org's workspaces. A hint that does not resolve on a reserved FA call is
        # an integrity failure (refused, dead-lettered); on a record with no
        # reservation it is ignored and the request log decides.
        try:
            if Workspace.no_workspace_objects.filter(
                pk=workspace_id, organization_id=org_id
            ).exists():
                return str(workspace_id)
        except (ValidationError, ValueError, TypeError):
            pass
        if reservation:
            raise ValueError("workspace_invalid")
        logger.warning(
            "managed_settlement_workspace_hint_unresolved",
            org_id=str(org_id),
            request_id=request_id,
        )
    elif reservation:
        return str(reservation.workspace_id)
    if not isinstance(request_id, str) or not request_id:
        return None
    request_ids = [request_id]
    attempt = _ATTEMPT_SUFFIX.match(request_id)
    if attempt:
        request_ids.append(attempt.group("base"))
    workspace_ids = (
        AgentccRequestLog.no_workspace_objects.filter(
            organization_id=org_id,
            request_id__in=request_ids,
            workspace__isnull=False,
        )
        .order_by("created_at")
        .values_list("workspace_id", flat=True)
    )
    found = workspace_ids.first()
    return str(found) if found else None


@dataclass
class DrainCounts:
    orgs: int = 0
    org_errors: int = 0
    settled: int = 0
    redelivered: int = 0
    voids: int = 0
    dead: int = 0
    markup_drift: int = 0
    same_key_new_dispatch: int = 0
    backing_off: int = 0
    lag_alarms: int = 0
    dead_alarms: int = 0
    trimmed: int = 0
    pushed: int = 0
    push_failed: int = 0
    push_unknown_org: int = 0


class BillingRedisConfigError(RuntimeError):
    """Raised when the managed-settlement billing Redis is unset or misconfigured."""


class BillingRedisEvictableError(BillingRedisConfigError):
    """Raised when the billing Redis uses an evicting maxmemory-policy."""


def _normalized_redis_target(url: str) -> tuple[str, str, int, str]:
    """Normalize a Redis URL to (scheme, host, port, db) for equivalence checks."""
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme == "unix":
        return (scheme, "", 0, parsed.path)
    host = (parsed.hostname or "").lower()
    port = parsed.port or (6379 if scheme in ("redis", "rediss") else 0)
    db = parsed.path.strip("/") or "0"
    return (scheme, host, port, db)


def _redis_url_with_db(url: str, db: int) -> str:
    """Return ``url`` targeting Redis database ``db`` when scheme is redis(s)."""
    parsed = urlsplit(url.strip())
    if parsed.scheme.lower() not in ("redis", "rediss"):
        return url
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() != "db"
    ]
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            f"/{db}",
            urlencode(query_pairs),
            parsed.fragment,
        )
    )


def _report_shared_fallback() -> None:
    """Log that the drain uses ``REDIS_URL`` because no billing Redis is set.

    On Cloud the setting is missing by mistake: an error on every run until it is
    there. A self-hosted install runs one Redis on purpose: one warning per
    process, not one per run. Cloud is what ``CLOUD_DEPLOYMENT`` names, so a Cloud
    process whose deployment secret is wrong still logs the error.
    """
    global _shared_fallback_warned  # noqa: PLW0603 - said once per process
    event = "managed_settlement_billing_redis_unconfigured_fallback"
    if is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""):
        logger.error(event)
    elif not _shared_fallback_warned:
        _shared_fallback_warned = True
        logger.warning(event)


def billing_redis_url() -> str:
    """Return the dedicated billing Redis URL, or the shared one when it is unset."""
    url = (getattr(settings, "AGENTCC_BILLING_REDIS_URL", "") or "").strip()
    shared = (getattr(settings, "REDIS_URL", "") or "").strip()
    required = bool(getattr(settings, "AGENTCC_BILLING_REDIS_REQUIRED", False))
    if not url:
        if required or not shared:
            logger.error("managed_settlement_billing_redis_unconfigured")
            raise BillingRedisConfigError(
                "AGENTCC_BILLING_REDIS_URL must be configured for managed settlement."
            )
        _report_shared_fallback()
        raw_gw_db = (os.getenv("AGENTCC_REDIS_DB") or "").strip()
        if raw_gw_db:
            try:
                gw_db = int(raw_gw_db)
            except ValueError:
                gw_db = -1
            if gw_db >= 0:
                return _redis_url_with_db(shared, gw_db)
        return shared
    allow_shared = bool(getattr(settings, "AGENTCC_BILLING_REDIS_ALLOW_SHARED", False))
    if (
        shared
        and _normalized_redis_target(url) == _normalized_redis_target(shared)
        and not allow_shared
    ):
        logger.error("managed_settlement_billing_redis_shared")
        raise BillingRedisConfigError(
            "AGENTCC_BILLING_REDIS_URL must not point to Django's shared REDIS_URL."
        )
    return url


def enforce_billing_redis_noeviction() -> bool:
    """True when the billing Redis must be ``noeviction`` or the drain refuses.

    Enforced for a dedicated billing Redis (``AGENTCC_BILLING_REDIS_URL`` set to a
    target other than ``REDIS_URL``) and whenever ``AGENTCC_BILLING_REDIS_REQUIRED``
    is on. The shared ``REDIS_URL`` fallback is not enforced: on a single-host
    install that Redis also holds caches and evicts by design, and refusing there
    would stop settlement altogether. Pure: no logging, never raises."""
    if bool(getattr(settings, "AGENTCC_BILLING_REDIS_REQUIRED", False)):
        return True
    url = (getattr(settings, "AGENTCC_BILLING_REDIS_URL", "") or "").strip()
    if not url:
        return False
    shared = (getattr(settings, "REDIS_URL", "") or "").strip()
    if not shared:
        return True
    try:
        return _normalized_redis_target(url) != _normalized_redis_target(shared)
    except ValueError:
        return True  # an unparsable URL is not the shared one


def drain_managed_settlements(
    client: redis.Redis | None = None, *, deadline_s: float = RUN_DEADLINE_S
) -> dict[str, int]:
    """Run the drain once; return what it did.

    ``client`` defaults to the dedicated billing Redis (``AGENTCC_BILLING_REDIS_URL``).
    It needs ``decode_responses=True``. An org's pass stops reading at ``deadline_s``
    after its first batch; orgs not reached are drained by the next run.
    """
    # Each entry commits in a durable block before it is acknowledged; inside a
    # caller's transaction that block raises, so check before reading anything.
    with transaction.atomic(durable=True):
        pass
    own_client = client is None
    active_client = (
        redis.Redis.from_url(billing_redis_url(), decode_responses=True)
        if client is None
        else client
    )
    run = _Run(active_client, deadline=time.monotonic() + deadline_s)
    try:
        run.check_redis_policy()
        run.check_alarms()
        run.drain_outboxes()
        run.service_needs_push()
    finally:
        if own_client:
            active_client.close()
    counts = asdict(run.counts)
    logger.info("managed_settlement_drain_completed", **counts)
    return counts


class _Run:
    """One drain run over one Redis connection."""

    def __init__(
        self,
        client: redis.Redis,
        *,
        deadline: float,
        enforce_noeviction: bool | None = None,
        replace_dead_id: str | None = None,
    ):
        self.client = client
        self.deadline = deadline
        self.enforce_noeviction = (
            enforce_billing_redis_noeviction()
            if enforce_noeviction is None
            else enforce_noeviction
        )
        self.counts = DrainCounts()
        self.markup_bps = expected_markup_bps()
        self._orgs: list[str] | None = None
        self._replace_dead_id = replace_dead_id

    def past_deadline(self) -> bool:
        return time.monotonic() >= self.deadline

    # --- alarms -----------------------------------------------------------

    def check_redis_policy(self) -> None:
        """An evicting Redis can drop outbox entries.

        A dedicated billing Redis that evicts is refused (error event, then
        ``BillingRedisEvictableError``). The shared fallback raises the same
        error event at most once per ``ALARM_TTL_S`` and the run goes on, so a
        single-host install keeps settling."""
        try:
            policy = self.client.config_get("maxmemory-policy").get(
                "maxmemory-policy", "unknown"
            )
        except Exception as exc:  # noqa: BLE001 - CONFIG may be renamed or refused
            # Managed Redis refuses CONFIG: its own event, not a claim of eviction.
            if self._alarm_due(f"{OUTBOX_ORGS}:alarm:redis_policy_unknown"):
                logger.warning(
                    "managed_settlement_redis_policy_unknown",
                    error_class=type(exc).__name__,
                )
            return
        if policy == "noeviction":
            return
        if self.enforce_noeviction:
            logger.error(
                "managed_settlement_redis_evictable",
                maxmemory_policy=policy,
                billing_redis="dedicated",
            )
            raise BillingRedisEvictableError(
                f"billing Redis maxmemory-policy must be 'noeviction', got {policy!r}"
            )
        if self._alarm_due(f"{OUTBOX_ORGS}:alarm:redis_evictable"):
            logger.error(
                "managed_settlement_redis_evictable",
                maxmemory_policy=policy,
                billing_redis="shared",
            )

    def check_alarms(self) -> None:
        """One lag alarm and one dead-letter alarm per org per run, at most.

        Two pipelined round trips for all orgs, so the check never eats the
        run's settlement budget. A stream or group that does not exist yet is
        no alarm."""
        now_ms = int(time.time() * 1000)
        org_ids = self.org_ids()
        pipe = self.client.pipeline(transaction=False)
        for org_id in org_ids:
            pipe.xinfo_groups(outbox_key(org_id))
            pipe.xpending(outbox_key(org_id), GROUP)
            pipe.xrange(outbox_key(org_id), count=1)
            pipe.xlen(dead_key(org_id))
            pipe.xrange(dead_key(org_id), count=1)
        replies = pipe.execute(raise_on_error=False)
        undelivered: list[tuple[str, list[str]]] = []
        pipe = self.client.pipeline(transaction=False)
        for n, org_id in enumerate(org_ids):
            groups, pending, first, depth, dead_first = replies[5 * n : 5 * n + 5]
            if not isinstance(depth, Exception) and depth and dead_first:
                self._alarm_dead(org_id, now_ms, depth, dead_first[0][0])
            if isinstance(groups, Exception) or isinstance(first, Exception):
                continue  # no outbox stream yet
            if not first:
                continue  # an empty outbox
            group = next((g for g in groups if g["name"] == GROUP), None)
            if group is None:
                # Nothing was ever read: the oldest entry is the first one.
                self._alarm_lag(org_id, now_ms, first[0][0])
                continue
            candidates = []
            if not isinstance(pending, Exception) and pending["pending"]:
                candidates.append(pending["min"])
            undelivered.append((org_id, candidates))
            pipe.xrange(
                outbox_key(org_id), min=f"({group['last-delivered-id']}", count=1
            )
        for (org_id, candidates), after in zip(
            undelivered, pipe.execute(raise_on_error=False), strict=True
        ):
            if not isinstance(after, Exception) and after:
                candidates.append(after[0][0])
            if candidates:
                self._alarm_lag(org_id, now_ms, min(candidates, key=_stream_id))

    def _alarm_due(self, key: str) -> bool:
        """True once per ALARM_TTL_S per key (SET NX EX)."""
        try:
            return bool(self.client.set(key, "1", nx=True, ex=ALARM_TTL_S))
        except Exception:  # noqa: BLE001 - an unreadable Redis must not hide an alarm
            return True

    def _alarm_lag(self, org_id: str, now_ms: int, oldest: str) -> None:
        lag_seconds = (now_ms - _stream_id(oldest)[0]) // 1000
        if lag_seconds <= LAG_ALERT_S:
            return
        if not self._alarm_due(f"mc:{{{org_id}}}:alarm:lag"):
            return
        self.counts.lag_alarms += 1
        logger.error(
            "managed_settlement_lag_exceeded",
            org_id=org_id,
            lag_seconds=lag_seconds,
            oldest_entry_id=oldest,
        )
        capture_message(
            "managed_settlement_lag_exceeded",
            level="error",
            tags={"alarm": "managed_settlement_lag_exceeded"},
            context={
                "billing": {
                    "org_id": org_id,
                    "lag_seconds": lag_seconds,
                    "oldest_entry_id": oldest,
                }
            },
        )

    def _alarm_dead(self, org_id: str, now_ms: int, depth: int, oldest: str) -> None:
        age_seconds = (now_ms - _stream_id(oldest)[0]) // 1000
        if depth < DEAD_ALERT_DEPTH and age_seconds <= DEAD_ALERT_AGE_S:
            return
        if not self._alarm_due(f"mc:{{{org_id}}}:alarm:dead"):
            return
        self.counts.dead_alarms += 1
        logger.error(
            "managed_settlement_dead_letter",
            org_id=org_id,
            depth=depth,
            oldest_age_seconds=age_seconds,
            oldest_entry_id=oldest,
        )
        capture_message(
            "managed_settlement_dead_letter",
            level="error",
            tags={"alarm": "managed_settlement_dead_letter"},
            context={
                "billing": {
                    "org_id": org_id,
                    "depth": depth,
                    "oldest_age_seconds": age_seconds,
                }
            },
        )

    # --- outboxes ---------------------------------------------------------

    def drain_outboxes(self) -> None:
        org_ids = self.org_ids()
        # A random order, so a backlog that outlasts a run never starves the same orgs.
        random.shuffle(org_ids)
        for org_id in org_ids:
            self.counts.orgs += 1
            try:
                self._drain_org(org_id)
            except redis.ResponseError:
                # One org's stream refusing a command (deleted mid-run, or not a
                # stream) must not hold back every other org's spend; its
                # entries stay pending for the next run.
                logger.exception("managed_settlement_org_failed", org_id=org_id)
                self.counts.org_errors += 1
            if self.past_deadline():
                break

    def org_ids(self) -> list[str]:
        """The orgs to visit, read once per run."""
        if self._orgs is None:
            self._orgs = self._org_ids()
        return list(self._orgs)

    def _org_ids(self) -> list[str]:
        hinted = self.client.smembers(OUTBOX_ORGS)
        accounts = ManagedCreditAccount.objects.values_list(
            "organization_id", flat=True
        )
        return sorted(set(hinted) | {str(org_id) for org_id in accounts})

    def _drain_org(self, org_id: str) -> None:
        stream = outbox_key(org_id)
        try:
            self.client.xgroup_create(stream, GROUP, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        while True:
            reply = self.client.xreadgroup(GROUP, CONSUMER, {stream: ">"}, count=BATCH)
            entries = reply[0][1] if reply else []
            self._handle_all(org_id, entries)
            if len(entries) < BATCH or self.past_deadline():
                break
        self._reclaim(org_id, stream)
        self._trim(stream)

    def _reclaim(self, org_id: str, stream: str) -> None:
        """Retry the pending entries whose backoff has passed (XPENDING
        times_delivered); the others wait for a later run. Pages on while a
        page yielded nothing due, even past the deadline, so a long line of
        entries still backing off never hides the due ones behind them."""
        start = "-"
        while True:  # at least one page, even past the deadline
            rows = self.client.xpending_range(
                stream, GROUP, min=start, max="+", count=BATCH, idle=RETRY_BASE_MS
            )
            due = [
                row["message_id"]
                for row in rows
                if row["time_since_delivered"]
                >= retry_backoff_ms(row["times_delivered"])
            ]
            self.counts.backing_off += len(rows) - len(due)
            if due:
                claimed = self.client.xclaim(
                    stream,
                    GROUP,
                    CONSUMER,
                    min_idle_time=RETRY_BASE_MS,
                    message_ids=due,
                )
                self._handle_all(org_id, claimed, replay=True)
            if len(rows) < BATCH or (self.past_deadline() and due):
                break
            start = f"({rows[-1]['message_id']}"

    def _handle_all(self, org_id: str, entries: list, *, replay: bool = False) -> None:
        for entry_id, fields in entries:
            if fields is not None:  # an entry deleted while it was pending
                self._handle(org_id, entry_id, fields, replay=replay)

    def _handle(
        self,
        org_id: str,
        entry_id: str,
        fields: dict[str, str],
        *,
        replay: bool = False,
    ) -> None:
        version, kind = fields.get("v"), fields.get("kind")
        if version not in ("1", "2") or kind not in ("spend", "void"):
            self._dead_letter(org_id, entry_id, fields, "not_settlement_record")
            return
        tool = settlement_shape(fields) == SHAPE_TOOL
        if tool and kind != "spend":
            # The gateway meters a tool only as a spend. Anything else carrying
            # product=tool is not a record to ack and forget.
            self._dead_letter(org_id, entry_id, fields, "tool_record_not_a_spend")
            return
        if fields.get("org_id") != org_id:
            self._dead_letter(org_id, entry_id, fields, "org_mismatch")
            return
        if replay and kind == "spend" and fields.get("ts_ms") in (None, ""):
            if tool:
                # A tool record always carries its settle time.
                self._dead_letter(org_id, entry_id, fields, "ts_ms_required")
                return
            # A model spend (v1) may lack ts_ms. A late retry must not book at
            # the retry time, so it books at the stream-entry time (the ms of
            # its id). A record already booked is found by its request id in
            # settle_spend and simply acked.
            fields = {**fields, "ts_ms": str(_stream_id(entry_id)[0])}
        same_key_first = None
        try:
            # Committed when the block exits, so the XACK below follows the
            # commit. settle_spend writes the spend's usage event in the same
            # transaction; the drain emits none (BL-LEDGER-2A interface).
            with transaction.atomic(durable=True):
                workspace_id = _workspace_id(org_id, fields)
                service_path = fields.get(
                    "request_origin"
                ) == "fa_internal_service" or str(
                    fields.get("idempotency_key", "")
                ).startswith("dsx:")
                if service_path and not workspace_id:
                    raise ValueError("workspace_missing")
                if not tool:
                    self._validate_reservation_identity(org_id, fields, workspace_id)
                entry, created = None, False
                if kind == "spend":
                    if tool:
                        from ee.usage.services.tool_credit_settlement import (
                            settle_tool_outbox_spend,
                        )

                        entry, created = settle_tool_outbox_spend(
                            fields, workspace_id=workspace_id
                        )
                    else:
                        entry, created = settle_spend(fields, workspace_id=workspace_id)
                # A FA reservation and its receipt are per model call (one per
                # request id); a tool call shares its request id, so it has none.
                if not tool:
                    if created:
                        same_key_first = self._other_dispatch_of_key(org_id, fields)
                    self._receipt(
                        org_id, fields, workspace_id=workspace_id, entry=entry
                    )
        except _DATABASE_UNAVAILABLE:
            logger.exception(
                "managed_settlement_database_unavailable",
                org_id=org_id,
                outbox_id=entry_id,
            )
            raise
        except _RECORD_REFUSALS as exc:
            self._dead_letter(org_id, entry_id, fields, _reason(exc), exc=exc)
            return
        except Exception:
            logger.exception(
                "managed_settlement_record_failed",
                org_id=org_id,
                outbox_id=entry_id,
            )
            raise
        if kind == "void":
            self.counts.voids += 1
            self._ack(org_id, entry_id)
            return
        if created and entry is not None:
            self.counts.settled += 1
            self._check_markup(org_id, entry)
            if same_key_first:
                # One gateway request id is one dispatch: a key sent again after
                # the gateway's idempotency window is a new billable call. Both
                # are booked; the pair is only flagged (ids, never amounts).
                self.counts.same_key_new_dispatch += 1
                logger.warning(
                    "managed_settlement_same_key_new_dispatch",
                    org_id=org_id,
                    idempotency_key=fields.get("idempotency_key"),
                    request_id=entry.request_id,
                    first_request_id=same_key_first,
                )
        else:
            self.counts.redelivered += 1
        self._ack(org_id, entry_id)

    @staticmethod
    def _other_dispatch_of_key(org_id, fields) -> str | None:
        """The request id of an earlier settled dispatch of this record's
        internal-service idempotency key, or None."""
        key = fields.get("idempotency_key")
        if not isinstance(key, str) or not key or len(key) > 200:
            return None
        return (
            ManagedSettlementReceipt.objects.filter(
                organization_id=org_id, dispatch_id=key, kind="spend"
            )
            .exclude(gateway_request_id=fields.get("request_id"))
            .values_list("gateway_request_id", flat=True)
            .first()
        )

    def _validate_reservation_identity(self, org_id, fields, workspace_id):
        request_id, dispatch_id = (
            fields.get("request_id"),
            fields.get("idempotency_key", ""),
        )
        if not isinstance(request_id, str) or not request_id or len(request_id) > 255:
            raise ValueError("request_identity_invalid")
        if not isinstance(dispatch_id, str) or len(dispatch_id) > 200:
            raise ValueError("dispatch_identity_invalid")
        rows = list(
            ManagedReservation.objects.select_for_update().filter(
                reservation_match(
                    gateway_request_id=request_id, dispatch_id=dispatch_id
                ),
                organization_id=org_id,
            )[:2]
        )
        if len(rows) > 1:
            raise ValueError("reservation_identity_conflict")
        for row in rows:
            if (
                (row.gateway_request_id and row.gateway_request_id != request_id)
                or (dispatch_id and row.dispatch_id != dispatch_id)
                or str(row.workspace_id) != str(workspace_id)
            ):
                raise ValueError("reservation_identity_conflict")

    def _receipt(self, org_id, fields, *, workspace_id, entry):
        """Commit evidence for both kinds, including drain-before-link voids."""
        kind = fields["kind"]
        amount = -entry.amount_micros if entry is not None else 0
        if kind == "void" and str(fields.get("billed_micros", "0")) != "0":
            raise ValueError("void_has_billed_amount")
        receipt, created = ManagedSettlementReceipt.objects.get_or_create(
            organization_id=org_id,
            gateway_request_id=fields["request_id"],
            defaults={
                "workspace_id": workspace_id,
                "dispatch_id": fields.get("idempotency_key", ""),
                "kind": kind,
                "amount_micros": amount,
                "entry": entry,
            },
        )
        if not created and (
            receipt.kind != kind
            or receipt.amount_micros != amount
            # A v1 record and the same request labelled with a key are one
            # dispatch: only two different non-empty keys contradict.
            or (
                receipt.dispatch_id
                and fields.get("idempotency_key", "")
                and receipt.dispatch_id != fields.get("idempotency_key", "")
            )
            # A redelivery that resolves no workspace is not contradicting
            # evidence; two different resolved workspaces are.
            or (
                receipt.workspace_id
                and workspace_id
                and str(receipt.workspace_id) != str(workspace_id)
            )
        ):
            raise ValueError("settlement_receipt_conflict")
        close_from_receipt(receipt)
        return receipt

    def _check_markup(self, org_id: str, entry: ManagedCreditEntry) -> None:
        """I10: flag a newly settled spend whose markup is not the catalog's."""
        if entry.markup_bps == self.markup_bps:
            return
        if entry.source_kind == "tool_call" and entry.markup_bps is None:
            return  # a tool's price card names no markup
        self.counts.markup_drift += 1
        logger.error(
            "managed_settlement_markup_drift",
            org_id=org_id,
            request_id=entry.request_id,
            markup_bps=entry.markup_bps,
            expected_bps=self.markup_bps,
        )

    def _ack(self, org_id: str, entry_id: str) -> None:
        self.client.xack(outbox_key(org_id), GROUP, entry_id)

    def _dead_letter(
        self,
        org_id: str,
        entry_id: str,
        fields: dict[str, str],
        error: str,
        exc: Exception | None = None,
    ) -> None:
        error = error[:_ERROR_CHARS]
        # error is a code; the exception's own text may echo record values.
        logger.error(
            "managed_settlement_dead_lettered",
            org_id=org_id,
            outbox_id=entry_id,
            error=error,
            error_class=type(exc).__name__ if exc is not None else None,
        )
        pipe = self.client.pipeline(transaction=True)
        pipe.xadd(
            dead_key(org_id), {**fields, DEAD_ERROR: error, DEAD_SOURCE: entry_id}
        )
        if self._replace_dead_id is not None:
            pipe.xdel(dead_key(org_id), self._replace_dead_id)
        else:
            pipe.xack(outbox_key(org_id), GROUP, entry_id)
        pipe.execute()
        self.counts.dead += 1

    def _trim(self, stream: str) -> None:
        """Trim acknowledged entries older than 7 days, so the outbox stays bounded.

        The bound is the lowest of now minus 7 days, the oldest pending entry
        and the entry after the group's last delivered one: an entry the group
        has not read yet is neither pending nor settled.
        """
        bounds = [(int(time.time() * 1000) - RETAIN_MS, 0)]
        pending = self.client.xpending(stream, GROUP)
        if pending["pending"]:
            bounds.append(_stream_id(pending["min"]))
        group = next(g for g in self.client.xinfo_groups(stream) if g["name"] == GROUP)
        ms, seq = _stream_id(group["last-delivered-id"])
        bounds.append((ms, seq + 1))
        ms, seq = min(bounds)
        self.counts.trimmed += self.client.xtrim(
            stream, minid=f"{ms}-{seq}", approximate=False
        )

    # --- needs push -------------------------------------------------------

    def service_needs_push(self) -> None:
        """Re-push every org whose account hash the gateway found missing."""
        failed: list[str] = []
        while popped := self.client.spop(NEEDS_PUSH, PUSH_BATCH):
            items = popped if isinstance(popped, list) else [popped]
            for raw_org_id in items:
                org_id = str(raw_org_id)
                if not self._push(org_id):
                    failed.append(org_id)
        # Re-added only now: inside the loop SPOP would hand them straight back.
        if failed:
            self.client.sadd(NEEDS_PUSH, *failed)
        self.counts.push_failed = len(failed)

    def _push(self, org_id: str) -> bool:
        """Push one org; False when it must stay in the set."""
        try:
            org = Organization.objects.get(pk=org_id)
        except (Organization.DoesNotExist, ValidationError):
            # Nothing to push; the gateway adds the org again on its next 503.
            logger.warning("managed_settlement_push_unknown_org", org_id=org_id)
            self.counts.push_unknown_org += 1
            return True
        try:
            state = ensure_account_pushed(org)
        except Exception:
            logger.exception("managed_settlement_push_failed", org_id=org_id)
            return False
        if state is None:  # ensure_account_pushed logged why
            return False
        self.counts.pushed += 1
        return True


def retry_managed_dead_letter(org_id: str, entry_id: str, *, client=None) -> bool:
    """Operator retry of one record, through the only debit path, not a repair debit.

    Delete the dead letter only after the durable receipt/spend transaction and
    normal acknowledgement succeed. A crash before XDEL is an idempotent retry.
    """
    if not re.fullmatch(r"\d+-\d+", entry_id):
        raise ValueError("invalid dead-letter stream id")
    own_client = client is None
    if own_client:
        client = redis.Redis.from_url(billing_redis_url(), decode_responses=True)
    try:
        records = client.xrange(dead_key(org_id), min=entry_id, max=entry_id, count=1)
        if not records:
            return False
        _, parked = records[0]
        source_id = parked.get(DEAD_SOURCE)
        if not source_id:
            return False
        fields = {
            key: value
            for key, value in parked.items()
            if key not in (DEAD_ERROR, DEAD_SOURCE)
        }
        run = _Run(
            client,
            deadline=time.monotonic() + RUN_DEADLINE_S,
            replace_dead_id=entry_id,
        )
        run._handle(org_id, source_id, fields, replay=True)
        if run.counts.dead:
            return False
        client.xdel(dead_key(org_id), entry_id)
        return True
    finally:
        if own_client:
            client.close()


# The dead-stream read is on the push path, so it must not hang: short socket
# timeouts on a shared pool, one pool per Redis URL.
DEAD_READ_TIMEOUT_S = 2
_DEAD_POOLS: dict = {}
# Per-org sums of the dead stream, valid while the stream is unchanged.
_DEAD_SUM_CACHE: dict = {}
_DEAD_SUM_TTL_S = 5
_DEAD_SUM_CACHE_MAX = 1024


def _dead_read_client():
    url = billing_redis_url()
    pool = _DEAD_POOLS.get(url)
    if pool is None:
        pool = redis.ConnectionPool.from_url(
            url,
            decode_responses=True,
            socket_timeout=DEAD_READ_TIMEOUT_S,
            socket_connect_timeout=DEAD_READ_TIMEOUT_S,
        )
        _DEAD_POOLS[url] = pool
    return redis.Redis(connection_pool=pool)


def dead_lettered_spend_micros(org_id: str, client=None) -> int:
    """The spend parked in ``org_id``'s dead stream: what the drain would book.

    A parked record is real spend the gateway already counted toward the cap,
    but Django has not booked it, so after a gateway Redis loss the account
    push's floor (the booked spend) undercounts it until an operator retries
    the record. The amount of each record is read with the drain's own parser
    (``_record_int`` on ``billed_micros``), for the records the drain books: a
    ``spend`` of version 1 or 2 (a model call or, with ``product=tool``, a tool
    call) of this org. A record that books nothing (a void, another org's) adds
    nothing; one whose amount does not parse is skipped and counted in one log
    line (the count, never the values). The whole stream is read, in pages,
    never capped.

    The sum is cached for a few seconds, keyed on the stream's length and last
    entry id: an unchanged stream is not rescanned, and an entry added or
    removed changes the key. Dead entries are never edited, so an unchanged
    key means an unchanged sum.

    A retried record leaves the stream only after its booking commits, so for
    one moment it is both booked and parked: the floor then counts it twice.
    That overcount, by that record, lasts until the XDEL (or the operator's
    next retry) and is the safe direction; an undercount would let the cap
    be passed (the push reads this sum before the booked spend for that reason).

    A record parked as permanently invalid (``workspace_missing``,
    ``ts_ms_required`` and the like) counts here until an operator deletes it
    from the dead stream, because it is spend the gateway counted. That
    overcount is also the safe direction.
    """
    own_client = client is None
    if own_client:
        client = _dead_read_client()
    try:
        key = dead_key(org_id)
        newest = client.xrevrange(key, count=1)
        stamp = (client.xlen(key), newest[0][0] if newest else None)
        cached = _DEAD_SUM_CACHE.get(org_id)
        now = time.monotonic()
        if cached and cached[0] == stamp and now - cached[2] < _DEAD_SUM_TTL_S:
            return int(cached[1])
        skipped, start = 0, "-"
        seen: dict[str, int] = {}
        while True:
            page = client.xrange(key, min=start, max="+", count=BATCH)
            for stream_id, fields in page:
                if (
                    fields.get("kind") != "spend"
                    or fields.get("v") not in ("1", "2")
                    or fields.get("org_id") != org_id
                ):
                    continue
                try:
                    amount = _record_int(fields, "billed_micros")
                except InvalidSettlementRecord:
                    amount = None
                if amount is None:
                    skipped += 1
                else:
                    dedupe_key = _dead_letter_dedupe_key(stream_id, fields)
                    prev = seen.get(dedupe_key)
                    if prev is None or amount > prev:
                        seen[dedupe_key] = amount
            if len(page) < BATCH:
                break
            start = f"({page[-1][0]}"
        total = sum(seen.values())
        if skipped:
            logger.warning(
                "managed_settlement_dead_letter_amount_unparseable",
                org_id=org_id,
                skipped=skipped,
            )
        if len(_DEAD_SUM_CACHE) >= _DEAD_SUM_CACHE_MAX:
            _DEAD_SUM_CACHE.clear()
        # The stamp was read before the scan: an entry added meanwhile makes
        # the next call's stamp differ, so it is scanned again.
        _DEAD_SUM_CACHE[org_id] = (stamp, total, now)
        return total
    finally:
        # The shared pool stays open for the next push.
        if own_client:
            client.close()


def _dead_letter_dedupe_key(stream_id: str, fields: dict[str, str]) -> str:
    """Identity key for deduplicating parked dead-letter spends."""
    if settlement_shape(fields) == SHAPE_TOOL:
        key = (fields.get("idempotency_key") or "").strip()
        if key:
            return f"tool:{key}"
    request_id = (fields.get("request_id") or "").strip()
    if request_id:
        return f"request:{request_id}"
    source_id = (fields.get(DEAD_SOURCE) or "").strip()
    if source_id:
        return f"outbox:{source_id}"
    return f"stream:{stream_id}"


def _reason(exc: Exception) -> str:
    """A dead-letter reason: a known drain code, else the exception's class.

    Never the exception text: the ledger's refusals quote the record's values."""
    if isinstance(exc, ValueError) and str(exc) in _REASON_CODES:
        return str(exc)
    return type(exc).__name__


def _stream_id(entry_id: str) -> tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)
