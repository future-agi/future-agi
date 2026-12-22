"""The operator key that lets collectors write trajectory pointer rows.

A collector dedups only while ``fi:trajectory:dedup_allowed`` exists in its
Redis (fi-collector/pkg/trajectory/gate.go ``DefaultGateKey``; the gate reads
it with EXISTS every 60 s). Deleting the key is the stop button: within one
gate interval every collector writes rows exactly as with dedup off, with no
deploy. Rows already written keep hydrating.

``open_gate`` sets the key only when:

- the backend's readers would be READY on their own ClickHouse endpoint: all
  six 040 pointer columns with the exact 040 types and ``trajectory_items``,
  on every replica of the probe cluster, read with a fresh strict probe (not
  the cached read state, not the existence-only fallback), the read flag is
  not ``false`` and the hydration kill switch is off;
- at least ``expect_collectors`` collectors wrote their field of the reuse
  contract (``traj:contract:v2``) within ``CONTRACT_FRESHNESS``, each with
  contract version 2 and a reuse age within ``MAX_REUSE_AGE_CAP``;
- no collector on the legacy seen-store layout is running (a legacy key
  would mean an unbounded reuse age);
- the collectors name the seen store whose contract was read: every running
  one in ``traj:store:location``, else the last one named in
  ``traj:store:last`` (``check_seen_store_location``).

When the seen store has a Redis of its own, the contract is read there and
the legacy keys on both Redis; the key itself is always on the collectors'
Redis. ``close_gate`` deletes the key. It reads nothing first and works while
ClickHouse is down.
"""

from __future__ import annotations

import json
import socket
import time
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any

import structlog

from tracer.services.clickhouse.v2.trajectory_hydration import (
    DEFAULT_PROBE_ENDPOINT,
    ReadStateProbe,
    _kill_switch,
    _probe_cluster,
    _read_flag,
    analytics_read_state_probe,
    probe_trajectory_schema,
)
from tracer.services.trajectory_seen_contract import (
    MAX_REUSE_AGE_CAP,
    SCAN_COUNT,
    SEEN_KEY_PREFIX,
    check_collector_redis_location,
    check_seen_store_location,
)

logger = structlog.get_logger(__name__)

# Go: trajectory.SeenContractKey. Each collector with the bounded seen store
# writes its field (contract version, reuse age) here; the gate only reads it.
CONTRACT_KEY = "traj:contract:v2"
# Legacy seen-store layout traj:seen:<project uuid>:<scope>. The first eight
# characters of a UUID are hex followed by "-", which no v2 key
# ("traj:seen:v2:...") has.
LEGACY_SEEN_KEYS_PATTERN = SEEN_KEY_PREFIX + "[0-9a-f]" * 8 + "-*"

# Go: trajectory.DefaultGateKey.
GATE_KEY = "fi:trajectory:dedup_allowed"
# Go: trajectory.DefaultGateInterval. The longest a collector keeps deduping
# after the key is deleted.
GATE_INTERVAL = timedelta(seconds=60)
# Go: seenContractVer.
CONTRACT_VERSION = 2
# Go: SeenContractRefresh is 1 h; a field refreshed on time is never older,
# plus slack for a slow Redis round trip or a clock a little apart.
CONTRACT_FRESHNESS = timedelta(minutes=75)


@dataclass(frozen=True)
class ContractWriter:
    """One collector's field of ``traj:contract:v2``."""

    writer: str
    version: int | None
    age_s: int | None
    max_reuse_age_s: int | None
    problem: str = ""


@dataclass
class GateReport:
    status: str
    refusals: list[str] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def backend_read_probe() -> ReadStateProbe:
    """The probe on the CH25 endpoint every span reader uses (the readers'
    default probe). The query service is built on first use, so a broken
    endpoint shows up as a probe failure."""

    def run(sql: str, params: dict[str, Any], names: tuple[str, ...]):
        from tracer.services.clickhouse.v2.query_service import (
            V2AnalyticsQueryService,
        )

        probe = analytics_read_state_probe(
            V2AnalyticsQueryService(), endpoint=DEFAULT_PROBE_ENDPOINT
        )
        return probe.run(sql, params, names)

    return ReadStateProbe(DEFAULT_PROBE_ENDPOINT, run)


