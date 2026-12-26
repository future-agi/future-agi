"""Versioned API key notices: every key change reaches the gateway, in order.

The database raises a key's ``sync_version`` with every change to what the
gateway loads (migration 0057), whichever writer makes it. A row whose
``sync_version`` is above its ``gateway_notified_version`` is a change the
gateway has not confirmed. ``sweep_gateway_key_notices`` sends each such key
to the gateway at its version, built from the key's row as read now, and
records the version only once the gateway confirms it.

The gateway applies a versioned update only when its version is above the
one it holds for the key, and loads a key sync row only at or above it, so a
late notice or a key sync read before a change never undoes the change. The
writers in auth_bridge still tell the gateway at once, unversioned, as
before; the sweep then sends the same change at its version, and is what
delivers a change whose first notice failed.
"""

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog
from django.core.cache import cache
from django.db.models import Count, F, Min
from django.utils import timezone

from agentcc.models import AgentccAPIKey
from agentcc.services.auth_bridge import (
    _is_platform_byok_key,
    _is_tombstoned_revocation,
    gateway_key_payload,
    server_metadata_for_keys,
)
from agentcc.services.gateway_client import GatewayClientError, get_gateway_client
from agentcc.services.key_metadata import platform_key_metadata, platform_speech_relay

logger = structlog.get_logger(__name__)

# Seconds one key notice waits for the gateway.
GATEWAY_KEY_NOTICE_TIMEOUT = 3.0

# The gateway's error code for a key it does not hold.
KEY_NOT_FOUND_CODE = "key_not_found"

# What came of one key notice: NOTICE_ACKED once the gateway confirmed it,
# else the status it is logged with: the HTTP status code, NO_ANSWER when no
# answer came at all, or NOTICE_ERROR when the notice could not be built or
# its answer read.
NOTICE_ACKED = "acked"
NO_ANSWER = "transport"
NOTICE_ERROR = "error"

# One sweep reads the keys the gateway has not confirmed in pages of
# NOTICE_SWEEP_PAGE_SIZE rows, sends for NOTICE_SWEEP_BUDGET_SECONDS at most,
# and ends early when the gateway gives no answer, answers a 404 that is not
# a key's (or a redirect), or answers NOTICE_SWEEP_MAX_SERVER_ERRORS 5xx in a
# row. After such a run, runs wait NOTICE_SWEEP_BACKOFF_SECONDS, doubling with
# each run that ends the same way, up to NOTICE_SWEEP_BACKOFF_MAX_SECONDS; a
# run that does not end that way clears the wait.
NOTICE_SWEEP_PAGE_SIZE = 200
NOTICE_SWEEP_BUDGET_SECONDS = 90
NOTICE_SWEEP_MAX_SERVER_ERRORS = 5
NOTICE_SWEEP_BACKOFF_SECONDS = 30
NOTICE_SWEEP_BACKOFF_MAX_SECONDS = 300
# Cache keys of the sweep's state: the primary key the last run ended at,
# where the next run starts, and the runs that ended early in a row.
NOTICE_SWEEP_CURSOR_KEY = "agentcc:gateway-key-notices:cursor"
NOTICE_SWEEP_FAILED_RUNS_KEY = "agentcc:gateway-key-notices:failed-runs"
NOTICE_SWEEP_STATE_SECONDS = 24 * 60 * 60
# A key the gateway has not confirmed for longer than this is logged as a
# warning by every run.
NOTICE_PENDING_WARNING_SECONDS = 300
# The most unconfirmed keys one run's summary names.
NOTICE_FAILED_KEYS_LOGGED = 20


def _not_served(key) -> bool:
    """Whether the gateway should not serve ``key`` at all, as
    notify_gateway_key_change decides it."""
    return (
        key.deleted
        or key.status != AgentccAPIKey.ACTIVE
        or (key.expires_at is not None and key.expires_at <= timezone.now())
    )


def _is_key_not_found(error: GatewayClientError) -> bool:
    return error.status_code == 404 and error.error_code == KEY_NOT_FOUND_CODE


