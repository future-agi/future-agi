"""Redis keys and reuse-age constants shared with fi-collector's seen store.

The collector (fi-collector/pkg/trajectory/seen.go) decides whether a span may
point at an item that is already stored instead of writing it again. Code in
this repo depends on two parts of that contract:

- How long a stored copy may be reused (``MAX_REUSE_AGE_CAP``). The reference
  audit (``trajectory_audit``) reports a span whose newest referenced copy is
  older than this window plus ``IN_FLIGHT_MARGIN`` as stale.
- Where the seen sets live and ``traj:epoch``, a token every collector reads,
  so a restore can make every pod forget what it has seen (in Redis and in its
  local LRU) and clear every seen set (``trajectory_seen_reset``).

The bounded seen store (seen store v2, fi-collector/pkg/trajectory/seen.go)
writes ``traj:seen:v2:<pid>:<epoch>:<scope>:<gen>`` keys and reads
``traj:epoch``. A collector without it writes the legacy layout
``traj:seen:<pid>:<scope>``. Both layouts are under ``traj:seen:``. Keep this
module and the Go constants in step; ``test_reuse_cap_matches_collector_constant``
compares them whenever the Go seen store v2 is present.

Nothing here touches ClickHouse, and trajectory items are never deleted (see
``tracer.services.clickhouse.v2.trajectory_lifecycle``).
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

# Largest reuse age the collector accepts (Go: trajectory.SeenMaxReuseAge).
MAX_REUSE_AGE_CAP = timedelta(hours=48)
# Allowance for a request that read the seen store and wrote its span later.
IN_FLIGHT_MARGIN = timedelta(hours=24)
# The reuse bound the reference audit checks: a span's newest referenced copy
# must have been persisted within this margin before the span.
GC_MARGIN = MAX_REUSE_AGE_CAP + IN_FLIGHT_MARGIN

EPOCH_KEY = "traj:epoch"
SEEN_KEY_PREFIX = "traj:seen:"
SEEN_V2_KEY_PREFIX = "traj:seen:v2:"
ALL_SEEN_KEYS_PATTERN = SEEN_KEY_PREFIX + "*"
# The seen store's reservation ledger and its witness (Go: seenBudgetKey,
# seenBudgetWitness) and their empty values. A collector creates them together
# with the epoch, all three with one MSETNX, and refuses every shared seen
# write while the epoch exists without a consistent ledger.
BUDGET_LEDGER_KEY = "traj:budget:reservations:1"
BUDGET_WITNESS_KEY = "traj:budget:initialized:1"
EMPTY_BUDGET_LEDGER = "1;"
EMPTY_BUDGET_WITNESS = "0"
# Which Redis holds the seen store (Go: SeenStoreIDKey, SeenStoreLocationKey).
# The store's Redis holds a random id; each collector names it every minute in
# its field of a hash on the collectors' own Redis (the gate key's Redis).
STORE_ID_KEY = "traj:store:id"
STORE_LOCATION_KEY = "traj:store:location"
# The last store id any collector named (no TTL), kept through a shutdown.
STORE_LAST_KEY = "traj:store:last"
# A field older than this is a collector that stopped (Go refreshes each
# minute: trajectory.SeenLocationRefresh).
LOCATION_FRESHNESS = timedelta(minutes=5)

SCAN_COUNT = 1000
UNLINK_BATCH = 500


def scan_unlink(client, patterns: Iterable[str]) -> int:
    """UNLINK every key matching ``patterns`` with SCAN, never KEYS.

    Returns the number of keys removed. Keys are removed in batches so one call
    never blocks Redis for long.
    """
    removed = 0
    for pattern in patterns:
        batch: list = []
        for key in client.scan_iter(match=pattern, count=SCAN_COUNT):
            batch.append(key)
            if len(batch) >= UNLINK_BATCH:
                removed += int(client.unlink(*batch) or 0)
                batch = []
        if batch:
            removed += int(client.unlink(*batch) or 0)
    return removed


def reset_seen_store(client) -> tuple[str, int]:
    """Start a new seen-store epoch, then remove every seen set.

    The epoch is set first: a collector that reads it stops reusing anything it
    saw before, so a key written between the two steps is never trusted. Returns
    the new epoch token and the number of keys removed. Seen sets are a cache
    of what is stored; removing them makes collectors write items again and
    removes no stored item.

    The reservation ledger is handled as the collector handles it. When the
    epoch and both ledger records are all absent (nothing has run yet, or
    Redis was emptied), they are created together with MSETNX, so collectors
    can admit shared writes after the reset. Otherwise only the epoch changes:
    the ledger is never created or zeroed beside an existing epoch, because
    writes in flight may hold reservations it records, and dropping them would
    grant headroom those writes already use. A ledger already missing beside an
    epoch stays missing and collectors keep refusing shared writes; see
    fi-collector/config/seen-budget.md for that recovery.
    """
    epoch = uuid.uuid4().hex
    created = client.msetnx(
        {
            EPOCH_KEY: epoch,
            BUDGET_LEDGER_KEY: EMPTY_BUDGET_LEDGER,
            BUDGET_WITNESS_KEY: EMPTY_BUDGET_WITNESS,
        }
    )
    if not created:
        client.set(EPOCH_KEY, epoch)
    return epoch, scan_unlink(client, (ALL_SEEN_KEYS_PATTERN,))


def open_seen_redis():
    """A client on the Redis the collector uses.

    The host comes from ``REDIS_URL``. The database is always
    ``FI_TRAJECTORY_SEEN_REDIS_DB`` (0, the collector's ``FI_AUTH_REDIS_ADDR``
    database), whatever database ``REDIS_URL`` names: the post-restore reset
    must act on the collector's keyspace. The dedup gate key is always here;
    the seen store's keys are here unless the store has a Redis of its own
    (``open_separate_seen_redis``).
    """
    import redis
    from django.conf import settings

    client = redis.Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=30,
    )
    # from_url lets the URL's database win over a db= argument, so set it on
    # the pool before any connection is made.
    client.connection_pool.connection_kwargs["db"] = int(
        getattr(settings, "FI_TRAJECTORY_SEEN_REDIS_DB", 0)
    )
    return client


def open_separate_seen_redis():
    """A client on the seen store's own Redis, or None when the store shares
    the collector's Redis (``open_seen_redis``).

    ``FI_TRAJECTORY_SEEN_REDIS_URL`` names it, database included: the Redis
    of the collectors' ``FI_TRAJECTORY_SEEN_REDIS_ADDR``. The store's keys
    live there (the seen sets, ``traj:epoch``, the reservation ledger and the
    reuse contract); the dedup gate key does not.
    """
    from django.conf import settings

    url = str(getattr(settings, "FI_TRAJECTORY_SEEN_REDIS_URL", "") or "").strip()
    if not url:
        return None
    import redis

    return redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=30,
    )


def check_seen_store_location(
    shared, store, *, now_s: float | None = None
) -> tuple[str, dict[str, Any]]:
    """Whether ``store`` is the Redis the collectors keep their seen store on.

    ``shared`` is the collectors' own Redis (``open_seen_redis``). There each
    running collector names its store's id in its ``STORE_LOCATION_KEY``
    field, stamped with that Redis's TIME (so ``now_s`` defaults to it, and
    no clock skew moves the window), and ``STORE_LAST_KEY`` keeps the last
    id any collector named, through a shutdown.

    Returns ``(problem, detail)``; ``detail["location_basis"]`` says what
    was compared: ``"fresh"`` (the running collectors' fields), ``"last"``
    (no collector runs: the one store the last writer named, so a fleet
    stopped part way through a repoint is not seen as split) or ``"none"``
    (no collector of this release ever named a store, so nothing could be
    compared: unverified). ``problem`` is "" when they name the id ``store``
    holds, or for ``"none"``; else ``seen_store_location_unreadable`` (this
    check could not read Redis), ``seen_store_id_unreadable`` (a running
    collector could not read its own store's id), ``seen_store_location_split``
    (running collectors name different stores, as during a repoint),
    ``seen_store_has_no_id`` (``store`` holds no id: not the collectors'
    store, or emptied) or ``seen_store_location_mismatch``. ``detail`` holds
    counts only, never an id or an address.
    """
    from redis.exceptions import RedisError

    detail: dict[str, Any] = {"location_basis": "none", "fresh_location_writers": 0}
    try:
        if now_s is None:
            seconds, _micro = shared.time()
            now_s = float(seconds)
        fields = shared.hgetall(STORE_LOCATION_KEY) or {}
        last = shared.get(STORE_LAST_KEY)
        target = store.get(STORE_ID_KEY)
    except (RedisError, OSError, TypeError, ValueError):
        return "seen_store_location_unreadable", detail
    named: set[str] = set()
    for body in fields.values():
        try:
            value = json.loads(body)
            store_id = str(value["store"])
            age = now_s - int(value["written_at"])
        except (KeyError, TypeError, ValueError):
            continue
        if age <= LOCATION_FRESHNESS.total_seconds():
            detail["fresh_location_writers"] += 1
            named.add(store_id)
    if named:
        detail["location_basis"] = "fresh"
        if "" in named:
            return "seen_store_id_unreadable", detail
        if len(named) > 1:
            return "seen_store_location_split", detail
    elif last:
        detail["location_basis"] = "last"
        named = {str(last)}
    else:
        return "", detail
    if not target:
        return "seen_store_has_no_id", detail
    if str(target) not in named:
        return "seen_store_location_mismatch", detail
    return "", detail


def seen_redis_target(client) -> str:
    """``redis=<host>:<port> db=<N>`` (or unix socket) without credentials."""
    pool = getattr(client, "connection_pool", None)
    kwargs = getattr(pool, "connection_kwargs", None) or {}
    if kwargs.get("path"):
        where = f"unix:{kwargs['path']}"
    else:
        where = f"{kwargs.get('host', '?')}:{kwargs.get('port', '?')}"
    return f"redis={where} db={kwargs.get('db', '?')}"


redis_target = seen_redis_target


def _normalize_redis_target(addr: str) -> tuple[str, str | int] | None:
    """Normalize a Redis address into ``("unix", path)`` or ``(host, port)``."""
    raw = (addr or "").strip()
    if not raw:
        return None
    if raw.startswith("unix://"):
        path = raw[len("unix://") :].strip()
        return ("unix", path) if path else None
    if raw.startswith("unix:"):
        path = raw[len("unix:") :].strip()
        return ("unix", path) if path else None
    if raw.startswith("/"):
        return ("unix", raw)
    if "://" in raw:
        from urllib.parse import urlparse

        try:
            parsed = urlparse(raw)
            port = parsed.port
        except ValueError:
            return None
        if parsed.scheme == "unix" and parsed.path:
            return ("unix", parsed.path)
        if not parsed.hostname:
            return None
        return parsed.hostname.lower(), int(port or 6379)
    if raw.startswith("[") and "]" in raw:
        host, rest = raw[1:].split("]", 1)
        if not host:
            return None
        port_s = rest.lstrip(":")
        try:
            port = int(port_s) if port_s else 6379
        except ValueError:
            return None
        return host.lower(), port
    if raw.count(":") > 1:
        # Bare IPv6 address without brackets or port.
        return raw.lower(), 6379
    if ":" in raw:
        host, port_s = raw.rsplit(":", 1)
        if not host:
            return None
        try:
            return host.lower(), int(port_s)
        except ValueError:
            return None
    return raw.lower(), 6379


def _format_normalized_target(target: tuple[str, str | int] | None) -> str:
    """Render a normalized target without any embedded credentials."""
    if target is None:
        return "<unparseable>"
    kind_or_host, port_or_path = target
    if kind_or_host == "unix":
        return f"unix:{port_or_path}"
    if ":" in kind_or_host:
        return f"[{kind_or_host}]:{port_or_path}"
    return f"{kind_or_host}:{port_or_path}"


def check_collector_redis_location(
    client,
    *,
    collector_addr: str | None = None,
    collector_db: int | str | None = None,
) -> tuple[bool, dict[str, object]]:
    """Verify ``client`` points at the collector's Redis when configured.

    Compares the client's connection target against ``FI_AUTH_REDIS_ADDR`` and
    ``FI_AUTH_REDIS_DB`` (or explicit overrides). When neither collector env
    setting is present, or the client has no ``connection_pool`` (test double),
    the check passes and reports no mismatch.
    """
    env_addr = (
        os.environ.get("FI_AUTH_REDIS_ADDR", "")
        if collector_addr is None
        else str(collector_addr)
    ).strip()
    env_db_raw = (
        os.environ.get("FI_AUTH_REDIS_DB", "")
        if collector_db is None
        else str(collector_db)
    ).strip()
    pool = getattr(client, "connection_pool", None)
    kwargs = getattr(pool, "connection_kwargs", None) or {}
    if not env_addr and not env_db_raw:
        return True, {}
    if not kwargs:
        return True, {}

    mismatches: dict[str, object] = {}
    if env_addr:
        expected = _normalize_redis_target(env_addr)
        if kwargs.get("path"):
            actual: tuple[str, str | int] | None = ("unix", str(kwargs["path"]))
        else:
            raw_host = str(kwargs.get("host") or "").strip().lower()
            if raw_host.startswith("[") and raw_host.endswith("]"):
                raw_host = raw_host[1:-1]
            try:
                actual_port: int | None = int(kwargs.get("port", 6379))
            except (TypeError, ValueError):
                actual_port = None
            actual = (
                (raw_host, actual_port)
                if raw_host and actual_port is not None
                else None
            )
        if expected is None or actual is None or actual != expected:
            mismatches["collector_redis_addr"] = _format_normalized_target(expected)
            mismatches["backend_redis_addr"] = (
                f"unix:{kwargs['path']}"
                if kwargs.get("path")
                else f"{kwargs.get('host', '?')}:{kwargs.get('port', '?')}"
            )
    if env_db_raw:
        try:
            expected_db = int(env_db_raw)
        except ValueError:
            expected_db = None
        try:
            actual_db = int(kwargs.get("db", 0))
        except (TypeError, ValueError):
            actual_db = None
        if expected_db is None or actual_db != expected_db:
            mismatches["collector_redis_db"] = env_db_raw
            mismatches["backend_redis_db"] = kwargs.get("db", "?")
    return not mismatches, mismatches


def count_seen_keys(client, patterns: Iterable[str] = (ALL_SEEN_KEYS_PATTERN,)) -> int:
    """Count keys matching ``patterns`` with SCAN without modifying Redis."""
    total = 0
    for pattern in patterns:
        for _ in client.scan_iter(match=pattern, count=SCAN_COUNT):
            total += 1
    return total


__all__ = [
    "ALL_SEEN_KEYS_PATTERN",
    "BUDGET_LEDGER_KEY",
    "BUDGET_WITNESS_KEY",
    "EMPTY_BUDGET_LEDGER",
    "EMPTY_BUDGET_WITNESS",
    "EPOCH_KEY",
    "GC_MARGIN",
    "IN_FLIGHT_MARGIN",
    "LOCATION_FRESHNESS",
    "MAX_REUSE_AGE_CAP",
    "SEEN_KEY_PREFIX",
    "SEEN_V2_KEY_PREFIX",
    "STORE_ID_KEY",
    "STORE_LAST_KEY",
    "STORE_LOCATION_KEY",
    "check_collector_redis_location",
    "check_seen_store_location",
    "count_seen_keys",
    "open_seen_redis",
    "open_separate_seen_redis",
    "redis_target",
    "reset_seen_store",
    "scan_unlink",
    "seen_redis_target",
]
