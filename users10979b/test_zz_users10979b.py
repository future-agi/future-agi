"""TH-10979 users remap bench driver, PR #5363 base vs head (VM only, never committed to the app).

Copied into <worktree>/futureagi/tracer/tests/ by run_walk.sh for one walk and removed afterwards. One walk =
one arm (base | head = the worktree /srv/c/wt-base | /srv/c/wt-head), one mode (b1 | ie), one cluster
(u_empty | u_us | u_us_mp), one fixture (S = F-small | L = F-large), one rep, in a fresh pytest process against
that cluster's ClickHouse database (CH25_DATABASE = CH_DATABASE = the cluster name). mode ie runs on u_us S only.

Mode b1 - request B1 is the Users grid's default first page inside a project, as UsersGrid.jsx
(buildBaseParams + listCursorPagination.requestParams) and axios.readQuery (null values dropped) send it:
  POST /tracer/users/ {project_id, sort_params: "[]", page_size: 25,
  filters: '[{"column_id":"created_at","filter_config":{"filter_type":"datetime",
  "filter_op":"between","filter_value":[start,end]}}]',
  requested_columns: the 8 in-project default visible columns (common.js
  DEFAULT_VISIBLE_COLUMNS without project_name), attribute_keys: "[]",
  cursor_mode: true, current_page_index: 0}
with the 7D window computed once by the seeder (fixtures.json) and sent byte-identical on every request.

Per b1 walk: target proof, one unrecorded warm-up request on an empty far-past window, the five SYSTEM DROP ...
CACHE statements plus the OS page cache, then one COLD request and immediately one WARM request with the same
body. Per request it records HTTP status, wall ms, rows, row ids, has_more, the response sha256 (rows + metrics +
has_more + cursor), the app's ClickHouse calls (captured by a wrapper on AnalyticsQueryService.execute_ch_query
that issues no statement) and every system.query_log row whose start falls in the request window on the cluster
db, with query_duration_ms, the microsecond duration, read_rows, read_bytes, memory_usage, ProfileEvents
SelectedParts / SelectedMarks / SelectedRows / OSCPUVirtualTimeMicroseconds / RealTimeMicroseconds,
Settings['max_threads'] and a statement class:
  explain  text starts with EXPLAIN (harness only, never inside a request)
  C2       starts with "SELECT toString(any_id) AS any_id" (build_dimension_survivor_query)
  C3       contains "touched_session_groups" (build_requested_page_metric_queries, num_sessions)
  C1       contains "FROM candidate_users" (build_candidate_page_query, cursor mode)
  other    anything else
App statements are the attributed rows with interface = 1 (native TCP, the app's pooled clickhouse_driver client);
other rows are recorded, not counted.

After the warm request, still in every b1 walk (outside every request window, each with its own query_log rows,
through the ORIGINAL execute_ch_query with the captured params, settings and timeout kwargs):
  * EXPLAIN PLAN of the captured C1, EXPLAIN_REPS (3) times: "EXPLAIN C1 time per ref";
  * the spans probe: the captured C1 replayed once with log_processors_profiles = 1 added to its settings, and the
    per-plan-step rows of system.processors_profile_log for that statement (report only: "C1 spans read_rows";
    the figure is processor OUTPUT rows of the ReadFromMergeTree steps whose description names spans, i.e. after
    PREWHERE, labelled as such; the C1 statement's own read_rows is in the replay row; if the log table or its
    columns are missing the probe is recorded as unavailable, never an error).
Rep r1 additionally: EXPLAIN PLAN of the captured C3 (3 times), one plain replay of C1, and EXPLAIN indexes = 1 of C1.

Mode ie - the unpaginated instant-eval statement path on u_us S: tracer.services.instant_eval_users._UsersView
(the view's filters pinned to the fixture window) builds the candidate statement with
candidates.build_candidate_page_query() (view.statement(), cursor_mode False), wrapped as count_users wraps it
("SELECT count() AS total FROM (<inner>)") and sent through instant_eval_users._read(sql, params, None) with no
deadline. It issues no Users HTTP request. One unrecorded warm-up on the far-past window, cache drop, then COLD
and WARM; per request: wall ms, total, the response sha256 (rows of the count), the app statements, the spans probe.

Gates (INVALID, the JSON is always written first): target proof; warm-up not 200; any cache-drop error; any
non-200 measured response; rows != expected (S 10, L 25) for b1; a measured b1 request without exactly one C1, one
C2 and one C3 app statement, an ie request without exactly one app statement, an app statement that raised, or
fewer app statements than captured app calls; the fixture's organization id != the driver's; the app modules not
imported from this walk's worktree; the worktree HEAD != the base/head line of results/states.txt; the head arm's
import of id_remap_sql lacking seeded_survivor_map_subquery or the base arm's having it; a C1 statement text that
contains the CTE name eu_remap_seed on the base arm or lacks it on the head arm (b1 only; recorded for ie); the
remap part counts (u_us_mp >= 20 per table, u_empty/u_us exactly 1) before or after the walk, or changed during it;
an EXPLAIN/replay/probe that failed or found no captured C1/C3; the server's use_query_condition_cache not
None/'0', or an app call that sets it (no cache-drop statement clears the query condition cache, so it must be
off); a cold and a warm response of the same walk whose hashes differ (checked by summarize.py).

Response sha256: sha256 of the canonical JSON (sorted keys, no spaces, floats rounded to 9 decimals) of
{rows: result.table, metrics: every other key of result except next_cursor and next_cursor_fingerprint,
has_more, cursor: next_cursor, cursor_fingerprint}. response_sha256_notoken replaces the two cursor values by
the cursor's presence (summarize.py falls back to it only if the token itself is not reproducible).
row_ids_match_expected compares the sorted page ids with fixtures.json expected_first_page_ids (b1); it is
recorded, not a walk gate (summarize.py turns a false into FAIL-EQUALITY).

Env: BENCH_RUN, BENCH_ARM, BENCH_MODE, BENCH_CLUSTER, BENCH_FIXTURE, BENCH_DB, BENCH_REP, BENCH_WT, BENCH_OUT,
BENCH_FIXTURES, BENCH_STATES, BENCH_DRYRUN. The harness's own statements go to 127.0.0.1:18123 (HTTP) with
database=default, so they are never attributed to a request. Exceptions, all outside every measured request
window: the target proof's getMacro('replica') through the app's native client, and the EXPLAIN / replay / probe
statements (cluster db, attributed to their own windows).

SQL dry run (BENCH_DRYRUN=1, run_all.sh step sql_dryrun, before the seed, on each EMPTY cluster db and arm):
fixtures.json does not exist yet, so placeholders are used (the UI 7D window of now, an all-zero project id, one
placeholder end user id; the Project row is created). b1: every ClickHouse statement the walk issues itself, once,
through the same helpers: target proof, use_query_condition_cache (gated off as in the walk), the server settings
record, the processors_profile_log probe, the parts snapshot, the app's real C1 (UsersListManager.list_cursor_payload
with B1's filters and columns), C2 (build_dimension_survivor_query) and C3 (_read_page_metrics on the placeholder
user) captured by the same wrapper, the FLUSH LOGS + query_log attribution of those three (each class exactly
once), EXPLAIN PLAN of C1 and C3, the C1 replay, EXPLAIN indexes = 1, the spans probe, the cache drops; then one
real B1 HTTP request pair (cold, warm) on the empty schema through the same _request path (rows 0, hashes equal).
ie: the ie statement path, its attribution and spans probe, a cold/warm pair through the same _ie_request. Any
ClickHouse error fails the test after the JSON is written.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import subprocess
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
import requests
from django.conf import settings as dj_settings

import tracer.services.clickhouse.v2.id_remap_sql as irs
import tracer.services.users_list_manager as ulm
from accounts.models.organization import Organization
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.query_service import (
    V2AnalyticsQueryService,
    get_v2_query_client,
)

pytestmark = [pytest.mark.django_db(transaction=True)]

CH = "http://127.0.0.1:18123/"
PATH = "/tracer/users/"
PAGE_SIZE = 25
# Same fixed id as seed_fixtures.py ORG; the walk checks fixtures.json against it.
ORG_ID = "10979000-0000-4000-8000-0000000000aa"
# UsersGrid requestedProjection inside a project: DEFAULT_VISIBLE_COLUMNS (common.js) present in
# getUsersColumnConfig({includeProject: false}), in column order.
REQUESTED_COLUMNS = [
    "user_id",
    "activated_at",
    "last_active",
    "num_traces",
    "num_sessions",
    "total_tokens",
    "total_cost",
    "actions",
]
EXPECTED_ROWS = {"S": 10, "L": 25}
CLASSES = ("C1", "C2", "C3")
EXPLAIN_REPS = 3
SEED_CTE = "eu_remap_seed"
SEED_MARKER_ATTR = "seeded_survivor_map_subquery"
MP_MIN_PARTS = 20

# The driver's own ClickHouse statements, defined once; the walk and the SQL
# dry run (BENCH_DRYRUN=1) both send exactly these texts through the same helpers.
# No aggregate is aliased with the name of a column referenced in the same SELECT.
JSON_ROWS = " FORMAT JSONEachRow"
FLUSH_LOGS_SQL = "SYSTEM FLUSH LOGS"
REPLICA_MACRO_SQL = "SELECT getMacro('replica')"
VERSION_SQL = "SELECT version()"
QUERY_CONDITION_CACHE_SQL = "SELECT value FROM system.settings WHERE name = 'use_query_condition_cache'"
SETTINGS_RECORD_SQL = (
    "SELECT name, value FROM system.settings WHERE name IN "
    "('optimize_move_to_prewhere_if_final', 'use_query_condition_cache', 'log_processors_profiles', "
    "'use_skip_indexes_if_final', 'max_threads') ORDER BY name"
)
PROFILE_COLUMNS_SQL = (
    "SELECT name FROM system.columns WHERE database = 'system' AND table = 'processors_profile_log' "
    "AND name IN ('event_date', 'query_id', 'name', 'plan_step_name', 'plan_step_description', "
    "'input_rows', 'output_rows', 'output_bytes') ORDER BY name"
)
PROFILE_COLUMNS_WANTED = 8
CACHE_DROP_SQL = (
    "SYSTEM DROP MARK CACHE",
    "SYSTEM DROP UNCOMPRESSED CACHE",
    "SYSTEM DROP QUERY CACHE",
    "SYSTEM DROP INDEX MARK CACHE",
    "SYSTEM DROP INDEX UNCOMPRESSED CACHE",
)
PAGE_CACHE_DROP_CMD = ["sudo", "sh", "-c", "sync; echo 3 > /proc/sys/vm/drop_caches"]
EXPLAIN_PREFIX = "EXPLAIN PLAN "
EXPLAIN_INDEXES_PREFIX = "EXPLAIN indexes = 1 "
PART_TABLES = ("spans", "end_users", "trace_sessions", "end_user_id_remap", "trace_session_id_remap")
REMAP_TABLES = ("end_user_id_remap", "trace_session_id_remap")

RUN = os.environ["BENCH_RUN"]
ARM = os.environ["BENCH_ARM"]
MODE = os.environ["BENCH_MODE"]
CLUSTER = os.environ["BENCH_CLUSTER"]
FX = os.environ["BENCH_FIXTURE"]
DB = os.environ["BENCH_DB"]
REP = os.environ["BENCH_REP"]
WT = os.environ["BENCH_WT"]
OUT = os.environ["BENCH_OUT"]
STATES = os.environ["BENCH_STATES"]
# Does not match summarize.py's walk-*.json glob; removed once OUT is written.
PARTIAL = (OUT[:-5] if OUT.endswith(".json") else OUT) + ".partial.jsonl"
SIDECAR_TCP_PORT = 19000
SIDECAR_HTTP_PORT = 18123
SIDECAR_REPLICA = "test-01"
NATIVE_TCP_INTERFACE = 1
DRYRUN = os.environ.get("BENCH_DRYRUN", "") == "1"
assert ARM in ("base", "head"), ARM
assert MODE in ("b1", "ie"), MODE
assert CLUSTER in ("u_empty", "u_us", "u_us_mp"), CLUSTER


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def _ui_window(now: datetime) -> list[str]:
    # Same rule as seed_fixtures.ui_window (timeWindowPresets.observePresetDateFilter "7D").
    start = (now - timedelta(days=7)).replace(minute=0, second=0, microsecond=0)
    end = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
    return [_iso(start), _iso(end)]


if DRYRUN:
    # Before the seed fixtures.json does not exist: placeholders of the real shapes.
    FIXTURES = None
    P = "00000000-0000-0000-0000-000000000000"
    WINDOW = _ui_window(datetime.now(UTC))
    PLACEHOLDER_USER = "00000000-0000-4000-8000-000000000001"
else:
    with open(os.environ["BENCH_FIXTURES"]) as _fh:
        FIXTURES = json.load(_fh)
    P = FIXTURES["projects"][FX]
    WINDOW = FIXTURES["window"]
    PLACEHOLDER_USER = None
# Set by the organization fixture: what the leftover cleanup removed (a killed walk under --reuse-db).
LEFTOVER_CLEANUP: dict = {}


def _compact(value) -> str:
    # JSON.stringify output (no spaces), as the grid sends it.
    return json.dumps(value, separators=(",", ":"))


def _filter_list(window: list[str]) -> list[dict]:
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [window[0], window[1]],
            },
        }
    ]


FILTERS = _compact(_filter_list(WINDOW))


def _body(filters: str) -> dict:
    return {
        "project_id": P,
        "sort_params": "[]",
        "page_size": PAGE_SIZE,
        "filters": filters,
        "requested_columns": _compact(REQUESTED_COLUMNS),
        "attribute_keys": "[]",
        "cursor_mode": True,
        "current_page_index": 0,
    }


@pytest.fixture
def organization(db):
    """The conftest organization, with the fixed id the seeded end_users carry.

    C1 keeps only end_users rows of the request user's organization, so the
    org id must equal the seeded one. A row left by a killed walk (--reuse-db,
    no teardown flush) is removed first.
    """

    try:
        LEFTOVER_CLEANUP["projects"] = Project.with_simulation.filter(id=uuid.UUID(P)).delete()[0]
    except Exception as exc:  # noqa: BLE001
        LEFTOVER_CLEANUP["projects_error"] = f"{type(exc).__name__}: {exc}"[:300]
    try:
        LEFTOVER_CLEANUP["organizations"] = Organization.objects.filter(id=uuid.UUID(ORG_ID)).delete()[0]
    except Exception as exc:  # noqa: BLE001
        LEFTOVER_CLEANUP["organizations_error"] = f"{type(exc).__name__}: {exc}"[:300]
    return Organization.objects.create(id=uuid.UUID(ORG_ID), name="users10979b TH-10979")


# ---------------------------------------------------------------- app-call capture

ORIGINAL_EXECUTE = AnalyticsQueryService.execute_ch_query
CAPTURE: dict = {"on": False, "calls": []}


def _capturing_execute(self, query, params=None, *args, **kwargs):
    """Record what the app asked ClickHouse for; issues no statement of its own."""

    rec = None
    if CAPTURE["on"]:
        rec = {
            "query": query,
            "params": dict(params or {}),
            "args": tuple(args),
            "kwargs": dict(kwargs),
            "service": type(self).__name__,
        }
        CAPTURE["calls"].append(rec)
    started = time.perf_counter()
    try:
        return ORIGINAL_EXECUTE(self, query, params, *args, **kwargs)
    finally:
        if rec is not None:
            rec["client_ms"] = round((time.perf_counter() - started) * 1000, 3)


def _call_summary(call: dict, *, full_text: bool) -> dict:
    kwargs = {k: v for k, v in call["kwargs"].items() if k != "settings"}
    out = {
        "cls": _cls(call["query"]),
        "service": call["service"],
        "query_len": len(call["query"]),
        "client_ms": call.get("client_ms"),
        "kwargs": kwargs,
        "settings": call["kwargs"].get("settings"),
        "has_seed_cte": SEED_CTE in call["query"],
    }
    if full_text:
        out["query"] = call["query"]
        out["params"] = call["params"]
    return out


# ---------------------------------------------------------------- harness SQL helpers


def _ch(sql: str) -> str:
    r = requests.post(CH, params={"database": "default"}, data=sql.encode(), timeout=120)
    r.raise_for_status()
    return r.text


def _rows(sql: str) -> list[dict]:
    return [json.loads(x) for x in _ch(sql + JSON_ROWS).splitlines() if x.strip()]


def _drop_caches(errors: list[str]) -> None:
    for stmt in CACHE_DROP_SQL:
        try:
            _ch(stmt)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{stmt}: {exc}"[:300])
    subprocess.run(PAGE_CACHE_DROP_CMD, check=True)


def _query_condition_cache():
    # None means the setting row is absent on this server version.
    qcc = _rows(QUERY_CONDITION_CACHE_SQL)
    return qcc[0]["value"] if qcc else None


# CACHE_DROP_SQL has no query-condition-cache drop (not proven on 25.3.14.14), so the cache must be off:
# with it on, a cold request could reuse filter results an earlier walk cached for the same B1 predicate.
QCC_OFF_VALUES = (None, "0")


def _qcc_problems(value, calls: list[dict]) -> list[str]:
    problems = []
    if value not in QCC_OFF_VALUES:
        problems.append(f"query condition cache: server use_query_condition_cache {value!r} is not off (None/'0')")
    for call in calls:
        call_settings = call["kwargs"].get("settings")
        per_query = call_settings.get("use_query_condition_cache") if isinstance(call_settings, dict) else None
        if per_query not in (None, 0, "0", False):
            problems.append(f"query condition cache: app call sets use_query_condition_cache={per_query!r}")
            break
    return problems


def _profile_info() -> dict:
    """Whether system.processors_profile_log and the columns the spans probe reads exist (record, never an error)."""

    names = sorted(r["name"] for r in _rows(PROFILE_COLUMNS_SQL))
    return {"available": len(names) == PROFILE_COLUMNS_WANTED, "columns": names}


def _parts_sql() -> str:
    names = ", ".join(f"'{t}'" for t in PART_TABLES)
    return (
        "SELECT table, count() AS part_count, sum(rows) AS part_rows FROM system.parts "
        f"WHERE database = '{DB}' AND active AND table IN ({names}) GROUP BY table ORDER BY table"
    )


def _parts() -> dict:
    return {r["table"]: {"parts": int(r["part_count"]), "rows": int(r["part_rows"])} for r in _rows(_parts_sql())}


def _parts_problems(parts: dict, when: str) -> list[str]:
    problems = []
    for table in REMAP_TABLES:
        n = (parts.get(table) or {}).get("parts")
        if CLUSTER == "u_us_mp":
            if n is None or n < MP_MIN_PARTS:
                problems.append(f"parts {when}: u_us_mp {table} has {n} active parts, expected >= {MP_MIN_PARTS}")
        elif n != 1:
            problems.append(f"parts {when}: {CLUSTER} {table} has {n} active parts, expected 1")
    return problems


def _parts_drift(before: dict, after: dict) -> list[str]:
    drift = []
    for table in ("spans", *REMAP_TABLES):
        a = (before.get(table) or {}).get("parts")
        b = (after.get(table) or {}).get("parts")
        if a != b:
            drift.append(f"parts drift: {table} {a} -> {b} during the walk")
    return drift


def _query_log_sql(t0_us: int, t1_us: int) -> str:
    return (
        "SELECT type, query_kind, interface, is_initial_query, query_duration_ms, "
        "toUnixTimestamp64Micro(event_time_microseconds) - "
        "toUnixTimestamp64Micro(query_start_time_microseconds) AS duration_us, "
        "read_rows, read_bytes, result_rows, memory_usage, exception_code, query_id, "
        "ProfileEvents['SelectedParts'] AS pe_selected_parts, "
        "ProfileEvents['SelectedMarks'] AS pe_selected_marks, "
        "ProfileEvents['SelectedRows'] AS pe_selected_rows, "
        "ProfileEvents['OSCPUVirtualTimeMicroseconds'] AS pe_cpu_virtual_us, "
        "ProfileEvents['RealTimeMicroseconds'] AS pe_real_time_us, "
        "Settings['max_threads'] AS max_threads, "
        "toUnixTimestamp64Micro(query_start_time_microseconds) AS start_us, "
        "query "
        "FROM system.query_log "
        "WHERE event_date >= today() - 1 "
        f"AND query_start_time_microseconds >= fromUnixTimestamp64Micro({t0_us}) "
        f"AND query_start_time_microseconds <= fromUnixTimestamp64Micro({t1_us}) "
        f"AND current_database = '{DB}' AND type != 'QueryStart' "
        "ORDER BY query_start_time_microseconds"
    )


QUERY_ID_RE = re.compile(r"[0-9a-fA-F-]{36}")


def _profile_steps_sql(query_ids: list[str]) -> str:
    ids = ", ".join(f"'{i}'" for i in query_ids if QUERY_ID_RE.fullmatch(i))
    return (
        "SELECT plan_step_name, plan_step_description, count() AS n_processors, "
        "sum(input_rows) AS in_rows, sum(output_rows) AS out_rows, sum(output_bytes) AS out_bytes "
        "FROM system.processors_profile_log "
        f"WHERE event_date >= today() - 1 AND query_id IN ({ids}) AND name LIKE 'MergeTreeSelect%' "
        "GROUP BY plan_step_name, plan_step_description ORDER BY plan_step_name, plan_step_description"
    )


INT_KEYS = (
    "interface", "is_initial_query", "query_duration_ms", "duration_us", "read_rows", "read_bytes",
    "result_rows", "memory_usage", "exception_code", "pe_selected_parts", "pe_selected_marks",
    "pe_selected_rows", "pe_cpu_virtual_us", "pe_real_time_us", "start_us",
)
METRIC_KEYS = (
    "duration_us", "query_duration_ms", "read_rows", "read_bytes", "memory_usage",
    "pe_selected_parts", "pe_selected_marks", "pe_selected_rows", "pe_cpu_virtual_us", "pe_real_time_us",
)


def _cls(query: str) -> str:
    """Statement class from the SQL text (markers read from the dev builders)."""

    s = " ".join(str(query).split()).upper()
    if s.startswith("EXPLAIN"):
        return "explain"
    if s.startswith("SELECT TOSTRING(ANY_ID) AS ANY_ID"):
        return "C2"
    if "TOUCHED_SESSION_GROUPS" in s:
        return "C3"
    if "FROM CANDIDATE_USERS" in s:
        return "C1"
    return "other"


def _queries(t0_us: int, t1_us: int, *, text_chars: int) -> list[dict]:
    _ch(FLUSH_LOGS_SQL)
    rows = _rows(_query_log_sql(t0_us, t1_us))
    for q in rows:
        for key in INT_KEYS:
            q[key] = int(q[key])
        q["cls"] = _cls(q["query"])
        q["app"] = q["interface"] == NATIVE_TCP_INTERFACE
        q["query_len"] = len(q["query"])
        q["query"] = q["query"][:text_chars]
    return rows


def _by_class(app_rows: list[dict]) -> dict:
    out = {}
    for cls in CLASSES:
        picked = [q for q in app_rows if q["cls"] == cls]
        entry = {"n": len(picked)}
        for key in METRIC_KEYS:
            entry[key] = sum(q[key] for q in picked)
        entry["max_threads"] = [q["max_threads"] for q in picked]
        out[cls] = entry
    return out


def _partial(record: dict, *, first: bool = False) -> None:
    # Append-only so a walk killed by `timeout` keeps its header and every finished request.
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


def _now_us() -> int:
    return int(time.time() * 1_000_000)


# ---------------------------------------------------------------- response hashes


def _norm(value):
    # Floats rounded to 9 decimals so summation order cannot move a hash.
    if isinstance(value, float):
        return round(value, 9)
    if isinstance(value, dict):
        return {str(k): _norm(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_norm(v) for v in value]
    return value


def _sha(obj) -> str:
    text = json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def _response_hashes(result: dict) -> tuple[str, str]:
    table = result.get("table") if isinstance(result.get("table"), list) else []
    metrics = {k: v for k, v in result.items() if k not in ("table", "next_cursor", "next_cursor_fingerprint")}
    core = {"rows": table, "metrics": metrics, "has_more": result.get("has_more")}
    full = {**core, "cursor": result.get("next_cursor"), "cursor_fingerprint": result.get("next_cursor_fingerprint")}
    notoken = {**core, "cursor_present": bool(result.get("next_cursor"))}
    return _sha(full), _sha(notoken)


# ---------------------------------------------------------------- git / state proof


def _read_states() -> dict:
    out = {}
    with open(STATES) as fh:
        for line in fh:
            parts = line.split()
            if len(parts) == 2:
                out[parts[0]] = parts[1]
    return out


def _code_problems(out: dict) -> list[str]:
    """INVALID unless the app code of this walk is the worktree of its arm."""

    problems = []
    wt_root = os.path.realpath(os.path.join(WT, "futureagi")) + os.sep
    mods = {"users_list_manager": ulm, "id_remap_sql": irs}
    out["module_files"] = {}
    for name, mod in mods.items():
        path = os.path.realpath(mod.__file__)
        out["module_files"][name] = path
        if not path.startswith(wt_root):
            problems.append(f"code: {name} imported from {path}, not {wt_root}")
    ref = subprocess.run(["git", "-C", WT, "rev-parse", "HEAD"], capture_output=True, text=True, check=False).stdout.strip()
    out["git_sha"] = ref
    if not re.fullmatch(r"[0-9a-f]{40}", ref):
        problems.append(f"ref: recorded git ref {ref!r} is not 40 lowercase hex")
    try:
        want = _read_states().get(ARM)
    except OSError as exc:
        want = None
        problems.append(f"states: {STATES} unreadable: {exc}"[:300])
    out["states_sha"] = want
    if want is None or ref != want:
        problems.append(f"ref: worktree HEAD {ref} != states.txt {ARM} line {want}")
    has_marker = hasattr(irs, SEED_MARKER_ATTR)
    out["has_seed_marker"] = has_marker
    if has_marker != (ARM == "head"):
        problems.append(f"code: id_remap_sql has {SEED_MARKER_ATTR}={has_marker} on arm {ARM}")
    return problems


def _seed_cte_problems(has_seed: bool, where: str, *, enforce: bool) -> list[str]:
    """The head's C1 text must carry the seed CTE, the base's must not (proof the code under test ran)."""

    if not enforce or has_seed == (ARM == "head"):
        return []
    return [f"code: {where} C1 text has {SEED_CTE}={has_seed} on arm {ARM}"]


# ---------------------------------------------------------------- target proof


def _prove_target(out: dict, invalid: list[str]) -> None:
    """INVALID unless the app's measured reads go to the local test sidecar and this cluster db."""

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
        rows = get_v2_query_client().execute(REPLICA_MACRO_SQL)
        out["app_native_replica"] = rows[0][0] if rows else None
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


