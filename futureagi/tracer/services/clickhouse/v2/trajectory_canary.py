"""Hourly canary report for the trajectory store (rollout S5 to S8).

``build_report`` reads, for each canary project and the last ``window``:

ClickHouse (SELECT only, ``readonly=2``):
- ``unresolved_refs``: references of ``items_v1`` spans with no
  ``trajectory_items`` row (every replica when a cluster is set). Spans
  younger than the readers' fresh-miss window are left out: a reader treats
  those misses as replica lag, so they are not lost content yet;
- ``hydration_sample``: up to ``sample`` ``items_v1`` spans hydrated through
  the readers' own hydrator, which verifies each side's checksum; a side that
  does not rebuild is content-unavailable;
- ``encoding_counts``: ``items_v1`` and inline spans;
- ``items_storage``: ``trajectory_items`` rows, bytes and parts of the
  partitions the projects hash to, and in total;
- ``replica_delay``: ``absolute_delay`` of ``spans`` and ``trajectory_items``;
- ``hydration_queries``: p95 duration and error rate of the readers' items
  queries (``log_comment = 'trajectory_hydration'``) in ``system.query_log``.

Collectors (``FI_TRAJECTORY_COLLECTOR_HEALTHZ``: ``host:port`` entries; each
host is resolved to every address, so a headless Service names every pod,
ready or not): the ``/healthz`` status and trajectory section of each pod:
inline fallback rate, seen Redis error rate, seen-store commits skipped
because they were over the store's Redis budget or the Redis memory sample
was unavailable (``seen_store_over_budget`` covers both), Go memory against
GOMEMLIMIT, dead-letter bytes, gate
state. Counters are cumulative per process; with the previous scrape of the
same pod and process start the rates cover the interval between them,
otherwise the process lifetime (``basis`` says which). Fewer pods than
``FI_TRAJECTORY_COLLECTOR_MIN_PODS`` alerts.

Redis: ``INFO memory`` of the Redis the seen store fills: the collectors'
Redis (which also holds billing streams and quota counters), or the store's
own when ``FI_TRAJECTORY_SEEN_REDIS_URL`` names one: used against
``maxmemory`` and the policy.

Billing (Postgres, EE usage log; per organisation, because usage events carry
no project id). Every statement is bounded by an index: the canary
organisations' rows through ``(organization, event_type, -timestamp)``, and
the newest ``BILLING_SCAN_ROWS`` rows through the primary key. It reports
stored and raw bytes of the canary organisations' dedup events, any event
that stores more than it received, dedup billing for an organisation outside
the canary (while every collector runs in canary mode), and events-billed
counts against the 7-day hourly mean (informational: hourly traffic varies
far more than 0.5%).

An alert is raised for each threshold crossed; a section that cannot be read
is ``unavailable`` and also alerts, so a report is clean only when every
alerting section was read and passed. An hour in which nothing was
deduplicated (a gate not open, no extracted span, a canary project without
``items_v1`` spans) or the billing scan did not reach the window's start
also alerts: such an hour proves nothing, so it is not clean. Each alert
carries its response: for a fault the operator one-shot
``SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py
trajectory_store_gate --close``.
"""

from __future__ import annotations

import ipaddress
import json
import math
import socket
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_HYDRATED,
    CONTENT_MISSING,
    CONTENT_STATE_KEY,
    FRESH_MISSING_WINDOW,
    ITEMS_QUERY_LOG_COMMENT,
    PROJECT_HASH_PREFIX,
    PROJECT_SCOPE_ID,
    TrajectoryReadState,
    hydrate_span_dicts,
)

logger = structlog.get_logger(__name__)

Execute = Callable[[str, dict], list]

DEFAULT_WINDOW = timedelta(hours=1)
DEFAULT_SAMPLE = 200
# Spans read for the anti-join per project and window.
MAX_REF_SPANS = 50_000
SCOPES_PER_LOOKUP = 500
HEALTHZ_TIMEOUT_S = 3.0
CANARY_LOG_COMMENT = "trajectory_canary_report"

# Alert thresholds (the rollout plan's RO-8 list).
MAX_HYDRATION_ERROR_RATE = 0.001
MAX_INLINE_FALLBACK_RATE = 0.01
MAX_SEEN_REDIS_ERROR_RATE = 0.01
MAX_MEMORY_FRACTION = 0.85
MAX_REDIS_MEMORY_FRACTION = 0.85
MAX_REPLICA_DELAY_S = int(FRESH_MISSING_WINDOW.total_seconds())

# The gate command runs only as an operator one-shot (model_hub.apps).
OPERATOR_ONE_SHOT = "SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator"
ALERT_RESPONSE = f"{OPERATOR_ONE_SHOT} python manage.py trajectory_store_gate --close"
# Not a fault: the hour has no deduplication (or billing rows) to check.
NO_EVIDENCE_RESPONSE = (
    "no fault found, but this hour proves nothing and is not clean: check "
    f"{OPERATOR_ONE_SHOT} python manage.py trajectory_store_gate --status "
    "and the canary projects' traffic"
)
NO_EVIDENCE_ALERTS = frozenset(
    {
        "collector_gate_not_open",
        "no_extracted_spans",
        "no_items_v1_spans",
        "billing_scan_partial",
    }
)
# Any failed ClickHouse write, trajectory or not, leaves the file non-empty
# until it is replayed.
DEAD_LETTER_RESPONSE = (
    "find the failed ClickHouse writes in the collector log and replay the "
    "dead-letter file; if trajectory_items inserts failed "
    "(items_insert_failures grew), also run " + ALERT_RESPONSE
)
# Newest usage-log rows the billing section reads by primary key: bounded
# cost whatever the table's size.
BILLING_SCAN_ROWS = 500_000


