"""Count collector spans that ingestion would link to an end user.

Discovery uses created_at, but the decision uses the latest version across
all arrivals of a span key. Only projects redacting now, with matching keyed
signers and working PII engines, reach derivation. ``would_stamp`` is the
number of eligible span keys, not the number of distinct end users. Tied
latest versions are skipped. No end user or span is changed.

The scheduled pass is off by default. Its lease protects read progress only:
the discovery watermark and the gap gauge's read cursor. A manual count
changes neither. Counts describe a window, not a cumulative total: scheduled
windows overlap, and the gauge reports older candidates separately.

Check alerts in staging for ``lease_lost``, ``state_write_failed``,
``step_a_failed`` and ``gauge_blind`` before enabling. Gauge ``unclassified``
is a budget count, not an alarm; ``unclassified_stalled`` and truncated
reads indicate incomplete coverage. No attribute, token or end-user id goes
into a result, log, cache entry or SQL text.
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import structlog
from django.conf import settings
from django.core.cache import cache

from tfc.settings.runtime_setting_specs import (
    COLLECTOR_END_USER_CLIENT_TIMEOUT_SECONDS,
    COLLECTOR_END_USER_SETTING_SPECS,
)
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.curated_writer import CuratedEndUser
from tracer.services.clickhouse.v2.query_builders import columns as cols
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY, marked_row_sql

logger = structlog.get_logger(__name__)
LOCK_KEY = "tracer:collector_end_users:lock:v1"
WATERMARK_KEY = "tracer:collector_end_users:watermark:v1"
GAUGE_CURSOR_KEY = "tracer:collector_end_users:gauge_cursor:v2"
ENABLED_SETTING = "TRACER_COLLECTOR_END_USER_RESOLVE_ENABLED"
_SETTING_PREFIX = "TRACER_COLLECTOR_END_USER_"
_US = 1_000_000
_DAY_US = 86_400 * _US
_MIN_STATEMENT_S = 5
_DEADLINE_MARGIN_S = 10
_LEASE_MARGIN_S = 15
_OVERFLOW_CODES = frozenset({158, 159, 241, 307})
_ERROR_CODE = re.compile(r"Code:\s*(\d+)")

HELD_SETTING_UNRESOLVED = "setting_unresolved"
HELD_PII_ENGINES = "pii_engines"
HELD_PII_SCRUB = "pii_scrub"
HELD_KEY_PARITY_PREFIX = "key_parity_"
SKIPPED_NOT_REDACTING_NOW = "skipped_not_redacting_now"
GAUGE_NOT_REDACTING_NOW = "intentional_not_redacting_now"

_USER_ID = "user.id"
_LANGFUSE_USER_ID = "langfuse.user.id"
_ID_PREFIXES = (("uid", _USER_ID), ("lf", _LANGFUSE_USER_ID))
_AUX_PREFIXES = (
    ("typ", "user.id.type"),
    ("hsh", "user.id.hash"),
    ("md", "user.metadata"),
)
_IDENTITY_PREFIXES = _ID_PREFIXES + _AUX_PREFIXES
_GUARD_PREFIXES = (("eu", "enduser.id"),)
_KNOWN_ID_TYPES = frozenset({"email", "phone", "uuid"})


class CollectorEndUserResolveError(Exception):
    """Fixed failure code only."""


class LeaseLost(CollectorEndUserResolveError):
    """Another scheduled pass may now own the read watermark."""


class DeadlineReached(CollectorEndUserResolveError):
    """Too little time remains to issue a query."""


class StatementFailed(CollectorEndUserResolveError):
    def __init__(self, error_type: str, code: int | None = None):
        super().__init__(f"statement failed ({error_type})")
        self.error_type = error_type
        self.code = code

    @property
    def overflow(self) -> bool:
        return self.code in _OVERFLOW_CODES


class UnredactedDeriveRefused(CollectorEndUserResolveError):
    """Derivation is restricted to projects that redact now."""


def resolve_enabled() -> bool:
    return bool(getattr(settings, ENABLED_SETTING, False))


def _knobs() -> dict[str, int]:
    return {
        name.removeprefix(_SETTING_PREFIX): int(getattr(settings, name, spec.default))
        for name, spec in COLLECTOR_END_USER_SETTING_SPECS.items()
    }


# The scheduled pass alone takes a lease. Redis compares and updates in one
# operation; a local cache has a process-local lock instead.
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
    return redis.call('DEL', KEYS[1])
end
return 0
"""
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
    return getattr(cache, "client", None)


def acquire_lease(key: str, token: str, *, lease_s: int) -> bool:
    try:
        client = _redis_cache_client()
        if client is None:
            with _LEASE_FALLBACK_LOCK:
                return bool(cache.add(key, token, timeout=lease_s))
        return bool(
            client.get_client(write=True).eval(
                _REDIS_ACQUIRE_SCRIPT,
                1,
                client.make_key(key),
                client.encode(token),
                lease_s * 1000,
            )
        )
    except Exception as exc:  # noqa: BLE001 - not acquired
        logger.warning("collector_end_user_lease_failed", error_type=type(exc).__name__)
        return False