# ---------------------------------------------------------------- EXPLAIN / replay / spans probe


def _timed_app_statement(sql: str, call: dict, *, keep_text: bool) -> dict:
    """Run one statement through the ORIGINAL execute_ch_query with the captured call's
    params, positional args and kwargs (settings, timeout), outside any request window."""

    error = None
    result_rows = None
    text = None
    t0_us = _now_us()
    started = time.perf_counter()
    try:
        res = ORIGINAL_EXECUTE(V2AnalyticsQueryService(), sql, call["params"], *call["args"], **call["kwargs"])
        result_rows = res.row_count
        if keep_text:
            text = [" | ".join(str(v) for v in r.values()) for r in (res.data or [])[:400]]
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:1000]
    wall_ms = (time.perf_counter() - started) * 1000
    t1_us = _now_us()
    stmts = [q for q in _queries(t0_us, t1_us, text_chars=200) if q["app"]]
    return {
        "sql_head": " ".join(sql.split())[:160],
        "wall_ms": round(wall_ms, 3),
        "result_rows": result_rows,
        "error": error,
        "server_duration_us": sum(q["duration_us"] for q in stmts),
        "read_rows": sum(q["read_rows"] for q in stmts),
        "pe_selected_parts": sum(q["pe_selected_parts"] for q in stmts),
        "pe_selected_marks": sum(q["pe_selected_marks"] for q in stmts),
        "statements": stmts,
        "plan_text": text,
    }