def alert_response(code: str) -> str:
    if code in NO_EVIDENCE_ALERTS:
        return NO_EVIDENCE_RESPONSE
    if code == "dead_letter_not_empty":
        return DEAD_LETTER_RESPONSE
    return ALERT_RESPONSE


@dataclass
class Alert:
    code: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class CanaryReport:
    window_s: int
    projects: list[str]
    sections: dict[str, Any] = field(default_factory=dict)
    alerts: list[Alert] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.alerts

    def responses(self) -> list[str]:
        """Each distinct response, the gate's --close first."""
        found = {alert_response(a.code) for a in self.alerts}
        return sorted(found, key=lambda r: (r != ALERT_RESPONSE, r))

    def as_dict(self) -> dict[str, Any]:
        responses = self.responses()
        return {
            "clean": self.clean,
            "window_s": self.window_s,
            "projects": self.projects,
            "alerts": [
                {"code": a.code, **a.detail, "response": alert_response(a.code)}
                for a in self.alerts
            ],
            "response": responses[0] if responses else "",
            "responses": responses,
            "sections": self.sections,
        }


def canonical_project_id(project_id: str | uuid.UUID) -> str:
    """The lowercase hyphenated form the collector uses; ValueError for
    anything that is not a UUID."""
    return str(uuid.UUID(str(project_id)))


def parse_projects(value: str | Iterable[str]) -> list[str]:
    """Canonical project UUIDs from a comma list; raises ValueError on junk."""
    items = value.split(",") if isinstance(value, str) else list(value)
    return sorted({canonical_project_id(p.strip()) for p in items if str(p).strip()})


def open_readonly_executor() -> tuple[Execute, Callable[[], None]]:
    """The preflight's read-only executor, tagged as this report."""
    from tracer.services.clickhouse.v2.trajectory_preflight import (
        open_readonly_executor as open_tagged,
    )

    return open_tagged(log_comment=CANARY_LOG_COMMENT)


# --------------------------------------------------------------------------- #
# ClickHouse sections
# --------------------------------------------------------------------------- #


def _span_refs(project_id: str, scope_id: str, hashes: Sequence[str]):
    """(project, scope, hash) of every reference, as readers resolve them:
    ``p:`` hashes live under ``__project__``."""
    for value in hashes or ():
        text = str(value or "")
        if not text:
            continue
        if text.startswith(PROJECT_HASH_PREFIX):
            yield project_id, PROJECT_SCOPE_ID, text[len(PROJECT_HASH_PREFIX) :]
        elif scope_id:
            yield project_id, scope_id, text


def _window_params(project: str, since_us: int, until_us: int) -> dict[str, Any]:
    return {"p": project, "since": since_us, "until": until_us}


_SPAN_WINDOW = (
    "project_id = toUUID(%(p)s) "
    "AND created_at >= fromUnixTimestamp64Micro(%(since)s, 'UTC') "
    "AND created_at < fromUnixTimestamp64Micro(%(until)s, 'UTC')"
)


def unresolved_refs(
    execute: Execute,
    project: str,
    *,
    since_us: int,
    until_us: int,
    cluster: str = "",
    database: str = "",
) -> dict[str, Any]:
    rows = execute(
        "SELECT item_scope_id, arrayConcat(input_item_hashes, output_item_hashes, "
        "tool_def_hashes, [JSONExtractString(payload_envelope, 'in', 'sh'), "
        "JSONExtractString(payload_envelope, 'out', 'sh')]) "
        f"FROM spans WHERE payload_encoding = 'items_v1' AND {_SPAN_WINDOW} "
        "LIMIT %(limit)s",
        {**_window_params(project, since_us, until_us), "limit": MAX_REF_SPANS},
    )
    refs: set[tuple[str, str, str]] = set()
    for scope_id, hashes in rows:
        refs.update(_span_refs(project, str(scope_id or ""), hashes))
    found: set[tuple[str, str]] = set()
    scopes = sorted({scope for _p, scope, _h in refs})
    source = (
        "clusterAllReplicas(%(cluster)s, %(database)s, 'trajectory_items')"
        if cluster
        else "trajectory_items"
    )
    for start in range(0, len(scopes), SCOPES_PER_LOOKUP):
        for scope, item_hash in execute(
            f"SELECT DISTINCT scope_id, toString(item_hash) FROM {source} "
            "WHERE project_id = toUUID(%(p)s) AND scope_id IN %(scopes)s",
            {
                "p": project,
                "scopes": tuple(scopes[start : start + SCOPES_PER_LOOKUP]),
                "cluster": cluster,
                "database": database,
            },
        ):
            found.add((str(scope), str(item_hash).rstrip("\x00")))
    missing = sorted(k for k in refs if (k[1], k[2]) not in found)
    return {
        "spans_read": len(rows),
        "spans_capped": len(rows) >= MAX_REF_SPANS,
        "references": len(refs),
        "unresolved": len(missing),
        "missing_keys": missing,
    }


