"""End users of collector spans, resolved after the spans are stored
(Users-view parity for collector spans).

The collector stores a span without an ``end_user_id`` when it cannot derive
one, such as in a redacting project, where the id must be the keyed token the
Python ingestion paths give it. This module finds those spans in ClickHouse,
derives each end user exactly as the OTLP paths do for a redacting project
(``create_otel_span.derive_collector_end_user``, keyed tokens), writes the
``end_users`` row when it is missing, and writes a new version of each span
that carries the id.

Only a project that redacts when the pass runs is resolved, with key parity
``ok`` and the PII engines required first. The collector leaves ``end_user_id`` NULL only where it saw the project as
redacting or could not tell, so a project that does not redact now is skipped
(``skipped_not_redacting_now``): nothing is derived or written for it, it
gets no pending entry, and the gap gauge counts its rows as left NULL on
purpose (``intentional_not_redacting_now``). An end user is never derived
without redaction (``UnredactedDeriveRefused``).

How a pass runs (``run_pass``, from the ``tracer.resolve_collector_end_users``
activity):

* It takes a region-wide lease (``LOCK_KEY``) that is renewed before every
  statement and every state write, and token-fenced on Redis; a pass that loses
  it stops before its next write (``lease_lost``). Every statement's
  ``max_execution_time`` ends before the lease and the pass deadline do.
* Step A finds the projects with candidate rows on the arrival axis,
  ``created_at``, in slices of ``SLICE_S`` from the watermark. The watermark
  moves to the end of the last slice that completed, so a wide window
  converges over passes. A failing Step A slice holds the watermark and counts
  ``step_a_failed``. Step A that stops at its share of the pass (or at the
  deadline) with slices left counts ``step_a_partial`` and logs it on the
  alarm event; the watermark still moves to the last completed slice, and
  ``SLICE_S`` is longer than ``OVERLAP_S``, so each pass moves it forward.
* Each project (the Step A projects plus every project in the pending map, in
  round-robin order from a stored cursor) is scanned per ``created_at`` slice
  and per ``start_time`` day. Step B reads each key's latest version; a key is
  kept only while that version has no end user and is not deleted (the
  ``argMax(tuple(end_user_id), _version).1`` form, which a plain ``argMax``
  over the Nullable column would get wrong).
* The new span version is written by one INSERT ... SELECT per chunk that
  copies a row only while the version read is still the latest for its exact
  sort key, that version is live and has no end user, and the end user is not
  deleted. Versions are spread 1 µs apart and carry a reserved sub-microsecond
  residue (``RESTAMP_VERSION_RESIDUE_NS``) that marks them as this module's.
* A project that cannot finish (its share of the pass, the pass caps or
  deadline, a ClickHouse error) or is blocked (its setting, the PII engines, a
  scrub failure, key parity) keeps an entry in the pending map with the first
  unfinished slice as its floor and the day and key hash that slice resumes
  from. An entry that has not moved for an hour raises ``held`` or
  ``pending_stalled``.
* Once an interval, a gap gauge counts rows the window and the pending map
  missed, by the same classification, and writes nothing.

Nothing here logs, returns or raises a value: results are counts, project ids,
microsecond integers and a value-free ledger. Value-bearing sets travel only as
external data or insert bodies, never in query text.

Enable preconditions (not settings; checked by the operator before the flag
is turned on in a region): alert rules exist, with an owner, and have each
fired once from staging, for the alarm counters and events this module emits:

* ``gap``: the ``collector_end_user_gap`` event reports ``would_stamp``
  above 0 in two complete sweeps in a row;
* ``gauge_blind``: that event reports ``unclassified_stalled`` or
  ``gauge_truncated`` above 0 (the ``gauge_blind`` alarm event), or no sweep
  has completed for more than 6 h. ``unclassified`` is not an alarm: it
  counts keys the classify cursor has not reached in this sweep, and stays
  above 0 for a project with more candidates than its budget while the
  cursor works through them;
* ``held`` (``held_*`` entries that have not moved for an hour);
* ``pending_expired``, ``pending_stalled``, ``lease_lost``, ``pending_full``,
  ``state_write_failed``, ``step_a_failed`` and ``replica_sync_failed``
  (event ``collector_end_user_alarm``).

``step_a_partial`` is logged on the same alarm event, at warning level, but is
not one of these counters: Step A is capped at half the pass by design, so it
is expected on every pass of a catch-up and clears as the window converges.

Until they exist, these counters are not a safety net. The flag
(``TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED``) is off by default.

On a replicated spans table only this module's own inserts wait for a
quorum. Its reads ask for no sequential consistency, which would hide rows
other writers insert without a quorum; instead each run syncs the replica it
reads from (``SYSTEM SYNC REPLICA ... LIGHTWEIGHT``) on a pinned session
first.

Any other job that rewrites spans or ``end_users`` rows of collector projects
(erasure, rewriting span attributes) takes the same lease through ``acquire_lease``,
``renew_lease_or_abort`` and ``release_lease``.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, TypeGuard

import structlog
from django.conf import settings
from django.core.cache import cache

from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.curated_writer import (
    _END_USER_COLUMNS,
    CuratedEndUser,
    CuratedWriteError,
    external_tables,
    insert_curated_end_users,
)
from tracer.services.clickhouse.v2.query_builders import columns as cols
from tracer.services.private_boundary_log import PrivateBoundaryLogger
from tracer.services.simulation_visibility import marked_row_sql

logger = structlog.get_logger(__name__)
_private_log = PrivateBoundaryLogger(__name__)

# ─── Cache keys (Django cache; values are project ids, µs integers, counts) ──
LOCK_KEY = "tracer:collector_end_users:lock:v1"
WATERMARK_KEY = "tracer:collector_end_users:watermark:v1"
PENDING_KEY = "tracer:collector_end_users:pending:v2"
RR_CURSOR_KEY = "tracer:collector_end_users:rr_cursor:v1"
GAUGE_LAST_KEY = "tracer:collector_end_users:gauge_last:v1"
GAUGE_CURSOR_KEY = "tracer:collector_end_users:gauge_cursor:v1"
GAUGE_PARTIAL_KEY = "tracer:collector_end_users:gauge_partial:v1"

# ─── Settings ────────────────────────────────────────────────────────────────
ENABLED_SETTING = "TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED"
REPLICATED_WRITE_SETTING = "TRACER_COLLECTOR_END_USER_REPLICATED_WRITE"
_SETTING_PREFIX = "TRACER_COLLECTOR_END_USER_"
# Defaults of the numeric settings, read as TRACER_COLLECTOR_END_USER_<name>.
# The specs in tfc/settings/runtime_setting_specs.py are authoritative and
# validated at settings import; these apply only where a setting is absent.
_KNOB_DEFAULTS: dict[str, int] = {
    "LAG_S": 60,
    "LOOKBACK_S": 1_800,
    "OVERLAP_S": 600,
    "MAX_BACKFILL_S": 86_400,
    "PENDING_MAX_BACKFILL_S": 604_800,
    "PENDING_MAX_PROJECTS": 5_000,
    "SLICE_S": 3_600,
    "PASS_DEADLINE_S": 200,
    "LOCK_LEASE_S": 300,
    "STATEMENT_MAX_S": 60,
    "CHUNK_ROWS": 2_000,
    "CHUNK_BYTES": 67_108_864,
    "PASS_ROWS": 20_000,
    "PASS_BYTES": 536_870_912,
    "PROJECT_SHARE_DIVISOR": 4,
    "WRITE_MAX_BYTES_TO_READ": 10 * 1024**3,
    "GAUGE_DAYS": 7,
    "GAUGE_INTERVAL_S": 3_600,
    "GAUGE_BUDGET_S": 60,
    "GAUGE_STATEMENT_MAX_S": 30,
    "GAUGE_MAX_BYTES_TO_READ": 10 * 1024**3,
    "GAUGE_CLASSIFY_KEYS_PER_PROJECT": 2_000,
    "GAUGE_CLASSIFY_KEYS_PER_SWEEP": 10_000,
}
_RESTAMP_CLIENT_TIMEOUT_DEFAULT_S = 90

# ─── Statement limits ────────────────────────────────────────────────────────
_MIN_STATEMENT_S = 5
_DEADLINE_MARGIN_S = 10
_LEASE_MARGIN_S = 15
_MAX_MEMORY_USAGE = 2 * 1024**3
_ROW_OVERHEAD_BYTES = 4 * 1024
# ClickHouse error codes that mean a statement hit a read, time or memory limit.
_OVERFLOW_CODES = frozenset({158, 159, 241, 307})
_ERROR_CODE = re.compile(r"Code:\s*(\d+)")

# ─── Versions ────────────────────────────────────────────────────────────────
_US = 1_000_000
_NS_PER_US = 1_000
# Every span version this module writes (restamp or revert) has this residue in
# its nanoseconds modulo 1000, on both branches of its greatest(). Combined with
# a version above the row's arrival time and a ledger range, it tells a version
# written here from one a collector or Python writer stamped itself.
RESTAMP_VERSION_RESIDUE_NS = 617
# 2000-01-01T00:00:00Z: a span start before this is not trusted as first seen.
_EARLIEST_START_US = 946_684_800 * _US
_MAX_EXACT_FLOAT_INT = 2**53

# ─── Reasons ─────────────────────────────────────────────────────────────────
# Held: the project is blocked until this clears; only the blocker is checked.
HELD_SETTING_UNRESOLVED = "setting_unresolved"
HELD_PII_ENGINES = "pii_engines"
HELD_PII_SCRUB = "pii_scrub"
HELD_KEY_PARITY_PREFIX = "key_parity_"
# Deferred: the project's next turn continues from its floor.
DEFERRED_SHARE = "share_reached"
DEFERRED_CAP = "cap_reached"
DEFERRED_DEADLINE = "deadline"
DEFERRED_CH_ERROR = "ch_error"
# Skipped: the project does not redact now. Its NULL rows are left NULL on
# purpose (nothing is derived without redaction), counted under this name by
# the pass and the command, and under ``GAUGE_NOT_REDACTING_NOW`` by the gauge.
SKIPPED_NOT_REDACTING_NOW = "skipped_not_redacting_now"
GAUGE_NOT_REDACTING_NOW = "intentional_not_redacting_now"

# The session graph metrics a restamp would add to a second time in the
# spans_per_session rollup. The resolver refuses to write while the session
# graph still reads any of them from that rollup.
_ROLLUP_SUM_METRICS = frozenset(
    {
        "cost",
        "total_cost",
        "tokens",
        "total_tokens",
        "prompt_tokens",
        "input_tokens",
        "completion_tokens",
        "output_tokens",
    }
)

# Span attributes the end user is derived from.
_USER_ID = "user.id"
_USER_ID_TYPE = "user.id.type"
_USER_ID_HASH = "user.id.hash"
_USER_METADATA = "user.metadata"
_AUX_PREFIXES = (
    ("typ", _USER_ID_TYPE),
    ("hsh", _USER_ID_HASH),
    ("md", _USER_METADATA),
)


# ─── Errors ──────────────────────────────────────────────────────────────────
class CollectorEndUserResolveError(Exception):
    """A resolve, revert or retire run failed. Carries a fixed code only."""


class LeaseLost(CollectorEndUserResolveError):
    """The lease was renewed by no one or taken by another owner: send nothing
    more and write no state."""


class LeaseBusy(CollectorEndUserResolveError):
    """Another owner holds the lease."""


class DeadlineReached(CollectorEndUserResolveError):
    """Too little time is left before the deadline or the lease for a
    statement; it was not sent."""


class StatementFailed(CollectorEndUserResolveError):
    """A ClickHouse statement failed. Holds the exception class name and the
    server's error code when it gave one, never its message."""

    def __init__(self, error_type: str, code: int | None = None):
        super().__init__(f"statement failed ({error_type})")
        self.error_type = error_type
        self.code = code

    @property
    def overflow(self) -> bool:
        return self.code in _OVERFLOW_CODES


class UnredactedDeriveRefused(CollectorEndUserResolveError):
    """An end user was to be derived without redaction. The resolver derives
    only for a project that redacts now, with keyed tokens; this stops the run
    before anything derived that way is written."""


class RevertShortfall(CollectorEndUserResolveError):
    """A revert or retire wrote fewer rows than it selected. ``result`` holds
    the run's counts, which are value-free."""

    def __init__(self, reason: str, result: dict[str, Any]):
        super().__init__(f"collector_end_user_revert_shortfall:{reason}")
        self.reason = reason
        self.result = result


# ─── Settings access ─────────────────────────────────────────────────────────
def resolve_enabled() -> bool:
    """Whether the resolver may write (``ENABLED_SETTING``, off by default)."""
    return bool(getattr(settings, ENABLED_SETTING, False))


def _knobs() -> dict[str, int]:
    """The numeric settings, resolved once per run."""
    return {
        name: int(getattr(settings, _SETTING_PREFIX + name, default))
        for name, default in _KNOB_DEFAULTS.items()
    }


def _replicated_write_mode() -> str:
    mode = str(getattr(settings, REPLICATED_WRITE_SETTING, "auto")).strip().lower()
    return mode if mode in ("auto", "on", "off") else "auto"


def _restamp_client_timeout_s() -> int:
    from tfc.settings import runtime_setting_specs

    return int(
        getattr(
            runtime_setting_specs,
            "COLLECTOR_END_USER_RESTAMP_CLIENT_TIMEOUT_SECONDS",
            _RESTAMP_CLIENT_TIMEOUT_DEFAULT_S,
        )
    )


def rollup_sum_guard_ok() -> bool:
    """Whether the session graph no longer reads a sum metric from the
    spans_per_session rollup, which every restamped span would add to again."""
    try:
        from tracer.services.clickhouse import session_graph
    except Exception:  # noqa: BLE001 - unknown routing refuses
        return False
    routed = getattr(session_graph, "_SESSION_ROLLUP_METRICS", None)
    if routed is None:
        return False
    return not (frozenset(routed) & _ROLLUP_SUM_METRICS)


# ─── Lease (token-fenced; Redis Lua, or a process lock on a local cache) ────
_REDIS_ACQUIRE_SCRIPT = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then
    return 1
end
return 0
"""

_REDIS_RENEW_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('PEXPIRE', KEYS[1], ARGV[2])
    return 1
end
return 0
"""

_REDIS_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('DEL', KEYS[1])
    return 1
end
return 0
"""

# KEYS[1] is the lease and ARGV[1] its token; KEYS[i] gets ARGV[i] for i >= 2,
# with no expiry.
_REDIS_FENCED_WRITE_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
    return 0
end
for i = 2, #KEYS do
    redis.call('SET', KEYS[i], ARGV[i])
end
return 1
"""