def _spans_probe(call: dict, profile: dict) -> dict:
    """Replay the captured statement once with log_processors_profiles = 1 and read its per-step row counts."""

    if not profile.get("available"):
        return {"available": False, "reason": "processors_profile_log columns missing", "profile": profile}
    base_settings = call["kwargs"].get("settings")
    settings = dict(base_settings) if isinstance(base_settings, dict) else {}
    settings["log_processors_profiles"] = 1
    probe_call = {**call, "kwargs": {**call["kwargs"], "settings": settings}}
    run = _timed_app_statement(call["query"], probe_call, keep_text=False)
    out = {
        "available": True,
        "error": run["error"],
        "wall_ms": run["wall_ms"],
        "result_rows": run["result_rows"],
        "statement_read_rows": run["read_rows"],
        "statement_classes": [q["cls"] for q in run["statements"]],
        "steps": [],
    }
    if run["error"]:
        return out
    qids = [q["query_id"] for q in run["statements"] if QUERY_ID_RE.fullmatch(str(q["query_id"]))]
    if not qids:
        out["error"] = "spans probe: no attributed app statement with a uuid query_id"
        return out
    _ch(FLUSH_LOGS_SQL)
    steps = _rows(_profile_steps_sql(qids))
    out["steps"] = steps
    buckets = {"spans": [0, 0], "remap": [0, 0], "other": [0, 0]}
    for s in steps:
        desc = str(s.get("plan_step_description") or "").lower()
        name = "spans" if "spans" in desc else "remap" if "remap" in desc else "other"
        buckets[name][0] += int(s["in_rows"])
        buckets[name][1] += int(s["out_rows"])
    out["spans_in_rows"], out["spans_out_rows"] = buckets["spans"]
    out["remap_in_rows"], out["remap_out_rows"] = buckets["remap"]
    out["other_in_rows"], out["other_out_rows"] = buckets["other"]
    out["label"] = "rows of MergeTreeSelect* source processors, bucketed by plan step description (after PREWHERE), not read_rows; per-step rows in steps"
    return out