def legacy_seen_keys_present(client) -> bool:
    """Whether any collector wrote a legacy ``traj:seen:<pid>:<scope>`` key.

    A legacy collector may reuse an item for as long as its key lives, with no
    bound on the reuse age. Reads only (SCAN, never KEYS) and stops at the first
    match. A missing client or any Redis error counts as present, which keeps
    the gate closed.
    """
    if client is None:
        return True
    from redis.exceptions import RedisError

    try:
        keys = client.scan_iter(match=LEGACY_SEEN_KEYS_PATTERN, count=SCAN_COUNT)
        return next(iter(keys), None) is not None
    except (RedisError, OSError):
        return True


def _legacy_keys_present(client, store) -> bool:
    """Legacy keys on the seen store's Redis or on the collectors' own: a
    legacy collector writes to its FI_AUTH_REDIS_ADDR Redis whatever Redis
    the current collectors give the store."""
    if legacy_seen_keys_present(store):
        return True
    return store is not client and legacy_seen_keys_present(client)


def read_contract_writers(
    client, *, now_s: float | None = None
) -> tuple[list[ContractWriter], str]:
    """Parse ``traj:contract:v2``. Returns (writers, error); error is ""
    when the key was read (absent counts as no writer)."""
    from redis.exceptions import RedisError, ResponseError

    now = time.time() if now_s is None else now_s
    try:
        raw = client.hgetall(CONTRACT_KEY)
    except ResponseError as exc:
        if "WRONGTYPE" in str(exc):
            return [], "contract_key_not_a_hash"
        return [], "redis_error"
    except (RedisError, OSError):
        return [], "redis_unavailable"
    writers: list[ContractWriter] = []
    for name, body in sorted((raw or {}).items()):
        try:
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ValueError("not an object")
            version = int(value["v"])
            written_at = int(value["written_at"])
            max_age = int(value["max_reuse_age_s"])
        except (KeyError, TypeError, ValueError):
            writers.append(ContractWriter(str(name), None, None, None, "unreadable"))
            continue
        age = int(now - written_at)
        problem = ""
        if version != CONTRACT_VERSION:
            problem = "version"
        elif age > CONTRACT_FRESHNESS.total_seconds():
            problem = "stale"
        elif max_age <= 0 or max_age > MAX_REUSE_AGE_CAP.total_seconds():
            problem = "reuse_age_out_of_bound"
        writers.append(ContractWriter(str(name), version, age, max_age, problem))
    return writers, ""


def _schema_refusals(probe: ReadStateProbe, cluster: str) -> tuple[list[str], dict]:
    try:
        facts = probe_trajectory_schema(probe, cluster=cluster)
    except Exception as exc:
        # Boundary into ClickHouse: the probe is the precondition, so any
        # executor failure is logged and refuses (fails closed).
        logger.exception("trajectory_gate_read_probe_failed", endpoint=probe.endpoint)
        return ["read_probe_failed"], {"read_probe_error": type(exc).__name__}
    detail = {
        "read_endpoint": probe.endpoint,
        "probe_cluster": cluster,
        "columns_exact": sorted(facts.exact),
        "columns_different": sorted(facts.different),
        "trajectory_items_present": facts.table_present,
        "lagging_replicas": list(facts.lagging_replicas),
    }
    return ([] if facts.complete else ["read_state_not_ready"]), detail


def gate_open(client) -> bool | None:
    """Whether the key exists; None when Redis cannot be read."""
    from redis.exceptions import RedisError

    try:
        return bool(client.exists(GATE_KEY))
    except (RedisError, OSError):
        return None


