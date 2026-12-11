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

import uuid
from collections.abc import Iterable
from datetime import timedelta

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


__all__ = [
    "ALL_SEEN_KEYS_PATTERN",
    "BUDGET_LEDGER_KEY",
    "BUDGET_WITNESS_KEY",
    "EMPTY_BUDGET_LEDGER",
    "EMPTY_BUDGET_WITNESS",
    "EPOCH_KEY",
    "GC_MARGIN",
    "IN_FLIGHT_MARGIN",
    "MAX_REUSE_AGE_CAP",
    "SEEN_KEY_PREFIX",
    "SEEN_V2_KEY_PREFIX",
    "open_seen_redis",
    "open_separate_seen_redis",
    "reset_seen_store",
    "scan_unlink",
]