def send_versioned_notice(client, key) -> None:
    """Tell the gateway of ``key`` as read, at its sync_version. Raises on a
    failure; returns once the gateway has it.

    A key the gateway should not serve is disabled: a 404 for a key the
    gateway does not hold, or a 503 for one it recorded a durable revocation
    of, confirms the disable as auth_bridge._revoke_on_gateway does. Any other
    key is sent the fields notify_gateway_key_change sends, at its version;
    a replica that does not hold the key is given it by hash, as
    notify_gateway_key_change does, and a key with no stored hash, which no
    gateway can load, needs nothing more.
    """
    if _not_served(key):
        try:
            client.revoke_key(
                key.gateway_key_id,
                sync_version=key.sync_version,
                timeout=GATEWAY_KEY_NOTICE_TIMEOUT,
            )
        except GatewayClientError as error:
            if _is_key_not_found(error) or _is_tombstoned_revocation(error):
                return
            raise
        return

    gw_metadata = platform_key_metadata(
        key.metadata or {},
        key.organization_id,
        speech_relay=platform_speech_relay(key.metadata, key.gateway_key_id),
        byok_relay=_is_platform_byok_key(key),
    )
    try:
        client.update_key(
            key.gateway_key_id,
            sync_version=key.sync_version,
            timeout=GATEWAY_KEY_NOTICE_TIMEOUT,
            name=key.name,
            owner=key.owner,
            models=key.allowed_models or [],
            providers=key.allowed_providers or [],
            metadata=gw_metadata,
            metadata_enforcement=key.metadata_enforcement,
            expires_at=key.expires_at,
        )
    except GatewayClientError as error:
        if not _is_key_not_found(error):
            raise
        if not key.key_hash:
            return
        server_meta = server_metadata_for_keys([key]).get(key.pk)
        client.import_keys([gateway_key_payload(key, server_metadata=server_meta)])


def _notice_outcome(client, key):
    """Send ``key``'s notice and return what came of it (NOTICE_ACKED, an HTTP
    status code, NO_ANSWER or NOTICE_ERROR). Never raises, and never reads the
    error's text, which carries the gateway's answer and address."""
    try:
        send_versioned_notice(client, key)
    except GatewayClientError as error:
        if error.status_code is None:
            return NO_ANSWER
        return error.status_code
    except httpx.HTTPError:
        return NO_ANSWER
    except Exception:  # noqa: BLE001 - this key's notice only; the run goes on
        return NOTICE_ERROR
    return NOTICE_ACKED


def _ack(pk, version) -> None:
    """Record that the gateway confirmed row ``pk`` at ``version``. Only ever
    raises the confirmed version, and the database keeps it at or below the
    row's sync_version, so a late or repeated confirmation changes nothing."""
    rows = AgentccAPIKey._base_manager.using("default")
    rows.filter(pk=pk, gateway_notified_version__lt=version).update(
        gateway_notified_version=version
    )


def _unconfirmed_keys():
    """Rows the gateway has yet to confirm, on the writer, with no manager
    filter: deleted rows and every workspace included."""
    return AgentccAPIKey._base_manager.using("default").filter(
        sync_version__gt=F("gateway_notified_version")
    )


def _unconfirmed_from(after):
    """(pk, gateway_key_id) of each unconfirmed row in primary-key order,
    starting after ``after`` and then from the start up to it, read a page of
    NOTICE_SWEEP_PAGE_SIZE rows at a time."""
    legs: list[tuple[Any, Any]] = (
        [(None, None)] if after is None else [(after, None), (None, after)]
    )
    for low, high in legs:
        while True:
            rows = _unconfirmed_keys()
            if low is not None:
                rows = rows.filter(pk__gt=low)
            if high is not None:
                rows = rows.filter(pk__lte=high)
            rows = rows.order_by("pk").values_list("pk", "gateway_key_id")
            page = list(rows[:NOTICE_SWEEP_PAGE_SIZE])
            yield from page
            if len(page) < NOTICE_SWEEP_PAGE_SIZE:
                break
            low = page[-1][0]