def open_gate(
    *,
    client,
    probe: ReadStateProbe,
    expect_collectors: int,
    cluster: str | None = None,
    require_cluster: bool = False,
    opened_by: str = "",
    now_s: float | None = None,
    store_client=None,
) -> GateReport:
    """Set the gate key if every precondition holds (see the module doc).
    Writes nothing when any refusal is reported.

    ``store_client`` is the seen store's own Redis when it has one: the
    reuse contract and the legacy keys are read there, and the gate key is
    written to ``client`` (the collectors' Redis) either way."""
    store = client if store_client is None else store_client
    if expect_collectors < 1:
        raise ValueError("expect_collectors must be at least 1")
    cluster = (cluster if cluster is not None else _probe_cluster()).strip()
    refusals: list[str] = []
    detail: dict[str, Any] = {}
    location_ok, env_location_detail = check_collector_redis_location(client)
    if not location_ok:
        refusals.append("seen_store_location_mismatch")
        detail.update(env_location_detail)
    if require_cluster and not cluster:
        refusals.append("probe_cluster_required")
    else:
        schema_refusals, schema_detail = _schema_refusals(probe, cluster)
        refusals += schema_refusals
        detail.update(schema_detail)
    if _read_flag() is False:
        # Readers stay NOT_READY while trajectory_items is empty, so the
        # first pointer rows would show only their previews.
        refusals.append("read_flag_false")
    if _kill_switch():
        refusals.append("hydration_kill_switch_on")

    writers, error = read_contract_writers(store, now_s=now_s)
    detail["contract_writers"] = [asdict(w) for w in writers]
    if error:
        refusals.append(error)
    else:
        fresh = [w for w in writers if not w.problem]
        bad = [w for w in writers if w.problem]
        if bad:
            refusals.append("contract_writers_not_valid")
        if len(fresh) < expect_collectors:
            refusals.append("too_few_contract_writers")
        detail["fresh_contract_writers"] = len(fresh)
        detail["expected_collectors"] = expect_collectors
    if _legacy_keys_present(client, store):
        refusals.append("legacy_seen_keys_present")
    location, location_detail = check_seen_store_location(client, store, now_s=now_s)
    detail.update(location_detail)
    if location and location not in refusals:
        refusals.append(location)

    if refusals:
        return GateReport("refused", refusals, detail)

    from redis.exceptions import RedisError

    body = json.dumps(
        {
            "opened_at": int(time.time() if now_s is None else now_s),
            "opened_by": opened_by or socket.gethostname(),
            "read_endpoint": probe.endpoint,
            "contract_writers": len(writers),
        },
        sort_keys=True,
    )
    try:
        client.set(GATE_KEY, body)
    except (RedisError, OSError) as exc:
        return GateReport(
            "refused", ["redis_write_failed"], {**detail, "error": type(exc).__name__}
        )
    return GateReport("opened", [], detail)


def close_gate(client) -> GateReport:
    """Delete the gate key. Collectors stop deduping within GATE_INTERVAL."""
    location_ok, location_detail = check_collector_redis_location(client)
    if not location_ok:
        return GateReport(
            "refused",
            ["seen_store_location_mismatch"],
            location_detail,
        )
    was_open = bool(client.delete(GATE_KEY))
    return GateReport(
        "closed",
        [],
        {
            "was_open": was_open,
            "effective_within_s": int(GATE_INTERVAL.total_seconds()),
        },
    )


def gate_status(
    *,
    client,
    probe: ReadStateProbe | None,
    cluster: str | None = None,
    store_client=None,
) -> GateReport:
    """Report the key, the contract writers and the readers' schema state.
    The contract and the legacy keys are read on ``store_client`` when the
    seen store has its own Redis, the key on ``client``."""
    store = client if store_client is None else store_client
    detail: dict[str, Any] = {"gate_open": gate_open(client)}
    writers, error = read_contract_writers(store)
    detail["contract_writers"] = [asdict(w) for w in writers]
    if error:
        detail["contract_error"] = error
    detail["legacy_seen_keys_present"] = _legacy_keys_present(client, store)
    location, location_detail = check_seen_store_location(client, store)
    detail.update(location_detail)
    if not location:
        unverified = location_detail["location_basis"] == "none"
        location = "unverified" if unverified else "verified"
    detail["seen_store_location"] = location
    if probe is not None:
        cluster = (cluster if cluster is not None else _probe_cluster()).strip()
        refusals, schema_detail = _schema_refusals(probe, cluster)
        detail.update(schema_detail)
        detail["read_state_ready"] = not refusals
    detail["read_flag"] = _read_flag()
    detail["hydration_kill_switch"] = _kill_switch()
    return GateReport("status", [], detail)


__all__ = [
    "CONTRACT_FRESHNESS",
    "CONTRACT_KEY",
    "CONTRACT_VERSION",
    "ContractWriter",
    "GATE_INTERVAL",
    "GATE_KEY",
    "GateReport",
    "LEGACY_SEEN_KEYS_PATTERN",
    "backend_read_probe",
    "close_gate",
    "gate_open",
    "gate_status",
    "legacy_seen_keys_present",
    "open_gate",
    "read_contract_writers",
]