def _explain_block(calls: list[dict], profile: dict, *, c1_reps: int, c3_reps: int, replay: bool, indexes: bool,
                   probe: bool) -> tuple[dict, list[str]]:
    picked: dict[str, dict] = {}
    for call in calls:
        cls = _cls(call["query"])
        if cls in ("C1", "C3") and cls not in picked:
            picked[cls] = call
    out: dict = {}
    errors: list[str] = []
    for cls, reps in (("C1", c1_reps), ("C3", c3_reps)):
        if reps <= 0:
            continue
        call = picked.get(cls)
        if call is None:
            errors.append(f"explain: no captured {cls} call")
            continue
        runs = [
            _timed_app_statement(EXPLAIN_PREFIX + call["query"].lstrip(), call, keep_text=(i == 0))
            for i in range(reps)
        ]
        out[cls] = {"explain": runs}
        for i, run in enumerate(runs):
            if run["error"]:
                errors.append(f"explain {cls} #{i}: {run['error']}"[:600])
            if not any(q["cls"] == "explain" for q in run["statements"]):
                errors.append(f"explain {cls} #{i}: no attributed EXPLAIN statement in query_log")
        out[cls]["explain_server_ms_p50"] = (
            statistics.median(r["server_duration_us"] for r in runs) / 1000 if runs else None
        )
    c1 = picked.get("C1")
    if c1 is None:
        if replay or indexes or probe:
            errors.append("explain: no captured C1 call for the replay / indexes / spans probe")
        return out, errors
    if indexes:
        run = _timed_app_statement(EXPLAIN_INDEXES_PREFIX + c1["query"].lstrip(), c1, keep_text=True)
        out.setdefault("C1", {})["explain_indexes"] = run
        if run["error"]:
            errors.append(f"explain indexes C1: {run['error']}"[:600])
        if not any(q["cls"] == "explain" for q in run["statements"]):
            errors.append("explain indexes C1: no attributed EXPLAIN statement in query_log")
    if replay:
        rep = _timed_app_statement(c1["query"], c1, keep_text=False)
        out.setdefault("C1", {})["replay"] = rep
        if rep["error"]:
            errors.append(f"C1 replay: {rep['error']}"[:600])
        if [q["cls"] for q in rep["statements"]] != ["C1"]:
            errors.append(f"C1 replay attributed {[q['cls'] for q in rep['statements']]}, expected ['C1']")
    if probe:
        sp = _spans_probe(c1, profile)
        out.setdefault("C1", {})["spans_probe"] = sp
        if sp.get("error"):
            errors.append(f"spans probe: {sp['error']}"[:600])
        elif sp.get("available") and sp.get("statement_classes") != ["C1"]:
            errors.append(f"spans probe attributed {sp.get('statement_classes')}, expected ['C1']")
    return out, errors