def _envelope_system_hashes(raw: Any) -> list[str]:
    """The ``sh`` (system prompt) hash of each side of a v2 envelope, which
    the hash arrays do not list (the anti-join reads them the same way)."""
    try:
        env = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    if not isinstance(env, dict):
        return []
    return [
        str(side.get("sh"))
        for side in (env.get("in"), env.get("out"))
        if isinstance(side, dict) and side.get("sh")
    ]


_SAMPLE_COLUMNS = (
    "id",
    "project_id",
    "input",
    "output",
    "input_item_hashes",
    "output_item_hashes",
    "tool_def_hashes",
    "item_scope_id",
    "payload_encoding",
    "payload_envelope",
    "created_at",
)


def hydration_sample(
    execute: Execute,
    project: str,
    *,
    since_us: int,
    until_us: int,
    sample: int,
    missing_keys: set[tuple[str, str, str]],
) -> dict[str, Any]:
    """Hydrate up to ``sample`` spans with the readers' hydrator."""
    rows = execute(
        "SELECT id, toString(project_id), input, output, input_item_hashes, "
        "output_item_hashes, tool_def_hashes, item_scope_id, payload_encoding, "
        "payload_envelope, created_at "
        f"FROM spans WHERE payload_encoding = 'items_v1' AND {_SPAN_WINDOW} "
        "ORDER BY cityHash64(id) LIMIT %(limit)s",
        {**_window_params(project, since_us, until_us), "limit": int(sample)},
    )
    dicts = [dict(zip(_SAMPLE_COLUMNS, row, strict=True)) for row in rows]

    def query_fn(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {"scope_id": s, "item_hash": h, "content": c}
            for s, h, c in execute(sql, params)
        ]

    refs_by_span = {
        str(d["id"]): set(
            _span_refs(
                project,
                str(d.get("item_scope_id") or ""),
                [
                    *(d.get("input_item_hashes") or ()),
                    *(d.get("output_item_hashes") or ()),
                    *(d.get("tool_def_hashes") or ()),
                    *_envelope_system_hashes(d.get("payload_envelope")),
                ],
            )
        )
        for d in dicts
    }
    hydrate_span_dicts(
        dicts,
        query_fn,
        state=TrajectoryReadState.READY,
        surface="canary_report",
    )
    hydrated = missing = checksum_or_envelope = 0
    for d in dicts:
        states = (d.get(CONTENT_STATE_KEY) or {}).values()
        hydrated += sum(s == CONTENT_HYDRATED for s in states)
        side_missing = sum(s == CONTENT_MISSING for s in states)
        missing += side_missing
        if side_missing and not (refs_by_span[str(d["id"])] & missing_keys):
            # Every referenced item is stored, yet a side did not rebuild:
            # the checksum or the envelope failed.
            checksum_or_envelope += 1
    return {
        "spans": len(dicts),
        "sides_hydrated": hydrated,
        "sides_unavailable": missing,
        "spans_checksum_or_envelope_failed": checksum_or_envelope,
    }


def encoding_counts(
    execute: Execute, project: str, *, since_us: int, until_us: int
) -> dict[str, int]:
    rows = execute(
        "SELECT countIf(payload_encoding = 'items_v1'), countIf(payload_encoding != 'items_v1') "
        f"FROM spans WHERE {_SPAN_WINDOW}",
        _window_params(project, since_us, until_us),
    )
    items_v1, inline = rows[0] if rows else (0, 0)
    return {"items_v1": int(items_v1), "inline": int(inline)}


def items_storage(execute: Execute, projects: Sequence[str]) -> dict[str, Any]:
    partitions = execute(
        "SELECT toString(modulo(cityHash64(toUUID(p)), 32)) FROM "
        "(SELECT arrayJoin(%(projects)s) AS p)",
        {"projects": list(projects)},
    )
    wanted = {str(r[0]) for r in partitions}
    rows = execute(
        "SELECT partition_id, sum(rows), sum(bytes_on_disk), count() FROM system.parts "
        "WHERE database = currentDatabase() AND table = 'trajectory_items' AND active "
        "GROUP BY partition_id",
        {},
    )
    per = {
        str(p): {"rows": int(r), "bytes": int(b), "parts": int(n)}
        for p, r, b, n in rows
    }
    return {
        "canary_partitions": {
            p: per.get(p, {"rows": 0, "bytes": 0, "parts": 0}) for p in sorted(wanted)
        },
        "total": {
            "rows": sum(v["rows"] for v in per.values()),
            "bytes": sum(v["bytes"] for v in per.values()),
            "parts": sum(v["parts"] for v in per.values()),
            "partitions": len(per),
        },
    }


def replica_delay(execute: Execute, *, cluster: str = "") -> dict[str, Any]:
    source = (
        "clusterAllReplicas(%(cluster)s, system.replicas)"
        if cluster
        else "system.replicas"
    )
    rows = execute(
        f"SELECT hostName(), table, absolute_delay FROM {source} "
        "WHERE database = currentDatabase() AND table IN ('spans', 'trajectory_items')",
        {"cluster": cluster},
    )
    delays = {f"{h}:{t}": int(d) for h, t, d in rows}
    return {
        "replicated": bool(rows),
        "absolute_delay_s": delays,
        "max_s": max(delays.values(), default=0),
    }