_LEASE_FALLBACK_LOCK = threading.RLock()


def _redis_cache_client() -> Any | None:
    """django-redis' client adapter, or None for a local cache, which has no
    ``client``. Read by name: ``BaseCache`` does not declare it."""
    return getattr(cache, "client", None)


def acquire_lease(key: str, token: str, *, lease_s: int) -> bool:
    """Take the lease *key* for *token* for *lease_s* seconds, unless another
    token holds it. Never raises; a failure is not an acquisition."""
    try:
        redis_client = _redis_cache_client()
        if redis_client is None:
            with _LEASE_FALLBACK_LOCK:
                return bool(cache.add(key, token, timeout=lease_s))
        raw = redis_client.get_client(write=True)
        return bool(
            raw.eval(
                _REDIS_ACQUIRE_SCRIPT,
                1,
                redis_client.make_key(key),
                redis_client.encode(token),
                int(lease_s * 1000),
            )
        )
    except Exception as exc:  # noqa: BLE001 - not acquired
        logger.warning("collector_end_user_lease_failed", error_type=type(exc).__name__)
        return False


def renew_lease_or_abort(
    token: str, *, key: str = LOCK_KEY, lease_s: int | None = None
) -> float:
    """Extend the lease *key* to a full *lease_s* from now while *token* holds
    it, and return when it now expires on ``time.monotonic``'s clock (measured
    from before the renewal, so never late). Raises ``LeaseLost`` when *token*
    no longer holds it or the renewal fails."""
    lease_s = int(lease_s if lease_s is not None else _knobs()["LOCK_LEASE_S"])
    started = time.monotonic()
    renewed = False
    try:
        redis_client = _redis_cache_client()
        if redis_client is None:
            with _LEASE_FALLBACK_LOCK:
                if cache.get(key) == token:
                    cache.set(key, token, timeout=lease_s)
                    renewed = True
        else:
            raw = redis_client.get_client(write=True)
            renewed = bool(
                raw.eval(
                    _REDIS_RENEW_SCRIPT,
                    1,
                    redis_client.make_key(key),
                    redis_client.encode(token),
                    lease_s * 1000,
                )
            )
    except Exception as exc:  # noqa: BLE001 - a failed renewal is a lost lease
        logger.warning(
            "collector_end_user_lease_renew_failed", error_type=type(exc).__name__
        )
    if not renewed:
        raise LeaseLost("lease_lost")
    return started + lease_s


def release_lease(key: str, token: str) -> bool:
    """Drop the lease *key* if *token* still holds it; never a replacement
    owner's. Never raises."""
    try:
        redis_client = _redis_cache_client()
        if redis_client is None:
            with _LEASE_FALLBACK_LOCK:
                if cache.get(key) == token:
                    cache.delete(key)
                    return True
                return False
        raw = redis_client.get_client(write=True)
        return bool(
            raw.eval(
                _REDIS_RELEASE_SCRIPT,
                1,
                redis_client.make_key(key),
                redis_client.encode(token),
            )
        )
    except Exception as exc:  # noqa: BLE001 - the lease expires on its own
        logger.warning(
            "collector_end_user_lease_release_failed", error_type=type(exc).__name__
        )
        return False


def fenced_state_write(
    token: str, values: Mapping[str, Any], *, key: str = LOCK_KEY
) -> bool:
    """Write every cache key of *values*, with no expiry, only while *token*
    holds the lease *key*, atomically on Redis. A stale owner never overwrites
    state. Returns whether it wrote; never raises."""
    if not values:
        return True
    try:
        redis_client = _redis_cache_client()
        if redis_client is None:
            with _LEASE_FALLBACK_LOCK:
                if cache.get(key) != token:
                    return False
                cache.set_many(dict(values), timeout=None)
                return True
        raw = redis_client.get_client(write=True)
        names = [redis_client.make_key(key)]
        args = [redis_client.encode(token)]
        for name, value in values.items():
            names.append(redis_client.make_key(name))
            args.append(redis_client.encode(value))
        return bool(raw.eval(_REDIS_FENCED_WRITE_SCRIPT, len(names), *names, *args))
    except Exception as exc:  # noqa: BLE001 - counted by the caller
        logger.warning(
            "collector_end_user_state_write_failed", error_type=type(exc).__name__
        )
        return False


# ─── Client ──────────────────────────────────────────────────────────────────
class _ClientHolder:
    """The resolver's shared client, built once per process under ``lock``."""

    def __init__(self) -> None:
        self.client: Any = None
        self.lock = threading.Lock()


_shared_client = _ClientHolder()


def _new_restamp_client(session_id: str | None = None):
    import clickhouse_connect

    cfg = get_v2_config()
    kwargs: dict[str, Any] = {}
    if session_id is not None:
        kwargs["session_id"] = session_id
    return clickhouse_connect.get_client(
        host=cfg["host"],
        port=cfg["http_port"],
        username=cfg["user"],
        password=cfg["password"] or "",
        database=cfg["database"],
        send_receive_timeout=_restamp_client_timeout_s(),
        **kwargs,
    )


def _get_restamp_client():
    """The resolver's own client, built once: its receive timeout outlasts every
    statement's ``max_execution_time``, so the server aborts a statement before
    the client gives up on it. Not the 15 s live-mirror client."""
    client = _shared_client.client
    if client is not None:
        return client
    with _shared_client.lock:
        if _shared_client.client is None:
            _shared_client.client = _new_restamp_client()
        return _shared_client.client


def _close_quietly(client: Any) -> None:
    """Close *client*; closing is best effort, so a failure is only logged,
    by its class."""
    try:
        client.close()
    except Exception as exc:  # noqa: BLE001 - closing is best effort
        logger.debug(
            "collector_end_user_client_close_failed", error_type=type(exc).__name__
        )


def _reset_restamp_client() -> None:
    with _shared_client.lock:
        if _shared_client.client is not None:
            _close_quietly(_shared_client.client)
        _shared_client.client = None


def _error_code(exc: BaseException) -> int | None:
    """The ClickHouse error code in *exc*, read as an integer only."""
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    match = _ERROR_CODE.search(str(exc))
    return int(match.group(1)) if match else None