def _authoritative_row(rows):
    """The row a gateway key ID's notice is built from: its live (not
    deleted) row when it has one, else its row with the highest version. A
    deleted row never speaks for a key that has a live row."""
    live = [row for row in rows if not row.deleted]
    return max(live or rows, key=lambda row: row.sync_version)


@dataclass
class _SweepRun:
    """What one sweep run did, for its summary log."""

    sent: int = 0
    acked: int = 0
    failed: int = 0
    failed_keys: list = field(default_factory=list)
    server_errors_in_a_row: int = 0
    ended_early: bool = False

    def note(self, key, status):
        """Note ``key``'s notice as unconfirmed with ``status``; the run's
        first such key is logged on its own."""
        if not self.failed_keys:
            logger.warning(
                "gateway_key_notice_failed",
                key_id=key.gateway_key_id,
                sync_version=key.sync_version,
                status=status,
            )
        if len(self.failed_keys) < NOTICE_FAILED_KEYS_LOGGED:
            self.failed_keys.append([key.gateway_key_id, key.sync_version, status])


# Maximum immediate re-sends when a key's sync_version advances while a notice
# is in flight, so an older gateway that ignores sync_version converges right
# away instead of staying widened until the next sweep.
MAX_VERSION_RESENDS = 2


def _sweep_key(client, gateway_key_id, run) -> bool:
    """Send the notice of one gateway key ID, built from its authoritative
    row as read now, and once the gateway confirms it, confirm every row of
    that ID at the version read. Returns False when the run is to end here."""
    every_row = AgentccAPIKey._base_manager.using("default")
    for attempt in range(MAX_VERSION_RESENDS + 1):
        rows = list(every_row.filter(gateway_key_id=gateway_key_id))
        if not rows:
            return True
        if not any(row.sync_version > row.gateway_notified_version for row in rows):
            return True
        key = _authoritative_row(rows)
        status = _notice_outcome(client, key)
        run.sent += 1
        if status == NOTICE_ACKED:
            for row in rows:
                if row.sync_version > row.gateway_notified_version:
                    _ack(row.pk, row.sync_version)
            run.acked += 1
            run.server_errors_in_a_row = 0
            if attempt < MAX_VERSION_RESENDS:
                latest = list(every_row.filter(gateway_key_id=gateway_key_id))
                if (
                    latest
                    and _authoritative_row(latest).sync_version > key.sync_version
                ):
                    continue
            return True
        break
    run.note(key, status)
    run.failed += 1
    if status == NO_ANSWER:
        run.ended_early = True
        return False
    if status == NOTICE_ERROR:
        # This key's notice alone: the next key is tried.
        return True
    if status >= 500:
        run.server_errors_in_a_row += 1
        if run.server_errors_in_a_row >= NOTICE_SWEEP_MAX_SERVER_ERRORS:
            run.ended_early = True
            return False
        return True
    run.server_errors_in_a_row = 0
    if status == 404 or status < 400:
        # Not the gateway's key route: every notice would fail the same way.
        run.ended_early = True
        return False
    return True


def _read_state(cache_key):
    """The sweep state under ``cache_key``, or None when there is none or the
    cache cannot be read: delivery goes on without it."""
    try:
        return cache.get(cache_key)
    except Exception:  # noqa: BLE001 - an unreadable cache never delays a run
        logger.warning("gateway_key_notice_state_unreadable", state=cache_key)
        return None


def _read_cursor():
    """The primary key the last run ended at, or None to start from the
    first unconfirmed row."""
    cursor = _read_state(NOTICE_SWEEP_CURSOR_KEY)
    if cursor is None:
        return None
    try:
        return uuid.UUID(str(cursor))
    except ValueError:
        return None


def _write_state(cache_key, value) -> None:
    """Store (or, for None, drop) the sweep state under ``cache_key``."""
    try:
        if value is None:
            cache.delete(cache_key)
        else:
            cache.set(cache_key, value, NOTICE_SWEEP_STATE_SECONDS)
    except Exception:  # noqa: BLE001 - the state only paces runs; a run still sends
        logger.warning("gateway_key_notice_state_unwritable", state=cache_key)