def renew_lease_or_abort(token: str, *, lease_s: int) -> float:
    started = time.monotonic()
    renewed = False
    try:
        client = _redis_cache_client()
        if client is None:
            with _LEASE_FALLBACK_LOCK:
                if cache.get(LOCK_KEY) == token:
                    cache.set(LOCK_KEY, token, timeout=lease_s)
                    renewed = True
        else:
            renewed = bool(
                client.get_client(write=True).eval(
                    _REDIS_RENEW_SCRIPT,
                    1,
                    client.make_key(LOCK_KEY),
                    client.encode(token),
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
    try:
        client = _redis_cache_client()
        if client is None:
            with _LEASE_FALLBACK_LOCK:
                if cache.get(key) != token:
                    return False
                cache.delete(key)
                return True
        return bool(
            client.get_client(write=True).eval(
                _REDIS_RELEASE_SCRIPT, 1, client.make_key(key), client.encode(token)
            )
        )
    except Exception as exc:  # noqa: BLE001 - the lease expires on its own
        logger.warning(
            "collector_end_user_lease_release_failed", error_type=type(exc).__name__
        )
        return False


def fenced_state_write(token: str, values: Mapping[str, Any]) -> bool:
    """Checkpoint read positions only while the scheduled pass owns the lease."""
    if not values.keys() <= {WATERMARK_KEY, GAUGE_CURSOR_KEY}:
        raise ValueError("unknown read position")
    try:
        client = _redis_cache_client()
        if client is None:
            with _LEASE_FALLBACK_LOCK:
                if cache.get(LOCK_KEY) != token:
                    return False
                return not cache.set_many(dict(values), timeout=None)
        names = [client.make_key(LOCK_KEY)]
        args = [client.encode(token)]
        for name, value in values.items():
            names.append(client.make_key(name))
            args.append(client.encode(value))
        return bool(
            client.get_client(write=True).eval(
                _REDIS_FENCED_WRITE_SCRIPT, len(names), *names, *args
            )
        )
    except Exception as exc:  # noqa: BLE001 - counted by the caller
        logger.warning(
            "collector_end_user_state_write_failed", error_type=type(exc).__name__
        )
        return False


def _new_client():
    import clickhouse_connect

    cfg = get_v2_config()
    return clickhouse_connect.get_client(
        host=cfg["host"],
        port=cfg["http_port"],
        username=cfg["user"],
        password=cfg["password"] or "",
        database=cfg["database"],
        send_receive_timeout=COLLECTOR_END_USER_CLIENT_TIMEOUT_SECONDS,
    )


@dataclass
class _Run:
    knobs: dict[str, int]
    deadline: float
    token: str | None = None
    counts: Counter = field(default_factory=Counter)
    project_counts: dict[str, Counter] = field(default_factory=dict)
    ch_now_us: int = 0
    client: Any = None

    def count(self, name: str, n: int = 1, project_id: str | None = None) -> None:
        if n:
            self.counts[name] += n
            if project_id is not None:
                self.project_counts.setdefault(project_id, Counter())[name] += n

    def close(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            try:
                client.close()
            except Exception as exc:  # noqa: BLE001 - no driver messages
                logger.warning(
                    "collector_end_user_close_failed", error_type=type(exc).__name__
                )

    def query(
        self,
        sql: str,
        parameters: Mapping[str, Any] | None = None,
        *,
        external: Any = None,
        gauge: bool = False,
    ) -> list[tuple]:
        """The only ClickHouse path. Never propagate a driver message or context."""
        end = self.deadline - _DEADLINE_MARGIN_S
        if self.token is not None:
            expiry = renew_lease_or_abort(
                self.token, lease_s=self.knobs["LOCK_LEASE_S"]
            )
            end = min(end, expiry - _LEASE_MARGIN_S)
        ceiling = self.knobs["GAUGE_STATEMENT_MAX_S" if gauge else "STATEMENT_MAX_S"]
        limit = min(ceiling, int(end - time.monotonic()))
        if limit < _MIN_STATEMENT_S:
            raise DeadlineReached("deadline_reached")
        try:
            if self.client is None:
                self.client = _new_client()
            result = self.client.query(
                sql,
                parameters=dict(parameters or {}),
                external_data=external,
                settings={
                    "max_execution_time": limit,
                    "timeout_overflow_mode": "throw",
                    "max_threads": 2,
                    "max_memory_usage": 2 * 1024**3,
                    "max_bytes_to_read": self.knobs["GAUGE_MAX_BYTES_TO_READ"],
                    "read_overflow_mode": "throw",
                },
            )
            return list(result.result_rows)
        except Exception as exc:  # noqa: BLE001 - retain only type and numeric code
            error_type = type(exc).__name__
            code = getattr(exc, "code", None)
            if not isinstance(code, int):
                match = _ERROR_CODE.search(str(exc))
                code = int(match.group(1)) if match else None
        self.close()
        raise StatementFailed(error_type, code)

    def result(self) -> dict[str, Any]:
        return {
            **self.counts,
            "projects": {
                pid: dict(counts) for pid, counts in sorted(self.project_counts.items())
            },
        }


# Values are server parameters, never interpolated. Only fixed fragments of
# the collector's schema are substituted into these templates.
_STAMP_ORG_PATH = cols.json_path(cols.RESOURCE_ATTRS, "fi.org_id", "String")
_STAMP_PROJECT_PATH = cols.json_path(cols.RESOURCE_ATTRS, "fi.project_id", "String")
_FRAGMENTS = {
    "STAMP_EXISTS": _STAMP_ORG_PATH + " IS NOT NULL",
    "STAMP_OK": (
        "ifNull("
        + _STAMP_PROJECT_PATH
        + " = toString(project_id) AND "
        + _STAMP_ORG_PATH
        + " = {org:String}, 0)"
    ),
    "USER_ID": (
        "("
        + " OR ".join(
            f"mapContains(attrs_string, '{key}')"
            f" OR mapContains(attrs_number, '{key}')"
            f" OR mapContains(attrs_bool, '{key}')"
            f" OR JSONHas(attributes_extra, '{key}')"
            for key in (_USER_ID, _LANGFUSE_USER_ID)
        )
        + ")"
    ),
    # Presence, even false, zero or JSON null, marks the entire trace.
    "SIM": (
        f"({marked_row_sql(map_column=cols.ATTRS_STRING)}"
        f" OR mapContains(attrs_number, '{SIMULATION_MARK_KEY}')"
        f" OR mapContains(attrs_bool, '{SIMULATION_MARK_KEY}')"
        f" OR JSONHas(attributes_extra, '{SIMULATION_MARK_KEY}'))"
    ),
    "KEY": "observation_type, service_name, toStartOfHour(start_time), trace_id, id",
    "KH": "cityHash64(<<KEY>>)",
    "CREATED_IN": (
        "created_at >= fromUnixTimestamp64Micro({lo:Int64}, 'UTC')"
        " AND created_at < fromUnixTimestamp64Micro({hi:Int64}, 'UTC')"
    ),
    "CANDIDATE": (
        "end_user_id IS NULL AND <<STAMP_EXISTS>> AND <<USER_ID>> AND NOT <<SIM>>"
    ),
    # A mixed tie must be visible regardless of which row argMax would choose.
    "HAS_LATEST_NULL": (
        "countIf(end_user_id IS NULL AND is_deleted = 0) > 0"
        " AND maxIf(_version, end_user_id IS NULL AND is_deleted = 0) = max(_version)"
    ),
}


def _sql(template: str, **extra: str) -> str:
    for _ in range(2):
        for name, text in {**_FRAGMENTS, **extra}.items():
            template = template.replace(f"<<{name}>>", text)
    if "<<" in template:
        raise ValueError("unfilled SQL fragment")
    return template


_CH_NOW_SQL = "SELECT toUnixTimestamp64Micro(now64(6, 'UTC'))"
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
_SIM_TRACES_SQL = _sql(
    """
SELECT DISTINCT trace_id FROM spans
PREWHERE project_id = {p:UUID}
  AND toDate(start_time) BETWEEN subtractDays({day:Date}, 1)
  AND addDays({day:Date}, 1)
WHERE <<SIM>>
"""
)


def _attribute_selects() -> tuple[list[str], str]:
    # JSONHas alone cannot distinguish invalid overflow JSON from absence.
    names = ["overflow_valid"]
    selects = ["(empty(attributes_extra) OR isValidJSON(attributes_extra))"]
    for prefix, key in _IDENTITY_PREFIXES + _GUARD_PREFIXES:
        pairs = [
            (f"{prefix}_has_s", f"mapContains(attrs_string, '{key}')"),
            (f"{prefix}_has_n", f"mapContains(attrs_number, '{key}')"),
            (f"{prefix}_has_b", f"mapContains(attrs_bool, '{key}')"),
            (f"{prefix}_has_x", f"JSONHas(attributes_extra, '{key}')"),
        ]
        if (prefix, key) not in _GUARD_PREFIXES:
            pairs.append((f"{prefix}_s", f"attrs_string['{key}']"))
        for name, expr in pairs:
            names.append(name)
            selects.append(expr)
    return names, ",\n       ".join(selects)


_ATTRIBUTE_FIELDS, _ATTRIBUTE_SELECTS = _attribute_selects()
_STEP_B_FIELDS = ("trace_id", "kh", "read_version", "latest_rows", "candidates")
_CANDIDATE_FIELDS = ("live_null", "stamp_ok", *_ATTRIBUTE_FIELDS)
# The window selects keys, not versions. Keep the admission inputs of each
# live NULL alternative together; independent argMax calls can mix rows.
_STEP_B_SQL = _sql(
    """
SELECT trace_id, <<KH>> AS kh, max(_version) AS read_version,
       countArgMax(1, _version) AS latest_rows,
       arrayFilter(x -> x.1, groupUniqArrayArgMax(tuple(
           end_user_id IS NULL AND is_deleted = 0, <<STAMP_OK>>, <<ATTRS>>),
           _version)) AS candidates
FROM spans
PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
WHERE (<<KEY>>) IN (
        SELECT <<KEY>> FROM spans
        PREWHERE project_id = {p:UUID} AND toDate(start_time) = {day:Date}
             AND <<CREATED_IN>>
        WHERE <<CANDIDATE>>)
  AND <<KH>> > {after:UInt64}
GROUP BY <<KEY>>
HAVING <<HAS_LATEST_NULL>>
ORDER BY kh
LIMIT {limit:UInt64}
""",
    ATTRS=_ATTRIBUTE_SELECTS,
)
_GAUGE_UNITS_SQL = _sql(
    """
SELECT DISTINCT project_id, toDate(start_time) AS day FROM spans
PREWHERE <<CREATED_IN>>
WHERE <<CANDIDATE>>
ORDER BY project_id, day
"""
)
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
    HAVING <<HAS_LATEST_NULL>>)
"""
)
_END_USER_STATES_SQL = """
SELECT end_user_id, is_deleted, first_seen = version AS mirrored
FROM end_users FINAL
PREWHERE project_id = {p:UUID}
WHERE end_user_id IN (SELECT end_user_id FROM _eu_ids)
"""


def _rebuild_attributes(row: Mapping[str, Any]) -> tuple[dict | None, str]:
    """Only link unambiguous string-tier identities. The maps lose ordering
    between tiers, so even a usable string cannot win over another tier."""
    if not row["overflow_valid"]:
        return None, "value_invalid_overflow"
    for prefix, _key in _GUARD_PREFIXES:
        if any(row[f"{prefix}_has_{tier}"] for tier in ("s", "n", "b", "x")):
            return None, "value_other_id_name"
    for prefix, _key in _IDENTITY_PREFIXES:
        if any(row[f"{prefix}_has_{tier}"] for tier in ("n", "b", "x")):
            return None, "value_non_string_" + prefix
    if row["typ_has_s"] and row["typ_s"] not in _KNOWN_ID_TYPES:
        return None, "value_unnamed_id_type"
    for prefix, _key in _ID_PREFIXES:
        if row[f"{prefix}_has_s"] and not row[f"{prefix}_s"]:
            return None, "value_empty"
    if not (row["uid_has_s"] or row["lf_has_s"]):
        return None, "value_missing"
    attributes = {_USER_ID: row["uid_s"] if row["uid_has_s"] else row["lf_s"]}
    for prefix, key in _AUX_PREFIXES:
        if row[f"{prefix}_has_s"]:
            attributes[key] = row[f"{prefix}_s"]
    return attributes, "ok"


@dataclass
class _Project:
    project: Any
    project_id: str
    org: str
    redacting: bool
    scrub_cache: dict = field(default_factory=dict)


def _load_projects(project_ids: Iterable[str]) -> dict[str, Any]:
    from tracer.models.project import Project

    ids = sorted(set(project_ids))
    if not ids:
        return {}
    return {str(p.pk): p for p in Project.with_simulation.filter(pk__in=ids)}


def _parity() -> str:
    from tracer.utils.id_signer_fingerprint import id_signer_parity

    return id_signer_parity()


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
    """Check the current setting and prerequisites before reading identities."""
    from tracer.utils.id_signer_fingerprint import PARITY_OK
    from tracer.utils.pii_settings import pii_redaction_for_project

    if project is None or project.deleted:
        return None, "skip", "skipped_project_deleted"
    if project.simulation_agent_id is not None:
        return None, "skip", "skipped_simulation_project"
    if project.trace_type != "observe":
        return None, "skip", "skipped_not_observe"
    try:
        redacting = pii_redaction_for_project(project)
    except Exception:  # noqa: BLE001 - unresolved fails closed
        return None, "held", HELD_SETTING_UNRESOLVED
    if not redacting:
        return None, "skip", SKIPPED_NOT_REDACTING_NOW
    if parity != PARITY_OK:
        return None, "held", HELD_KEY_PARITY_PREFIX + parity
    if not _engines_ready():
        return None, "held", HELD_PII_ENGINES
    return _Project(project, project_id, str(project.organization_id), True), "ok", ""


def _derive(pctx: _Project, attributes: dict[str, Any]) -> CuratedEndUser | None:
    from tracer.utils.create_otel_span import derive_collector_end_user

    if pctx.redacting is not True:
        raise UnredactedDeriveRefused("unredacted_derive_refused")
    return derive_collector_end_user(
        attributes,
        pctx.project,
        pctx.org,
        redacting=True,
        scrub_cache=pctx.scrub_cache,
    )


def _load_trace_states(ids: set[uuid.UUID]) -> dict[uuid.UUID, tuple[uuid.UUID, bool]]:
    """Read the primary by id alone, including soft deletions. Collector-only
    exports normally have no trace in Postgres."""
    from tracer.models.trace import Trace

    rows = (
        Trace.all_objects.using("default")
        .filter(id__in=ids)
        .values_list("id", "project_id", "deleted")
    )
    return {trace_id: (owner, deleted) for trace_id, owner, deleted in rows}


def _end_user_states(
    run: _Run, pctx: _Project, ids: set[str], *, gauge: bool
) -> dict[str, tuple[bool, bool]]:
    """Keep the derived ids out of query text and query parameters."""
    from clickhouse_connect.driver.external import ExternalData

    external = ExternalData(
        file_name="_eu_ids",
        data=b"\n".join(json.dumps({"end_user_id": i}).encode() for i in sorted(ids)),
        fmt="JSONEachRow",
        structure="end_user_id UUID",
    )
    rows = run.query(
        _END_USER_STATES_SQL, {"p": pctx.project_id}, external=external, gauge=gauge
    )
    return {str(i): (bool(deleted), bool(mirrored)) for i, deleted, mirrored in rows}


Tally = Callable[..., None]


def _classify_page(
    run: _Run,
    pctx: _Project,
    keys: list[dict[str, Any]],
    simulated: set,
    tally: Tally,
    *,
    gauge: bool,
) -> None:
    """Count one outcome per key. A tie is never a would-link, even if one of
    its live NULL alternatives passes every admission check."""
    skips: dict[int, str] = {}
    eligible: list[tuple[int, dict, uuid.UUID]] = []
    for index, key in enumerate(keys):
        if key["trace_id"] in simulated:
            skips[index] = "skipped_simulated_trace"
            continue
        for alternative in key["candidates"]:
            row = dict(zip(_CANDIDATE_FIELDS, alternative, strict=True))
            if not row["stamp_ok"]:
                skips[index] = "skipped_stamp_mismatch"
                continue
            attributes, reason = _rebuild_attributes(row)
            if attributes is None:
                skips[index] = reason
                continue
            try:
                trace_id = uuid.UUID(str(key["trace_id"]))
            except ValueError:
                skips[index] = "skipped_invalid_trace"
                continue
            eligible.append((index, attributes, trace_id))
    trace_ids = {trace_id for _, _, trace_id in eligible}
    traces = _load_trace_states(trace_ids) if trace_ids else {}
    derived: list[tuple[int, str]] = []
    for index, attributes, trace_id in eligible:
        trace = traces.get(trace_id)
        if trace is not None and (trace[0] != pctx.project.id or trace[1]):
            skips[index] = "skipped_refused_trace"
            continue
        end_user = _derive(pctx, attributes)
        if end_user is None:
            skips[index] = "skipped_not_derived"
            continue
        derived.append((index, str(end_user.end_user_id)))
    ids = {eu_id for _, eu_id in derived}
    states = _end_user_states(run, pctx, ids, gauge=gauge) if ids else {}
    admitted: set[int] = set()
    for index, eu_id in derived:
        if index in admitted:
            continue
        deleted, _mirrored = states.get(eu_id, (False, False))
        if deleted:
            skips[index] = "skipped_deleted_end_user"
            continue
        admitted.add(index)
        skips.pop(index, None)
        if keys[index]["latest_rows"] != 1:
            tally("skipped_tied_version")
            continue
        if int(keys[index]["read_version"]) == 0:
            tally("zero_version")
        tally("would_stamp")
    for reason in skips.values():
        tally(reason)


@dataclass
class _DayScan:
    finished: bool = True
    last_kh: int = 0
    keys_seen: int = 0


def _scan_day(
    run: _Run,
    pctx: _Project,
    day: date,
    ranges: Sequence[tuple[int, int]],
    *,
    tally: Tally,
    key_budget: int | None = None,
    after: int = 0,
    scan: _DayScan | None = None,
) -> _DayScan:
    """Page by key hash. Split gauge reads share a cursor and budget."""
    gauge = key_budget is not None
    scan = scan or _DayScan()
    scan.last_kh = after
    params = {"p": pctx.project_id, "day": day.isoformat()}
    simulated = {r[0] for r in run.query(_SIM_TRACES_SQL, params, gauge=gauge)}
    while True:
        limit = run.knobs["CHUNK_ROWS"]
        if key_budget is not None:
            limit = min(limit, key_budget - scan.keys_seen)
            if limit <= 0:
                scan.finished = False
                return scan
        keys: list[dict[str, Any]] = []
        for lo, hi in ranges:
            rows = run.query(
                _STEP_B_SQL,
                {
                    **params,
                    "org": pctx.org,
                    "after": scan.last_kh,
                    "limit": limit,
                    "lo": lo,
                    "hi": hi,
                },
                gauge=gauge,
            )
            keys.extend(dict(zip(_STEP_B_FIELDS, row, strict=True)) for row in rows)
        if not keys:
            return scan
        if len(ranges) > 1:
            by_hash = {key["kh"]: key for key in keys}
            keys = [by_hash[kh] for kh in sorted(by_hash)[:limit]]
        scan.keys_seen += len(keys)
        scan.last_kh = int(keys[-1]["kh"])
        pctx.scrub_cache.clear()
        _classify_page(run, pctx, keys, simulated, tally, gauge=gauge)
        if len(keys) < limit:
            return scan


def _step_a(
    run: _Run, floor_us: int, ceiling_us: int, *, stop_at: float | None
) -> tuple[set[str], int | None]:
    """Return discovered projects and the end of the last complete slice."""
    found: set[str] = set()
    covered = None
    lo = floor_us
    while lo < ceiling_us:
        hi = min(lo + run.knobs["SLICE_S"] * _US, ceiling_us)
        try:
            if stop_at is not None and time.monotonic() >= stop_at:
                raise DeadlineReached("discovery_share")
            rows = run.query(_STEP_A_SQL, {"lo": lo, "hi": hi})
        except DeadlineReached:
            run.count("step_a_partial")
            logger.warning("collector_end_user_alarm", alarm="step_a_partial")
            break
        except StatementFailed as exc:
            run.count("step_a_failed")
            logger.warning(
                "collector_end_user_alarm",
                alarm="step_a_failed",
                error_type=exc.error_type,
            )
            break
        found.update(str(row[0]) for row in rows)
        covered = hi
        lo = hi
    return found, covered


def _count_project(run: _Run, pctx: _Project, lo: int, hi: int) -> str:
    """Each start day is scanned once across the whole discovery range, so
    resends in different discovery slices do not double-count a span."""
    from tracer.utils.pii_scrubber import PIIScrubError

    def tally(name: str, n: int = 1) -> None:
        run.count(name, n, project_id=pctx.project_id)

    try:
        days = run.query(_DAYS_SQL, {"p": pctx.project_id, "lo": lo, "hi": hi})
        for (day,) in days:
            _scan_day(run, pctx, day, [(lo, hi)], tally=tally)
    except (LeaseLost, UnredactedDeriveRefused):
        raise
    except DeadlineReached:
        tally("deadline_reached")
        return "deadline"
    except PIIScrubError:
        held = HELD_PII_SCRUB if _engines_ready() else HELD_PII_ENGINES
        tally("skipped_" + held)
        return held
    except Exception as exc:  # noqa: BLE001 - no values from either database
        logger.warning(
            "collector_end_user_project_failed",
            project_id=pctx.project_id,
            error_type=type(exc).__name__,
        )
        tally("ch_error")
        return "ch_error"
    return ""


def _count_projects(
    run: _Run, ids: list[str], lo: int, hi: int, parity: str
) -> list[dict[str, Any]]:
    projects = _load_projects(ids)
    stopped = []
    for pid in ids:
        run.project_counts.setdefault(pid, Counter())
        pctx, kind, reason = _prepare_project(projects.get(pid), pid, parity)
        if pctx is None:
            run.count("skipped_" + reason if kind == "held" else reason, project_id=pid)
            continue
        reason = _count_project(run, pctx, lo, hi)
        if reason:
            stopped.append({"project_id": pid, "floor_us": lo, "reason": reason})
            if reason == "deadline":
                break
    return stopped


# The gauge samples older candidates independently of the main window. Its
# position is [arrival day, start day, key hash]. Only read positions survive
# a scheduled pass, never candidates, decisions or per-project holds.
@dataclass
class _GaugeSweep:
    cursor: dict[str, list] = field(default_factory=dict)
    rr: str = ""
    progress: dict[str, list] = field(default_factory=dict)
    exhausted: dict[str, bool] = field(default_factory=dict)
    starved: str = ""
    classified: Counter = field(default_factory=Counter)
    total_classified: int = 0

    def unit_key(self, project_id: str, day: date) -> tuple[bool, str, str]:
        return project_id < self.rr, project_id, day.isoformat()


def _slice_start(us: int) -> int:
    return us - us % _DAY_US


def _gauge_attempt(
    run: _Run,
    sweep: _GaugeSweep,
    prepared: tuple[_Project | None, str, str],
    project_id: str,
    day: date,
    ranges: Sequence[tuple[int, int]],
) -> Counter:
    from tracer.utils.pii_scrubber import PIIScrubError

    pctx, kind, reason = prepared
    unit = (_slice_start(ranges[0][0]), day.isoformat())
    candidates = 0
    for lo, hi in ranges:
        params = {"p": project_id, "day": day.isoformat(), "lo": lo, "hi": hi}
        candidates += int(run.query(_GAUGE_CANDIDATES_SQL, params, gauge=True)[0][0])
    counts = Counter({"candidates": candidates})
    if not candidates:
        return counts
    if kind == "skip":
        name = (
            GAUGE_NOT_REDACTING_NOW
            if reason == SKIPPED_NOT_REDACTING_NOW
            else "intentional_project"
        )
        counts[name] += candidates
        return counts
    if pctx is None:
        counts["held_" + reason] += candidates
        return counts
    position = sweep.cursor.get(project_id)
    if position and unit < tuple(position[:2]):
        counts["unclassified"] += candidates
        return counts
    after = position[2] if position and unit == tuple(position[:2]) else 0
    project_left = (
        run.knobs["GAUGE_CLASSIFY_KEYS_PER_PROJECT"] - sweep.classified[project_id]
    )
    sweep_left = run.knobs["GAUGE_CLASSIFY_KEYS_PER_SWEEP"] - sweep.total_classified
    budget = min(project_left, sweep_left)
    if budget <= 0:
        if sweep_left <= 0 and not sweep.classified[project_id]:
            sweep.starved = sweep.starved or project_id
        counts["unclassified"] += candidates
        sweep.exhausted[project_id] = False
        return counts

    def tally(name: str, n: int = 1) -> None:
        counts[name] += n

    scan = _DayScan()
    try:
        scan = _scan_day(
            run,
            pctx,
            day,
            ranges,
            tally=tally,
            key_budget=budget,
            after=after,
            scan=scan,
        )
    except PIIScrubError:
        held = HELD_PII_SCRUB if _engines_ready() else HELD_PII_ENGINES
        return Counter({"candidates": candidates, "held_" + held: candidates})
    finally:
        # A query that overflowed after its first page still spent budget.
        sweep.classified[project_id] += scan.keys_seen
        sweep.total_classified += scan.keys_seen
    counts["unclassified"] += max(0, candidates - scan.keys_seen)
    if scan.keys_seen:
        sweep.progress[project_id] = [*unit, scan.last_kh]
    if not scan.finished:
        sweep.exhausted[project_id] = False
    else:
        sweep.exhausted.setdefault(project_id, True)
    return counts


def _gauge_unit(
    run: _Run,
    sweep: _GaugeSweep,
    prepared: tuple[_Project | None, str, str],
    pid: str,
    day: date,
    lo: int,
    hi: int,
) -> Counter:
    """Retry an overflowing arrival slice once as two halves, never as zero."""
    middle = (lo + hi) // 2
    for ranges in (((lo, hi),), ((lo, middle), (middle, hi))):
        try:
            return _gauge_attempt(run, sweep, prepared, pid, day, ranges)
        except StatementFailed as exc:
            if not exc.overflow:
                raise
    return Counter(gauge_truncated=1)


def _gauge_units(run: _Run, lo: int, hi: int, counts: dict[str, Counter]) -> list:
    def read(start: int, end: int) -> list[tuple]:
        return run.query(_GAUGE_UNITS_SQL, {"lo": start, "hi": end}, gauge=True)

    try:
        rows = read(lo, hi)
    except StatementFailed as exc:
        if not exc.overflow:
            raise
        rows = []
        middle = (lo + hi) // 2
        for start, end in ((lo, middle), (middle, hi)):
            try:
                rows.extend(read(start, end))
            except StatementFailed as half_exc:
                if not half_exc.overflow:
                    raise
                counts.setdefault("_all", Counter())["gauge_truncated"] += 1
    return list({(str(row[0]), row[1]) for row in rows})


def _gauge_finish(sweep: _GaugeSweep, counts: dict[str, Counter]) -> None:
    for pid, finished in sweep.exhausted.items():
        if finished:
            sweep.cursor.pop(pid, None)
        elif pid in sweep.progress:
            sweep.cursor[pid] = sweep.progress[pid]
        elif not sweep.starved:
            counts[pid]["unclassified_stalled"] += 1
    sweep.rr = sweep.starved


def _gauge(
    run: _Run,
    floor: int,
    parity: str,
    sweep: _GaugeSweep,
    scope: set[str] | None = None,
) -> dict[str, Any]:
    """Read older candidates within the time and classification budgets."""
    lo = run.ch_now_us - run.knobs["GAUGE_DAYS"] * _DAY_US
    end = run.deadline - _DEADLINE_MARGIN_S
    if run.token is not None:
        end = min(end, time.monotonic() + run.knobs["GAUGE_BUDGET_S"])
    counts: dict[str, Counter] = {}
    completed = False
    try:
        while lo < floor:
            if time.monotonic() >= end:
                raise DeadlineReached("gauge_budget")
            hi = min(_slice_start(lo) + _DAY_US, floor)
            units = _gauge_units(run, lo, hi, counts)
            units.sort(key=lambda unit: sweep.unit_key(*unit))
            ids = {pid for pid, _ in units if scope is None or pid in scope}
            projects = _load_projects(ids)
            for pid, day in units:
                if pid not in ids:
                    continue
                if time.monotonic() >= end:
                    raise DeadlineReached("gauge_budget")
                prepared = _prepare_project(projects.get(pid), pid, parity)
                counters = counts.setdefault(pid, Counter())
                counters.update(_gauge_unit(run, sweep, prepared, pid, day, lo, hi))
            lo = hi
        completed = True
    except DeadlineReached:
        run.count("gauge_deferred")
    except StatementFailed:
        run.count("gauge_ch_error")
    _gauge_finish(sweep, counts)
    projects = {pid: dict(+c) for pid, c in counts.items()}
    totals: Counter = Counter()
    for counters in projects.values():
        totals.update(counters)
    logger.info(
        "collector_end_user_gap",
        source="pass" if run.token is not None else "command",
        completed=completed,
        projects=projects,
        totals=dict(totals),
    )
    if not completed or totals["gauge_truncated"] or totals["unclassified_stalled"]:
        logger.warning("collector_end_user_alarm", alarm="gauge_blind")
    if run.token is not None:
        for name in ("would_stamp", "unclassified", "unclassified_stalled"):
            run.count("gauge_" + name, totals[name])
        run.count("gauge_truncated", totals["gauge_truncated"])
    return {"completed": completed, "projects": projects}


def _main_window(run: _Run, watermark: int | None) -> tuple[int, int]:
    ceiling = run.ch_now_us - run.knobs["LAG_S"] * _US
    if watermark is None:
        run.count("watermark_missing")
        floor = run.ch_now_us - run.knobs["LOOKBACK_S"] * _US
    else:
        floor = watermark - run.knobs["OVERLAP_S"] * _US
        oldest = run.ch_now_us - run.knobs["MAX_BACKFILL_S"] * _US
        if floor < oldest:
            run.count("window_clamped")
            floor = oldest
    return min(floor, ceiling), ceiling


def _run_pass(run: _Run, token: str) -> None:
    run.ch_now_us = int(run.query(_CH_NOW_SQL)[0][0])
    positions = cache.get_many([WATERMARK_KEY, GAUGE_CURSOR_KEY])
    watermark = positions.get(WATERMARK_KEY)
    floor, ceiling = _main_window(run, watermark)
    parity = _parity()
    run.count("parity_" + parity)
    stop_at = time.monotonic() + run.knobs["PASS_DEADLINE_S"] / 2
    discovered, covered = _step_a(run, floor, ceiling, stop_at=stop_at)
    checkpoint: dict[str, Any] = {}
    if covered is not None:
        stopped = _count_projects(run, sorted(discovered), floor, covered, parity)
        if not stopped:
            watermark = max(watermark or covered, covered)
            checkpoint[WATERMARK_KEY] = watermark
    if watermark is not None:
        run.count("watermark_lag_s", max(0, (run.ch_now_us - watermark) // _US))
    cursor = positions.get(GAUGE_CURSOR_KEY) or {}
    last = cursor.get("last_us", 0)
    if run.ch_now_us - last >= run.knobs["GAUGE_INTERVAL_S"] * _US:
        sweep = _GaugeSweep(
            cursor=dict(cursor.get("cursor", {})), rr=cursor.get("rr", "")
        )
        gauge = _gauge(run, floor, parity, sweep)
        if gauge["completed"]:
            checkpoint[GAUGE_CURSOR_KEY] = {
                "last_us": run.ch_now_us,
                "cursor": sweep.cursor,
                "rr": sweep.rr,
            }
    if checkpoint and not fenced_state_write(token, checkpoint):
        run.count("state_write_failed")


def run_pass() -> dict[str, Any]:
    """One scheduled count. No database or cache access while disabled."""
    if not resolve_enabled():
        return {"skipped_flag_off": 1}
    knobs = _knobs()
    token = uuid.uuid4().hex
    run = _Run(knobs, time.monotonic() + knobs["PASS_DEADLINE_S"], token)
    if not acquire_lease(LOCK_KEY, token, lease_s=knobs["LOCK_LEASE_S"]):
        return {"skipped_locked": 1}
    failure = None
    try:
        _run_pass(run, token)
    except LeaseLost:
        run.count("lease_lost")
    except DeadlineReached:
        run.count("deadline_reached")
    except Exception as exc:  # noqa: BLE001 - leave the handler before raising
        failure = type(exc).__name__
    finally:
        release_lease(LOCK_KEY, token)
        run.close()
    if failure is not None:
        raise CollectorEndUserResolveError(f"collector_end_user_pass_failed:{failure}")
    return run.result()


def resolve_range(
    *,
    project_ids: Iterable[Any] | None = None,
    since_us: int | None = None,
    until_us: int | None = None,
    max_seconds: float = 3_600,
    gauge: bool = True,
) -> dict[str, Any]:
    """Count a manual [since, until) range without taking a lease or advancing
    any cursor. An omitted scope discovers every project with candidates."""
    run = _Run(_knobs(), time.monotonic() + max_seconds)
    try:
        run.ch_now_us = int(run.query(_CH_NOW_SQL)[0][0])
        ceiling = run.ch_now_us - run.knobs["LAG_S"] * _US
        until = ceiling if until_us is None else until_us
        if until > ceiling:
            raise CollectorEndUserResolveError("until_after_lag")
        since = (
            run.ch_now_us - run.knobs["LOOKBACK_S"] * _US
            if since_us is None
            else since_us
        )
        if since >= until:
            raise CollectorEndUserResolveError("empty_range")
        parity = _parity()
        scope = {str(uuid.UUID(str(pid))) for pid in project_ids or ()}
        if scope:
            ids = sorted(scope)
        else:
            found, covered = _step_a(run, since, until, stop_at=None)
            if covered != until:
                raise CollectorEndUserResolveError("step_a_incomplete")
            ids = sorted(found)
        stopped = _count_projects(run, ids, since, until, parity)
        result = run.result()
        result.update(parity=parity, since_us=since, until_us=until, stopped_at=stopped)
        if gauge:
            floor, _ = _main_window(run, cache.get(WATERMARK_KEY))
            result["gauge"] = _gauge(run, floor, parity, _GaugeSweep(), scope or None)
        return result
    finally:
        run.close()
