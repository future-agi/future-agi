"""TH-8459 status-seed bench driver, PR #5342 (VM only, never committed to the app).

Copied into <worktree>/futureagi/tracer/tests/ by run_walk.sh for one walk and
removed afterwards. One walk = one state (base|head), one cell, one rep, in a
fresh pytest process against that cell's ClickHouse database
(CH25_DATABASE = CH_DATABASE = sb_s|sb_g|sb_c|sb_d|sb_m).

Cells: S_eq, S_in, S_lat (sb_s), G_eq (sb_g), C_eq (sb_c), D_eq (sb_d),
M_eq (sb_m). It drives POST /tracer/observation-span/list_spans_observe/ as
the carrybench did: project_id, page_size 25, cursor_mode true, page_number 0,
filters = [status (SYSTEM_METRIC text) equals ERROR | in [ERROR], optionally
latency (SYSTEM_METRIC number) greater_than 500, created_at between the
fixture window]; a continuation sends the same body with cursor instead of
page_number. The filter string is built once and sent byte-identical on every
hop. The walk follows metadata.next_cursor until has_more is false, or until
500 published rows (ROW_CAP; only the dense fixture reaches it), loop guard 200
responses. Page 1 = responses until 25 published rows or has_more false (cap 40).

Statement kinds. A wrapper on AnalyticsQueryService.execute_ch_query (it
issues nothing) records every app call in order and whether it ran inside
read_bounded_filter_page (a second wrapper, on the selector the view imports
at call time, marks that span and records the selector's attempts). The
selector appends exactly one FilterReadAttempt per execute_ch_query call, in
call order, so the i-th in-selector call has the i-th attempt's kind; calls
outside the selector are the view's page reads (bucket hydration). The
response's query_log rows (fixture db, request window, type != QueryStart)
are paired with the calls in start order; the counts must match and EXPLAIN
rows must pair with seed_density_probe attempts and nothing else (INVALID
otherwise). Buckets: seed, seed_density_probe, population_time_discovery,
classifier (classify), hydration (hydrate + view), other.

Per response it records status, published ids/starts/statuses, has_more,
metadata query_count/elapsed/error/status, wall ms, the verified cursor
payload, the selector call (kwargs, builder class, status-lane flag, attempts)
and every attributed statement (kind, duration_us, query_duration_ms,
read_rows, read_bytes, result_rows, memory, exception code, max_threads, sha256
of the normalized text, seed-predicate markers; text 2000 chars on r1, 160
otherwise). Per walk: page1 / total aggregates with per-kind splits, published
ids, seed read_rows list, the statement sha and kind sequences, and on head r1
of a status-only cell EXPLAIN PLAN of the first seed statement.

Gates (INVALID; the JSON is always written first): see rule.txt. Exactness is
recorded separately: a head exactness failure is a FAIL-EQUALITY finding for
summarize.py, not a harness failure.

SQL dry run (BENCH_DRYRUN=1, rep "dry", before the seed, on the EMPTY
database): fixtures.json does not exist yet, so the window is computed from
now (the fixture's width) and the flip-version read uses a placeholder id. The
whole walk runs (target proof, query condition cache read, parts snapshot,
warm-up, cache drops, the real cursor walk on the empty schema with
FLUSH LOGS + query_log attribution per response, flip versions) and, on head
status-only cells, EXPLAIN PLAN of the head seed (the first captured seed, or
one built from the captured builder). It must complete with zero rows and no
ClickHouse error.

Env: BENCH_RUN, BENCH_STATE, BENCH_CELL, BENCH_DB, BENCH_REP, BENCH_WT,
BENCH_OUT, BENCH_FIXTURES, BENCH_STATES, BENCH_DRYRUN. Harness statements go to
127.0.0.1:18123 (HTTP) with database=default and are never attributed to a
request. Exceptions, all outside every measured request window: the target
proof's getMacro('replica') through the app's native client, and the EXPLAIN
PLAN statement (cell db, its own window).
SQL rule: no alias equals a column name; the query_log read has no aggregate
and no alias that shadows a column.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
import requests
from django.conf import settings as dj_settings
from django.core import signing

import tracer.selectors.trace_filter_reads as tfr
import tracer.services.clickhouse.query_builders.latest_filter_predicates as lfp
import tracer.views.observation_span as view_mod
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse import list_cursor
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.query_service import (
    V2AnalyticsQueryService,
    get_v2_query_client,
)

pytestmark = [pytest.mark.django_db(transaction=True)]

CH = "http://127.0.0.1:18123/"
PATH = "/tracer/observation-span/list_spans_observe/"
PAGE_SIZE = 25
PAGE1_CAP = 40
ROW_CAP = 500
RESPONSE_GUARD = 200
LATENCY_GT_MS = 500
MARKER = "post_collapse_seed_admissible"
SEED_STATUS_PREDICATE = "lowerUTF8(toString(status))"
SIDECAR_TCP_PORT = 19000
SIDECAR_HTTP_PORT = 18123
SIDECAR_REPLICA = "test-01"
P = "00000000-0000-4000-8000-000000005342"

CELLS = {
    "S_eq": ("S", "eq"),
    "S_in": ("S", "in"),
    "S_lat": ("S", "lat"),
    "G_eq": ("G", "eq"),
    "C_eq": ("C", "eq"),
    "D_eq": ("D", "eq"),
    "M_eq": ("M", "eq"),
}
WINDOW_DAYS = {"S": 7, "G": 31, "C": 7, "D": 7, "M": 7}
KIND_BUCKETS = {
    "seed": "seed",
    "seed_density_probe": "seed_density_probe",
    "population_time_discovery": "population_time_discovery",
    "classify": "classifier",
    "hydrate": "hydration",
    "view": "hydration",
}
BUCKETS = ("seed", "seed_density_probe", "population_time_discovery", "classifier", "hydration", "other")

# The driver's own ClickHouse statements, defined once; the walk and the dry run send exactly these texts.
JSON_ROWS = " FORMAT JSONEachRow"
FLUSH_LOGS_SQL = "SYSTEM FLUSH LOGS"
REPLICA_MACRO_SQL = "SELECT getMacro('replica')"
QUERY_CONDITION_CACHE_SQL = "SELECT value FROM system.settings WHERE name = 'use_query_condition_cache'"
CACHE_DROP_SQL = (
    "SYSTEM DROP MARK CACHE",
    "SYSTEM DROP UNCOMPRESSED CACHE",
    "SYSTEM DROP QUERY CACHE",
    "SYSTEM DROP INDEX MARK CACHE",
    "SYSTEM DROP INDEX UNCOMPRESSED CACHE",
)
PAGE_CACHE_DROP_CMD = ["sudo", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"]
EXPLAIN_PREFIX = "EXPLAIN PLAN "
# Result/read caps of the captured seed call that could reject or truncate an EXPLAIN's plan text.
EXPLAIN_DROP_SETTINGS = (
    "max_result_rows",
    "result_overflow_mode",
    "max_rows_to_read",
    "max_bytes_to_read",
    "read_overflow_mode",
    "max_execution_time",
    "timeout_overflow_mode",
)
# CACHE_DROP_SQL has no query-condition-cache drop, so that cache must be off.
QCC_OFF_VALUES = (None, "0")

RUN = os.environ["BENCH_RUN"]
STATE = os.environ["BENCH_STATE"]
CELL = os.environ["BENCH_CELL"]
DB = os.environ["BENCH_DB"]
REP = os.environ["BENCH_REP"]
WT = os.environ["BENCH_WT"]
OUT = os.environ["BENCH_OUT"]
DRYRUN = os.environ.get("BENCH_DRYRUN", "") == "1"
# Does not match summarize.py's walk-*.json / dry-*.json globs; removed once OUT is written.
PARTIAL = (OUT[:-5] if OUT.endswith(".json") else OUT) + ".partial.jsonl"
FX, VARIANT = CELLS[CELL]
STATUS_ONLY = VARIANT in ("eq", "in")


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


if DRYRUN:
    # Before the seed fixtures.json does not exist: the fixture's window width ending now, no expected ids,
    # and one placeholder id so the flip-version read runs.
    ANCHOR = datetime.now(UTC).replace(microsecond=0)
    WINDOW = [_iso(ANCHOR - timedelta(days=WINDOW_DAYS[FX])), _iso(ANCHOR)]
    EXPECTED: list[str] = []
    FLIP_IDS = ["0000000000000000"]
else:
    with open(os.environ["BENCH_FIXTURES"]) as _fh:
        _FIXTURES = json.load(_fh)
    if _FIXTURES.get("project_id") != P or _FIXTURES.get("dry_run"):
        raise RuntimeError(f"fixtures.json is not this bench's seeded fixture set: {_FIXTURES.get('project_id')}")
    _FIX = _FIXTURES["fixtures"][FX]
    if _FIX["db"] != DB:
        raise RuntimeError(f"fixture {FX} lives in {_FIX['db']}, walk runs on {DB}")
    ANCHOR = _parse(_FIXTURES["anchor"])
    WINDOW = _FIX["window"]
    EXPECTED = list(_FIX["expected_order_latency"] if VARIANT == "lat" else _FIX["expected_order"])
    FLIP_IDS = list(_FIX["flip_in_ids"]) + list(_FIX["flip_out_ids"])


def _status_item(variant: str) -> dict:
    if variant == "in":
        op, value = "in", ["ERROR"]
    else:
        op, value = "equals", "ERROR"
    return {
        "column_id": "status",
        "filter_config": {"col_type": "SYSTEM_METRIC", "filter_type": "text", "filter_op": op, "filter_value": value},
    }


def _filters(window: list[str], variant: str) -> str:
    items = [_status_item(variant)]
    if variant == "lat":
        # The PR's own control shape (test_span_status_post_collapse_seed.LATENCY): an indexed native anchor.
        items.append(
            {
                "column_id": "latency",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "number",
                    "filter_op": "greater_than",
                    "filter_value": LATENCY_GT_MS,
                },
            }
        )
    items.append(
        {
            "column_id": "created_at",
            "filter_config": {"filter_type": "datetime", "filter_op": "between", "filter_value": [window[0], window[1]]},
        }
    )
    return json.dumps(items)


FILTERS = _filters(WINDOW, VARIANT)


def _body(filters: str, cursor: str | None = None) -> dict:
    # validate_cursor_exclusivity rejects cursor + page_number, so a continuation omits page_number.
    body = {"project_id": P, "page_size": PAGE_SIZE, "cursor_mode": True, "filters": filters}
    if cursor:
        body["cursor"] = cursor
    else:
        body["page_number"] = 0
    return body


# ---------------------------------------------------------------- capture (issues no statement)

ORIGINAL_EXECUTE = AnalyticsQueryService.execute_ch_query
CAP: dict = {"on": False, "selector_depth": 0, "calls": []}


def _capturing_execute(self, query, params=None, *args, **kwargs):
    rec = None
    if CAP["on"]:
        rec = {
            "query": query,
            "params": dict(params or {}),
            "args": tuple(args),
            "kwargs": dict(kwargs),
            "in_selector": CAP["selector_depth"] > 0,
        }
        CAP["calls"].append(rec)
    started = time.perf_counter()
    try:
        return ORIGINAL_EXECUTE(self, query, params, *args, **kwargs)
    finally:
        if rec is not None:
            rec["client_ms"] = round((time.perf_counter() - started) * 1000, 3)


# ---------------------------------------------------------------- harness SQL helpers (HTTP, database=default)


def _ch(sql: str) -> str:
    r = requests.post(CH, params={"database": "default"}, data=sql.encode(), timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"ClickHouse HTTP {r.status_code}: {r.text[:1500]} (sql: {sql[:300]})")
    return r.text


def _rows(sql: str) -> list[dict]:
    return [json.loads(x) for x in _ch(sql + JSON_ROWS).splitlines() if x.strip()]


def _drop_caches(errors: list[str]) -> None:
    for stmt in CACHE_DROP_SQL:
        try:
            _ch(stmt)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{stmt}: {exc}"[:400])
    page = subprocess.run(PAGE_CACHE_DROP_CMD, check=False, capture_output=True, text=True)
    if page.returncode != 0:
        errors.append(f"page cache drop rc={page.returncode}: {page.stderr[:300]}")


def _query_condition_cache():
    qcc = _rows(QUERY_CONDITION_CACHE_SQL)
    return qcc[0]["value"] if qcc else None


def _qcc_call_problems(calls: list[dict]) -> list[str]:
    for call in calls:
        call_settings = call["kwargs"].get("settings")
        per_query = call_settings.get("use_query_condition_cache") if isinstance(call_settings, dict) else None
        if per_query not in (None, 0, "0", False):
            return [f"query condition cache: app call sets use_query_condition_cache={per_query!r}"]
    return []


def _parts_sql() -> str:
    return (
        "SELECT count() AS part_count, sum(rows) AS part_rows, uniqExact(partition) AS partition_count "
        f"FROM system.parts WHERE database = '{DB}' AND table = 'spans' AND active"
    )


def _parts() -> dict:
    r = _rows(_parts_sql())[0]
    return {k: int(v) for k, v in r.items()}


def _flips_sql(ids: list[str]) -> str:
    id_list = ", ".join(f"'{i}'" for i in ids)
    return f"SELECT id, count() AS n FROM {DB}.spans WHERE id IN ({id_list}) GROUP BY id"


def _flip_versions() -> dict:
    if not FLIP_IDS:
        return {}
    found = {r["id"]: int(r["n"]) for r in _rows(_flips_sql(FLIP_IDS))}
    return {i: found.get(i, 0) for i in FLIP_IDS}


def _query_log_sql(t0_us: int, t1_us: int) -> str:
    return (
        "SELECT type, query_kind, interface, query_duration_ms, "
        "toUnixTimestamp64Micro(event_time_microseconds) - "
        "toUnixTimestamp64Micro(query_start_time_microseconds) AS duration_us, "
        "read_rows, read_bytes, result_rows, memory_usage, normalized_query_hash, exception_code, "
        "Settings['max_threads'] AS max_threads_setting, "
        "toUnixTimestamp64Micro(query_start_time_microseconds) AS start_us, "
        "query "
        "FROM system.query_log "
        "WHERE event_date >= today() - 1 "
        f"AND query_start_time_microseconds >= fromUnixTimestamp64Micro({t0_us}) "
        f"AND query_start_time_microseconds <= fromUnixTimestamp64Micro({t1_us}) "
        f"AND current_database = '{DB}' AND type != 'QueryStart' "
        "ORDER BY query_start_time_microseconds"
    )


INT_KEYS = (
    "interface", "query_duration_ms", "duration_us", "read_rows", "read_bytes", "result_rows",
    "memory_usage", "exception_code", "start_us",
)
SUM_KEYS = ("duration_us", "query_duration_ms", "read_rows", "read_bytes")


def _queries(t0_us: int, t1_us: int, *, text_chars: int) -> list[dict]:
    _ch(FLUSH_LOGS_SQL)
    out = _rows(_query_log_sql(t0_us, t1_us))
    for q in out:
        for key in INT_KEYS:
            q[key] = int(q[key])
        text = " ".join(str(q.pop("query")).split())
        q["sha"] = hashlib.sha256(text.encode()).hexdigest()
        q["is_explain"] = text.upper().startswith("EXPLAIN")
        q["has_status_seed_predicate"] = SEED_STATUS_PREDICATE in text
        q["has_one_eq_one"] = "1 = 1" in text
        q["query_len"] = len(text)
        q["query"] = text[:text_chars]
    return out


def _now_us() -> int:
    return int(time.time() * 1_000_000)


def _dt(value):
    return value.isoformat() if isinstance(value, datetime) else value


def _attempt(a) -> dict:
    return {
        k: _dt(getattr(a, k, None))
        for k in (
            "kind", "slice_start", "slice_end", "elapsed_ms", "rows_returned",
            "query_count", "error_code", "read_rows", "probe_rows",
        )
    }


def _cursor_payload(token: str | None) -> dict | None:
    if not token:
        return None
    try:
        payload = signing.loads(token, key=dj_settings.SECRET_KEY, salt=list_cursor.CURSOR_SALT)
    except Exception as exc:  # noqa: BLE001
        return {"decode_error": str(exc)[:200]}
    keep = ("window_start", "window_end", "order", "seen_rows", "scan_slice_start",
            "scan_slice_end", "scan_before_start_time", "scan_before_id")
    return {k: payload.get(k) for k in keep} if isinstance(payload, dict) else None


def _attribute(calls: list[dict], selector_recs: list[dict], statements: list[dict]) -> tuple[list[str], list[str]]:
    """Give each app call, and its attributed statement, the kind it came from (see module docstring).

    Returns (problems, raw kind per call)."""

    problems: list[str] = []
    attempts = [a for s in selector_recs for a in s["attempts"]]
    in_selector = [c for c in calls if c["in_selector"]]
    if len(in_selector) != len(attempts):
        problems.append(f"attribution: {len(in_selector)} in-selector calls != {len(attempts)} selector attempts")
    raw: list[str] = []
    it = iter(attempts)
    for c in calls:
        if c["in_selector"]:
            a = next(it, None)
            raw.append(a["kind"] if a else "?")
        else:
            raw.append("view")
    if len(statements) != len(calls):
        problems.append(f"attribution: {len(statements)} query_log rows != {len(calls)} captured app calls")
    for i, q in enumerate(statements):
        kind = raw[i] if i < len(raw) else "?"
        q["raw_kind"] = kind
        q["kind"] = KIND_BUCKETS.get(kind, "other")
        # The span seed density probe is an EXPLAIN ESTIMATE (v2 span_list.py) and the only EXPLAIN the span-list
        # request path issues, so a probe paired with a non-EXPLAIN row, or an EXPLAIN row paired with any other
        # kind, means the pairing slipped (rule.txt: both directions are INVALID).
        if kind == "seed_density_probe" and not q["is_explain"]:
            problems.append(f"attribution: statement {i} is not an EXPLAIN but paired with a seed_density_probe")
        if q["is_explain"] and kind != "seed_density_probe":
            problems.append(f"attribution: EXPLAIN statement {i} paired with {kind}")
    return problems, raw


def _agg(responses: list[dict]) -> dict:
    stmts = [q for r in responses for q in r["statements"]]
    by_kind = {}
    for b in BUCKETS:
        picked = [q for q in stmts if q.get("kind") == b]
        entry = {"n": len(picked)}
        for key in SUM_KEYS:
            entry[key] = sum(q[key] for q in picked)
        entry["server_ms"] = round(entry["duration_us"] / 1000, 3)
        by_kind[b] = entry
    return {
        "responses": len(responses),
        "rows": sum(r["rows"] for r in responses),
        "statements": len(stmts),
        "server_ms": round(sum(q["duration_us"] for q in stmts) / 1000, 3),
        "query_duration_ms": sum(q["query_duration_ms"] for q in stmts),
        "read_rows": sum(q["read_rows"] for q in stmts),
        "read_bytes": sum(q["read_bytes"] for q in stmts),
        "meta_query_count": sum(r["meta"].get("query_count") or 0 for r in responses),
        "wall_ms": round(sum(r["wall_ms"] for r in responses), 1),
        "by_kind": by_kind,
        "raw_kinds": dict(Counter(q.get("raw_kind") for q in stmts)),
        "exception_codes": dict(Counter(str(q["exception_code"]) for q in stmts)),
        "error_codes": dict(Counter(str(r["meta"].get("query_error_code")) for r in responses)),
    }


def _partial(record: dict, *, first: bool = False) -> None:
    # Append-only so a walk killed by `timeout` keeps its header and every finished response.
    with open(PARTIAL, "w" if first else "a") as fh:
        fh.write(json.dumps(record, default=str) + "\n")
        fh.flush()


def _write_final(out: dict, invalid: list[str]) -> None:
    out["invalid"] = invalid
    out["valid"] = not invalid
    out["finished"] = datetime.now(UTC).isoformat()
    with open(OUT, "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    try:
        os.remove(PARTIAL)
    except FileNotFoundError:
        pass


def _states() -> dict:
    out = {}
    try:
        with open(os.environ["BENCH_STATES"]) as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2:
                    out[parts[0]] = parts[1]
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- target proof


def _prove_target(out: dict, invalid: list[str]) -> None:
    problems: list[str] = []
    _check_target(out, problems)
    out["target_proven"] = not problems
    invalid.extend(problems)


def _check_target(out: dict, invalid: list[str]) -> None:
    try:
        cfg = get_v2_config()
    except Exception as exc:  # noqa: BLE001
        invalid.append(f"target: get_v2_config failed: {exc}"[:300])
        return
    out["ch_config"] = {k: v for k, v in cfg.items() if k != "password"}
    host = str(cfg.get("host") or "")
    if host not in ("127.0.0.1", "localhost"):
        invalid.append(f"target: app CH25 host {host!r} is not 127.0.0.1/localhost")
    if int(cfg.get("tcp_port") or 0) != SIDECAR_TCP_PORT:
        invalid.append(f"target: app CH25 tcp_port {cfg.get('tcp_port')} != {SIDECAR_TCP_PORT}")
    if int(cfg.get("http_port") or 0) != SIDECAR_HTTP_PORT:
        invalid.append(f"target: app CH25 http_port {cfg.get('http_port')} != {SIDECAR_HTTP_PORT}")
    if cfg.get("database") != DB:
        invalid.append(f"target: app CH25 database {cfg.get('database')!r} != {DB}")
    if invalid:
        return
    try:
        res = get_v2_query_client().execute(REPLICA_MACRO_SQL)
        out["app_native_replica"] = res[0][0] if res else None
    except Exception as exc:  # noqa: BLE001
        out["app_native_replica"] = None
        invalid.append(f"target: getMacro via app native client failed: {exc}"[:300])
        return
    if out["app_native_replica"] != SIDECAR_REPLICA:
        invalid.append(f"target: app native client replica {out['app_native_replica']!r} != {SIDECAR_REPLICA!r}")
    try:
        out["harness_http_replica"] = _ch(REPLICA_MACRO_SQL).strip()
    except Exception as exc:  # noqa: BLE001
        out["harness_http_replica"] = None
        invalid.append(f"target: getMacro via harness HTTP failed: {exc}"[:300])
        return
    if out["harness_http_replica"] != SIDECAR_REPLICA:
        invalid.append(f"target: harness HTTP replica {out['harness_http_replica']!r} != {SIDECAR_REPLICA!r}")


# ---------------------------------------------------------------- EXPLAIN PLAN of the head seed


def _explain_seed(seed_call: dict | None, builder) -> dict:
    """EXPLAIN PLAN of the first captured seed (else one built from the captured builder), outside any
    request window, through the ORIGINAL execute_ch_query on the v2 service (same pooled native client)."""

    out: dict = {"source": None, "error": None}
    try:
        if seed_call is not None:
            out["source"] = "captured_seed"
            query, params = seed_call["query"], seed_call["params"]
            call_settings = dict(seed_call["kwargs"].get("settings") or {})
        elif builder is not None:
            out["source"] = "builder_seed"
            end = _parse(WINDOW[1])
            query, params = builder.build_filter_seed_page(
                slice_start=end - timedelta(hours=1), slice_end=end, limit=PAGE_SIZE + 1
            )
            call_settings = {}
        else:
            out["error"] = "no captured seed call and no captured builder"
            return out
        for key in EXPLAIN_DROP_SETTINGS:
            call_settings.pop(key, None)
        sql = EXPLAIN_PREFIX + query.lstrip()
        out["seed_sql_head"] = " ".join(query.split())[:3000]
        t0_us = _now_us()
        res = ORIGINAL_EXECUTE(
            V2AnalyticsQueryService(), sql, params, timeout_ms=None, settings=call_settings or None
        )
        t1_us = _now_us()
        out["plan"] = [" | ".join(str(v) for v in r.values()) for r in (res.data or [])[:400]]
        stmts = _queries(t0_us, t1_us, text_chars=300)
        out["statements"] = stmts
        if not any(q["is_explain"] for q in stmts):
            out["error"] = "no attributed EXPLAIN statement in query_log"
        elif any(q["exception_code"] for q in stmts):
            out["error"] = f"EXPLAIN raised {[q['exception_code'] for q in stmts]}"
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"[:1000]
    return out


# ---------------------------------------------------------------- the walk


def test_status_seed_walk(auth_client, organization, workspace, settings, monkeypatch):
    settings.CH25_EVAL_LOGGER_TABLE = os.getenv("CH25_EVAL_LOGGER_TABLE", "tracer_eval_logger")
    # --reuse-db + a fixed project id: a walk killed before its teardown flush leaves this row behind.
    stale_deleted, _ = Project.with_simulation.filter(id=uuid.UUID(P)).delete()
    Project.objects.create(
        id=uuid.UUID(P),
        name="statusbench TH-8459 PR 5342",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    invalid: list[str] = []

    # State proof, part 1: the imported app code is this state's worktree, and the compiler carries the
    # marker on head only.
    wt_root = os.path.realpath(WT) + os.sep
    files = {name: os.path.realpath(mod.__file__) for name, mod in (("view", view_mod), ("selector", tfr), ("compiler", lfp))}
    for name, path in files.items():
        if not path.startswith(wt_root):
            invalid.append(f"state: {name} imported from {path}, not {WT}")
    with open(lfp.__file__) as fh:
        marker_count = fh.read().count(MARKER)
    if (STATE == "head" and marker_count < 1) or (STATE == "base" and marker_count != 0):
        invalid.append(f"state: compiler carries the marker {marker_count} times in {STATE}")
    ref = subprocess.run(["git", "-C", WT, "rev-parse", "HEAD"], capture_output=True, text=True, check=False).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        invalid.append(f"ref: recorded git ref {ref!r} is not 40 lowercase hex")
    expected_ref = _states().get(STATE)
    if ref != expected_ref:
        invalid.append(f"ref: {ref} != states.txt {STATE} {expected_ref}")

    # Wrap the selector the view imports at call time (it records; it issues nothing) and the app's
    # ClickHouse entry point.
    selector_recs: list[dict] = []
    original_selector = tfr.read_bounded_filter_page
    last_builder: dict = {}

    def wrapped(*args, **kwargs):
        CAP["selector_depth"] += 1
        first_call = len(CAP["calls"])
        try:
            page = original_selector(*args, **kwargs)
        finally:
            CAP["selector_depth"] -= 1
        builder = kwargs.get("builder")
        last_builder["builder"] = builder
        lane_fn = getattr(builder, "_post_collapse_status_seed_lane", None)
        lane = None
        if callable(lane_fn):
            try:
                lane = bool(lane_fn())
            except Exception as exc:  # noqa: BLE001
                lane = f"error: {type(exc).__name__}: {exc}"[:200]
        selector_recs.append(
            {
                "builder_cls": type(builder).__name__,
                "has_status_lane_method": callable(lane_fn),
                "status_lane": lane,
                "call_range": [first_call, len(CAP["calls"])],
                "carry_kwarg": kwargs.get("carry_continuation_slice_width", "<absent>"),
                "deadline_ms": kwargs.get("deadline_ms"),
                "in_slice_start": _dt(kwargs.get("continuation_slice_start")),
                "in_slice_end": _dt(kwargs.get("continuation_slice_end")),
                "in_before_start_time": _dt(kwargs.get("continuation_before_start_time")),
                "complete": page.complete,
                "has_more": page.has_more,
                "status": page.status,
                "error_code": page.error_code,
                "query_count": page.query_count,
                "rows": len(page.rows),
                "out_slice_start": _dt(page.continuation_slice_start),
                "out_slice_end": _dt(page.continuation_slice_end),
                "attempts": [_attempt(a) for a in page.attempts],
            }
        )
        return page

    monkeypatch.setattr(tfr, "read_bounded_filter_page", wrapped)
    monkeypatch.setattr(AnalyticsQueryService, "execute_ch_query", _capturing_execute)

    out = {
        "bench_run": RUN,
        "dry_run": DRYRUN,
        "state": STATE,
        "cell": CELL,
        "fixture": FX,
        "variant": VARIANT,
        "status_only": STATUS_ONLY,
        "rep": REP,
        "db": DB,
        "ref": ref,
        "started": datetime.now(UTC).isoformat(),
        "module_files": files,
        "marker_count": marker_count,
        "effective": {
            "SPAN_LIST_PAGE_WALL_MS": getattr(view_mod, "SPAN_LIST_PAGE_WALL_MS", None),
            "tfr._QUERY_TIMEOUT_MS": getattr(tfr, "_QUERY_TIMEOUT_MS", None),
            "FILTER_SELECTOR_MAX_THREADS": getattr(dj_settings, "FILTER_SELECTOR_MAX_THREADS", None),
            "FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS": getattr(
                dj_settings, "FILTER_SELECTOR_SPAN_SEED_TARGET_READ_ROWS", None
            ),
            "CLICKHOUSE_V2.CH25_DATABASE": dj_settings.CLICKHOUSE_V2.get("CH25_DATABASE"),
            "CLICKHOUSE_V2.CH25_HOST": dj_settings.CLICKHOUSE_V2.get("CH25_HOST"),
            "CLICKHOUSE_V2.CH25_HTTP_PORT": dj_settings.CLICKHOUSE_V2.get("CH25_HTTP_PORT"),
        },
        "window": WINDOW,
        "filters": FILTERS,
        "expected_count": len(EXPECTED),
        "stale_project_rows_deleted": stale_deleted,
        "responses": [],
        "cache_drop_errors": [],
    }
    if out["effective"]["CLICKHOUSE_V2.CH25_DATABASE"] != DB:
        invalid.append(f"app CH25_DATABASE {out['effective']['CLICKHOUSE_V2.CH25_DATABASE']} != {DB}")
    _prove_target(out, invalid)
    if not out["target_proven"]:
        _write_final(out, invalid)
        print("walk", CELL, STATE, REP, "target not proven", invalid, flush=True)
        pytest.fail(f"INVALID {invalid}")
    out["use_query_condition_cache"] = _query_condition_cache()
    if out["use_query_condition_cache"] not in QCC_OFF_VALUES:
        invalid.append(f"query condition cache: server value {out['use_query_condition_cache']!r} is not off")
    out["parts_before"] = _parts()
    _partial({k: v for k, v in out.items() if k != "responses"}, first=True)

    # One unrecorded request on an empty far-past window warms imports and connections without touching the
    # fixture's hours; then flip versions (before the drop so this read warms nothing) and the cache drop.
    warm_filters = _filters([_iso(ANCHOR - timedelta(days=400)), _iso(ANCHOR - timedelta(days=399))], VARIANT)
    CAP["calls"] = []
    CAP["on"] = True
    try:
        warm = auth_client.post(PATH, _body(warm_filters), format="json")
    finally:
        CAP["on"] = False
    out["warmup_status"] = warm.status_code
    out["warmup_selector_calls"] = len(selector_recs)
    out["warmup_app_calls"] = len(CAP["calls"])
    if warm.status_code != 200:
        invalid.append(f"warm-up HTTP {warm.status_code}: {warm.content[:300]!r}")
    invalid.extend(_qcc_call_problems(CAP["calls"]))
    selector_recs.clear()
    out["flip_versions_before"] = _flip_versions()
    _drop_caches(out["cache_drop_errors"])
    if out["cache_drop_errors"]:
        invalid.append(f"cache drop errors: {out['cache_drop_errors']}")

    text_chars = 2000 if REP in ("r1", "dry") else 160
    all_calls: list[dict] = []

    def call(index: int, phase: str, cursor: str | None) -> tuple[dict, str | None]:
        selector_recs.clear()
        CAP["calls"] = []
        CAP["on"] = True
        t0_us = _now_us()
        started = time.perf_counter()
        try:
            response = auth_client.post(PATH, _body(FILTERS, cursor), format="json")
        finally:
            wall_ms = (time.perf_counter() - started) * 1000
            CAP["on"] = False
        t1_us = _now_us()
        calls = list(CAP["calls"])
        try:
            payload = response.json() if response.content else {}
        except ValueError:
            payload = {}
        result = payload.get("result") if isinstance(payload, dict) else None
        result = result if isinstance(result, dict) else {}
        meta = result.get("metadata") if isinstance(result.get("metadata"), dict) else {}
        table = result.get("table") if isinstance(result.get("table"), list) else []
        next_cursor = result.get("next_cursor") or meta.get("next_cursor")
        statements = _queries(t0_us, t1_us, text_chars=text_chars)
        problems, raw_kinds = _attribute(calls, list(selector_recs), statements)
        for c, kind in zip(calls, raw_kinds):
            c["kind"] = kind
        all_calls.extend(calls)
        rec = {
            "index": index,
            "phase": phase,
            "status": response.status_code,
            "wall_ms": round(wall_ms, 1),
            "rows": len(table),
            "row_ids": [str(row.get("span_id")) if row.get("span_id") else None for row in table],
            "row_starts": [str(row.get("start_time")) for row in table],
            "row_status": [row.get("status") for row in table],
            "has_more": bool(meta.get("has_more")),
            "next_cursor_present": bool(next_cursor),
            "next_cursor_payload": _cursor_payload(next_cursor),
            "meta": {
                k: meta.get(k)
                for k in (
                    "has_more", "query_count", "query_elapsed_ms", "query_error_code",
                    "query_status", "query_complete", "total_rows", "query_rows_returned",
                )
            },
            "app_calls": len(calls),
            "app_calls_in_selector": sum(1 for c in calls if c["in_selector"]),
            "statements": statements,
            "selector": list(selector_recs),
            "attribution_problems": problems,
            "qcc_problems": _qcc_call_problems(calls),
        }
        if response.status_code != 200:
            rec["error_body"] = response.content[:1000].decode("utf-8", "replace")
        print(CELL, STATE, REP, phase, index, response.status_code, round(wall_ms), len(table),
              rec["has_more"], meta.get("query_count"), len(statements), dict(Counter(q["kind"] for q in statements)),
              flush=True)
        return rec, next_cursor

    responses = out["responses"]
    cursor = None
    published = 0
    page1_rows = 0
    page1_len = None
    completed = False
    row_capped = False
    while True:
        index = len(responses)
        if index >= RESPONSE_GUARD:
            invalid.append(f"loop guard: has_more still true after {index} responses")
            break
        if page1_len is None and index >= PAGE1_CAP:
            page1_len = index
            out["page1_capped"] = True
        phase = "page1" if page1_len is None else "rest"
        rec, next_cursor = call(index, phase, cursor)
        responses.append(rec)
        _partial({"response": {k: v for k, v in rec.items() if k != "statements"}})
        if rec["status"] != 200:
            invalid.append(f"response {index}: HTTP {rec['status']}")
            break
        invalid.extend(f"response {index}: {p}" for p in rec["attribution_problems"])
        if len(rec["selector"]) != 1:
            invalid.append(f"response {index}: {len(rec['selector'])} selector calls captured")
        for s in rec["selector"]:
            # Base predates the status lane: its builder either lacks the method or, if an older copy exists,
            # must not report the lane (the compiler marker, gated above, is absent in base).
            if STATE == "base" and s["status_lane"] is True:
                invalid.append(f"response {index}: base builder {s['builder_cls']} reports the status lane")
            if STATE == "head" and STATUS_ONLY and s["status_lane"] is not True:
                invalid.append(f"response {index}: head status-only builder status_lane={s['status_lane']!r}")
        invalid.extend(f"response {index}: {p}" for p in rec["qcc_problems"])
        published += rec["rows"]
        if phase == "page1":
            page1_rows += rec["rows"]
        if not rec["has_more"]:
            completed = True
            if page1_len is None:
                page1_len = index + 1
            break
        if not next_cursor:
            invalid.append(f"response {index}: has_more without next_cursor")
            break
        cursor = next_cursor
        if phase == "page1" and page1_rows >= PAGE_SIZE:
            page1_len = index + 1
        if published >= ROW_CAP:
            row_capped = True
            if page1_len is None:
                page1_len = index + 1
            break
    out.setdefault("page1_capped", False)
    out["completed"] = completed
    out["row_capped"] = row_capped
    out["page1_len"] = page1_len

    # Exactness (a finding, not a harness gate on head; summarize.py decides).
    ids = [i for r in responses for i in r["row_ids"]]
    expected_set = set(EXPECTED)
    counts = Counter(ids)
    union = {i for i in ids if i}
    # A row-capped walk (D only: distinct start times, so the published order is fully determined) must publish
    # exactly the first ROW_CAP expected ids, in the expected order (start_time DESC, id DESC).
    prefix_ok = ids[:ROW_CAP] == EXPECTED[:ROW_CAP]
    first_prefix_diff = next(
        (k for k in range(ROW_CAP) if ids[k:k + 1] != EXPECTED[k:k + 1]), None
    ) if row_capped and not prefix_ok else None
    exact = {
        "returned": len(ids),
        "unique": len(union),
        "missing_span_id": sum(1 for i in ids if not i),
        "duplicates": sorted(i for i, n in counts.items() if n > 1 and i),
        "unexpected": sorted(union - expected_set)[:50],
        "missing": sorted(expected_set - union)[:50] if completed else [],
        # Truthy string (summarize.py prints only truthy fields, truncated) when a row-capped prefix differs; kept
        # before missing_in_prefix so the truncation cannot cut it off.
        "prefix_mismatch": (f"first {ROW_CAP} ids differ from the expected order at position {first_prefix_diff}"
                            if first_prefix_diff is not None else ""),
        # Row-capped only: expected ids of the first ROW_CAP that are not in the published first ROW_CAP.
        "missing_in_prefix": sorted(set(EXPECTED[:ROW_CAP]) - set(ids[:ROW_CAP]))[:50] if row_capped else [],
        "non_error_rows": sum(1 for r in responses for s in r["row_status"] if str(s or "").upper() != "ERROR"),
        "order_matches_expected": ids == EXPECTED[: len(ids)],
    }
    exact["ok"] = bool(
        (completed or row_capped)
        and not exact["duplicates"]
        and not exact["missing_span_id"]
        and not exact["unexpected"]
        and not exact["non_error_rows"]
        and ((completed and union == expected_set) or (row_capped and len(ids) >= ROW_CAP and prefix_ok))
    )
    out["exact"] = exact
    out["published_ids"] = ids
    if not (completed or row_capped):
        invalid.append("walk neither completed nor row-capped")
    if DRYRUN and (ids or not completed):
        invalid.append(f"dry run: expected a completed walk with zero rows, got {len(ids)} rows, completed={completed}")

    out["flip_versions_after"] = _flip_versions()
    if not DRYRUN and (
        any(n != 2 for n in out["flip_versions_after"].values())
        or any(n != 2 for n in out["flip_versions_before"].values())
    ):
        invalid.append("flip spans no longer hold 2 physical versions")
    out["parts_after"] = _parts()

    # Any ClickHouse error on an attributed app statement: recorded; it STOPs the dry run.
    raised = [(r["index"], q["raw_kind"], q["exception_code"]) for r in responses for q in r["statements"] if q["exception_code"]]
    out["app_statement_exceptions"] = raised
    if DRYRUN and raised:
        invalid.append(f"dry run: app statements raised {raised}")

    n1 = page1_len or 0
    out["page1"] = _agg(responses[:n1])
    out["rest"] = _agg(responses[n1:])
    out["total"] = _agg(responses)
    stmts = [q for r in responses for q in r["statements"]]
    out["statement_shas"] = [q["sha"] for q in stmts]
    out["statement_kinds"] = [q["raw_kind"] for q in stmts]
    out["seed_read_rows"] = [q["read_rows"] for q in stmts if q["kind"] == "seed"]
    out["seed_text"] = {
        "seeds": sum(1 for q in stmts if q["kind"] == "seed"),
        "with_status_predicate": sum(1 for q in stmts if q["kind"] == "seed" and q["has_status_seed_predicate"]),
        "with_one_eq_one": sum(1 for q in stmts if q["kind"] == "seed" and q["has_one_eq_one"]),
    }
    out["status_lane_per_response"] = [[s["status_lane"] for s in r["selector"]] for r in responses]

    # EXPLAIN PLAN of the head seed statement, once per status-only cell (head r1; and every head dry walk).
    if STATE == "head" and STATUS_ONLY and REP in ("r1", "dry"):
        seed_call = next((c for c in all_calls if c.get("kind") == "seed"), None)
        out["explain_seed"] = _explain_seed(seed_call, last_builder.get("builder"))
        if DRYRUN and out["explain_seed"].get("error"):
            invalid.append(f"dry run: EXPLAIN PLAN of the head seed failed: {out['explain_seed']['error']}")

    _write_final(out, invalid)
    print("walk", CELL, STATE, REP, "page1", out["page1"]["responses"], out["page1"]["statements"],
          out["page1"]["server_ms"], "total", out["total"]["responses"], out["total"]["statements"],
          out["total"]["server_ms"], "pop_disc", out["total"]["by_kind"]["population_time_discovery"]["n"],
          "exact", exact["ok"], "invalid", invalid, flush=True)
    assert not invalid, invalid