# ---------------------------------------------------------------- request records


def _statement_block(calls: list[dict], t0_us: int, t1_us: int, phase: str, text_chars: int) -> dict:
    statements = _queries(t0_us, t1_us, text_chars=text_chars)
    app = [q for q in statements if q["app"]]
    by_class = _by_class(app)
    c1_calls = [c for c in calls if _cls(c["query"]) == "C1"]
    return {
        "app_calls": [_call_summary(c, full_text=(REP == "r1" and phase == "cold")) for c in calls],
        "app_call_classes": dict(Counter(_cls(c["query"]) for c in calls)),
        "c1_has_seed_cte": (any(SEED_CTE in c["query"] for c in c1_calls) if c1_calls else None),
        "statements": statements,
        "app_statement_count": len(app),
        "app_classes": dict(Counter(q["cls"] for q in app)),
        "nonapp_statement_count": len(statements) - len(app),
        "by_class": by_class,
        "sum_c123_us": sum(by_class[c]["duration_us"] for c in CLASSES),
        "server_app_us": sum(q["duration_us"] for q in app),
    }


def _request(auth_client, body: dict, phase: str, *, text_chars: int) -> tuple[dict, list[dict]]:
    CAPTURE["calls"] = []
    CAPTURE["on"] = True
    t0_us = _now_us()
    started = time.perf_counter()
    try:
        response = auth_client.post(PATH, body, format="json")
    finally:
        wall_ms = (time.perf_counter() - started) * 1000
        CAPTURE["on"] = False
    t1_us = _now_us()
    calls = list(CAPTURE["calls"])
    try:
        payload = response.json() if response.content else {}
    except ValueError:
        payload = {}
    result = payload.get("result") if isinstance(payload, dict) else None
    result = result if isinstance(result, dict) else {}
    table = result.get("table") if isinstance(result.get("table"), list) else []
    rec = {
        "phase": phase,
        "status": response.status_code,
        "wall_ms": round(wall_ms, 3),
        "rows": len(table),
        "row_ids": [str(row.get("end_user_id")) for row in table],
        "has_more": result.get("has_more"),
        "query_status": result.get("query_status"),
        "query_complete": result.get("query_complete"),
        "next_cursor_present": bool(result.get("next_cursor")),
    }
    rec["response_sha256"], rec["response_sha256_notoken"] = _response_hashes(result)
    rec.update(_statement_block(calls, t0_us, t1_us, phase, text_chars))
    if response.status_code != 200:
        rec["error_body"] = response.content[:1000].decode("utf-8", "replace")
    print(ARM, CLUSTER, FX, REP, phase, response.status_code, round(wall_ms), len(table), rec["app_classes"],
          round(rec["sum_c123_us"] / 1000, 1), rec["response_sha256"][:12], flush=True)
    return rec, calls


def _request_gates(rec: dict, invalid: list[str], *, expected_rows: int | None) -> None:
    phase = rec["phase"]
    if rec["status"] != 200:
        invalid.append(f"{phase}: HTTP {rec['status']}")
        return
    if expected_rows is not None and rec["rows"] != expected_rows:
        invalid.append(f"{phase}: rows {rec['rows']} != expected {expected_rows}")
    if expected_rows is not None:
        for cls in CLASSES:
            if rec["app_classes"].get(cls) != 1:
                invalid.append(f"{phase}: {rec['app_classes'].get(cls, 0)} {cls} app statements, expected 1")
    raised = [q["exception_code"] for q in rec["statements"] if q["app"] and q["exception_code"]]
    if raised:
        invalid.append(f"{phase}: app statements raised {raised}")
    if rec["app_statement_count"] < len(rec["app_calls"]):
        invalid.append(
            f"{phase}: {rec['app_statement_count']} attributed app statements < {len(rec['app_calls'])} app calls"
        )


# ---------------------------------------------------------------- instant-eval path (mode ie)


def _ie_modules():
    import tracer.services.instant_eval_users as ieu

    return ieu


def _ie_view(ieu, window: list[str]):
    return ieu._UsersView(P, _filter_list(window), None)


def _ie_request(ieu, view, phase: str, *, text_chars: int) -> tuple[dict, list[dict]]:
    """One unpaginated instant-eval candidate read: view.statement() wrapped as count_users wraps it."""

    CAPTURE["calls"] = []
    CAPTURE["on"] = True
    t0_us = _now_us()
    started = time.perf_counter()
    status, error, rows = 200, None, []
    try:
        inner, params = view.statement()
        sql = f"SELECT count() AS total FROM ({inner})"
        rows = ieu._read(sql, params, None)
    except Exception as exc:  # noqa: BLE001
        status, error = 500, f"{type(exc).__name__}: {exc}"[:1000]
    finally:
        wall_ms = (time.perf_counter() - started) * 1000
        CAPTURE["on"] = False
    t1_us = _now_us()
    calls = list(CAPTURE["calls"])
    total = int(rows[0]["total"]) if rows else None
    rec = {
        "phase": phase,
        "status": status,
        "wall_ms": round(wall_ms, 3),
        "rows": total,
        "total": total,
        "in_sql": bool(getattr(view, "in_sql", None)),
        "entry": "instant_eval_users._UsersView.statement() wrapped as count_users + instant_eval_users._read",
    }
    result = {"table": list(rows), "total": total}
    rec["response_sha256"], rec["response_sha256_notoken"] = _response_hashes(result)
    rec.update(_statement_block(calls, t0_us, t1_us, phase, text_chars))
    if error:
        rec["error_body"] = error
    print(ARM, CLUSTER, "ie", FX, REP, phase, status, round(wall_ms), total, rec["app_classes"],
          rec["response_sha256"][:12], flush=True)
    return rec, calls