def _failed_run_count(failed_runs) -> int:
    """The runs in a row that ended early, from ``failed_runs``
    ({"count", "at"}); 0 when there is no such state or it is unreadable."""
    try:
        return max(0, int(failed_runs["count"]))
    except (KeyError, TypeError, ValueError):
        return 0


def _backoff_seconds_left(failed_runs, now: float) -> float:
    """Seconds runs still wait after ``failed_runs`` ({"count", "at"}): 30 s
    after the last such run, doubling per run, at most 300 s. 0 when runs may
    send now, or when the state is unreadable."""
    count = _failed_run_count(failed_runs)
    if count < 1:
        return 0
    try:
        at: float = float(failed_runs["at"])
    except (KeyError, TypeError, ValueError):
        return 0
    wait: float = min(
        NOTICE_SWEEP_BACKOFF_SECONDS * 2 ** min(count - 1, 16),
        NOTICE_SWEEP_BACKOFF_MAX_SECONDS,
    )
    return max(0.0, at + wait - now)


def _log_unconfirmed() -> None:
    """Log how many rows the gateway has yet to confirm and how long the
    oldest has waited, as a warning past NOTICE_PENDING_WARNING_SECONDS."""
    pending = _unconfirmed_keys().aggregate(count=Count("pk"), oldest=Min("updated_at"))
    oldest = pending["oldest"]
    age = int((timezone.now() - oldest).total_seconds()) if oldest else 0
    log = logger.warning if age > NOTICE_PENDING_WARNING_SECONDS else logger.info
    log("gateway_key_notices_pending", count=pending["count"], oldest_age_seconds=age)


def sweep(client):
    """One sweep run; see sweep_gateway_key_notices."""
    failed_runs = _read_state(NOTICE_SWEEP_FAILED_RUNS_KEY)
    wait = _backoff_seconds_left(failed_runs, time.time())
    if wait > 0:
        logger.info("gateway_key_notice_sweep_deferred", retry_in_seconds=int(wait) + 1)
        _log_unconfirmed()
        return {"deferred": True}

    run = _SweepRun()
    deadline = time.monotonic() + NOTICE_SWEEP_BUDGET_SECONDS
    left_off = None
    sent_ids = set()
    for pk, gateway_key_id in _unconfirmed_from(_read_cursor()):
        if gateway_key_id in sent_ids:
            continue
        if time.monotonic() >= deadline:
            break
        sent_ids.add(gateway_key_id)
        left_off = pk
        if not _sweep_key(client, gateway_key_id, run):
            break

    if left_off is not None:
        # The next run starts after the last key tried, so a key that always
        # fails is tried last, not first.
        _write_state(NOTICE_SWEEP_CURSOR_KEY, str(left_off))
    if run.ended_early:
        _write_state(
            NOTICE_SWEEP_FAILED_RUNS_KEY,
            {"count": _failed_run_count(failed_runs) + 1, "at": time.time()},
        )
    elif failed_runs is not None:
        _write_state(NOTICE_SWEEP_FAILED_RUNS_KEY, None)

    summary = {
        "sent": run.sent,
        "acked": run.acked,
        "failed": run.failed,
        "failed_keys": run.failed_keys,
    }
    logger.info("gateway_key_notice_sweep_result", **summary)
    _log_unconfirmed()
    return summary


def sweep_gateway_key_notices():
    """Send the gateway every key change it has not confirmed, and record
    each confirmation. Runs on a Temporal schedule
    (tfc/temporal/schedules/agentcc_key_notices.py), one run at a time.

    A row is unconfirmed while its sync_version is above its
    gateway_notified_version; deleted rows are included. Each gateway key ID
    with an unconfirmed row gets one notice per run, built from its
    authoritative row as read now (see _authoritative_row): its current
    state at its current version, never an older one. Only the gateway's
    confirmation records it, and then every row of that ID read is confirmed
    at its version. No key is given up on: a row leaves the unconfirmed set
    only when it is confirmed.

    Runs start where the last one left off, so no key is always tried first.
    See NOTICE_SWEEP_* for when a run ends early and how later runs wait.
    Everything is logged by key ID, version and status only.
    """
    return sweep(get_gateway_client())