# ─── Run: lease, deadline, counters and the one statement path ───────────────
@dataclass
class _Run:
    """One run's lease, deadline, counters and ledger. Every ClickHouse
    statement goes through ``statement``, which renews the lease first, bounds
    the statement by what is left of the lease and the deadline, and resets the
    client after a failure."""

    token: str
    knobs: dict[str, int]
    deadline: float
    lease_expiry: float
    pass_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    counts: Counter = field(default_factory=Counter)
    ledger: list[dict[str, Any]] = field(default_factory=list)
    project_counts: dict[str, Counter] = field(default_factory=dict)
    replicated: bool = False
    columns: list[str] = field(default_factory=list)
    ch_now_us: int = 0
    rows_written: int = 0
    bytes_written: int = 0
    sleep_s: float = 0.0
    _session_client: Any = None
    _synced: bool = False

    @property
    def lease_s(self) -> int:
        return self.knobs["LOCK_LEASE_S"]

    def count(self, name: str, n: int = 1, project_id: str | None = None) -> None:
        if not n:
            return
        self.counts[name] += n
        if project_id is not None:
            self.project_counts.setdefault(project_id, Counter())[name] += n

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def renew(self) -> None:
        self.lease_expiry = renew_lease_or_abort(self.token, lease_s=self.lease_s)

    def client(self):
        if self._session_client is not None:
            return self._session_client
        return _get_restamp_client()

    def pin_session(self) -> None:
        """Send the rest of the run through one session (replicated tables)."""
        if self._session_client is None:
            self._session_client = _new_restamp_client(uuid.uuid4().hex)

    def close(self) -> None:
        if self._session_client is not None:
            _close_quietly(self._session_client)
            self._session_client = None

    def _reset(self) -> None:
        if self._session_client is not None:
            self.close()
            self._session_client = _new_restamp_client(uuid.uuid4().hex)
            # A new session may land on another replica: sync it again before
            # the next statement.
            self._synced = False
        else:
            _reset_restamp_client()

    def sync_replica(self) -> None:
        """Bring the replica this run's session reads from up to date with the
        parts the other replicas already hold (``_SYNC_REPLICA_SQL``), before
        the run reads spans. Every later statement goes through the same
        session, so it reads from that replica while the client reaches one
        server per session (no load balancer that ignores the session). A
        failure counts ``replica_sync_failed``, raises the alarm and raises
        ``StatementFailed``; nothing after it is sent."""
        self.renew()
        limit_s = self._limit_s(False)
        if limit_s < _MIN_STATEMENT_S:
            raise DeadlineReached("deadline_reached")
        failed: str | None = None
        code: int | None = None
        try:
            # The sync waits for up to receive_timeout; it and
            # max_execution_time are both the statement's limit.
            self.client().command(
                _SYNC_REPLICA_SQL,
                settings={"max_execution_time": limit_s, "receive_timeout": limit_s},
            )
        except Exception as exc:  # noqa: BLE001 - re-raised below, value-free
            failed = type(exc).__name__
            code = _error_code(exc)
        if failed is not None:
            self._reset()
            self.count("replica_sync_failed")
            _alarm(self, "replica_sync_failed", error_type=failed)
            raise StatementFailed(failed, code)
        self._synced = True

    def _limit_s(self, gauge: bool) -> int:
        now = time.monotonic()
        ceiling = self.knobs["GAUGE_STATEMENT_MAX_S" if gauge else "STATEMENT_MAX_S"]
        return int(
            min(
                ceiling,
                self.deadline - now - _DEADLINE_MARGIN_S,
                self.lease_expiry - now - _LEASE_MARGIN_S,
            )
        )

    def _settings(self, limit_s: int, *, write: bool) -> dict[str, Any]:
        # A write reads its source rows under a limit of its own, so the
        # gauge's sizing never decides whether a restamp can run.
        read_limit = "WRITE_MAX_BYTES_TO_READ" if write else "GAUGE_MAX_BYTES_TO_READ"
        values: dict[str, Any] = {
            "max_execution_time": limit_s,
            "timeout_overflow_mode": "throw",
            "max_threads": 2,
            "max_memory_usage": _MAX_MEMORY_USAGE,
            "max_bytes_to_read": self.knobs[read_limit],
            "read_overflow_mode": "throw",
        }
        if write:
            values.update(
                {
                    "max_insert_threads": 1,
                    "max_partitions_per_insert_block": 1,
                    "asterisk_include_materialized_columns": 0,
                    "asterisk_include_alias_columns": 0,
                }
            )
        # Only this module's own inserts wait for a quorum. Reads never ask for
        # sequential consistency: other writers fill spans without a quorum,
        # and such a read leaves out their rows that landed in a partition
        # after the last quorum insert there. The replica is brought up to
        # date before a run reads instead (``sync_replica``).
        if self.replicated and write:
            values.update(
                {
                    "insert_quorum": "auto",
                    "insert_quorum_parallel": 0,
                    "insert_quorum_timeout": max(1, limit_s - 1) * 1000,
                }
            )
        return values

    def statement(
        self,
        send: Callable[[Any, dict[str, Any]], Any],
        *,
        write: bool = False,
        gauge: bool = False,
    ) -> Any:
        """Renew the lease, then call ``send(client, settings)``. Raises
        ``LeaseLost``, ``DeadlineReached`` (nothing sent) or
        ``StatementFailed`` (value-free, no cause or context). On a replicated
        spans table, a session not yet synced is synced first."""
        if self.replicated and not self._synced:
            self.sync_replica()
        self.renew()
        limit_s = self._limit_s(gauge)
        if limit_s < _MIN_STATEMENT_S:
            raise DeadlineReached("deadline_reached")
        failed: str | None = None
        code: int | None = None
        try:
            return send(self.client(), self._settings(limit_s, write=write))
        except CuratedWriteError:
            failed = "CuratedWriteError"
        except Exception as exc:  # noqa: BLE001 - re-raised below, value-free
            failed = type(exc).__name__
            code = _error_code(exc)
        self._reset()
        raise StatementFailed(failed, code)

    def query(
        self,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
        *,
        external: Any = None,
        gauge: bool = False,
    ) -> list[tuple]:
        def send(client, values):
            result = client.query(
                sql,
                parameters=dict(parameters or {}),
                settings=values,
                external_data=external,
            )
            return list(result.result_rows)

        rows: list[tuple] = self.statement(send, gauge=gauge)
        return rows

    def command(
        self,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
        *,
        external: Any = None,
    ) -> Any:
        def send(client, values):
            return client.command(
                sql,
                parameters=dict(parameters or {}),
                settings=values,
                external_data=external,
            )

        return self.statement(send, write=True)

    def result(self, *, per_project: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {name: int(n) for name, n in self.counts.items() if n}
        out["pass_id"] = self.pass_id
        out["ledger"] = list(self.ledger)
        if per_project:
            out["projects"] = {
                project_id: {name: int(n) for name, n in counts.items() if n}
                for project_id, counts in sorted(self.project_counts.items())
            }
        return out


def _alarm(run: _Run, alarm: str, **fields: Any) -> None:
    """One alarm event. *fields* are project ids, counts and µs bounds only."""
    logger.warning(
        "collector_end_user_alarm", alarm=alarm, pass_id=run.pass_id, **fields
    )


# ─── SQL ─────────────────────────────────────────────────────────────────────
# Templates are plain strings: ``{name:Type}`` are server-side parameters, and
# ``<<NAME>>`` marks a fixed fragment filled in by ``_sql``. No value is ever
# placed in query text.
_STAMP_ORG_PATH = cols.json_path(cols.RESOURCE_ATTRS, "fi.org_id", "String")
_STAMP_PROJECT_PATH = cols.json_path(cols.RESOURCE_ATTRS, "fi.project_id", "String")
_FRAGMENTS: dict[str, str] = {
    # The collector's stamp exists (Step A, discovery).
    "STAMP_EXISTS": _STAMP_ORG_PATH + " IS NOT NULL",
    # The stamp names the row's project and the project's organization in PG.
    # Non-Nullable, so it is safe inside argMax.
    "STAMP_OK": (
        "ifNull("
        + _STAMP_PROJECT_PATH
        + " = toString(project_id) AND "
        + _STAMP_ORG_PATH
        + " = {org:String}, 0)"
    ),
    "USER_ID": (
        "(mapContains(attrs_string, 'user.id')"
        " OR mapContains(attrs_number, 'user.id')"
        " OR position(attributes_extra, '\"user.id\"') > 0)"
    ),
    "SIM": marked_row_sql(map_column=cols.ATTRS_STRING),
    # The spans sort key, exactly as the table's ORDER BY.
    "KEY": "observation_type, service_name, toStartOfHour(start_time), trace_id, id",
    "KH": (
        "cityHash64(observation_type, service_name, toStartOfHour(start_time),"
        " trace_id, id)"
    ),
    # The same key for a row of an external table carrying k_start_us.
    "EXT_KEY": (
        "observation_type, service_name,"
        " toStartOfHour(fromUnixTimestamp64Micro(k_start_us, 'UTC')), trace_id, id"
    ),
    "CREATED_IN": (
        "created_at >= fromUnixTimestamp64Micro({lo:Int64}, 'UTC')"
        " AND created_at < fromUnixTimestamp64Micro({hi:Int64}, 'UTC')"
    ),
    "LATEST_NULL": (
        "argMax(tuple(end_user_id), _version).1 IS NULL"
        " AND argMax(is_deleted, _version) = 0"
    ),
    "LATEST_STAMPED": (
        "argMax(tuple(end_user_id), _version).1 IS NOT NULL"
        " AND argMax(is_deleted, _version) = 0"
    ),
    # A version this module writes: 1 µs apart within a statement, above the
    # copied version, with the reserved residue on both branches.
    "NEW_VERSION": (
        "greatest({base:UInt64} + rowNumberInAllBlocks() * 1000,"
        " (intDiv(s._version, 1000) + 1) * 1000 + {residue:UInt64})"
    ),
}
# Traces of the project with any marked span within a day of {day}: the
# collector withholds end users for every span of such a trace. A template like
# the others: ``_sql`` fills ``<<SIM>>``.
_FRAGMENTS["SIM_TRACES"] = """
SELECT DISTINCT trace_id FROM spans
PREWHERE project_id = {p:UUID}
  AND toDate(start_time) BETWEEN subtractDays({day:Date}, 1)
  AND addDays({day:Date}, 1)
WHERE <<SIM>>
"""
_FRAGMENTS["CANDIDATE"] = (
    "end_user_id IS NULL AND "
    + _FRAGMENTS["STAMP_EXISTS"]
    + " AND "
    + _FRAGMENTS["USER_ID"]
    + " AND NOT "
    + _FRAGMENTS["SIM"]
)


def _sql(template: str, **extra: str) -> str:
    """*template* with each ``<<NAME>>`` filled from *extra* or ``_FRAGMENTS``,
    until none is left (a fragment may name another)."""
    parts = {**_FRAGMENTS, **extra}
    for _ in range(4):
        before = template
        for name, text in parts.items():
            template = template.replace(f"<<{name}>>", text)
        if template == before:
            break
    if "<<" in template:
        raise ValueError("unfilled SQL fragment")
    return template


_CH_NOW_SQL = "SELECT toUnixTimestamp64Micro(now64(6, 'UTC'))"
_CH_NOW_NS_SQL = "SELECT toUnixTimestamp64Nano(now64(9, 'UTC'))"
_PHYSICAL_COLUMNS_SQL = """
SELECT name FROM system.columns
WHERE database = currentDatabase() AND table = 'spans'
  AND default_kind NOT IN ('MATERIALIZED', 'ALIAS')
ORDER BY position
"""
_SPANS_ENGINE_SQL = """
SELECT engine FROM system.tables
WHERE database = currentDatabase() AND name = 'spans'
"""
# Waits until this replica has fetched the parts already logged for it, so a
# run's reads see what other writers committed elsewhere before it started.
_SYNC_REPLICA_SQL = "SYSTEM SYNC REPLICA spans LIGHTWEIGHT"

_STEP_A_SQL = _sql(
    """
SELECT DISTINCT project_id FROM spans
PREWHERE <<CREATED_IN>>
WHERE <<CANDIDATE>>
"""
)

_DAYS_SQL = _sql(
    """
SELECT DISTINCT toDate(start_time) AS day FROM spans
PREWHERE project_id = {p:UUID} AND <<CREATED_IN>>
WHERE <<CANDIDATE>>
ORDER BY day
"""
)

_SIM_TRACES_SQL = _sql("<<SIM_TRACES>>")


def _attribute_selects() -> tuple[list[str], str]:
    """Step B's latest-version reads of the end user attributes, as
    ``(field names, select list)``."""
    names: list[str] = []
    selects: list[str] = []
    for prefix, key, numeric in (
        ("uid", _USER_ID, True),
        ("typ", _USER_ID_TYPE, False),
        ("hsh", _USER_ID_HASH, False),
        ("md", _USER_METADATA, False),
    ):
        literal = "'" + key + "'"
        pairs = [
            (f"{prefix}_has_s", f"mapContains(attrs_string, {literal})"),
            (f"{prefix}_s", f"attrs_string[{literal}]"),
        ]
        if numeric:
            pairs += [
                (f"{prefix}_has_n", f"mapContains(attrs_number, {literal})"),
                (f"{prefix}_n", f"attrs_number[{literal}]"),
            ]
        pairs.append(
            (
                f"{prefix}_x",
                f"if(position(attributes_extra, '\"{key}\"') > 0,"
                f" JSONExtractRaw(attributes_extra, {literal}), '')",
            )
        )
        for name, expr in pairs:
            names.append(name)
            selects.append(f"argMax({expr}, _version) AS {name}")
    return names, ",\n       ".join(selects)


_ATTRIBUTE_FIELDS, _ATTRIBUTE_SELECTS = _attribute_selects()
_STEP_B_FIELDS = (
    "observation_type",
    "service_name",
    "trace_id",
    "id",
    "kh",
    "k_start_us",
    "arrived_us",
    "read_version",
    "stamp_ok",
    "est_len",
    "session_id",
    "cost",
    "total_tokens",
    *_ATTRIBUTE_FIELDS,
)

# Step B: per project, start_time day and created_at slice, the keys found in
# the slice, grouped by exactly the sort key, kept while their latest version
# has no end user and is not deleted. Paged by the key hash.
_STEP_B_SQL = _sql(
    """
SELECT observation_type, service_name, trace_id, id,
       <<KH>> AS kh,
       toUnixTimestamp64Micro(argMax(start_time, _version)) AS k_start_us,
       toUnixTimestamp64Micro(min(created_at)) AS arrived_us,
       max(_version) AS read_version,
       argMax(<<STAMP_OK>>, _version) AS stamp_ok,
       argMax(input_length + output_length, _version) AS est_len,
       argMax(tuple(trace_session_id), _version).1 AS session_id,
       argMax(cost, _version) AS cost,
       argMax(total_tokens, _version) AS total_tokens,
       <<ATTRS>>
FROM spans
PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
WHERE (<<KEY>>) IN (
        SELECT <<KEY>> FROM spans
        PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
             AND <<CREATED_IN>>
        WHERE <<CANDIDATE>>)
  AND <<KH>> > {after:UInt64}
GROUP BY <<KEY>>
HAVING <<LATEST_NULL>>
ORDER BY kh
LIMIT {limit:UInt64}
""",
    ATTRS=_ATTRIBUTE_SELECTS,
)

# Gauge stage 1: candidate rows per project and start_time day in a slice.
_GAUGE_UNITS_SQL = _sql(
    """
SELECT project_id, toDate(start_time) AS day, count() AS null_rows
FROM spans
PREWHERE <<CREATED_IN>>
WHERE <<CANDIDATE>>
GROUP BY project_id, day
ORDER BY project_id, day
"""
)

# Gauge stage 1: candidate keys of one project and day, latest version taken
# over every version of the key, not only those in the slice.
_GAUGE_CANDIDATES_SQL = _sql(
    """
SELECT count() FROM (
    SELECT 1 FROM spans
    PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
    WHERE (<<KEY>>) IN (
            SELECT <<KEY>> FROM spans
            PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
                 AND <<CREATED_IN>>
            WHERE <<CANDIDATE>>)
    GROUP BY <<KEY>>
    HAVING <<LATEST_NULL>>)
"""
)

_END_USER_STATES_SQL = """
SELECT end_user_id, is_deleted,
       toUnixTimestamp64Micro(first_seen) - toUnixTimestamp64Micro(version) AS d
FROM end_users FINAL
PREWHERE project_id = {p:UUID}
WHERE end_user_id IN (SELECT end_user_id FROM _eu_ids)
"""

_KEYS_STRUCTURE = (
    "observation_type String, service_name String, trace_id String, id String, "
    "k_start_us Int64, read_version UInt64"
)
_RESTAMP_STRUCTURE = _KEYS_STRUCTURE + ", end_user_id UUID"
_IDS_STRUCTURE = "end_user_id UUID"


def _quote(name: str) -> str:
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def _copy_sql(
    columns: Sequence[str],
    *,
    keys_table: str,
    end_user_expr: str,
    source_filter: str,
    latest_rule: str,
    extra_where: str = "",
) -> str:
    """INSERT ... SELECT that writes a new version of each key in *keys_table*
    whose version read (``read_version``) is still the latest for its exact
    sort key and meets *latest_rule*, copying every physical column of that
    version except ``end_user_id`` (*end_user_expr*) and ``_version``."""
    column_list = ", ".join(_quote(c) for c in columns)
    select_list = []
    for c in columns:
        if c == "end_user_id":
            select_list.append(end_user_expr)
        elif c == "_version":
            select_list.append("<<NEW_VERSION>>")
        else:
            select_list.append("s." + _quote(c))
    template = """
INSERT INTO spans (<<COLUMNS>>)
SELECT <<SELECT>>
FROM (
    SELECT <<COLUMNS>>, toStartOfHour(start_time) AS _rs_hour FROM spans
    PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
    WHERE <<SOURCE_FILTER>>
      AND (observation_type, service_name, toStartOfHour(start_time), trace_id, id,
           _version) IN (
            SELECT <<KEY>>, max(_version) FROM spans
            PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
            WHERE (<<KEY>>) IN (SELECT <<EXT_KEY>> FROM <<KEYS>>)
            GROUP BY <<KEY>>
            HAVING <<LATEST_RULE>>)
) AS s
INNER JOIN (
    SELECT *, toStartOfHour(fromUnixTimestamp64Micro(k_start_us, 'UTC')) AS hour
    FROM <<KEYS>>
) AS m
    ON s.observation_type = m.observation_type
   AND s.service_name = m.service_name
   AND s._rs_hour = m.hour
   AND s.trace_id = m.trace_id
   AND s.id = m.id
   AND s._version = m.read_version
<<EXTRA_WHERE>>
LIMIT 1 BY s.observation_type, s.service_name, s._rs_hour, s.trace_id, s.id
"""
    return _sql(
        template,
        COLUMNS=column_list,
        SELECT=",\n       ".join(select_list),
        SOURCE_FILTER=source_filter,
        LATEST_RULE=_FRAGMENTS[latest_rule],
        KEYS=keys_table,
        EXTRA_WHERE=extra_where,
    )


def _restamp_sql(columns: Sequence[str]) -> str:
    # Keys of simulated traces never reach _restamp: Step B reads the project
    # day's simulated traces once and drops their keys, so the statement does
    # not scan for them again per chunk. A mark that lands after that read is
    # the same late-mark case as one that lands after the restamp.
    return _copy_sql(
        columns,
        keys_table="_restamp",
        end_user_expr="m.end_user_id",
        source_filter="end_user_id IS NULL AND is_deleted = 0",
        latest_rule="LATEST_NULL",
        extra_where=(
            "WHERE m.end_user_id NOT IN (\n"
            "    SELECT end_user_id FROM end_users FINAL\n"
            "    PREWHERE project_id = {p:UUID}\n"
            "    WHERE is_deleted = 1\n"
            "      AND end_user_id IN (SELECT end_user_id FROM _restamp))"
        ),
    )


def _revert_sql(columns: Sequence[str]) -> str:
    return _copy_sql(
        columns,
        keys_table="_revert",
        end_user_expr="CAST(NULL, 'Nullable(UUID)')",
        source_filter="end_user_id IS NOT NULL AND is_deleted = 0",
        latest_rule="LATEST_STAMPED",
    )


# Rows a statement of this module wrote for the keys of *keys_table*: versions
# from the statement's base with the reserved residue.
_WRITTEN_SQL = """
SELECT count(), min(_version), max(_version) FROM spans
PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
WHERE _version >= {base:UInt64} AND _version % 1000 = {residue:UInt64}
  AND <<STAMPED>>
  AND (<<KEY>>) IN (SELECT <<EXT_KEY>> FROM <<KEYS>>)
"""


def _written_sql(*, keys_table: str, stamped: bool) -> str:
    return _sql(
        _WRITTEN_SQL,
        STAMPED="end_user_id IS NOT NULL" if stamped else "end_user_id IS NULL",
        KEYS=keys_table,
    )


# ─── Value rebuild ───────────────────────────────────────────────────────────
_PARSE_ERRORS = (ValueError, TypeError, json.JSONDecodeError, OverflowError)


def _number_text(value: Any) -> tuple[str | None, str]:
    """An id stored as a number, as integer text, or the reason it is not one."""
    try:
        number = float(value)
        if not math.isfinite(number) or not number.is_integer():
            return None, "value_unparseable"
        if abs(number) > _MAX_EXACT_FLOAT_INT:
            return None, "value_unparseable"
        integer = int(number)
    except _PARSE_ERRORS:
        return None, "value_unparseable"
    return (str(integer), "ok") if integer else (None, "value_empty")


def _json_id_text(parsed: Any) -> tuple[str | None, str]:
    if parsed is None:
        return None, "value_empty"
    if isinstance(parsed, bool):
        return None, "value_unsupported"
    if isinstance(parsed, str):
        return (parsed, "ok") if parsed else (None, "value_empty")
    if isinstance(parsed, int):
        try:
            return (str(parsed), "ok") if parsed else (None, "value_empty")
        except _PARSE_ERRORS:
            return None, "value_unparseable"
    if isinstance(parsed, float):
        return _number_text(parsed)
    return None, "value_unsupported"


def _rebuild_user_id(row: Mapping[str, Any]) -> tuple[str | None, str]:
    """The latest version's ``user.id`` as the OTLP paths would read it: text
    as stored, an integral number as its integer text. Returns ``(value,
    "ok")`` or ``(None, reason)``. Never raises."""
    if row["uid_has_s"]:
        text = row["uid_s"]
        return (text, "ok") if text else (None, "value_empty")
    if row["uid_has_n"]:
        return _number_text(row["uid_n"])
    raw = row["uid_x"]
    if not raw:
        return None, "value_missing"
    try:
        parsed = json.loads(raw)
    except _PARSE_ERRORS:
        return None, "value_unparseable"
    return _json_id_text(parsed)


def _rebuild_attributes(row: Mapping[str, Any]) -> tuple[dict | None, str]:
    """The end user attributes of the latest version, or ``(None, reason)``."""
    user_id, reason = _rebuild_user_id(row)
    if user_id is None:
        return None, reason
    attributes: dict[str, Any] = {_USER_ID: user_id}
    for prefix, key in _AUX_PREFIXES:
        if row[f"{prefix}_has_s"]:
            attributes[key] = row[f"{prefix}_s"]
            continue
        raw = row[f"{prefix}_x"]
        if not raw:
            continue
        try:
            attributes[key] = json.loads(raw)
        except _PARSE_ERRORS:
            return None, "value_unparseable"
    return attributes, "ok"


# ─── Projects ────────────────────────────────────────────────────────────────
@dataclass
class _Project:
    """A project being resolved in this run. The derive cache holds values for
    this run only, in this process. ``redacting`` is True for every context
    ``_prepare_project`` builds; ``_derive`` refuses any other."""

    project: Any
    project_id: str
    org: str
    redacting: bool
    derive_cache: dict[str, CuratedEndUser | None] = field(default_factory=dict)
    scrub_cache: dict = field(default_factory=dict)
    sessions: set = field(default_factory=set)
    candidate_cost: float = 0.0
    candidate_tokens: int = 0


def _load_projects(project_ids: Iterable[str]) -> dict[str, Any]:
    """PG projects by id, simulation and deleted projects included."""
    from tracer.models.project import Project

    ids = sorted({str(pid) for pid in project_ids})
    if not ids:
        return {}
    return {str(p.pk): p for p in Project.with_simulation.filter(pk__in=ids)}


def _parity() -> str:
    """Key parity with the ingesting processes (``id_signer_parity``); this
    process's own publication never counts."""
    from tracer.utils.id_signer_fingerprint import id_signer_parity

    return id_signer_parity()


def _parity_ok(parity: str) -> bool:
    from tracer.utils.id_signer_fingerprint import PARITY_OK

    return parity == PARITY_OK


def _engines_ready() -> bool:
    from tracer.utils.pii_scrubber import require_engines

    try:
        require_engines()
    except Exception:  # noqa: BLE001 - any failure means not ready
        return False
    return True


def _prepare_project(
    project: Any, project_id: str, parity: str
) -> tuple[_Project | None, str, str]:
    """Whether *project* can be resolved now: ``(context, "ok", "")``,
    ``(None, "skip", count)`` for a project left NULL on purpose, or
    ``(None, "held", reason)`` for one blocked until *reason* clears. Reads no
    span.

    Only a project that redacts now is resolved, and only with key parity
    ``ok`` and the PII engines ready. One that does not redact now is skipped
    (``SKIPPED_NOT_REDACTING_NOW``): the collector leaves a row NULL only
    where it saw the project as redacting or could not tell, so no end user is
    derived for it without redaction."""
    if project is None or project.deleted:
        return None, "skip", "skipped_project_deleted"
    if project.simulation_agent_id is not None:
        return None, "skip", "skipped_simulation_project"
    if project.trace_type != "observe":
        return None, "skip", "skipped_not_observe"
    from tracer.utils.pii_settings import pii_redaction_for_project

    try:
        redacting = pii_redaction_for_project(project)
    except Exception:  # noqa: BLE001 - unresolved fails closed
        return None, "held", HELD_SETTING_UNRESOLVED
    if not redacting:
        return None, "skip", SKIPPED_NOT_REDACTING_NOW
    if not _parity_ok(parity):
        return None, "held", HELD_KEY_PARITY_PREFIX + str(parity)
    if not _engines_ready():
        return None, "held", HELD_PII_ENGINES
    context = _Project(
        project=project,
        project_id=project_id,
        org=str(project.organization_id),
        redacting=True,
    )
    return context, "ok", ""


def _derive(pctx: _Project, attributes: dict[str, Any]) -> CuratedEndUser | None:
    """``derive_collector_end_user`` for *attributes*, with redaction, cached
    for the run. Raises ``PIIScrubError`` as it does, and
    ``UnredactedDeriveRefused``, before any value is read, for a context
    without redaction."""
    from tracer.utils.create_otel_span import derive_collector_end_user

    if pctx.redacting is not True:
        raise UnredactedDeriveRefused("unredacted_derive_refused")
    cache_key = json.dumps(attributes, sort_keys=True, default=str)
    if cache_key in pctx.derive_cache:
        return pctx.derive_cache[cache_key]
    end_user = derive_collector_end_user(
        attributes,
        pctx.project,
        pctx.org,
        redacting=True,
        scrub_cache=pctx.scrub_cache,
    )
    pctx.derive_cache[cache_key] = end_user
    return end_user


# ─── Scan and write ──────────────────────────────────────────────────────────
Tally = Callable[..., None]


@dataclass
class _DayScan:
    """One day's Step B scan. ``last_kh`` is the last key hash read;
    ``done_kh`` the last up to which every key was handled (written, or left
    NULL for its reason), where a later scan of the day can resume."""

    finished: bool = True
    reason: str = ""
    last_kh: int = 0
    done_kh: int = 0
    keys_seen: int = 0
    rows_written: int = 0


def _simulated_traces(run: _Run, pctx: _Project, day: date, *, gauge: bool) -> set:
    rows = run.query(
        _SIM_TRACES_SQL, {"p": pctx.project_id, "day": day.isoformat()}, gauge=gauge
    )
    return {row[0] for row in rows}


def _end_user_states(
    run: _Run, pctx: _Project, ids: Sequence[str], *, gauge: bool
) -> dict[str, tuple[bool, int]]:
    """``end_users`` state of each of *ids*: ``(deleted, first_seen - version
    in µs)``; an id with no row is absent."""
    external = external_tables(
        [("_eu_ids", _IDS_STRUCTURE, [{"end_user_id": i} for i in ids])]
    )
    rows = run.query(
        _END_USER_STATES_SQL, {"p": pctx.project_id}, external=external, gauge=gauge
    )
    return {str(eu_id): (bool(deleted), int(d)) for eu_id, deleted, d in rows}


def _classify_page(
    run: _Run,
    pctx: _Project,
    keys: list[dict[str, Any]],
    simulated: set,
    tally: Tally,
    *,
    gauge: bool,
) -> list[tuple[dict[str, Any], CuratedEndUser, bool]]:
    """The keys of a Step B page that would be stamped, each with its end user
    and whether ``end_users`` lacks its row. Every other key is counted under
    its reason. Raises ``PIIScrubError`` from the derivation."""
    derived: list[tuple[dict[str, Any], CuratedEndUser]] = []
    for key in keys:
        if key["trace_id"] in simulated:
            tally("skipped_simulated_trace")
            continue
        if not key["stamp_ok"]:
            tally("skipped_stamp_mismatch")
            continue
        attributes, reason = _rebuild_attributes(key)
        if attributes is None:
            tally(reason)
            continue
        end_user = _derive(pctx, attributes)
        if end_user is None:
            tally("skipped_not_derived")
            continue
        if int(key["read_version"]) == 0:
            tally("zero_version")
        derived.append((key, end_user))
    if not derived:
        return []
    ids = sorted({str(end_user.end_user_id) for _, end_user in derived})
    states = _end_user_states(run, pctx, ids, gauge=gauge)
    ready: list[tuple[dict[str, Any], CuratedEndUser, bool]] = []
    python_path_ids: set[str] = set()
    for key, end_user in derived:
        eu_id = str(end_user.end_user_id)
        state = states.get(eu_id)
        if state is not None and state[0]:
            tally("skipped_deleted_end_user")
            continue
        if state is not None and state[1] == 0:
            python_path_ids.add(eu_id)
        ready.append((key, end_user, state is None))
    # The runtime parity proof: ids the live mirrors (first_seen = version)
    # already wrote. Near zero in a project fed by both paths means the two
    # derive different ids.
    tally("parity_proof_python_ids", len(python_path_ids))
    return ready


def _key_bytes(key: Mapping[str, Any]) -> int:
    return int(key["est_len"] or 0) + _ROW_OVERHEAD_BYTES


def _first_seen(
    run: _Run,
    ready: list[tuple[dict[str, Any], CuratedEndUser, bool]],
    tally: Tally,
) -> dict[str, int]:
    """Per end user id of *ready*, the first-seen time in µs: the least, over
    its keys, of the span start when it lies between 2000-01-01 and the
    server's clock, else the key's first arrival; never after the server's
    clock."""
    first: dict[str, int] = {}
    for key, end_user, _absent in ready:
        start = int(key["k_start_us"])
        if _EARLIEST_START_US <= start <= run.ch_now_us:
            seen = start
        else:
            seen = int(key["arrived_us"])
            tally("start_time_out_of_range")
        eu_id = str(end_user.end_user_id)
        first[eu_id] = min(first.get(eu_id, seen), seen, run.ch_now_us)
    return first


def _new_base(run: _Run) -> int:
    """A version base from the server's clock with the reserved residue."""
    now_ns = int(run.query(_CH_NOW_NS_SQL)[0][0])
    return (now_ns // _NS_PER_US) * _NS_PER_US + RESTAMP_VERSION_RESIDUE_NS


def _key_row(key: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "observation_type": key["observation_type"],
        "service_name": key["service_name"],
        "trace_id": key["trace_id"],
        "id": key["id"],
        "k_start_us": int(key["k_start_us"]),
        "read_version": int(key["read_version"]),
    }


def _ledger(
    run: _Run, phase: str, project_id: str, day: date, **values: int
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "pass_id": run.pass_id,
        "project_id": project_id,
        "day": day.isoformat(),
        **values,
    }
    logger.info("collector_end_user_restamp_ledger", phase=phase, **entry)
    return entry


def _restamp_chunk(
    run: _Run,
    pctx: _Project,
    day: date,
    chunk: list[tuple[dict[str, Any], CuratedEndUser, bool]],
    tally: Tally,
    end_users_inserted: int,
) -> int:
    """Write the new version of each key in *chunk*; return how many were
    written, read back from the table (an insert's own summary also counts
    the rows its materialized views wrote)."""
    base = _new_base(run)
    rows = [
        {**_key_row(key), "end_user_id": str(end_user.end_user_id)}
        for key, end_user, _absent in chunk
    ]
    max_read = max(row["read_version"] for row in rows)
    estimate_max = max(
        base + (len(rows) - 1) * _NS_PER_US,
        (max_read // _NS_PER_US + 1) * _NS_PER_US + RESTAMP_VERSION_RESIDUE_NS,
    )
    # Logged before sending, so a statement that commits in part is findable.
    _ledger(
        run,
        "attempted",
        pctx.project_id,
        day,
        version_min=base,
        version_max=estimate_max,
        rows=len(rows),
        end_users_inserted=end_users_inserted,
    )
    external = external_tables([("_restamp", _RESTAMP_STRUCTURE, rows)])
    parameters = {
        "p": pctx.project_id,
        "day": day.isoformat(),
        "base": base,
        "residue": RESTAMP_VERSION_RESIDUE_NS,
    }
    run.command(_restamp_sql(run.columns), parameters, external=external)
    written, version_min, version_max = run.query(
        _written_sql(keys_table="_restamp", stamped=True),
        parameters,
        external=external,
    )[0]
    written = int(written)
    entry = _ledger(
        run,
        "written",
        pctx.project_id,
        day,
        version_min=int(version_min) if written else base,
        version_max=int(version_max) if written else estimate_max,
        rows=written,
        end_users_inserted=end_users_inserted,
    )
    if written:
        run.ledger.append(entry)
    tally("restamped", written)
    tally("skipped_superseded", len(rows) - written)
    return written


def _write_page(
    run: _Run,
    pctx: _Project,
    day: date,
    ready: list[tuple[dict[str, Any], CuratedEndUser, bool]],
    tally: Tally,
    row_budget: int | None,
) -> tuple[int, str, int | None]:
    """Insert the missing ``end_users`` rows of *ready*, then restamp its keys
    in chunks, within the pass caps and *row_budget*. Returns ``(rows
    written, reason, key hash of the last key sent)``; *reason* is empty when
    every key of *ready* was written or dropped by the guard, and the key hash
    is None when no key was sent."""
    knobs = run.knobs
    pass_rows_left = knobs["PASS_ROWS"] - run.rows_written
    bytes_left = knobs["PASS_BYTES"] - run.bytes_written
    rows_left = pass_rows_left
    if row_budget is not None:
        rows_left = min(rows_left, row_budget)
    take: list[tuple[dict[str, Any], CuratedEndUser, bool]] = []
    reason = ""
    for item in ready:
        size = _key_bytes(item[0])
        if len(take) >= rows_left or size > bytes_left:
            capped = len(take) >= pass_rows_left or size > bytes_left
            reason = DEFERRED_CAP if capped else DEFERRED_SHARE
            break
        take.append(item)
        bytes_left -= size
    if not take:
        return 0, reason, None

    first_seen = _first_seen(run, ready, tally)
    new_rows: dict[str, tuple[CuratedEndUser, int]] = {}
    for _key, end_user, absent in take:
        eu_id = str(end_user.end_user_id)
        if absent and eu_id not in new_rows:
            new_rows[eu_id] = (end_user, first_seen[eu_id])
    inserted = 0
    if new_rows:
        rows = list(new_rows.values())
        result = run.statement(
            lambda client, values: insert_curated_end_users(
                rows, client=client, project_id=pctx.project_id, settings=values
            ),
            write=True,
        )
        inserted = int(result or 0)
        tally("end_users_insert_attempted", len(rows))

    written = 0
    chunk: list[tuple[dict[str, Any], CuratedEndUser, bool]] = []
    chunk_bytes = 0
    for item in take:
        size = _key_bytes(item[0])
        full = len(chunk) >= knobs["CHUNK_ROWS"]
        if chunk and (full or chunk_bytes + size > knobs["CHUNK_BYTES"]):
            written += _restamp_chunk(run, pctx, day, chunk, tally, inserted)
            run.bytes_written += chunk_bytes
            inserted = 0
            chunk, chunk_bytes = [], 0
            if run.sleep_s:
                time.sleep(run.sleep_s)
        chunk.append(item)
        chunk_bytes += size
    if chunk:
        written += _restamp_chunk(run, pctx, day, chunk, tally, inserted)
        run.bytes_written += chunk_bytes
        if run.sleep_s:
            time.sleep(run.sleep_s)
    run.rows_written += written
    return written, reason, int(take[-1][0]["kh"])


def _scan_day(
    run: _Run,
    pctx: _Project,
    day: date,
    lo_us: int,
    hi_us: int,
    *,
    mode: str,
    tally: Tally,
    row_budget: int | None = None,
    key_budget: int | None = None,
    after: int = 0,
    progress: list | None = None,
) -> _DayScan:
    """Step B for one project, start_time day and created_at range, paged by
    key hash from *after*, then (by *mode*) write (``apply``), count what would
    be written (``count``), or classify only (``gauge``). After each page,
    ``progress[1]`` (when given) is set to the scan's ``done_kh``, so a caller
    whose scan raised still knows where the day can resume."""
    gauge = mode == "gauge"
    simulated = _simulated_traces(run, pctx, day, gauge=gauge)
    base_parameters = {
        "p": pctx.project_id,
        "org": pctx.org,
        "day": day.isoformat(),
        "lo": int(lo_us),
        "hi": int(hi_us),
    }
    scan = _DayScan(last_kh=int(after), done_kh=int(after))

    def handled_up_to(kh: int) -> None:
        scan.done_kh = kh
        if progress is not None:
            progress[1] = kh

    while True:
        limit = run.knobs["CHUNK_ROWS"]
        if key_budget is not None:
            limit = min(limit, key_budget - scan.keys_seen)
            if limit <= 0:
                scan.finished = False
                return scan
        rows = run.query(
            _STEP_B_SQL,
            {**base_parameters, "after": scan.last_kh, "limit": limit},
            gauge=gauge,
        )
        if not rows:
            return scan
        keys = [dict(zip(_STEP_B_FIELDS, row, strict=True)) for row in rows]
        scan.keys_seen += len(keys)
        scan.last_kh = int(keys[-1]["kh"])
        ready = _classify_page(run, pctx, keys, simulated, tally, gauge=gauge)
        if mode == "apply":
            budget = None if row_budget is None else row_budget - scan.rows_written
            written, reason, last_sent = _write_page(
                run, pctx, day, ready, tally, budget
            )
            scan.rows_written += written
            if reason:
                # Only the keys sent are done; the rest of the page is read
                # again on the project's next turn.
                if last_sent is not None:
                    handled_up_to(last_sent)
                scan.finished = False
                scan.reason = reason
                return scan
            handled_up_to(scan.last_kh)
        else:
            tally("would_stamp", len(ready))
            if mode == "count":
                rewrite_bytes = sum(_key_bytes(key) for key, _eu, _absent in ready)
                tally("estimated_rewrite_bytes", rewrite_bytes)
                for key, _eu, _absent in ready:
                    if key["session_id"] is not None:
                        pctx.sessions.add(str(key["session_id"]))
                        pctx.candidate_cost += float(key["cost"] or 0)
                        pctx.candidate_tokens += int(key["total_tokens"] or 0)
        if len(rows) < limit:
            return scan


def _project_failure(run: _Run, pctx: _Project, exc: BaseException) -> str:
    """The pending reason for a project whose scan raised *exc*, counted and
    logged without the exception's text."""
    from tracer.utils.pii_scrubber import PIIScrubError

    project_id = pctx.project_id
    if isinstance(exc, DeadlineReached):
        run.count("deadline_reached", project_id=project_id)
        return DEFERRED_DEADLINE
    if isinstance(exc, PIIScrubError):
        held = HELD_PII_SCRUB if _engines_ready() else HELD_PII_ENGINES
        run.count("skipped_" + held, project_id=project_id)
        _private_log.exception(
            "collector_end_user_project_failed",
            exc,
            reason=held,
            project_id=project_id,
        )
        return held
    run.count(DEFERRED_CH_ERROR, project_id=project_id)
    _private_log.exception(
        "collector_end_user_project_failed",
        exc,
        reason=DEFERRED_CH_ERROR,
        project_id=project_id,
    )
    return DEFERRED_CH_ERROR


def _resolve_project(
    run: _Run,
    pctx: _Project,
    floor_us: int,
    ceiling_us: int,
    *,
    mode: str,
    row_budget: int | None,
    start: Sequence | None = None,
) -> tuple[bool, int, str, list | None]:
    """Scan *pctx* from *floor_us* to *ceiling_us* in created_at slices.
    Returns ``(finished, floor_us, reason, position)``: the floor is the start
    of the first slice not finished, and the position ``[start_time day, key
    hash]`` is where that slice can resume (every key of an earlier day, and
    of that day up to the key hash, was handled), or None. *start* is such a
    position for the slice at *floor_us*, from an earlier turn. Raises only
    ``LeaseLost`` and ``UnredactedDeriveRefused``."""
    slice_us = run.knobs["SLICE_S"] * _US

    def tally(name: str, n: int = 1) -> None:
        run.count(name, n, project_id=pctx.project_id)

    written = 0
    lo = int(floor_us)
    # [start_time day (ISO text), key hash (int)]
    position: list[Any] | None = [str(start[0]), int(start[1])] if start else None
    try:
        while lo < ceiling_us:
            hi = min(lo + slice_us, int(ceiling_us))
            days = run.query(_DAYS_SQL, {"p": pctx.project_id, "lo": lo, "hi": hi})
            for (day,) in days:
                day_iso = day.isoformat()
                after = 0
                if position is not None:
                    if day_iso < position[0]:
                        continue
                    if day_iso == position[0]:
                        after = position[1]
                position = [day_iso, after]
                budget = None if row_budget is None else row_budget - written
                scan = _scan_day(
                    run,
                    pctx,
                    day,
                    lo,
                    hi,
                    mode=mode,
                    tally=tally,
                    row_budget=budget,
                    after=after,
                    progress=position,
                )
                written += scan.rows_written
                if not scan.finished:
                    return False, lo, scan.reason, position
            lo = hi
            position = None
    except (LeaseLost, UnredactedDeriveRefused):
        raise
    except Exception as exc:  # noqa: BLE001 - counted, value-free, project held
        return False, lo, _project_failure(run, pctx, exc), position
    finally:
        if mode == "count":
            tally("sessions_affected", len(pctx.sessions))
            tally("candidate_cost_micros", round(pctx.candidate_cost * _US))
            tally("candidate_total_tokens", pctx.candidate_tokens)
            pctx.sessions.clear()
            pctx.candidate_cost = 0.0
            pctx.candidate_tokens = 0
    return True, int(ceiling_us), "", None


# ─── Run setup and state ─────────────────────────────────────────────────────
class _StateReadFailed(CollectorEndUserResolveError):
    """The watermark, pending map or cursor could not be read; writing state
    now could drop pending projects."""


@dataclass
class _State:
    watermark_us: int | None
    pending: dict[str, list]
    rr_cursor: str | None


def _prepare_run(run: _Run) -> None:
    """Read the server clock and the physical column list of spans. When spans
    is replicated, pin the run to one session and sync that replica before
    any span is read (a failed sync stops the run here)."""
    run.ch_now_us = int(run.query(_CH_NOW_SQL)[0][0])
    run.columns = [str(row[0]) for row in run.query(_PHYSICAL_COLUMNS_SQL)]
    if "end_user_id" not in run.columns or "_version" not in run.columns:
        raise CollectorEndUserResolveError("spans_columns_unexpected")
    mode = _replicated_write_mode()
    if mode == "auto":
        engine = run.query(_SPANS_ENGINE_SQL)
        replicated = bool(engine) and str(engine[0][0]).startswith("Replicated")
    else:
        replicated = mode == "on"
    if replicated:
        run.replicated = True
        run.pin_session()
        run.sync_replica()


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _clean_position(value: Any) -> list | None:
    """A stored ``[start_time day, key hash]`` position, or None."""
    if (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and isinstance(value[0], str)
        and _is_int(value[1])
    ):
        return [value[0], int(value[1])]
    return None


def _clean_pending(value: Any) -> dict[str, list]:
    """The pending map as stored, keeping only well-formed entries. An entry
    is ``[floor_us, reason, since_us, position]``: ``since_us`` is when the
    entry last moved (it appeared, or its floor or position advanced), and
    ``position`` is where the slice at the floor resumes, or None."""
    if not isinstance(value, dict):
        return {}
    pending: dict[str, list] = {}
    for project_id, entry in value.items():
        if (
            isinstance(project_id, str)
            and isinstance(entry, (list, tuple))
            and len(entry) in (3, 4)
            and _is_int(entry[0])
            and isinstance(entry[1], str)
            and _is_int(entry[2])
        ):
            position = _clean_position(entry[3]) if len(entry) == 4 else None
            pending[project_id] = [int(entry[0]), entry[1], int(entry[2]), position]
    return pending


def _read_state() -> _State:
    failed = False
    try:
        values = cache.get_many([WATERMARK_KEY, PENDING_KEY, RR_CURSOR_KEY])
    except Exception:  # noqa: BLE001 - raised below, value-free
        failed = True
    if failed:
        raise _StateReadFailed("state_read_failed")
    watermark = values.get(WATERMARK_KEY)
    cursor = values.get(RR_CURSOR_KEY)
    return _State(
        watermark_us=int(watermark) if _is_int(watermark) else None,
        pending=_clean_pending(values.get(PENDING_KEY)),
        rr_cursor=cursor if isinstance(cursor, str) else None,
    )


def _is_held(reason: str) -> bool:
    return reason in (
        HELD_SETTING_UNRESOLVED,
        HELD_PII_ENGINES,
        HELD_PII_SCRUB,
    ) or reason.startswith(HELD_KEY_PARITY_PREFIX)


def _rotate(project_ids: list[str], cursor: str | None) -> list[str]:
    """*project_ids* (sorted) starting just after *cursor*, wrapping round."""
    if not cursor:
        return project_ids
    after = [pid for pid in project_ids if pid > cursor]
    return after + [pid for pid in project_ids if pid <= cursor]


def _main_window(run: _Run, state: _State, *, count: bool) -> tuple[int, int]:
    """``(floor, ceiling)`` of the main window in µs on the server's clock."""
    knobs = run.knobs
    ceiling = run.ch_now_us - knobs["LAG_S"] * _US
    if state.watermark_us is None:
        floor = run.ch_now_us - knobs["LOOKBACK_S"] * _US
        if count:
            run.count("watermark_missing")
            _alarm(run, "watermark_missing")
    else:
        floor = state.watermark_us - knobs["OVERLAP_S"] * _US
        oldest = run.ch_now_us - knobs["MAX_BACKFILL_S"] * _US
        if floor < oldest:
            if count:
                # Rows between the two bounds are left to the gauge and the
                # command.
                run.count("window_clamped")
                _alarm(run, "window_clamped", from_us=floor, to_us=oldest)
            floor = oldest
    return min(floor, ceiling), ceiling


def _step_a(
    run: _Run, floor_us: int, ceiling_us: int, *, stop_at: float | None
) -> tuple[set[str], int | None]:
    """Projects with candidate rows created in ``[floor_us, ceiling_us)``,
    found in slices of ``SLICE_S``, and the end of the last slice that
    completed (None when none did). A failing slice ends Step A and counts
    ``step_a_failed``; the slices after it are left to the next pass. Stopping
    with slices left, at *stop_at* or the deadline, counts ``step_a_partial``
    and logs it on the alarm event with the range left and what stopped it."""
    slice_us = run.knobs["SLICE_S"] * _US
    found: set[str] = set()
    covered: int | None = None
    lo = int(floor_us)

    def stopped_early(stopped_by: str) -> None:
        run.count("step_a_partial")
        _alarm(
            run,
            "step_a_partial",
            left_lo_us=lo,
            left_hi_us=int(ceiling_us),
            stopped_by=stopped_by,
        )

    while lo < ceiling_us:
        if stop_at is not None and time.monotonic() >= stop_at:
            stopped_early("pass_share")
            break
        hi = min(lo + slice_us, int(ceiling_us))
        try:
            rows = run.query(_STEP_A_SQL, {"lo": lo, "hi": hi})
        except DeadlineReached:
            stopped_early("deadline")
            break
        except StatementFailed as exc:
            run.count("step_a_failed")
            _alarm(
                run,
                "step_a_failed",
                slice_lo_us=lo,
                slice_hi_us=hi,
                error_type=exc.error_type,
                overflow=exc.overflow,
            )
            break
        found.update(str(row[0]) for row in rows)
        covered = hi
        lo = hi
    return found, covered


def _failure_code(exc: BaseException) -> str:
    if isinstance(exc, _StateReadFailed):
        return "state_read_failed"
    if isinstance(exc, UnredactedDeriveRefused):
        return "unredacted_derive_refused"
    if isinstance(exc, StatementFailed):
        return "ch_error"
    if isinstance(exc, DeadlineReached):
        return "deadline"
    return "unexpected"


# ─── Scheduled pass ──────────────────────────────────────────────────────────
def run_pass() -> dict[str, Any]:
    """One scheduled pass under the lease; see the module docstring.

    Returns integer counts, the parity reason and the value-free ledger.
    Returns ``{"skipped_flag_off": 1}`` with the flag off,
    ``{"skipped_locked": 1}`` when another owner holds the lease, and
    ``{"rollup_sum_guard": 1}`` while the session graph still reads sums from
    the spans_per_session rollup. A lost lease ends the pass with its counts
    (``lease_lost``) and no state written. Any other failure raises
    ``CollectorEndUserResolveError`` with a fixed code, no cause and no
    context.
    """
    if not resolve_enabled():
        return {"skipped_flag_off": 1}
    if not rollup_sum_guard_ok():
        logger.warning("collector_end_user_alarm", alarm="rollup_sum_guard")
        return {"rollup_sum_guard": 1}
    knobs = _knobs()
    token = uuid.uuid4().hex
    started = time.monotonic()
    if not acquire_lease(LOCK_KEY, token, lease_s=knobs["LOCK_LEASE_S"]):
        return {"skipped_locked": 1}
    run = _Run(
        token=token,
        knobs=knobs,
        deadline=started + knobs["PASS_DEADLINE_S"],
        lease_expiry=started + knobs["LOCK_LEASE_S"],
    )
    failed: str | None = None
    try:
        _run_pass(run)
    except LeaseLost:
        run.count("lease_lost")
        _alarm(run, "lease_lost")
    except DeadlineReached:
        run.count("deadline_reached")
    except Exception as exc:  # noqa: BLE001 - raised below, value-free
        failed = _failure_code(exc)
        if failed == "state_read_failed":
            _alarm(run, "state_read_failed")
        _private_log.exception("collector_end_user_pass_failed", exc, reason=failed)
    finally:
        release_lease(LOCK_KEY, token)
        run.close()
    if failed is not None:
        raise CollectorEndUserResolveError(f"collector_end_user_pass_failed:{failed}")
    return run.result()


def _run_pass(run: _Run) -> None:
    knobs = run.knobs
    _prepare_run(run)
    state = _read_state()
    ch_now = run.ch_now_us
    floor, ceiling = _main_window(run, state, count=True)
    parity = _parity()
    run.count("parity_" + str(parity))

    # Step A may use at most half the pass, so projects always get a turn.
    stop_at = time.monotonic() + knobs["PASS_DEADLINE_S"] / 2
    discovered, covered = _step_a(run, floor, ceiling, stop_at=stop_at)

    pending = state.pending
    work = _rotate(sorted(discovered | set(pending)), state.rr_cursor)
    projects = _load_projects(work)
    new_pending: dict[str, list] = dict(pending)
    share = max(
        knobs["CHUNK_ROWS"], knobs["PASS_ROWS"] // knobs["PROJECT_SHARE_DIVISOR"]
    )
    oldest_floor = ch_now - knobs["PENDING_MAX_BACKFILL_S"] * _US
    cursor = state.rr_cursor
    stop_reason = ""
    for project_id in work:
        entry = pending.get(project_id)
        since = entry[2] if entry is not None else ch_now
        project_floor = floor if entry is None else min(entry[0], floor)
        if project_floor < oldest_floor:
            # Rows older than this leave automatic coverage: the command with
            # --since is the remedy.
            run.count("pending_expired", project_id=project_id)
            _alarm(run, "pending_expired", project_id=project_id, to_us=oldest_floor)
            project_floor = oldest_floor
        # A stored position belongs to the slice at the stored floor only.
        start = entry[3] if entry is not None and project_floor == entry[0] else None
        if not stop_reason:
            if run.remaining() < _DEADLINE_MARGIN_S + _MIN_STATEMENT_S:
                stop_reason = DEFERRED_DEADLINE
                run.count("deadline_reached")
            elif (
                run.rows_written >= knobs["PASS_ROWS"]
                or run.bytes_written >= knobs["PASS_BYTES"]
            ):
                stop_reason = DEFERRED_CAP
                run.count("cap_reached")
        if stop_reason:
            kept = entry[1] if entry is not None else stop_reason
            new_pending[project_id] = [project_floor, kept, since, start]
            continue

        cursor = project_id
        pctx, kind, reason = _prepare_project(
            projects.get(project_id), project_id, parity
        )
        if kind == "skip":
            # Left NULL on purpose, including a project that does not redact
            # now: counted, nothing derived or written, and no pending entry.
            # Its rows stay in the gap gauge's range, counted as intentional.
            run.count(reason, project_id=project_id)
            new_pending.pop(project_id, None)
            continue
        # Only an "ok" preparation carries a context; any other is held.
        if kind == "held" or pctx is None:
            run.count("skipped_" + reason, project_id=project_id)
            new_pending[project_id] = [project_floor, reason, since, start]
            continue
        finished, next_floor, reason, position = _resolve_project(
            run,
            pctx,
            project_floor,
            ceiling,
            mode="apply",
            row_budget=share,
            start=start,
        )
        if finished:
            new_pending.pop(project_id, None)
            continue
        if entry is None or [next_floor, position] != [entry[0], entry[3]]:
            since = ch_now
        new_pending[project_id] = [next_floor, reason, since, position]
        if reason == DEFERRED_SHARE:
            run.count("share_reached", project_id=project_id)
        elif reason == DEFERRED_CAP:
            run.count("cap_reached")
            stop_reason = reason
        elif reason == DEFERRED_DEADLINE:
            stop_reason = reason

    # An entry that has not moved for an hour: held, or deferred pass after
    # pass with no progress (a slice that cannot be paged or written in a
    # turn). Both are alarms.
    for project_id, (_floor, reason, since, _position) in new_pending.items():
        if ch_now - since <= 3_600 * _US:
            continue
        if _is_held(reason):
            run.count("held_over_1h")
            _alarm(run, "held", project_id=project_id, reason=reason, since_us=since)
        else:
            run.count("pending_stalled")
            _alarm(
                run,
                "pending_stalled",
                project_id=project_id,
                reason=reason,
                since_us=since,
            )

    advance = covered is not None
    if len(new_pending) > knobs["PENDING_MAX_PROJECTS"]:
        run.count("pending_full")
        _alarm(run, "pending_full", entries=len(new_pending))
        oldest_first = sorted(new_pending.items(), key=lambda item: item[1][0])
        new_pending = dict(oldest_first[: knobs["PENDING_MAX_PROJECTS"]])
        advance = False

    values: dict[str, Any] = {PENDING_KEY: new_pending}
    if cursor is not None:
        values[RR_CURSOR_KEY] = cursor
    watermark = state.watermark_us
    if advance and covered is not None:
        watermark = covered if watermark is None else max(watermark, covered)
        values[WATERMARK_KEY] = watermark
    run.renew()
    if not fenced_state_write(run.token, values):
        run.count("state_write_failed")
        _alarm(run, "state_write_failed")
    run.count("pending_projects", len(new_pending))
    if watermark is not None:
        run.count("watermark_lag_s", max(0, (ch_now - watermark) // _US))

    _maybe_gauge(run, floor, new_pending, parity)


# ─── Gap gauge ───────────────────────────────────────────────────────────────
_DAY_US = 86_400 * _US
_MAX_TRUNCATED_RECORDS = 200


@dataclass
class _GaugeSweep:
    """A sweep's progress, and the cursors that outlive it.

    ``cursor`` is each project's classify position, ``[created_at slice,
    start day, key hash]``, where the slice is the UTC day its created_at
    range starts in (slices sit on that fixed grid, so a position names the
    same slice in every sweep). A sweep walks a project's units in (slice,
    start day) order and pages each by key hash, which is the position's
    order; it classifies from the position on, so successive sweeps classify
    different keys of a project with more candidates than its budget, and
    once every key after the position has been classified, the next sweep
    starts from the beginning. Keys before the position count as
    ``unclassified`` for that sweep: a progress figure that converges, not an
    alarm. ``rr`` is the first project the sweep-wide budget left with
    nothing classified; the next sweep takes the projects from it first.
    """

    sweep_id: str = ""
    lo_us: int = 0
    hi_us: int = 0
    slice_lo_us: int = 0
    unit_after: list | None = None
    cursor: dict[str, list] = field(default_factory=dict)
    rr: str = ""
    progress: dict[str, list] = field(default_factory=dict)
    exhausted: dict[str, bool] = field(default_factory=dict)
    starved: str = ""
    classified: dict[str, int] = field(default_factory=dict)
    total_classified: int = 0

    def to_state(self) -> dict[str, Any]:
        return {
            "sweep_id": self.sweep_id,
            "lo_us": self.lo_us,
            "hi_us": self.hi_us,
            "slice_lo_us": self.slice_lo_us,
            "unit_after": self.unit_after,
            "cursor": dict(self.cursor),
            "rr": self.rr,
            "progress": dict(self.progress),
            "exhausted": dict(self.exhausted),
            "starved": self.starved,
            "classified": dict(self.classified),
            "total_classified": self.total_classified,
        }

    @classmethod
    def from_state(cls, value: Any) -> _GaugeSweep:
        sweep = cls()
        if not isinstance(value, dict):
            return sweep
        for name in ("sweep_id", "rr", "starved"):
            if isinstance(value.get(name), str):
                setattr(sweep, name, value[name])
        for name in ("lo_us", "hi_us", "slice_lo_us", "total_classified"):
            if _is_int(value.get(name)):
                setattr(sweep, name, int(value[name]))
        unit_after = value.get("unit_after")
        if (
            isinstance(unit_after, list)
            and len(unit_after) == 3
            and isinstance(unit_after[0], bool)
            and isinstance(unit_after[1], str)
            and isinstance(unit_after[2], str)
        ):
            sweep.unit_after = list(unit_after)
        for name in ("cursor", "progress"):
            positions = value.get(name)
            if isinstance(positions, dict):
                setattr(
                    sweep,
                    name,
                    {
                        str(project_id): [int(pos[0]), str(pos[1]), int(pos[2])]
                        for project_id, pos in positions.items()
                        if isinstance(pos, list)
                        and len(pos) == 3
                        and _is_int(pos[0])
                        and isinstance(pos[1], str)
                        and _is_int(pos[2])
                    },
                )
        classified = value.get("classified")
        if isinstance(classified, dict):
            sweep.classified = {
                str(k): int(v) for k, v in classified.items() if _is_int(v)
            }
        exhausted = value.get("exhausted")
        if isinstance(exhausted, dict):
            sweep.exhausted = {str(k): bool(v) for k, v in exhausted.items()}
        return sweep

    def unit_key(self, project_id: str, day: date) -> tuple[bool, str, str]:
        """The order units are gauged in: from ``rr`` on, wrapping round."""
        wrapped = bool(self.rr) and project_id < self.rr
        return (wrapped, project_id, day.isoformat())


def _slice_start(us: int) -> int:
    """The start of the UTC day *us* falls in: the gauge's slice grid."""
    return us - us % _DAY_US


def _new_partial() -> dict[str, Any]:
    return {"projects": {}, "truncated": []}


def _record_truncated(
    partial: dict[str, Any], project_id: str, lo_us: int, hi_us: int
) -> None:
    """A slice the gauge could not read within its limits: an alarm, never a
    zero."""
    counts = partial["projects"].setdefault(project_id or "_all", {})
    counts["gauge_truncated"] = counts.get("gauge_truncated", 0) + 1
    if len(partial["truncated"]) < _MAX_TRUNCATED_RECORDS:
        partial["truncated"].append([int(lo_us), int(hi_us), project_id])


def _add_counts(partial: dict[str, Any], project_id: str, counts: Counter) -> None:
    stored = partial["projects"].setdefault(project_id, {})
    for name, n in counts.items():
        if n:
            stored[name] = stored.get(name, 0) + int(n)


def _gauge_units(
    run: _Run, partial: dict[str, Any], lo_us: int, hi_us: int
) -> list[tuple[str, date]]:
    """(project, start_time day) pairs with candidate rows created in the
    slice; an overflowing slice is retried once as two halves."""

    def read(lo: int, hi: int) -> list[tuple]:
        return run.query(_GAUGE_UNITS_SQL, {"lo": lo, "hi": hi}, gauge=True)

    try:
        rows = read(lo_us, hi_us)
    except StatementFailed as exc:
        if not exc.overflow:
            raise
        rows = []
        middle = (lo_us + hi_us) // 2
        for lo, hi in ((lo_us, middle), (middle, hi_us)):
            try:
                rows += read(lo, hi)
            except StatementFailed as half_exc:
                if not half_exc.overflow:
                    raise
                _record_truncated(partial, "", lo, hi)
    return sorted({(str(row[0]), row[1]) for row in rows})


def _gauge_attempt(
    run: _Run,
    sweep: _GaugeSweep,
    prepared: tuple[_Project | None, str, str],
    project_id: str,
    day: date,
    lo_us: int,
    hi_us: int,
    slice_key: int,
) -> tuple[Counter, int, list | None, bool]:
    """Stage 1 and stage 2 for one project, day and created_at range of the
    slice *slice_key*: the counts, the keys classified, the position of the
    last key classified (None when none was), and whether every key from the
    project's position on was classified."""
    from tracer.utils.pii_scrubber import PIIScrubError

    pctx, kind, reason = prepared
    counts: Counter = Counter()
    day_iso = day.isoformat()
    unit = (int(slice_key), day_iso)
    parameters = {"p": project_id, "day": day_iso, "lo": lo_us, "hi": hi_us}
    candidate_rows = run.query(_GAUGE_CANDIDATES_SQL, parameters, gauge=True)
    candidates = int(candidate_rows[0][0])
    counts["candidates"] += candidates
    if not candidates:
        return counts, 0, None, True
    if kind == "skip":
        # Left NULL on purpose: never a gap. A project that does not redact
        # now has its own count, so its rows are told apart from the others.
        if reason == SKIPPED_NOT_REDACTING_NOW:
            counts[GAUGE_NOT_REDACTING_NOW] += candidates
        else:
            counts["intentional_project"] += candidates
        return counts, 0, None, True
    # Only an "ok" preparation carries a context; any other is held.
    if kind == "held" or pctx is None:
        counts["held_" + reason] += candidates
        return counts, 0, None, True
    position = sweep.cursor.get(project_id)
    at = (position[0], position[1]) if position is not None else None
    if at is not None and unit < at:
        # Before the project's position: classified by an earlier sweep, and
        # again once the position wraps round.
        counts["unclassified"] += candidates
        return counts, 0, None, True
    after = position[2] if position is not None and unit == at else 0
    knobs = run.knobs
    project_left = knobs["GAUGE_CLASSIFY_KEYS_PER_PROJECT"] - sweep.classified.get(
        project_id, 0
    )
    sweep_left = knobs["GAUGE_CLASSIFY_KEYS_PER_SWEEP"] - sweep.total_classified
    budget = min(project_left, sweep_left)
    if budget <= 0:
        if sweep_left <= 0 and not sweep.classified.get(project_id):
            sweep.starved = sweep.starved or project_id
        counts["unclassified"] += candidates
        return counts, 0, None, False

    def tally(name: str, n: int = 1) -> None:
        counts[name] += n

    try:
        scan = _scan_day(
            run,
            pctx,
            day,
            lo_us,
            hi_us,
            mode="gauge",
            tally=tally,
            key_budget=budget,
            after=after,
        )
    except PIIScrubError:
        held = HELD_PII_SCRUB if _engines_ready() else HELD_PII_ENGINES
        held_counts = Counter({"candidates": candidates, "held_" + held: candidates})
        return held_counts, 0, None, True
    counts["unclassified"] += max(0, candidates - scan.keys_seen)
    last = [unit[0], unit[1], scan.last_kh] if scan.keys_seen else None
    return counts, scan.keys_seen, last, scan.finished


def _gauge_unit(
    run: _Run,
    sweep: _GaugeSweep,
    partial: dict[str, Any],
    pending: Mapping[str, list],
    prepared: tuple[_Project | None, str, str],
    project_id: str,
    day: date,
    slice_lo_us: int,
    slice_hi_us: int,
) -> None:
    """Gauge one project and day of a slice, up to the project's pending floor
    (rows above it are the pass's). An overflow is retried once as two halves,
    then recorded as truncated."""
    entry = pending.get(project_id)
    hi_us = slice_hi_us if entry is None else min(slice_hi_us, entry[0])
    if hi_us <= slice_lo_us:
        return
    if prepared[1] == "ok" and entry is not None and _is_held(entry[1]):
        prepared = (None, "held", entry[1])
    slice_key = _slice_start(slice_lo_us)
    middle = (slice_lo_us + hi_us) // 2
    for ranges in (
        ((slice_lo_us, hi_us),),
        ((slice_lo_us, middle), (middle, hi_us)),
    ):
        results = []
        try:
            for lo, hi in ranges:
                results.append(
                    _gauge_attempt(
                        run, sweep, prepared, project_id, day, lo, hi, slice_key
                    )
                )
        except StatementFailed as exc:
            if not exc.overflow:
                raise
            continue
        for counts, seen, last, finished in results:
            _add_counts(partial, project_id, counts)
            if seen:
                classified = sweep.classified.get(project_id, 0) + seen
                sweep.classified[project_id] = classified
                sweep.total_classified += seen
            if last is not None:
                reached = sweep.progress.get(project_id)
                if reached is None or tuple(last) > tuple(reached):
                    sweep.progress[project_id] = last
            if not finished:
                sweep.exhausted[project_id] = False
            else:
                sweep.exhausted.setdefault(project_id, True)
        return
    _record_truncated(partial, project_id, slice_lo_us, hi_us)


def _gauge_advance(
    run: _Run,
    sweep: _GaugeSweep,
    partial: dict[str, Any],
    pending: Mapping[str, list],
    parity: str,
    budget_end: float,
    project_filter: frozenset[str] | None = None,
) -> bool:
    """Continue *sweep* until it completes (True) or *budget_end* passes."""
    prepared: dict[str, tuple[_Project | None, str, str]] = {}
    while sweep.slice_lo_us < sweep.hi_us:
        if time.monotonic() >= budget_end:
            return False
        slice_lo = sweep.slice_lo_us
        # Slices end on UTC day bounds, so a slice is the same in every sweep
        # and a classify position keeps naming it.
        slice_hi = min(_slice_start(slice_lo) + _DAY_US, sweep.hi_us)
        try:
            units = _gauge_units(run, partial, slice_lo, slice_hi)
        except DeadlineReached:
            return False
        units.sort(key=lambda unit: sweep.unit_key(*unit))
        done_until = tuple(sweep.unit_after) if sweep.unit_after else None
        for project_id, day in units:
            unit_key = sweep.unit_key(project_id, day)
            if done_until is not None and unit_key <= done_until:
                continue
            if project_filter is not None and project_id not in project_filter:
                continue
            if time.monotonic() >= budget_end:
                return False
            if project_id not in prepared:
                project = _load_projects([project_id]).get(project_id)
                prepared[project_id] = _prepare_project(project, project_id, parity)
            try:
                _gauge_unit(
                    run,
                    sweep,
                    partial,
                    pending,
                    prepared[project_id],
                    project_id,
                    day,
                    slice_lo,
                    slice_hi,
                )
            except DeadlineReached:
                return False
            sweep.unit_after = list(unit_key)
        sweep.slice_lo_us = slice_hi
        sweep.unit_after = None
    return True


def _gauge_finish(
    run: _Run, sweep: _GaugeSweep, partial: dict[str, Any], *, source: str = "pass"
) -> None:
    """Move each project's classify position and the sweep rotation, and emit
    the sweep's event. A project that classified nothing although the sweep
    budget was not what stopped it counts ``unclassified_stalled``."""
    for project_id in set(sweep.classified) | set(sweep.exhausted):
        if sweep.exhausted.get(project_id, True):
            # Every key from the position on was classified: start over.
            sweep.cursor.pop(project_id, None)
        elif project_id in sweep.progress:
            sweep.cursor[project_id] = list(sweep.progress[project_id])
        elif not sweep.starved:
            counts = partial["projects"].setdefault(project_id, {})
            counts["unclassified_stalled"] = counts.get("unclassified_stalled", 0) + 1
    sweep.rr = sweep.starved
    totals: Counter = Counter()
    for counts in partial["projects"].values():
        totals.update(counts)
    logger.info(
        "collector_end_user_gap",
        source=source,
        sweep_id=sweep.sweep_id,
        range_lo_us=sweep.lo_us,
        range_hi_us=sweep.hi_us,
        projects=partial["projects"],
        totals=dict(totals),
        truncated=partial["truncated"],
    )
    for name in (
        "would_stamp",
        "unclassified",
        "unclassified_stalled",
        "gauge_truncated",
    ):
        run.count("gauge_" + name, int(totals.get(name, 0)))
    if totals.get("gauge_truncated") or totals.get("unclassified_stalled"):
        _alarm(run, "gauge_blind", sweep_id=sweep.sweep_id)


def _maybe_gauge(
    run: _Run, main_floor_us: int, pending: Mapping[str, list], parity: str
) -> None:
    """Run the gauge for up to ``GAUGE_BUDGET_S`` when a sweep is due or in
    progress, and store its progress through the fenced write."""
    knobs = run.knobs
    try:
        values = cache.get_many([GAUGE_LAST_KEY, GAUGE_CURSOR_KEY, GAUGE_PARTIAL_KEY])
    except Exception:  # noqa: BLE001 - the gauge waits for the next pass
        run.count("gauge_state_read_failed")
        return
    sweep = _GaugeSweep.from_state(values.get(GAUGE_CURSOR_KEY))
    last = values.get(GAUGE_LAST_KEY)
    in_progress = bool(sweep.sweep_id)
    interval_us = knobs["GAUGE_INTERVAL_S"] * _US
    if not in_progress and _is_int(last) and run.ch_now_us - last < interval_us:
        return
    budget_end = min(
        time.monotonic() + knobs["GAUGE_BUDGET_S"],
        run.deadline - _DEADLINE_MARGIN_S,
    )
    if budget_end - time.monotonic() < _MIN_STATEMENT_S:
        run.count("gauge_deferred")
        return
    partial = values.get(GAUGE_PARTIAL_KEY)
    if not in_progress or not isinstance(partial, dict) or "projects" not in partial:
        partial = _new_partial()
    if not in_progress:
        sweep = _GaugeSweep(
            sweep_id=uuid.uuid4().hex[:16],
            lo_us=run.ch_now_us - knobs["GAUGE_DAYS"] * _DAY_US,
            hi_us=main_floor_us,
            cursor=sweep.cursor,
            rr=sweep.rr,
        )
        sweep.slice_lo_us = sweep.lo_us
    try:
        completed = _gauge_advance(run, sweep, partial, pending, parity, budget_end)
    except StatementFailed as exc:
        run.count("gauge_ch_error")
        _alarm(run, "gauge_ch_error", error_type=exc.error_type)
        completed = False
    if completed:
        _gauge_finish(run, sweep, partial)
        state = {
            GAUGE_LAST_KEY: run.ch_now_us,
            GAUGE_CURSOR_KEY: {"cursor": dict(sweep.cursor), "rr": sweep.rr},
            GAUGE_PARTIAL_KEY: _new_partial(),
        }
    else:
        state = {GAUGE_CURSOR_KEY: sweep.to_state(), GAUGE_PARTIAL_KEY: partial}
    run.renew()
    if not fenced_state_write(run.token, state):
        run.count("state_write_failed")
        _alarm(run, "state_write_failed", state="gauge")


# ─── Command engine ──────────────────────────────────────────────────────────
# The resolve_collector_end_users command runs these. They take the same lease
# as the pass (renewed before every statement) and never write the watermark,
# the pending map, the cursor or the gauge state.
_UNBOUNDED = 2**62


def _acquire_for_command(
    knobs: Mapping[str, int], lease_token: str | None
) -> tuple[str, bool]:
    """The token to run under, and whether this call took the lease (and so
    releases it). A caller that already holds the lease passes its token; the
    first statement's renewal then checks that it still does."""
    if lease_token:
        return lease_token, False
    token = uuid.uuid4().hex
    if not acquire_lease(LOCK_KEY, token, lease_s=knobs["LOCK_LEASE_S"]):
        raise LeaseBusy("lease_busy")
    return token, True


def _command_run(
    knobs: dict[str, int], token: str, max_seconds: float, sleep_s: float
) -> _Run:
    started = time.monotonic()
    run = _Run(
        token=token,
        knobs=knobs,
        deadline=started + float(max_seconds),
        lease_expiry=started + knobs["LOCK_LEASE_S"],
    )
    run.sleep_s = max(0.0, float(sleep_s))
    return run


def _project_scope(project_ids: Iterable[Any] | None) -> list[str]:
    return sorted({str(uuid.UUID(str(pid))) for pid in project_ids or ()})


def resolve_range(
    *,
    project_ids: Iterable[Any] | None = None,
    all_projects: bool = False,
    since_us: int | None = None,
    until_us: int | None = None,
    apply: bool = False,
    max_rows: int | None = None,
    max_seconds: float = 3_600,
    sleep_between_chunks: float = 2.0,
    gauge: bool = True,
    lease_token: str | None = None,
) -> dict[str, Any]:
    """Resolve the given projects (or every project with candidate rows) over
    ``created_at`` in ``[since_us, until_us)``.

    Count-only unless *apply*: it then reports, per project, candidates by
    reason, ``would_stamp``, ``zero_version``, the estimated rewrite bytes,
    the sessions affected with the candidates' summed cost (µ units) and
    tokens, the parity proof (``parity_proof_python_ids``), the parity
    reason, and (with *gauge*) a gap gauge sweep of the selected projects.
    With *apply* it writes, with no per-project share, up to *max_rows* rows.

    Projects are prepared as the pass prepares them (``_prepare_project``),
    in every mode and whatever *since_us* is: one that does not redact now is
    counted as ``skipped_not_redacting_now`` and nothing is read, derived or
    written for it.

    The lease is taken first, unless the caller holds it and passes its
    *lease_token*; it is then renewed under that token and left for the
    caller to release. Raises ``LeaseBusy``, ``LeaseLost``, or
    ``CollectorEndUserResolveError`` with a fixed code: ``resolve_disabled``
    (*apply* with the flag off), ``scope_required`` (*apply* without exactly
    one of *project_ids* and *all_projects*), ``rollup_sum_guard``,
    ``until_after_lag``, ``step_a_incomplete`` and
    ``pii_engines_unavailable`` (a selected project redacts and this process
    has no PII engines; nothing is counted or written). Stops cleanly between
    chunks at *max_seconds* and reports where it got to (``stopped_at``).
    """
    if apply:
        if not resolve_enabled():
            raise CollectorEndUserResolveError("resolve_disabled")
        if bool(project_ids) == bool(all_projects):
            raise CollectorEndUserResolveError("scope_required")
        if not rollup_sum_guard_ok():
            raise CollectorEndUserResolveError("rollup_sum_guard")
    knobs = dict(_knobs())
    knobs["PASS_ROWS"] = int(max_rows) if max_rows else _UNBOUNDED
    knobs["PASS_BYTES"] = _UNBOUNDED
    token, owned = _acquire_for_command(knobs, lease_token)
    run = _command_run(knobs, token, max_seconds, sleep_between_chunks)
    try:
        return _resolve_range(
            run,
            _project_scope(project_ids),
            since_us=since_us,
            until_us=until_us,
            apply=apply,
            gauge=gauge,
        )
    finally:
        if owned:
            release_lease(LOCK_KEY, token)
        run.close()


def _resolve_range(
    run: _Run,
    project_ids: list[str],
    *,
    since_us: int | None,
    until_us: int | None,
    apply: bool,
    gauge: bool,
) -> dict[str, Any]:
    knobs = run.knobs
    _prepare_run(run)
    ceiling = run.ch_now_us - knobs["LAG_S"] * _US
    until = ceiling if until_us is None else int(until_us)
    if until > ceiling:
        raise CollectorEndUserResolveError("until_after_lag")
    if since_us is None:
        since = run.ch_now_us - knobs["LOOKBACK_S"] * _US
    else:
        since = int(since_us)
    parity = _parity()
    if project_ids:
        ids = project_ids
    else:
        found, covered = _step_a(run, since, until, stop_at=None)
        if since < until and covered != until:
            raise CollectorEndUserResolveError("step_a_incomplete")
        ids = sorted(found)
    projects = _load_projects(ids)
    prepared = {pid: _prepare_project(projects.get(pid), pid, parity) for pid in ids}
    # A project resolved, or held for its engines or for key parity, redacts;
    # a run that selects one needs the engines, even to count. One that does
    # not redact now is skipped below, with nothing read for it.
    redacting_held = any(
        kind == "held"
        and (reason == HELD_PII_ENGINES or reason.startswith(HELD_KEY_PARITY_PREFIX))
        for _pctx, kind, reason in prepared.values()
    )
    redacting_ok = any(
        pctx is not None and pctx.redacting for pctx, _kind, _r in prepared.values()
    )
    if (redacting_held or redacting_ok) and not _engines_ready():
        raise CollectorEndUserResolveError("pii_engines_unavailable")

    stopped_at: list[dict[str, Any]] = []
    mode = "apply" if apply else "count"
    for project_id in ids:
        pctx, kind, reason = prepared[project_id]
        if kind == "skip":
            run.count(reason, project_id=project_id)
            continue
        # Only an "ok" preparation carries a context; any other is held.
        if kind == "held" or pctx is None:
            run.count("skipped_" + reason, project_id=project_id)
            continue
        finished, floor, reason, _position = _resolve_project(
            run, pctx, since, until, mode=mode, row_budget=None
        )
        if finished:
            continue
        stopped_at.append(
            {"project_id": project_id, "floor_us": floor, "reason": reason}
        )
        if reason in (DEFERRED_DEADLINE, DEFERRED_CAP):
            break

    result = run.result(per_project=True)
    result["parity"] = parity
    result["since_us"] = since
    result["until_us"] = until
    result["stopped_at"] = stopped_at
    if gauge and not apply:
        result["gauge"] = _command_gauge(run, ids if project_ids else None, parity)
    return result


def _command_gauge(
    run: _Run, project_ids: list[str] | None, parity: str
) -> dict[str, Any]:
    """A gap gauge sweep of *project_ids* (every project when None) that
    stores nothing: the pass's state is read, never written."""
    try:
        state = _read_state()
    except _StateReadFailed:
        return {"skipped": "state_read_failed"}
    floor, _ceiling = _main_window(run, state, count=False)
    sweep = _GaugeSweep(
        sweep_id="command-" + uuid.uuid4().hex[:8],
        lo_us=run.ch_now_us - run.knobs["GAUGE_DAYS"] * _DAY_US,
        hi_us=floor,
    )
    sweep.slice_lo_us = sweep.lo_us
    partial = _new_partial()
    scope = frozenset(project_ids) if project_ids is not None else None
    budget_end = run.deadline - _DEADLINE_MARGIN_S
    try:
        completed = _gauge_advance(
            run, sweep, partial, state.pending, parity, budget_end, scope
        )
    except (DeadlineReached, StatementFailed):
        completed = False
    if completed:
        _gauge_finish(run, sweep, partial, source="command")
    return {"completed": completed, **partial}


_REVERT_PROJECTS_SQL = """
SELECT DISTINCT project_id FROM spans
WHERE _version BETWEEN {v1:UInt64} AND {v2:UInt64}
  AND _version % 1000 = {residue:UInt64}
  AND end_user_id IS NOT NULL
"""

_REVERT_DAYS_SQL = """
SELECT DISTINCT toDate(start_time) AS day FROM spans
PREWHERE project_id = {p:UUID} AND _version BETWEEN {v1:UInt64} AND {v2:UInt64}
WHERE end_user_id IS NOT NULL AND _version % 1000 = {residue:UInt64}
ORDER BY day
"""

# Keys whose latest version is one this module wrote in [v1, v2]: the residue,
# a version above the row's arrival (a native version is set before the row
# arrives), and the collector stamp. The latest row is copied with no end
# user, so a merge that removed older versions changes nothing.
_REVERT_SELECT_SQL = _sql(
    """
SELECT observation_type, service_name, trace_id, id,
       toUnixTimestamp64Micro(argMax(start_time, _version)) AS k_start_us,
       max(_version) AS v_latest,
       argMax(tuple(end_user_id), _version).1 AS eu_latest
FROM spans
PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
WHERE (<<KEY>>) IN (
        SELECT <<KEY>> FROM spans
        PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
             AND _version BETWEEN {v1:UInt64} AND {v2:UInt64}
        WHERE end_user_id IS NOT NULL AND _version % 1000 = {residue:UInt64})
GROUP BY <<KEY>>
HAVING v_latest BETWEEN {v1:UInt64} AND {v2:UInt64}
   AND v_latest % 1000 = {residue:UInt64}
   AND <<LATEST_STAMPED>>
   AND argMax(_version > toUnixTimestamp64Nano(created_at), _version) = 1
   AND argMax(<<STAMP_EXISTS>>, _version) = 1
"""
)

# The end_users state of each id the selected keys carry: whether it is
# deleted, and first_seen - version in µs (1 for a row this module created).
_RETIRE_CANDIDATES_SQL = """
SELECT end_user_id, is_deleted,
       toUnixTimestamp64Micro(first_seen) - toUnixTimestamp64Micro(version) AS d
FROM end_users FINAL
PREWHERE project_id = {p:UUID}
WHERE end_user_id IN (SELECT end_user_id FROM _retire)
"""

# The ids of _retire still carried by the latest version of a live key other
# than the keys about to be reverted (_revert_all), which will carry none.
_FRAGMENTS["REFERENCED"] = _sql(
    """
SELECT eu FROM (
    SELECT argMax(tuple(end_user_id), _version).1 AS eu FROM spans
    PREWHERE project_id = {p:UUID}
    WHERE (<<KEY>>) IN (
            SELECT <<KEY>> FROM spans
            PREWHERE project_id = {p:UUID}
            WHERE end_user_id IN (SELECT end_user_id FROM _retire))
      AND (<<KEY>>) NOT IN (SELECT <<EXT_KEY>> FROM _revert_all)
    GROUP BY <<KEY>>
    HAVING argMax(is_deleted, _version) = 0)
WHERE eu IS NOT NULL
"""
)

_RETIRE_REFERENCED_SQL = _sql(
    """
SELECT uniqExact(eu) FROM (<<REFERENCED>>)
WHERE eu IN (SELECT end_user_id FROM _retire)
"""
)

# A tombstone at the server's clock for each resolver-created, live and
# orphaned row of _retire; values stay inside ClickHouse.
_RETIRE_SQL = _sql(
    """
INSERT INTO end_users (<<COLUMNS>>)
SELECT project_id, end_user_id, organization_id, user_id, user_id_type,
       user_id_hash, metadata, first_seen, now64(6, 'UTC'), 1
FROM end_users FINAL
PREWHERE project_id = {p:UUID}
WHERE end_user_id IN (SELECT end_user_id FROM _retire)
  AND is_deleted = 0
  AND toUnixTimestamp64Micro(first_seen) - toUnixTimestamp64Micro(version) = 1
  AND end_user_id NOT IN (<<REFERENCED>>)
""",
    COLUMNS=", ".join(_END_USER_COLUMNS),
)

_RETIRED_SQL = """
SELECT count() FROM end_users FINAL
PREWHERE project_id = {p:UUID}
WHERE end_user_id IN (SELECT end_user_id FROM _retire) AND is_deleted = 1
"""


def _id_table(name: str, ids: Sequence[str]) -> Any:
    return external_tables([(name, _IDS_STRUCTURE, [{"end_user_id": i} for i in ids])])


def revert_range(
    *,
    project_ids: Iterable[Any] | None = None,
    all_projects: bool = False,
    version_min: int,
    version_max: int,
    apply: bool = False,
    retire_end_users: bool = False,
    max_seconds: float = 3_600,
    sleep_between_chunks: float = 2.0,
    lease_token: str | None = None,
) -> dict[str, Any]:
    """Undo restamps whose version lies in ``[version_min, version_max]`` (a
    ledger range): for each key whose latest version is one this module wrote
    in the range (``_REVERT_SELECT_SQL``), write a newer version that copies
    that latest row with no end user. It never depends on the version before
    the restamp, which a merge may have removed. Allowed with the flag off.

    Every key, and with *retire_end_users* every end user id to retire, is
    collected under the lease before the first write. With
    *retire_end_users*, each project's ids are retired before any of its
    spans is reverted: a tombstone for each collected id whose ``end_users``
    row this module created (``first_seen - version = 1 µs``) and that no live
    key outside the ones being reverted still carries
    (``retire_still_referenced`` counts those, kept on purpose). A retired id
    is never stamped again. So a run cut short, at any point, leaves no
    collected id behind: its reverted keys' ids were retired first, and a
    rerun of the same range selects the keys still stamped, whose ids are
    either retired already (``retire_already_deleted``) or collected again.
    A project whose retire fell short has none of its spans reverted.

    Count-only unless *apply*. A caller that holds the lease passes its
    *lease_token*, as for ``resolve_range``. Raises ``LeaseBusy``, ``LeaseLost``,
    ``CollectorEndUserResolveError`` (``version_range_invalid``,
    ``scope_required``), or ``RevertShortfall`` when fewer rows were reverted
    or retired than selected (``revert``, ``retire``), when the run stopped at
    *max_seconds* (``deadline``), or when retiring was asked for and no id
    was found to retire or already retired (``nothing_collected``).
    """
    if version_min < 0 or version_min > version_max:
        raise CollectorEndUserResolveError("version_range_invalid")
    if bool(project_ids) == bool(all_projects):
        raise CollectorEndUserResolveError("scope_required")
    knobs = _knobs()
    token, owned = _acquire_for_command(knobs, lease_token)
    run = _command_run(knobs, token, max_seconds, sleep_between_chunks)
    try:
        result, shortfall = _revert_range(
            run,
            _project_scope(project_ids),
            int(version_min),
            int(version_max),
            apply=apply,
            retire=retire_end_users,
        )
    finally:
        if owned:
            release_lease(LOCK_KEY, token)
        run.close()
    if shortfall:
        raise RevertShortfall(shortfall, result)
    return result


def _revert_collect(
    run: _Run, project_id: str, ranges: Mapping[str, int]
) -> dict[date, list[dict[str, Any]]]:
    keys: dict[date, list[dict[str, Any]]] = {}
    days = run.query(_REVERT_DAYS_SQL, {"p": project_id, **ranges})
    for (day,) in days:
        rows = run.query(
            _REVERT_SELECT_SQL, {"p": project_id, "day": day.isoformat(), **ranges}
        )
        keys[day] = [
            {
                "observation_type": row[0],
                "service_name": row[1],
                "trace_id": row[2],
                "id": row[3],
                "k_start_us": int(row[4]),
                "read_version": int(row[5]),
                "end_user_id": str(row[6]),
            }
            for row in rows
        ]
    return keys


def _revert_chunk(
    run: _Run, project_id: str, day: date, chunk: list[dict[str, Any]]
) -> int:
    base = _new_base(run)
    rows = [{k: v for k, v in key.items() if k != "end_user_id"} for key in chunk]
    max_read = max(row["read_version"] for row in rows)
    estimate_max = max(
        base + (len(rows) - 1) * _NS_PER_US,
        (max_read // _NS_PER_US + 1) * _NS_PER_US + RESTAMP_VERSION_RESIDUE_NS,
    )
    ledger = {"pass_id": run.pass_id, "project_id": project_id, "day": day.isoformat()}
    logger.info(
        "collector_end_user_revert_ledger",
        phase="attempted",
        version_min=base,
        version_max=estimate_max,
        rows=len(rows),
        **ledger,
    )
    external = external_tables([("_revert", _KEYS_STRUCTURE, rows)])
    parameters = {
        "p": project_id,
        "day": day.isoformat(),
        "base": base,
        "residue": RESTAMP_VERSION_RESIDUE_NS,
    }
    run.command(_revert_sql(run.columns), parameters, external=external)
    written, version_min, version_max = run.query(
        _written_sql(keys_table="_revert", stamped=False),
        parameters,
        external=external,
    )[0]
    written = int(written)
    logger.info(
        "collector_end_user_revert_ledger",
        phase="written",
        version_min=int(version_min) if written else base,
        version_max=int(version_max) if written else estimate_max,
        rows=written,
        **ledger,
    )
    if run.sleep_s:
        time.sleep(run.sleep_s)
    return written


def _revert_range(
    run: _Run,
    project_ids: list[str],
    version_min: int,
    version_max: int,
    *,
    apply: bool,
    retire: bool,
) -> tuple[dict[str, Any], str]:
    """Returns the result and the first shortfall reason ('' when none)."""
    _prepare_run(run)
    ranges = {
        "v1": version_min,
        "v2": version_max,
        "residue": RESTAMP_VERSION_RESIDUE_NS,
    }
    ids = project_ids or sorted(
        str(row[0]) for row in run.query(_REVERT_PROJECTS_SQL, ranges)
    )
    shortfall = ""
    found_total = 0
    for project_id in ids:
        reverted = 0
        try:
            keys = _revert_collect(run, project_id, ranges)
            selected = sum(len(rows) for rows in keys.values())
            run.count("revert_selected", selected, project_id=project_id)
            expected_ids: list[str] = []
            if retire:
                # Before any revert write: after it, the reverted versions no
                # longer name these ids.
                expected_ids, already = _retire_collect(run, project_id, keys)
                found_total += len(expected_ids) + already
            if not apply:
                continue
            if expected_ids and _retire_ids(run, project_id, expected_ids, keys):
                # The spans keep their ids until the retire is complete, so
                # a rerun of the same range collects these ids again.
                run.count("revert_not_sent", selected, project_id=project_id)
                shortfall = shortfall or "retire"
                continue
            chunk_rows = run.knobs["CHUNK_ROWS"]
            for day, rows in sorted(keys.items()):
                for start in range(0, len(rows), chunk_rows):
                    chunk = rows[start : start + chunk_rows]
                    reverted += _revert_chunk(run, project_id, day, chunk)
        except DeadlineReached:
            # Nothing was sent for the statement that hit the limit. The
            # project's ids were retired before its first revert, and the keys
            # not reverted yet still carry theirs, so a rerun finishes.
            run.count("reverted", reverted, project_id=project_id)
            run.count("deadline_reached", project_id=project_id)
            shortfall = shortfall or "deadline"
            break
        run.count("reverted", reverted, project_id=project_id)
        if reverted < selected:
            run.count("revert_shortfall", selected - reverted, project_id=project_id)
            shortfall = shortfall or "revert"
    if retire and not found_total and not shortfall:
        run.count("retire_nothing_collected")
        if apply:
            shortfall = "nothing_collected"
    result = run.result(per_project=True)
    result["version_min"] = version_min
    result["version_max"] = version_max
    return result, shortfall


def _key_rows(keys: Mapping[date, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """The selected keys as rows of ``_KEYS_STRUCTURE`` (no end user)."""
    return [
        {name: value for name, value in key.items() if name != "end_user_id"}
        for rows in keys.values()
        for key in rows
    ]


def _retire_collect(
    run: _Run, project_id: str, keys: Mapping[date, list[dict[str, Any]]]
) -> tuple[list[str], int]:
    """The ids the selected keys carry whose ``end_users`` row this module
    created and is live (to retire), and how many of the ids are deleted
    already (retired by an earlier run, or deleted by someone else)."""
    end_user_ids = sorted(
        {key["end_user_id"] for rows in keys.values() for key in rows}
    )
    if not end_user_ids:
        return [], 0
    rows = run.query(
        _RETIRE_CANDIDATES_SQL,
        {"p": project_id},
        external=_id_table("_retire", end_user_ids),
    )
    expected: list[str] = []
    already = 0
    for end_user_id, deleted, first_seen_minus_version in rows:
        if deleted:
            already += 1
        elif int(first_seen_minus_version) == 1:
            expected.append(str(end_user_id))
    run.count("retire_expected", len(expected), project_id=project_id)
    run.count("retire_already_deleted", already, project_id=project_id)
    return sorted(expected), already


def _retire_ids(
    run: _Run,
    project_id: str,
    expected_ids: Sequence[str],
    keys: Mapping[date, list[dict[str, Any]]],
) -> int:
    """Tombstone each of *expected_ids* that no live key outside *keys* still
    carries; return how many were neither retired nor kept for such a key."""
    external = external_tables(
        [
            ("_retire", _IDS_STRUCTURE, [{"end_user_id": i} for i in expected_ids]),
            ("_revert_all", _KEYS_STRUCTURE, _key_rows(keys)),
        ]
    )
    parameters = {"p": project_id}
    referenced_rows = run.query(_RETIRE_REFERENCED_SQL, parameters, external=external)
    referenced = int(referenced_rows[0][0])
    run.count("retire_still_referenced", referenced, project_id=project_id)
    run.command(_RETIRE_SQL, parameters, external=external)
    retired = int(run.query(_RETIRED_SQL, parameters, external=external)[0][0])
    run.count("retired", retired, project_id=project_id)
    # An id a live key still carries (the Python path derives the same id) is
    # kept on purpose; every other collected id must be retired.
    missing = len(expected_ids) - referenced - retired
    if missing > 0:
        run.count("retire_shortfall", missing, project_id=project_id)
    return max(0, missing)