def _ie_gates(rec: dict, invalid: list[str]) -> None:
    phase = rec["phase"]
    if rec["status"] != 200:
        invalid.append(f"{phase}: ie read failed: {rec.get('error_body')}")
        return
    if rec["app_statement_count"] != 1:
        invalid.append(f"{phase}: {rec['app_statement_count']} app statements, expected exactly 1 (classes {rec['app_classes']})")
    if rec["app_classes"].get("C2") or rec["app_classes"].get("C3"):
        invalid.append(f"{phase}: ie read issued C2/C3 statements {rec['app_classes']}")
    raised = [q["exception_code"] for q in rec["statements"] if q["app"] and q["exception_code"]]
    if raised:
        invalid.append(f"{phase}: app statements raised {raised}")
    if rec["app_statement_count"] < len(rec["app_calls"]):
        invalid.append(f"{phase}: {rec['app_statement_count']} attributed app statements < {len(rec['app_calls'])} app calls")


# ---------------------------------------------------------------- SQL dry run


class _DryRecorder:
    def __init__(self, out: dict):
        self.out = out
        self.errors: list[str] = []

    def run(self, name: str, sql, fn):
        try:
            result = fn()
        except Exception as exc:  # noqa: BLE001
            # raise_for_status() omits the body; the ClickHouse "Code: N ..." text is in the response.
            response = getattr(exc, "response", None)
            body = f" body: {response.text[:1500]}" if response is not None else ""
            self.out["statements"].append(
                {"name": name, "sql": sql, "ok": False, "error": f"{type(exc).__name__}: {exc}{body}"[:2000]}
            )
            self.errors.append(f"{name}: {type(exc).__name__}: {exc}{body}"[:1000])
            return None
        self.out["statements"].append({"name": name, "sql": sql, "ok": True, "result": result})
        return result


def _dry_common(rec: _DryRecorder, out: dict):
    """Target proof, server setting reads, profile probe, parts snapshot; shared by the b1 and ie dry runs."""

    target: list[str] = []
    _prove_target(out, target)
    out["statements"].append(
        {
            "name": "target_proof",
            "sql": [
                f"native 127.0.0.1:{SIDECAR_TCP_PORT} database={DB}: {REPLICA_MACRO_SQL}",
                f"HTTP 127.0.0.1:{SIDECAR_HTTP_PORT} database=default: {REPLICA_MACRO_SQL}",
            ],
            "ok": not target,
            "result": {
                "app_native_replica": out.get("app_native_replica"),
                "harness_http_replica": out.get("harness_http_replica"),
            },
            "error": target,
        }
    )
    rec.errors.extend(target)
    if target:
        _write_final(out, rec.errors)
        pytest.fail(f"SQL DRY RUN FAILED {rec.errors}")

    def qcc() -> object:
        # Same gate as the walk: stops before the seed instead of invalidating every walk.
        value = _query_condition_cache()
        problems = _qcc_problems(value, [])
        if problems:
            raise RuntimeError(f"{problems}")
        return value

    rec.run("use_query_condition_cache", QUERY_CONDITION_CACHE_SQL + JSON_ROWS, qcc)
    rec.run("server_version", VERSION_SQL, lambda: _ch(VERSION_SQL).strip())
    rec.run("server_settings", SETTINGS_RECORD_SQL + JSON_ROWS, lambda: _rows(SETTINGS_RECORD_SQL))
    profile = rec.run("processors_profile_probe", PROFILE_COLUMNS_SQL + JSON_ROWS, _profile_info) or {"available": False}
    out["profile_log"] = profile
    rec.run("parts", _parts_sql() + JSON_ROWS, _parts)
    return profile


def _dry_cache_drop(rec: _DryRecorder, out: dict) -> None:
    def drop() -> str:
        _drop_caches(out["cache_drop_errors"])
        if out["cache_drop_errors"]:
            raise RuntimeError(f"cache drop errors: {out['cache_drop_errors']}")
        return "ok"

    rec.run("cache_drop", list(CACHE_DROP_SQL) + [" ".join(PAGE_CACHE_DROP_CMD)], drop)


def _dry_run(auth_client) -> None:
    """BENCH_DRYRUN=1, mode b1: every driver ClickHouse statement once, on the empty cluster db."""

    out = {
        "bench_run": RUN,
        "dry_run": True,
        "arm": ARM,
        "mode": MODE,
        "cluster": CLUSTER,
        "fixture": FX,
        "rep": REP,
        "db": DB,
        "started": datetime.now(UTC).isoformat(),
        "placeholders": {"window": WINDOW, "project_id": P, "end_user_id": PLACEHOLDER_USER, "org_id": ORG_ID},
        "statements": [],
        "cache_drop_errors": [],
    }
    code = _code_problems(out)
    rec = _DryRecorder(out)
    rec.errors.extend(code)
    if code:
        _write_final(out, rec.errors)
        pytest.fail(f"SQL DRY RUN FAILED {rec.errors}")
    profile = _dry_common(rec, out)

    # The app's real C1, C2 and C3 texts, captured by the walk's wrapper (inputs of the EXPLAIN block).
    filter_list = _filter_list(WINDOW)
    manager = ulm.UsersListManager(
        organization_id=ORG_ID,
        allowed_project_ids=[P],
        project_names={P: "dry"},
        project_id=P,
        search=None,
        filters=filter_list,
        sort_params=[],
        requested_columns=list(REQUESTED_COLUMNS),
        attribute_keys=[],
    )
    out["metric_keys"] = sorted(manager.metric_keys)
    CAPTURE["calls"] = []
    CAPTURE["on"] = True
    t0_us = _now_us()

    def c1():
        read = manager.list_cursor_payload(page_size=PAGE_SIZE, cursor=None)
        return {"rows": len(read.payload.get("table") or []), "has_more": read.has_more}

    def c2():
        builder = ulm.UserListQueryBuilderV2(
            organization_id=ORG_ID,
            project_ids=[P],
            search=None,
            filters=filter_list,
            empty_scope=False,
        )
        query, params = builder.build_dimension_survivor_query([PLACEHOLDER_USER])
        res = V2AnalyticsQueryService().execute_ch_query(
            query,
            params,
            timeout_ms=None,
            settings=ulm._page_read_settings(max_result_rows=ulm._USER_LIST_ATTR_RESULT_ROWS),
        )
        return {"rows": res.row_count}

    def c3():
        window_start, window_end = ulm.UserListQueryBuilderV2.parse_time_range(filter_list)
        frozen = manager._frozen_filters(manager.filters, window_start=window_start, window_end=window_end)
        builder = manager._exact_candidate_builder(
            candidate_ids=[PLACEHOLDER_USER],
            candidate_scan_ids=[PLACEHOLDER_USER],
            candidate_end_user_id_map={PLACEHOLDER_USER: PLACEHOLDER_USER},
            frozen_filters=frozen,
        )
        metrics = manager._read_page_metrics([{"end_user_id": PLACEHOLDER_USER}], builder, None)
        return {"users_with_metrics": len(metrics)}

    rec.run("app_C1", "UsersListManager.list_cursor_payload(page_size=25) with B1 filters/columns", c1)
    rec.run("app_C2", "UserListQueryBuilderV2.build_dimension_survivor_query([placeholder])", c2)
    rec.run("app_C3", "UsersListManager._read_page_metrics([placeholder]) (num_sessions)", c3)
    CAPTURE["on"] = False
    t1_us = _now_us()
    calls = list(CAPTURE["calls"])
    out["app_calls"] = [_call_summary(c, full_text=True) for c in calls]
    # Per-query override in the app's own settings (None = check the calls only; the server value is gated above).
    rec.errors.extend(_qcc_problems(None, calls))
    c1_calls = [c for c in calls if _cls(c["query"]) == "C1"]
    rec.errors.extend(_seed_cte_problems(any(SEED_CTE in c["query"] for c in c1_calls), "dry", enforce=bool(c1_calls)))

    # query_log attribution of those three app statements (the walk runs it once per request).
    def attribution() -> dict:
        rows = _queries(t0_us, t1_us, text_chars=300)
        app = [q for q in rows if q["app"]]
        classes = Counter(q["cls"] for q in app)
        if any(classes.get(c) != 1 for c in CLASSES):
            raise RuntimeError(f"attributed app classes {dict(classes)}, expected C1, C2, C3 once each")
        if any(q["exception_code"] for q in app):
            raise RuntimeError(f"app statement raised: {[q['exception_code'] for q in app]}")
        return {"rows": len(rows), "app_rows": len(app), "classes": dict(classes), "by_class": _by_class(app)}

    rec.run("query_log", [FLUSH_LOGS_SQL, _query_log_sql(t0_us, t1_us) + JSON_ROWS], attribution)

    # EXPLAIN PLAN of the captured C1 and C3, the C1 replay, EXPLAIN indexes and the spans probe (each once here).
    def explain() -> dict:
        block, errs = _explain_block(calls, profile, c1_reps=1, c3_reps=1, replay=True, indexes=True, probe=True)
        if errs:
            raise RuntimeError(f"explain block: {errs}")
        return block

    rec.run("explain_block", ["EXPLAIN PLAN <captured C1>", "EXPLAIN PLAN <captured C3>", "<captured C1> replay",
                              "EXPLAIN indexes = 1 <captured C1>", "<captured C1> replay with log_processors_profiles = 1",
                              "SELECT ... FROM system.processors_profile_log (spans probe)",
                              f"each followed by {FLUSH_LOGS_SQL} + query_log"], explain)

    _dry_cache_drop(rec, out)

    # One real B1 request pair on the empty schema through the same _request path the walk uses (rows 0).
    dry_reqs = []
    body = _body(FILTERS)
    for phase in ("cold", "warm"):
        try:
            r, rcalls = _request(auth_client, body, phase, text_chars=300)
        except Exception as exc:  # noqa: BLE001
            rec.errors.append(f"dry request {phase}: {type(exc).__name__}: {exc}"[:600])
            break
        dry_reqs.append(r)
        if r["status"] != 200 or r["rows"] != 0:
            rec.errors.append(f"dry request {phase}: status {r['status']} rows {r['rows']}, expected 200 and 0")
        if not r["app_classes"].get("C1"):
            rec.errors.append(f"dry request {phase}: no C1 app statement ({r['app_classes']})")
        raised = [q["exception_code"] for q in r["statements"] if q["app"] and q["exception_code"]]
        if raised:
            rec.errors.append(f"dry request {phase}: app statements raised {raised}")
        rec.errors.extend(_qcc_problems(None, rcalls))
        rec.errors.extend(f"dry request {phase}: {p}" for p in _seed_cte_problems(
            bool(r["c1_has_seed_cte"]), "dry request", enforce=r["c1_has_seed_cte"] is not None))
    out["dry_requests"] = dry_reqs
    if len(dry_reqs) == 2 and dry_reqs[0]["response_sha256_notoken"] != dry_reqs[1]["response_sha256_notoken"]:
        rec.errors.append("dry request: cold and warm response hashes differ")

    _write_final(out, rec.errors)
    print("dryrun", ARM, MODE, CLUSTER, FX, REP, DB, "statements", len(out["statements"]), "errors", rec.errors, flush=True)
    if rec.errors:
        pytest.fail(f"SQL DRY RUN FAILED {rec.errors}")