def hydration_queries(
    execute: Execute, *, since_us: int, cluster: str = ""
) -> dict[str, Any]:
    source = (
        "clusterAllReplicas(%(cluster)s, system.query_log)"
        if cluster
        else "system.query_log"
    )
    rows = execute(
        "SELECT countIf(type = 'QueryFinish'), "
        "countIf(type IN ('ExceptionBeforeStart', 'ExceptionWhileProcessing')), "
        "quantileIf(0.95)(query_duration_ms, type = 'QueryFinish') "
        f"FROM {source} WHERE log_comment = %(comment)s "
        "AND current_database = currentDatabase() "
        "AND event_date >= toDate(toDateTime(intDiv(%(since)s, 1000000), 'UTC')) "
        "AND event_time >= toDateTime(intDiv(%(since)s, 1000000), 'UTC')",
        {"comment": ITEMS_QUERY_LOG_COMMENT, "since": since_us, "cluster": cluster},
    )
    finished, failed, p95 = rows[0] if rows else (0, 0, 0)
    total = int(finished) + int(failed)
    p95_value = float(p95 or 0.0)
    return {
        "queries": total,
        "errors": int(failed),
        "error_rate": (int(failed) / total) if total else 0.0,
        "p95_ms": 0.0 if math.isnan(p95_value) else round(p95_value, 1),
    }


def seen_redis_memory(info: dict[str, Any]) -> dict[str, Any]:
    """``INFO memory`` of the Redis the seen store fills (shared with billing
    streams and quota counters unless the store has its own)."""
    used = int(info.get("used_memory") or 0)
    limit = int(info.get("maxmemory") or 0)
    return {
        "used_memory": used,
        "maxmemory": limit,
        "maxmemory_policy": str(info.get("maxmemory_policy") or ""),
        # None: no maxmemory, so there is no share of it to check. The
        # collector still refuses: without FI_TRAJECTORY_SEEN_REDIS_MAX_MB it
        # keeps shared dedup off, and with it that absolute cap refuses new
        # seen-store entries over budget (counted in budget_skips).
        "fraction": round(used / limit, 4) if limit else None,
    }


def server_now_us(execute: Execute) -> int:
    return int(execute("SELECT toUnixTimestamp64Micro(now64(6, 'UTC'))", {})[0][0])


# --------------------------------------------------------------------------- #
# Collector /healthz
# --------------------------------------------------------------------------- #