def _dry_run_ie() -> None:
    """BENCH_DRYRUN=1, mode ie: the instant-eval statement path once on the empty cluster db."""

    out = {
        "bench_run": RUN,
        "dry_run": True,
        "arm": ARM,
        "mode": MODE,
        "cluster": CLUSTER,
        "fixture": FX,
        "rep": REP,
        "db": DB,
        "started": datetime.now(UTC).isoformat(),
        "placeholders": {"window": WINDOW, "project_id": P, "org_id": ORG_ID},
        "statements": [],
        "cache_drop_errors": [],
    }
    code = _code_problems(out)
    rec = _DryRecorder(out)
    rec.errors.extend(code)
    if code:
        _write_final(out, rec.errors)
        pytest.fail(f"SQL DRY RUN FAILED {rec.errors}")
    profile = _dry_common(rec, out)
    ieu = _ie_modules()
    entry = {
        "module_file": os.path.realpath(ieu.__file__),
        "has_UsersView": hasattr(ieu, "_UsersView"),
        "has_read": hasattr(ieu, "_read"),
        "read_settings": getattr(ieu, "_READ_SETTINGS", None),
    }
    out["ie_entry"] = entry
    wt_root = os.path.realpath(os.path.join(WT, "futureagi")) + os.sep
    if not entry["module_file"].startswith(wt_root):
        rec.errors.append(f"code: instant_eval_users imported from {entry['module_file']}, not {wt_root}")
    if not (entry["has_UsersView"] and entry["has_read"]):
        rec.errors.append(f"ie entry point missing at arm {ARM}: {entry}")
        _write_final(out, rec.errors)
        pytest.fail(f"SQL DRY RUN FAILED {rec.errors}")
    view = _ie_view(ieu, WINDOW)
    if not getattr(view, "in_sql", False):
        rec.errors.append("ie: view.in_sql is false for the B1 date filter (the unpaginated candidate statement is not used)")
    recs = []
    for phase in ("cold", "warm"):
        r, rcalls = _ie_request(ieu, view, phase, text_chars=300)
        recs.append(r)
        gates: list[str] = []
        _ie_gates(r, gates)
        rec.errors.extend(gates)
        rec.errors.extend(_qcc_problems(None, rcalls))
        c1_calls = [c for c in rcalls if _cls(c["query"]) == "C1"]
        rec.errors.extend(_seed_cte_problems(any(SEED_CTE in c["query"] for c in c1_calls), f"ie {phase}", enforce=bool(c1_calls)))
    out["dry_requests"] = recs
    if len(recs) == 2 and recs[0]["response_sha256_notoken"] != recs[1]["response_sha256_notoken"]:
        rec.errors.append("ie dry request: cold and warm response hashes differ")

    def probe() -> dict:
        ie_calls = [c for c in rcalls if _cls(c["query"]) in ("C1", "other")]
        if not ie_calls:
            raise RuntimeError("ie: no captured statement to probe")
        sp = _spans_probe(ie_calls[0], profile)
        if sp.get("error"):
            raise RuntimeError(sp["error"])
        return sp

    rec.run("ie_spans_probe", "<captured ie statement> replay with log_processors_profiles = 1 + processors_profile_log", probe)
    _dry_cache_drop(rec, out)
    _write_final(out, rec.errors)
    print("dryrun", ARM, MODE, CLUSTER, FX, REP, DB, "statements", len(out["statements"]), "errors", rec.errors, flush=True)
    if rec.errors:
        pytest.fail(f"SQL DRY RUN FAILED {rec.errors}")


# ---------------------------------------------------------------- the walks


def _base_out(organization, invalid: list[str]) -> dict:
    out = {
        "bench_run": RUN,
        "arm": ARM,
        "mode": MODE,
        "cluster": CLUSTER,
        "fixture": FX,
        "rep": REP,
        "db": DB,
        "started": datetime.now(UTC).isoformat(),
        "project_id": P,
        "organization_id": str(organization.id),
        "leftover_cleanup": dict(LEFTOVER_CLEANUP),
        "window": WINDOW,
        "body": _body(FILTERS) if MODE == "b1" else None,
        "effective": {
            "USER_LIST_PAGE_WALL_MS": getattr(ulm, "USER_LIST_PAGE_WALL_MS", None),
            "_USER_LIST_READ_SETTINGS": getattr(ulm, "_USER_LIST_READ_SETTINGS", None),
            "CLICKHOUSE_V2.CH25_DATABASE": dj_settings.CLICKHOUSE_V2.get("CH25_DATABASE"),
            "CLICKHOUSE_V2.CH25_HOST": dj_settings.CLICKHOUSE_V2.get("CH25_HOST"),
            "CLICKHOUSE_V2.CH25_HTTP_PORT": dj_settings.CLICKHOUSE_V2.get("CH25_HTTP_PORT"),
        },
        "requests": [],
        "cache_drop_errors": [],
    }
    if FIXTURES.get("organization_id") != ORG_ID or str(organization.id) != ORG_ID:
        invalid.append(f"org: fixtures {FIXTURES.get('organization_id')} / request org {organization.id} != {ORG_ID}")
    invalid.extend(_code_problems(out))
    return out