def parse_targets(value: str) -> list[tuple[str, int]]:
    out = []
    for entry in (value or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        host, _, port = entry.rpartition(":")
        if not host or not port.isdigit():
            raise ValueError(f"collector healthz target {entry!r} is not host:port")
        out.append((host.strip("[]"), int(port)))
    return out


def resolve_targets(targets: Sequence[tuple[str, int]]) -> list[tuple[str, int]]:
    """Every address each host resolves to (a headless Service: every pod)."""
    addresses: set[tuple[str, int]] = set()
    for host, port in targets:
        for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
            addresses.add((str(info[4][0]), port))
    return sorted(addresses)


def fetch_healthz(address: str, port: int) -> dict[str, Any]:
    host = f"[{address}]" if ipaddress.ip_address(address).version == 6 else address
    request = urllib.request.Request(f"http://{host}:{port}/healthz", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=HEALTHZ_TIMEOUT_S) as response:  # noqa: S310
            body: dict[str, Any] = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        # /healthz answers 503 with the same body while writes fail.
        body = json.loads(exc.read())
    return body


def _rate(num: float, den: float) -> float:
    return (num / den) if den > 0 else 0.0


def collector_pod(
    key: str, body: dict[str, Any], previous: dict[str, Any] | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(report row, state to keep) for one pod's /healthz body."""
    section = body.get("trajectory")
    if not isinstance(section, dict):
        return {"pod": key, "status": "no_trajectory_section"}, {}
    stats = section.get("stats") or {}
    seen = stats.get("seen") or {}
    counters = {
        "extracted": int(stats.get("extracted_spans") or 0),
        "inline": int(sum((stats.get("inline_fallback_spans") or {}).values())),
        "redis_ops": int(seen.get("redis_ops") or 0),
        "redis_errors": int(seen.get("redis_errors") or 0),
        "budget_skips": int(seen.get("budget_skips") or 0),
        "items_insert_failures": int(stats.get("items_insert_failures") or 0),
    }
    start = int(section.get("process_start_unix") or 0)
    basis = "lifetime"
    delta = dict(counters)
    if previous and previous.get("process_start_unix") == start:
        prior = previous.get("counters") or {}
        delta = {k: v - int(prior.get(k, 0)) for k, v in counters.items()}
        basis = "since_last_report"
    memory = int(section.get("go_memory_total_bytes") or 0)
    limit = int(section.get("go_memory_limit_bytes") or 0)
    row = {
        "pod": key,
        "status": "ok",
        # /healthz's own verdict: "unhealthy" (HTTP 503) while most insert
        # batches fail.
        "health": str(body.get("status") or ""),
        "basis": basis,
        "mode": stats.get("mode"),
        "gate": stats.get("gate"),
        "gate_reason": stats.get("gate_reason", ""),
        "extracted_spans": delta["extracted"],
        "inline_fallback_rate": round(_rate(delta["inline"], delta["extracted"]), 6),
        "seen_redis_error_rate": round(
            _rate(delta["redis_errors"], delta["redis_ops"]), 6
        ),
        "memory_fraction": round(_rate(memory, limit), 4) if limit else None,
        "dead_letter_bytes": int(section.get("dead_letter_bytes") or 0),
        "items_insert_failures": delta["items_insert_failures"],
        # Seen-store commits skipped because they were over the store's
        # Redis budget, or because the Redis memory sample the budget needs
        # was unavailable (the collector counts both as budget_skips): no
        # cross-pod reuse for those items. Alert: seen_store_over_budget.
        "seen_budget_skips": delta["budget_skips"],
    }
    return row, {"process_start_unix": start, "counters": counters}


def collectors(
    targets: Sequence[tuple[str, int]],
    previous: dict[str, Any] | None,
    *,
    fetch: Callable[[str, int], dict[str, Any]] = fetch_healthz,
) -> tuple[dict[str, Any], dict[str, Any]]:
    pods: list[dict[str, Any]] = []
    state: dict[str, Any] = {}
    errors: list[str] = []
    addresses = resolve_targets(targets)
    for address, port in addresses:
        key = f"{address}:{port}"
        try:
            body = fetch(address, port)
        except (OSError, ValueError) as exc:
            # One unreachable pod (connection, timeout, a body that is not
            # JSON) is reported, not hidden.
            errors.append(f"{key}: {type(exc).__name__}")
            continue
        row, keep = collector_pod(key, body, (previous or {}).get(key))
        pods.append(row)
        if keep:
            state[key] = keep
    return {"pods": pods, "unreachable": errors, "resolved": len(addresses)}, state


# --------------------------------------------------------------------------- #
# Billing (EE usage log, per organisation)
# --------------------------------------------------------------------------- #


def billing(
    projects: Sequence[str], *, since: datetime, scan_rows: int = BILLING_SCAN_ROWS
) -> dict[str, Any]:
    """Every statement is bounded by an index (the table is append-only and
    large): the canary organisations' rows through ``(organization,
    event_type, -timestamp)``; dedup billing outside them in the newest
    ``scan_rows`` rows by primary key, with ``window_covered`` saying whether
    those reach back to ``since``."""
    from tfc.ee_loader import has_ee

    if not has_ee("ee.usage"):
        return {"status": "not_applicable", "reason": "usage log not installed"}
    from django.db.models import Max

    from ee.usage.models.usage import UsageEventLog
    from tracer.models.project import Project

    orgs = sorted(
        {
            str(o)
            for o in Project.all_objects.filter(id__in=list(projects)).values_list(
                "organization_id", flat=True
            )
        }
    )
    log = UsageEventLog.objects.order_by()
    raw = stored = dedup_events = over = 0
    canary_dedup = log.filter(
        organization_id__in=orgs,
        event_type="observe_add",
        timestamp__gte=since,
        properties__has_key="billing_basis",
    ).values_list("properties", flat=True)
    for properties in canary_dedup.iterator(chunk_size=2000):
        props = properties or {}
        dedup_events += 1
        r, s = int(props.get("raw_bytes") or 0), int(props.get("stored_bytes") or 0)
        raw += r
        stored += s
        if s > r:
            over += 1

    # Outside the canary: the newest rows by primary key, never a scan of
    # the whole table.
    top = int(log.aggregate(top=Max("id"))["top"] or 0)
    first_id = max(top - int(scan_rows), 0)
    recent = log.filter(id__gt=first_id, id__lte=top)
    oldest = recent.order_by("id").values_list("timestamp", flat=True).first()
    outside = sorted(
        {
            str(o)
            for o in recent.filter(
                event_type="observe_add", properties__has_key="billing_basis"
            )
            .exclude(organization_id__in=orgs)
            .values_list("organization_id", flat=True)
            .distinct()
        }
    )
    window_covered = first_id == 0 or (oldest is not None and oldest <= since)

    events = log.filter(organization_id__in=orgs, event_type="tracing_event")
    week = events.filter(
        timestamp__gte=since - timedelta(days=7), timestamp__lt=since
    ).count()
    hour = events.filter(timestamp__gte=since).count()
    events_with_dedup = events.filter(
        timestamp__gte=since, properties__has_key="stored_bytes"
    ).count()
    baseline = week / (7 * 24)
    return {
        "status": "ok",
        "organisations": len(orgs),
        "dedup_events": dedup_events,
        "raw_bytes": raw,
        "stored_bytes": stored,
        "stored_over_raw": round(_rate(stored, raw), 6),
        "events_storing_more_than_raw": over,
        "dedup_billing_outside_canary": outside,
        "outside_scan": {
            "from_id": first_id,
            "to_id": top,
            "oldest_scanned": oldest.isoformat() if oldest else None,
            "window_covered": window_covered,
        },
        "tracing_events_last_window": hour,
        "tracing_events_hourly_mean_7d": round(baseline, 2),
        "tracing_events_deviation": round(_rate(hour - baseline, baseline), 4)
        if baseline
        else None,
        "tracing_events_with_dedup_properties": events_with_dedup,
    }


# --------------------------------------------------------------------------- #
# The report
# --------------------------------------------------------------------------- #


def _section(report: CanaryReport, name: str, fn: Callable[[], Any]) -> Any:
    try:
        value = fn()
    except Exception as exc:
        # Boundary into ClickHouse, Redis and Postgres: a section that cannot
        # be read is logged, reported and alerts; it is never read as zero.
        logger.exception("trajectory_canary_section_unavailable", section=name)
        report.sections[name] = {"status": "unavailable", "error": type(exc).__name__}
        report.alerts.append(
            Alert("section_unavailable", {"section": name, "error": type(exc).__name__})
        )
        return None
    report.sections[name] = value
    return value


def build_report(
    *,
    execute: Execute,
    projects: Sequence[str],
    window: timedelta = DEFAULT_WINDOW,
    sample: int = DEFAULT_SAMPLE,
    cluster: str = "",
    healthz_targets: Sequence[tuple[str, int]] = (),
    previous_collectors: dict[str, Any] | None = None,
    kill_switch: bool = False,
    include_billing: bool = True,
    fetch: Callable[[str, int], dict[str, Any]] = fetch_healthz,
    redis_info: Callable[[], dict[str, Any]] | None = None,
    min_pods: int = 0,
) -> tuple[CanaryReport, dict[str, Any]]:
    """The report and the collector state to keep for the next run.
    ``redis_info`` returns ``INFO memory`` of the collectors' Redis;
    ``min_pods`` is the fewest collector pods the targets must resolve to
    (0: not checked)."""
    report = CanaryReport(window_s=int(window.total_seconds()), projects=list(projects))
    now_us = _section(report, "server_time", lambda: {"now_us": server_now_us(execute)})
    if now_us is None:
        return report, {}
    until_us = now_us["now_us"]
    since_us = until_us - int(window.total_seconds() * 1_000_000)
    # The anti-join and the sample leave out spans in the fresh-miss window.
    settled_us = until_us - int(FRESH_MISSING_WINDOW.total_seconds() * 1_000_000)
    database = ""
    if cluster:
        database = str(execute("SELECT currentDatabase()", {})[0][0])

    per_project: dict[str, Any] = {}
    for project in projects:
        row: dict[str, Any] = {}
        try:
            refs = unresolved_refs(
                execute,
                project,
                since_us=since_us,
                until_us=settled_us,
                cluster=cluster,
                database=database,
            )
            missing_keys = set(refs.pop("missing_keys"))
            row["unresolved_refs"] = refs
            row["hydration_sample"] = hydration_sample(
                execute,
                project,
                since_us=since_us,
                until_us=settled_us,
                sample=sample,
                missing_keys=missing_keys,
            )
            row["encoding_counts"] = encoding_counts(
                execute, project, since_us=since_us, until_us=until_us
            )
        except Exception as exc:
            # Boundary into ClickHouse: reported and alerting, never zero.
            logger.exception("trajectory_canary_section_unavailable", section="project")
            row = {"status": "unavailable", "error": type(exc).__name__}
            report.alerts.append(
                Alert("section_unavailable", {"section": "project", "project": project})
            )
        else:
            if refs["unresolved"]:
                report.alerts.append(
                    Alert(
                        "unresolved_refs",
                        {"project": project, "count": refs["unresolved"]},
                    )
                )
            sampled = row["hydration_sample"]
            if sampled["spans_checksum_or_envelope_failed"]:
                report.alerts.append(
                    Alert(
                        "checksum_mismatch",
                        {
                            "project": project,
                            "spans": sampled["spans_checksum_or_envelope_failed"],
                        },
                    )
                )
            if sampled["sides_unavailable"] and not kill_switch:
                report.alerts.append(
                    Alert(
                        "content_unavailable",
                        {"project": project, "sides": sampled["sides_unavailable"]},
                    )
                )
            counts = row["encoding_counts"]
            if not counts["items_v1"]:
                # Nothing of this project was deduplicated: no evidence.
                report.alerts.append(
                    Alert(
                        "no_items_v1_spans",
                        {"project": project, "inline": counts["inline"]},
                    )
                )
        per_project[project] = row
    report.sections["projects"] = per_project

    _section(report, "items_storage", lambda: items_storage(execute, projects))
    delay = _section(
        report, "replica_delay", lambda: replica_delay(execute, cluster=cluster)
    )
    if delay and delay["max_s"] > MAX_REPLICA_DELAY_S:
        report.alerts.append(Alert("replica_delay", {"max_s": delay["max_s"]}))
    queries = _section(
        report,
        "hydration_queries",
        lambda: hydration_queries(execute, since_us=since_us, cluster=cluster),
    )
    if queries and queries["error_rate"] > MAX_HYDRATION_ERROR_RATE:
        report.alerts.append(
            Alert("hydration_error_rate", {"rate": queries["error_rate"]})
        )
    # Trace-detail reads carry no query tag, so their p95 is not measured here.
    report.sections["trace_detail_p95"] = {
        "status": "not_measured",
        "reason": "trace-detail queries carry no log_comment",
    }

    state: dict[str, Any] = {}
    if not healthz_targets:
        report.sections["collectors"] = {
            "status": "unavailable",
            "error": "FI_TRAJECTORY_COLLECTOR_HEALTHZ is not set",
        }
        report.alerts.append(Alert("section_unavailable", {"section": "collectors"}))
    else:

        def scrape():
            nonlocal state
            value, state = collectors(healthz_targets, previous_collectors, fetch=fetch)
            return value

        pods = _section(report, "collectors", scrape)
        if pods is not None:
            if pods["unreachable"]:
                report.alerts.append(
                    Alert("collector_unreachable", {"pods": pods["unreachable"]})
                )
            if not pods["pods"] and not pods["unreachable"]:
                report.alerts.append(
                    Alert(
                        "section_unavailable",
                        {"section": "collectors", "error": "no pods"},
                    )
                )
            if min_pods and pods["resolved"] < min_pods:
                # A pod with no address (pending, evicted) is in no DNS answer.
                report.alerts.append(
                    Alert(
                        "collector_pods_missing",
                        {"resolved": pods["resolved"], "expected": min_pods},
                    )
                )
            wired = [p for p in pods["pods"] if p["status"] == "ok"]
            if wired and not sum(p["extracted_spans"] for p in wired):
                # No pod extracted a span: dedup did not run this hour.
                report.alerts.append(Alert("no_extracted_spans", {"pods": len(wired)}))
            for pod in pods["pods"]:
                if pod["status"] != "ok":
                    report.alerts.append(
                        Alert("collector_not_wired", {"pod": pod["pod"]})
                    )
                    continue
                if pod["health"] != "ok":
                    report.alerts.append(
                        Alert(
                            "collector_unhealthy",
                            {"pod": pod["pod"], "health": pod["health"]},
                        )
                    )
                if pod["gate"] != "open":
                    report.alerts.append(
                        Alert(
                            "collector_gate_not_open",
                            {
                                "pod": pod["pod"],
                                "gate": pod["gate"],
                                "reason": pod["gate_reason"],
                            },
                        )
                    )
                if pod["inline_fallback_rate"] > MAX_INLINE_FALLBACK_RATE:
                    report.alerts.append(
                        Alert(
                            "inline_fallback_rate",
                            {"pod": pod["pod"], "rate": pod["inline_fallback_rate"]},
                        )
                    )
                if pod["seen_redis_error_rate"] > MAX_SEEN_REDIS_ERROR_RATE:
                    report.alerts.append(
                        Alert(
                            "seen_redis_error_rate",
                            {"pod": pod["pod"], "rate": pod["seen_redis_error_rate"]},
                        )
                    )
                if (
                    pod["memory_fraction"] is not None
                    and pod["memory_fraction"] > MAX_MEMORY_FRACTION
                ):
                    report.alerts.append(
                        Alert(
                            "collector_memory",
                            {"pod": pod["pod"], "fraction": pod["memory_fraction"]},
                        )
                    )
                if pod["seen_budget_skips"]:
                    # Over the seen-store budget, or no usable Redis memory
                    # sample: this one alert code covers both cases.
                    report.alerts.append(
                        Alert(
                            "seen_store_over_budget",
                            {"pod": pod["pod"], "skips": pod["seen_budget_skips"]},
                        )
                    )
                if pod["dead_letter_bytes"]:
                    report.alerts.append(
                        Alert(
                            "dead_letter_not_empty",
                            {"pod": pod["pod"], "bytes": pod["dead_letter_bytes"]},
                        )
                    )

    if redis_info is None:
        report.sections["seen_redis_memory"] = {
            "status": "unavailable",
            "error": "no Redis client",
        }
        report.alerts.append(
            Alert("section_unavailable", {"section": "seen_redis_memory"})
        )
    else:
        memory = _section(
            report, "seen_redis_memory", lambda: seen_redis_memory(redis_info())
        )
        if (
            memory
            and memory["fraction"] is not None
            and memory["fraction"] > MAX_REDIS_MEMORY_FRACTION
        ):
            report.alerts.append(
                Alert(
                    "seen_redis_memory",
                    {
                        "fraction": memory["fraction"],
                        "policy": memory["maxmemory_policy"],
                    },
                )
            )

    # Dedup billing outside the canary projects' organisations is a fault
    # only while every collector runs in canary mode.
    scraped = report.sections.get("collectors") or {}
    modes = {
        p.get("mode") for p in scraped.get("pods") or () if p.get("status") == "ok"
    }
    canary_only = modes == {"canary"}
    if include_billing:
        since = datetime.fromtimestamp(since_us / 1_000_000, tz=UTC)
        bill = _section(report, "billing", lambda: billing(projects, since=since))
        if bill and bill.get("status") == "ok":
            if bill["events_storing_more_than_raw"]:
                report.alerts.append(
                    Alert(
                        "stored_exceeds_raw",
                        {"events": bill["events_storing_more_than_raw"]},
                    )
                )
            if bill["dedup_billing_outside_canary"] and canary_only:
                report.alerts.append(
                    Alert(
                        "dedup_billing_outside_canary",
                        {"organisations": len(bill["dedup_billing_outside_canary"])},
                    )
                )
            if not bill["outside_scan"]["window_covered"]:
                report.alerts.append(
                    Alert(
                        "billing_scan_partial",
                        {"oldest_scanned": bill["outside_scan"]["oldest_scanned"]},
                    )
                )
            if bill["tracing_events_with_dedup_properties"]:
                report.alerts.append(
                    Alert(
                        "events_billing_changed",
                        {"events": bill["tracing_events_with_dedup_properties"]},
                    )
                )
    return report, state


# --------------------------------------------------------------------------- #
# Scheduled and operator runs
# --------------------------------------------------------------------------- #

COLLECTOR_STATE_KEY = "traj:canary:collectors"
COLLECTOR_STATE_TTL = timedelta(hours=3)


def configured_cluster() -> str:
    from django.conf import settings

    return str(
        getattr(settings, "FI_TRAJECTORY_CH_CLUSTER", "")
        or getattr(settings, "FI_TRAJECTORY_READ_PROBE_CLUSTER", "")
        or ""
    ).strip()


def _load_state(client) -> dict[str, Any] | None:
    from redis.exceptions import RedisError

    try:
        raw = client.get(COLLECTOR_STATE_KEY)
        state: dict[str, Any] | None = json.loads(raw) if raw else None
    except (RedisError, OSError, ValueError, TypeError):
        # No previous scrape: rates fall back to the process lifetime.
        return None
    return state if isinstance(state, dict) else None


def _store_state(client, state: dict[str, Any]) -> None:
    from redis.exceptions import RedisError

    try:
        client.set(
            COLLECTOR_STATE_KEY,
            json.dumps(state, sort_keys=True),
            ex=int(COLLECTOR_STATE_TTL.total_seconds()),
        )
    except (RedisError, OSError):
        logger.warning("trajectory_canary_state_not_saved")


def run(
    *,
    projects: Sequence[str],
    window: timedelta = DEFAULT_WINDOW,
    sample: int = DEFAULT_SAMPLE,
    cluster: str | None = None,
    healthz: str | None = None,
    keep_state: bool = True,
    alerts: bool = True,
) -> CanaryReport:
    """One report on the v2 ClickHouse and the collectors' /healthz, with
    the previous scrape from Redis, and the alerts routed."""
    from django.conf import settings

    from tracer.services.trajectory_seen_contract import (
        open_seen_redis,
        open_separate_seen_redis,
    )

    targets = parse_targets(
        healthz
        if healthz is not None
        else getattr(settings, "FI_TRAJECTORY_COLLECTOR_HEALTHZ", "")
    )
    redis_client = open_seen_redis()
    # The memory section watches the Redis the seen store fills: its own when
    # it has one. The scrape state stays on the collectors' Redis.
    store_client = None
    store_error: Exception | None = None
    try:
        try:
            store_client = open_separate_seen_redis()
        except ValueError as exc:
            # An unusable FI_TRAJECTORY_SEEN_REDIS_URL marks the memory
            # section unavailable; the rest of the report still runs.
            store_error = exc
        memory_client = redis_client if store_client is None else store_client

        def memory_info():
            if store_error is not None:
                raise store_error
            return memory_client.info("memory")

        execute, close = open_readonly_executor()
        try:
            report, state = build_report(
                execute=execute,
                projects=projects,
                window=window,
                sample=sample,
                cluster=configured_cluster() if cluster is None else cluster,
                healthz_targets=targets,
                previous_collectors=_load_state(redis_client) if keep_state else None,
                redis_info=memory_info,
                min_pods=int(
                    getattr(settings, "FI_TRAJECTORY_COLLECTOR_MIN_PODS", 0) or 0
                ),
                kill_switch=bool(
                    getattr(settings, "FI_TRAJECTORY_HYDRATION_KILL", False)
                ),
            )
        finally:
            close()
        if keep_state and state:
            _store_state(redis_client, state)
    finally:
        redis_client.close()
        if store_client is not None:
            store_client.close()
    if alerts:
        route_alerts(
            report,
            webhook=str(
                getattr(settings, "FI_TRAJECTORY_CANARY_ALERT_WEBHOOK", "") or ""
            ),
        )
    return report


def run_scheduled() -> dict[str, Any]:
    """The hourly schedule's body. With FI_TRAJECTORY_CANARY_PROJECTS empty
    (the default) it returns at once: no ClickHouse, Redis, HTTP or Postgres
    call."""
    from django.conf import settings

    raw = str(getattr(settings, "FI_TRAJECTORY_CANARY_PROJECTS", "") or "").strip()
    if not raw:
        return {"status": "disabled"}
    report = run(projects=parse_projects(raw))
    return {
        "status": "clean" if report.clean else "alerts",
        "alerts": [a.code for a in report.alerts],
        "projects": len(report.projects),
    }


# --------------------------------------------------------------------------- #
# Alert routing
# --------------------------------------------------------------------------- #


def alert_text(report: CanaryReport) -> str:
    lines = [
        f"Trajectory store canary: {len(report.alerts)} alert(s) over the last {report.window_s // 60} min."
    ]
    for alert in report.alerts:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(alert.detail.items()))
        lines.append(f"- {alert.code}" + (f" ({detail})" if detail else ""))
    for response in report.responses():
        codes = sorted(
            {a.code for a in report.alerts if alert_response(a.code) == response}
        )
        lines.append(f"Response ({', '.join(codes)}): {response}")
    return "\n".join(lines)


def route_alerts(report: CanaryReport, *, webhook: str = "") -> bool:
    """Log every alert at ERROR and post one message to Slack: the dedicated
    webhook when set, else the internal alerts channel (ERROR_LOGS_WEBHOOK).
    Returns whether anything was routed."""
    if report.clean:
        return False
    logger.error(
        "trajectory_canary_alert",
        alerts=[a.code for a in report.alerts],
        projects=len(report.projects),
    )
    text = alert_text(report)
    if webhook:
        try:
            from slack_sdk.webhook import WebhookClient

            WebhookClient(webhook, timeout=10).send(text=text)
        except Exception:
            # Boundary into Slack: the alerts are already logged above.
            logger.exception("trajectory_canary_alert_post_failed")
    else:
        from analytics.utils import mixpanel_slack_notfy

        mixpanel_slack_notfy(text)
    return True


__all__ = [
    "ALERT_RESPONSE",
    "NO_EVIDENCE_RESPONSE",
    "Alert",
    "CanaryReport",
    "alert_response",
    "alert_text",
    "build_report",
    "collector_pod",
    "parse_projects",
    "parse_targets",
    "route_alerts",
    "run",
    "run_scheduled",
]