def _preamble(out: dict, invalid: list[str]) -> bool:
    """Target proof, server settings, parts. False if the target is not proven (the JSON is already written)."""

    _prove_target(out, invalid)
    if not out["target_proven"]:
        _write_final(out, invalid)
        print("walk", ARM, CLUSTER, FX, REP, "target not proven", invalid, flush=True)
        return False
    # Server setting for user default (harness HTTP, database=default, never attributed).
    out["use_query_condition_cache"] = _query_condition_cache()
    # No statement drops the query condition cache, so it must be off (else cold requests after r1 are partly warm).
    invalid.extend(_qcc_problems(out["use_query_condition_cache"], []))
    out["server_version"] = _ch(VERSION_SQL).strip()
    out["server_settings"] = _rows(SETTINGS_RECORD_SQL)
    out["profile_log"] = _profile_info()
    out["parts_before"] = _parts()
    invalid.extend(_parts_problems(out["parts_before"], "before"))
    _partial({k: v for k, v in out.items() if k != "requests"}, first=True)
    return True


def _warm_window() -> list[str]:
    anchor = datetime.fromisoformat(FIXTURES["anchor"].replace("Z", "+00:00"))
    return [_iso(anchor - timedelta(days=400)), _iso(anchor - timedelta(days=399))]


def _finish_walk(out: dict, invalid: list[str]) -> None:
    out["parts_after"] = _parts()
    invalid.extend(_parts_problems(out["parts_after"], "after"))
    invalid.extend(_parts_drift(out["parts_before"], out["parts_after"]))
    _write_final(out, invalid)
    print("walk", ARM, MODE, CLUSTER, FX, REP,
          [(r["phase"], r["status"], r["wall_ms"], r["rows"], round(r["sum_c123_us"] / 1000, 1)) for r in out["requests"]],
          "invalid", invalid, flush=True)
    assert not invalid, invalid


def _walk_b1(auth_client, organization) -> None:
    invalid: list[str] = []
    out = _base_out(organization, invalid)
    if not _preamble(out, invalid):
        pytest.fail(f"INVALID {invalid}")

    # One unrecorded request on an empty far-past window warms imports, Django and the pooled native
    # client without touching the fixture's partitions; then drop caches.
    warm_window = _warm_window()
    warmup, _ = _request(auth_client, _body(_compact(_filter_list(warm_window))), "warmup", text_chars=160)
    out["warmup"] = {k: warmup[k] for k in ("status", "wall_ms", "rows", "app_statement_count", "app_classes")}
    if warmup["status"] != 200:
        # A rejected warm-up moves the one-time setup into the cold request.
        invalid.append(f"warm-up HTTP {warmup['status']}")
    _drop_caches(out["cache_drop_errors"])
    if out["cache_drop_errors"]:
        invalid.append(f"cache drop errors: {out['cache_drop_errors']}")

    body = _body(FILTERS)
    cold_calls: list[dict] = []
    expected_ids = sorted(FIXTURES["expected_first_page_ids"][FX])
    for phase in ("cold", "warm"):
        rec, calls = _request(auth_client, body, phase, text_chars=(50_000 if REP == "r1" else 300))
        if phase == "cold":
            cold_calls = calls
        out["requests"].append(rec)
        _partial({"request": {k: v for k, v in rec.items() if k != "statements"}})
        _request_gates(rec, invalid, expected_rows=EXPECTED_ROWS[FX])
        invalid.extend(f"{phase}: {p}" for p in _qcc_problems(None, calls))
        invalid.extend(f"{phase}: {p}" for p in _seed_cte_problems(
            bool(rec["c1_has_seed_cte"]), phase, enforce=True))
        rec["row_ids_match_expected"] = sorted(rec["row_ids"]) == expected_ids

    # Outside every request window: EXPLAIN C1 x3 and the spans probe in every walk; rep r1 adds EXPLAIN C3 x3,
    # one plain C1 replay and EXPLAIN indexes = 1.
    r1 = REP == "r1"
    out["explain"], errs = _explain_block(
        cold_calls, out["profile_log"], c1_reps=EXPLAIN_REPS, c3_reps=(EXPLAIN_REPS if r1 else 0),
        replay=r1, indexes=r1, probe=True,
    )
    invalid.extend(errs)
    _finish_walk(out, invalid)


def _walk_ie(organization) -> None:
    invalid: list[str] = []
    out = _base_out(organization, invalid)
    ieu = _ie_modules()
    wt_root = os.path.realpath(os.path.join(WT, "futureagi")) + os.sep
    out["ie_module_file"] = os.path.realpath(ieu.__file__)
    out["ie_read_settings"] = getattr(ieu, "_READ_SETTINGS", None)
    if not out["ie_module_file"].startswith(wt_root):
        invalid.append(f"code: instant_eval_users imported from {out['ie_module_file']}, not {wt_root}")
    if not _preamble(out, invalid):
        pytest.fail(f"INVALID {invalid}")

    # Unrecorded warm-up on the empty far-past window (imports, Django, the pooled native client), then drop caches.
    warm_view = _ie_view(ieu, _warm_window())
    warmup, _ = _ie_request(ieu, warm_view, "warmup", text_chars=160)
    out["warmup"] = {k: warmup[k] for k in ("status", "wall_ms", "rows", "app_statement_count", "app_classes")}
    if warmup["status"] != 200:
        invalid.append(f"warm-up failed: {warmup.get('error_body')}")
    _drop_caches(out["cache_drop_errors"])
    if out["cache_drop_errors"]:
        invalid.append(f"cache drop errors: {out['cache_drop_errors']}")

    view = _ie_view(ieu, WINDOW)
    if not getattr(view, "in_sql", False):
        invalid.append("ie: view.in_sql is false (the unpaginated candidate statement is not the path under test)")
    cold_calls: list[dict] = []
    for phase in ("cold", "warm"):
        rec, calls = _ie_request(ieu, view, phase, text_chars=(50_000 if REP == "r1" else 300))
        if phase == "cold":
            cold_calls = calls
        out["requests"].append(rec)
        _partial({"request": {k: v for k, v in rec.items() if k != "statements"}})
        _ie_gates(rec, invalid)
        if rec.get("total") != EXPECTED_ROWS[FX]:
            invalid.append(f"{phase}: ie total {rec.get('total')!r}, expected {EXPECTED_ROWS[FX]} for fixture {FX}")
        invalid.extend(f"{phase}: {p}" for p in _qcc_problems(None, calls))
        # Recorded for the report; not a gate (the instant-eval statement may use a different C1 branch).
        rec["row_ids_match_expected"] = None

    ie_calls = [c for c in cold_calls if _cls(c["query"]) in ("C1", "other")]
    if ie_calls:
        out["spans_probe"] = _spans_probe(ie_calls[0], out["profile_log"])
        if out["spans_probe"].get("error"):
            invalid.append(f"spans probe: {out['spans_probe']['error']}"[:600])
    else:
        invalid.append("ie: no captured statement to probe")
    _finish_walk(out, invalid)


def test_users_remap_walk(auth_client, organization, workspace, monkeypatch):
    monkeypatch.setattr(AnalyticsQueryService, "execute_ch_query", _capturing_execute)
    Project.objects.create(
        id=uuid.UUID(P),
        name=f"users10979b {FX}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    if DRYRUN:
        # Before the seed: SQL only, on the empty schema.
        if MODE == "ie":
            _dry_run_ie()
        else:
            _dry_run(auth_client)
        return
    if MODE == "ie":
        _walk_ie(organization)
    else:
        _walk_b1(auth_client, organization)
