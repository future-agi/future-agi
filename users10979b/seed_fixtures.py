"""TH-10979 users remap bench fixture seeder (VM only, never in a PR).

Seeds the three cluster databases built by build_dbs.sh (u_empty, u_us, u_us_mp) with the
SAME fixture rows, generated once (same RNG seed as the earlier users floor bench, so the ids are
the same), inserted in the same batches and order:

  F-small (S): project P_S, 10 end users, 50 traces x 2 spans = 100 spans,
               2 sessions per user (20 sessions).
  F-large (L): project P_L, 2,000 end users, 50,000 traces x 4 spans =
               200,000 spans, 5 sessions per user (10,000 sessions), inserted
               in 8 batches; batch b holds every trace whose index is b mod 8,
               so every batch touches every day partition of the window and
               each day ends with several parts. Merges on spans were stopped
               by build_dbs.sh before any insert; nothing optimizes spans.

All spans lie in the UI's default 7D window, computed once here exactly as the
frontend computes it (start = anchor - 7 d floored to the UTC hour, end = the
next UTC midnight), with at least 30 min margin at the start and 10 min before
the anchor. The window is written to fixtures.json and the driver sends it
byte-identical on every request.

Row shapes reuse the repo:
  * spans through tracer.tests._ch_seed.seed_ch_spans(..., version_from_created_at=True)
    (production adapt() row shape);
  * trace_sessions through tracer.tests._ch_seed.seed_ch_trace_sessions;
  * end_users with the column list the real-schema ch25 Users tests insert
    (project_id, end_user_id, organization_id, user_id, user_id_type, first_seen);
    there is no repo helper for that table;
  * remap rows exactly as tracer/management/commands/ch25_build_id_remap.py
    builds them: (old_id = the id carried on spans, new_id =
    deterministic_end_user_id / deterministic_trace_session_id of the natural
    key, version = one timestamp), its _REMAP_COLUMNS, client.insert.
    User ids and session names are unique per project, so no fixture group
    consolidates: every fixture user and session is its own survivor.

u_us and u_us_mp additionally get the SAME background noise for OTHER (non-fixture) org/project
ids: 282,582 end_user_id_remap rows and 685,601 trace_session_id_remap rows (the US prod counts),
shaped as the build command shapes them (uuid4 old_id, deterministic new_id); every 10th noise
user and every 1000th noise session has a second old id in the same group (many-to-one). No
spans, end_users or trace_sessions rows for the noise.

Remap part layouts (the only difference between u_us and u_us_mp):
  u_empty, u_us  both remap tables get OPTIMIZE TABLE ... FINAL -> exactly ONE active part each.
  u_us_mp        SYSTEM STOP MERGES on both remap tables (also issued here, beside build_dbs.sh), the
                 SAME rows (fixture rows then noise rows, in one list per table) inserted in 20 batches
                 (row i goes to batch i mod 20, so every batch holds fixture and noise rows), and NO
                 OPTIMIZE -> at least 20 active parts per remap table, gated and recorded.
The multi-part layout is a stand-in for prod's (unknown); rule.txt labels the H4 results accordingly.

After the OPTIMIZEs the seed waits for a quiet period (6 consecutive samples 5 s apart with no running
merge and an unchanged active-part snapshot of every table in all three databases, MV targets included;
STOP after 600 s), and it proves from SQL: per-project span/trace/user/session counts, end_users /
trace_sessions / remap row counts, one active part per remap table in u_empty/u_us, >= 20 in u_us_mp,
an identical spans part layout per day in all three databases, and the same active-part snapshot after
the proof reads as at the end of the quiet period.

Every ClickHouse statement goes to 127.0.0.1:18123 (the test sidecar).
Usage (from futureagi/): python seed_fixtures.py <out.json>

SQL dry run (SEED_DRYRUN=1, run_all.sh step sql_dryrun, after build_dbs.sh and
before the real seed): against the already built, EMPTY databases it runs the
same reads, the same SYSTEM STOP MERGES and the same OPTIMIZE statements through the same SQL
builders in the same order, skips every INSERT (no rows are generated into the database),
and requires every count to be 0 and every grouped read to be empty. Any
ClickHouse error exits non-zero (q() raises SystemExit). <out.json> then
receives the executed statements and their raw results, never fixtures.json.
"""

import json
import os
import random
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import requests

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
import django  # noqa: E402

django.setup()

import clickhouse_connect  # noqa: E402

from tracer.management.commands.ch25_build_id_remap import _REMAP_COLUMNS  # noqa: E402
from tracer.services.clickhouse.v2.deterministic_id import (  # noqa: E402
    deterministic_end_user_id,
    deterministic_trace_session_id,
)
from tracer.tests._ch_seed import seed_ch_spans, seed_ch_trace_sessions  # noqa: E402

CH_HOST, CH_PORT = "127.0.0.1", 18123
CH = f"http://{CH_HOST}:{CH_PORT}/"
DBS = ("u_empty", "u_us", "u_us_mp")
NOISE_DBS = ("u_us", "u_us_mp")
MP_DB = "u_us_mp"
MP_BATCHES = 20
MP_MIN_PARTS = 20
# Fixed ids shared with the driver (test_zz_users10979b.py ORG_ID; projects come from fixtures.json).
ORG = "10979000-0000-4000-8000-0000000000aa"
PROJECTS = {"S": "10979000-0000-4000-8000-000000000001", "L": "10979000-0000-4000-8000-000000000002"}
SHAPES = {
    "S": {"users": 10, "traces": 50, "spans_per_trace": 2, "sessions_per_user": 2, "batches": 1},
    "L": {"users": 2000, "traces": 50_000, "spans_per_trace": 4, "sessions_per_user": 5, "batches": 8},
}
# The page the driver must receive for B1 (page_size 25): F-small has 10 users, F-large 2,000.
EXPECTED_ROWS = {"S": 10, "L": 25}
PAGE_SIZE = 25
SERVICE = "users10979-svc"
NOISE_EU_ROWS = 282_582
NOISE_TS_ROWS = 685_601
NOISE_PROJECTS = 500
NOISE_ORGS = 100
NOISE_BATCH = 100_000
REMAP_TABLES = ("end_user_id_remap", "trace_session_id_remap")
TABLES = ("spans", "end_users", "trace_sessions", "end_user_id_remap", "trace_session_id_remap")
EU_COLUMNS = ["project_id", "end_user_id", "organization_id", "user_id", "user_id_type", "first_seen"]
MERGE_SETTLE_S = 600
SETTLE_SAMPLES = 6
SETTLE_INTERVAL_S = 5
DRYRUN = os.environ.get("SEED_DRYRUN", "") == "1"
# SEED_DRYRUN=1 only: every statement sent through q(), with its raw result or error.
EXECUTED = []


def q(sql):
    # Harness statements run with current_database = default, so the driver's
    # query_log attribution (current_database = cluster db) never counts them.
    r = requests.post(CH, params={"database": "default"}, data=sql.encode(), timeout=600)
    if DRYRUN:
        EXECUTED.append({"sql": sql, "http_status": r.status_code, "result": r.text[:2000]})
    if r.status_code != 200:
        raise SystemExit(f"STOP ClickHouse {r.status_code}: {r.text[:500]}")
    return r.text


def rows(sql):
    return [json.loads(x) for x in q(sql + " FORMAT JSONEachRow").splitlines() if x]


# The seed's own ClickHouse statements, defined once; the real seed and the dry run use these.
# No aggregate is aliased with the name of a column referenced in the same SELECT (ClickHouse 25.3
# Code 184 ILLEGAL_AGGREGATION).
CURRENT_DATABASE_SQL = "SELECT currentDatabase()"


def count_sql(db, table):
    return f"SELECT count() FROM {db}.{table}"


def spans_by_project_sql(db):
    return (
        "SELECT toString(project_id) AS pid, count() AS n_spans, uniqExact(trace_id) AS n_traces, "
        "uniqExact(end_user_id) AS n_users, uniqExact(trace_session_id) AS n_sessions, "
        "toString(min(start_time)) AS oldest, toString(max(start_time)) AS newest "
        f"FROM {db}.spans GROUP BY project_id ORDER BY project_id"
    )


def end_users_sql(db):
    return (
        "SELECT toString(project_id) AS pid, count() AS n_rows, uniqExact(end_user_id) AS n_users "
        f"FROM {db}.end_users FINAL WHERE organization_id = toUUID('{ORG}') AND is_deleted = 0 "
        "GROUP BY project_id ORDER BY project_id"
    )


def trace_sessions_sql(db):
    return (
        "SELECT toString(project_id) AS pid, count() AS n_rows "
        f"FROM {db}.trace_sessions FINAL GROUP BY project_id ORDER BY project_id"
    )


def remap_sql(db, table):
    return f"SELECT count() AS n_rows, uniqExact(new_id) AS n_groups FROM {db}.{table} FINAL"


def optimize_sql(db, table):
    return f"OPTIMIZE TABLE {db}.{table} FINAL"


def stop_merges_sql(db, table):
    return f"SYSTEM STOP MERGES {db}.{table}"


def parts_by_day_sql(db):
    return (
        "SELECT partition, count() AS part_count, sum(rows) AS part_rows FROM system.parts "
        f"WHERE database = '{db}' AND table = 'spans' AND active GROUP BY partition ORDER BY partition"
    )


def parts_by_table_sql(db):
    names = ", ".join(f"'{t}'" for t in TABLES)
    return (
        "SELECT table, count() AS part_count, sum(rows) AS part_rows FROM system.parts "
        f"WHERE database = '{db}' AND active AND table IN ({names}) GROUP BY table ORDER BY table"
    )


def merges_sql():
    names = ", ".join(f"'{d}'" for d in DBS)
    return f"SELECT count() AS n FROM system.merges WHERE database IN ({names})"


def all_parts_sql():
    # Every table of all dbs (MV targets included), for the merge-settle quiet check.
    names = ", ".join(f"'{d}'" for d in DBS)
    return (
        "SELECT database, table, count() AS part_count, sum(rows) AS part_rows FROM system.parts "
        f"WHERE database IN ({names}) AND active GROUP BY database, table ORDER BY database, table"
    )


def iso(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def ui_window(now):
    """The frontend's default "Past 7D" window (timeWindowPresets.observePresetDateFilter).

    start = now - 7 d floored to the UTC hour; end = the next midnight (UTC on the VM).
    """
    start = (now - timedelta(days=7)).replace(minute=0, second=0, microsecond=0)
    end = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
    return start, end


def uuid4(rng):
    return uuid.UUID(int=rng.getrandbits(128), version=4)


def build_fixture(fx, anchor, window_start, rng):
    """One fixture's rows: users, sessions, remap rows and span batches (dicts for adapt())."""

    shape = SHAPES[fx]
    project = PROJECTS[fx]
    n_users, n_traces = shape["users"], shape["traces"]
    spt, spu, n_batches = shape["spans_per_trace"], shape["sessions_per_user"], shape["batches"]
    users = []
    for i in range(n_users):
        users.append({"end_user_id": str(uuid4(rng)), "user_id": f"u10979-{fx.lower()}-{i:05d}"})
    sessions = {}
    for i in range(n_users):
        for s in range(spu):
            sessions[(i, s)] = {
                "id": str(uuid4(rng)),
                "name": f"u10979-{fx.lower()}-sess-{i:05d}-{s}",
                "first_seen": None,
            }
    lo = window_start + timedelta(minutes=30)
    hi = anchor - timedelta(minutes=10)
    width_s = (hi - lo).total_seconds()
    batches = [[] for _ in range(n_batches)]
    user_first, user_last = {}, {}
    for k in range(n_traces):
        start = lo + timedelta(seconds=(k + 0.5) * width_s / n_traces)
        start = start.replace(microsecond=(start.microsecond // 1000) * 1000)
        ui = k % n_users
        si = (k // n_users) % spu
        session = sessions[(ui, si)]
        user = users[ui]
        trace_id = str(uuid4(rng))
        root_id = f"{rng.getrandbits(64):016x}"
        version_at = start + timedelta(seconds=3)
        for j in range(spt):
            span_id = root_id if j == 0 else f"{rng.getrandbits(64):016x}"
            s_start = start + timedelta(milliseconds=100 * j)
            s_end = start + timedelta(seconds=2) if j == 0 else s_start + timedelta(seconds=1)
            batches[k % n_batches].append(
                {
                    "id": span_id,
                    "trace_id": trace_id,
                    "project_id": project,
                    "org_id": ORG,
                    "parent_span_id": None if j == 0 else root_id,
                    "name": "users10979-root" if j == 0 else f"users10979-llm-{j}",
                    "observation_type": "chain" if j == 0 else "llm",
                    "status": "OK",
                    "start_time": s_start,
                    "end_time": s_end,
                    "latency_ms": int((s_end - s_start).total_seconds() * 1000),
                    "model": "" if j == 0 else "gpt-4o",
                    "provider": "" if j == 0 else "openai",
                    "prompt_tokens": 0 if j == 0 else 30,
                    "completion_tokens": 0 if j == 0 else 20,
                    "total_tokens": 0 if j == 0 else 50,
                    "cost": 0.0 if j == 0 else 0.001,
                    "input": "",
                    "output": "",
                    "resource_attributes": {"service.name": SERVICE},
                    "end_user_id": user["end_user_id"],
                    "trace_session_id": session["id"],
                    # _version := created_at in ns (one version per span).
                    "created_at": version_at,
                    "updated_at": version_at,
                }
            )
        user_first.setdefault(ui, start)
        user_last[ui] = start + timedelta(seconds=2)
        if session["first_seen"] is None:
            session["first_seen"] = start
    for i, user in enumerate(users):
        user["first_seen"] = user_first[i]
        user["last_active"] = user_last[i]
    # C1 orders by last_active DESC (max span end_time); every user's newest root end is distinct.
    ranked = sorted(users, key=lambda u: u["last_active"], reverse=True)
    expected_page = [u["end_user_id"] for u in ranked[:PAGE_SIZE]]
    return {
        "project": project,
        "users": users,
        "sessions": list(sessions.values()),
        "batches": batches,
        "expected_first_page_ids": sorted(expected_page),
        "n_spans": sum(len(b) for b in batches),
    }


def fixture_rows(fixtures, version_at):
    eu_rows, ts_ns, eu_remap, ts_remap = [], [], [], []
    for fx in ("S", "L"):
        f = fixtures[fx]
        for u in f["users"]:
            eu_rows.append([f["project"], u["end_user_id"], ORG, u["user_id"], None, u["first_seen"]])
            new_id = deterministic_end_user_id(f["project"], ORG, u["user_id"], None)
            eu_remap.append([u["end_user_id"], str(new_id), version_at])
        for s in f["sessions"]:
            ts_ns.append(
                SimpleNamespace(project_id=f["project"], id=s["id"], name=s["name"], created_at=s["first_seen"])
            )
            new_id = deterministic_trace_session_id(f["project"], s["name"])
            ts_remap.append([s["id"], str(new_id), version_at])
    return eu_rows, ts_ns, eu_remap, ts_remap


def noise_rows(rng, version_at):
    """Background remap rows for other tenants, shaped as ch25_build_id_remap writes them."""

    def project(k):
        p = k % NOISE_PROJECTS
        return f"20979000-0000-4000-8000-{p:012x}", f"30979000-0000-4000-8000-{p % NOISE_ORGS:012x}"

    eu, k = [], 0
    while len(eu) < NOISE_EU_ROWS:
        proj, org = project(k)
        new_id = str(deterministic_end_user_id(proj, org, f"noise-user-{k}", None))
        eu.append([str(uuid4(rng)), new_id, version_at])
        if k % 10 == 9 and len(eu) < NOISE_EU_ROWS:
            eu.append([str(uuid4(rng)), new_id, version_at])
        k += 1
    ts, k = [], 0
    while len(ts) < NOISE_TS_ROWS:
        proj, _org = project(k)
        new_id = str(deterministic_trace_session_id(proj, f"noise-session-{k}"))
        ts.append([str(uuid4(rng)), new_id, version_at])
        if k % 1000 == 999 and len(ts) < NOISE_TS_ROWS:
            ts.append([str(uuid4(rng)), new_id, version_at])
        k += 1
    return eu, ts


def main(out):
    if not DRYRUN:
        seed(out)
        return
    # Dry run: the executed statements (and the error, if any) are written even when a statement fails.
    record = {"dry_run": True, "statements": EXECUTED, "error": None}
    try:
        seed(out=None)
    except BaseException as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"[:2000]
        raise
    finally:
        with open(out, "w") as fh:
            json.dump(record, fh, indent=1, default=str)
    print("SEED SQL DRY RUN OK", len(EXECUTED), "statements", flush=True)


def seed(out):
    t_start = time.monotonic()
    anchor = datetime.now(UTC).replace(microsecond=0)
    window_start, window_end = ui_window(anchor)
    rng = random.Random(10979)
    fixtures = {fx: build_fixture(fx, anchor, window_start, rng) for fx in ("S", "L")}
    for fx, f in fixtures.items():
        shape = SHAPES[fx]
        if f["n_spans"] != shape["traces"] * shape["spans_per_trace"]:
            raise SystemExit(f"STOP {fx}: generator produced {f['n_spans']} spans")
        times = [s["start_time"] for b in f["batches"] for s in b]
        if not (window_start + timedelta(minutes=1) <= min(times) and max(times) <= anchor - timedelta(minutes=1)):
            raise SystemExit(f"STOP {fx}: a span falls outside the window margin")
    eu_rows, ts_ns, eu_remap, ts_remap = fixture_rows(fixtures, anchor)
    noise_eu, noise_ts = ([], []) if DRYRUN else noise_rows(rng, anchor)
    print("generated in", round(time.monotonic() - t_start, 1), "s; noise", len(noise_eu), len(noise_ts), flush=True)

    for db in DBS:
        for table in TABLES:
            if q(count_sql(db, table)).strip() != "0":
                raise SystemExit(f"STOP {db}.{table} is not empty before seeding")
        if db == MP_DB:
            # build_dbs.sh stopped these already; repeated (idempotent) so the dry run exercises the statement
            # and a restarted server cannot silently merge the 20 batches.
            for table in REMAP_TABLES:
                q(stop_merges_sql(db, table))
        client = clickhouse_connect.get_client(
            host=CH_HOST, port=CH_PORT, username="default", password="", database=db,
            send_receive_timeout=600,
        )
        try:
            bound = client.command(CURRENT_DATABASE_SQL)
            if DRYRUN:
                EXECUTED.append({"sql": f"clickhouse_connect database={db}: {CURRENT_DATABASE_SQL}", "result": bound})
            if bound != db:
                raise SystemExit(f"STOP client is not bound to {db}")
            if not DRYRUN:
                t0 = time.monotonic()
                client.insert("end_users", eu_rows, column_names=EU_COLUMNS)
                seed_ch_trace_sessions(ts_ns, client=client)
                if db != MP_DB:
                    client.insert("end_user_id_remap", eu_remap, column_names=list(_REMAP_COLUMNS))
                    client.insert("trace_session_id_remap", ts_remap, column_names=list(_REMAP_COLUMNS))
                for fx in ("S", "L"):
                    for batch in fixtures[fx]["batches"]:
                        seed_ch_spans(batch, client=client, version_from_created_at=True)
                if db in NOISE_DBS and db != MP_DB:
                    for table, noise in (("end_user_id_remap", noise_eu), ("trace_session_id_remap", noise_ts)):
                        for i in range(0, len(noise), NOISE_BATCH):
                            client.insert(table, noise[i:i + NOISE_BATCH], column_names=list(_REMAP_COLUMNS))
                if db == MP_DB:
                    # The same rows as u_us (fixture rows, then noise), in MP_BATCHES inserts; row i goes to
                    # batch i mod MP_BATCHES so every batch (= one part, merges stopped) holds both kinds.
                    for table, fixture_part, noise in (
                        ("end_user_id_remap", eu_remap, noise_eu),
                        ("trace_session_id_remap", ts_remap, noise_ts),
                    ):
                        combined = fixture_part + noise
                        for b in range(MP_BATCHES):
                            client.insert(table, combined[b::MP_BATCHES], column_names=list(_REMAP_COLUMNS))
                print(db, "inserted in", round(time.monotonic() - t0, 1), "s", flush=True)
        finally:
            client.close()
        # u_empty and u_us: the remap tables are read with FINAL, so their part count is part of H4; one merged
        # part each keeps it fixed. u_us_mp keeps its batches as parts (no OPTIMIZE).
        if db != MP_DB:
            for table in REMAP_TABLES:
                q(optimize_sql(db, table))

    # Let the MV targets fed by the span inserts finish merging before any walk measures. One zero sample of
    # system.merges is not enough (the pool may not have scheduled a merge yet): require SETTLE_SAMPLES
    # consecutive samples SETTLE_INTERVAL_S apart with no running merge AND an unchanged active-part snapshot
    # of every table in all dbs (a quiet period of (SETTLE_SAMPLES - 1) x SETTLE_INTERVAL_S).
    settle_start = time.monotonic()
    deadline = settle_start + MERGE_SETTLE_S
    streak, n_samples, last_snap = 0, 0, None
    first_snap = None
    while True:
        n = int(rows(merges_sql())[0]["n"])
        snap = rows(all_parts_sql())
        n_samples += 1
        if first_snap is None:
            first_snap = snap
        if n != 0:
            streak = 0
        elif snap == last_snap:
            streak += 1
        else:
            streak = 1
        last_snap = snap
        if streak >= SETTLE_SAMPLES:
            settled = round(time.monotonic() - settle_start, 1)
            break
        if time.monotonic() > deadline:
            raise SystemExit(
                f"STOP merges/parts not quiet for {SETTLE_SAMPLES} consecutive samples within {MERGE_SETTLE_S} s "
                f"(last sample: {n} merges running, streak {streak})"
            )
        time.sleep(SETTLE_INTERVAL_S)

    proofs = {}
    for db in DBS:
        proofs[db] = {
            "spans_by_project": rows(spans_by_project_sql(db)),
            "end_users": rows(end_users_sql(db)),
            "trace_sessions": rows(trace_sessions_sql(db)),
            "remap": {t: rows(remap_sql(db, t)) for t in REMAP_TABLES},
            "parts_by_day": rows(parts_by_day_sql(db)),
            "parts_by_table": rows(parts_by_table_sql(db)),
        }
    if DRYRUN:
        for db, p in proofs.items():
            nonempty = [k for k in ("spans_by_project", "end_users", "trace_sessions", "parts_by_day", "parts_by_table") if p[k]]
            remap_rows = {t: int(r[0]["n_rows"]) for t, r in p["remap"].items()}
            if nonempty or any(remap_rows.values()):
                raise SystemExit(f"STOP {db}: dry-run reads returned rows on empty tables: {nonempty} {remap_rows}")
            print(db, "dry run reads empty", flush=True)
        return

    problems = []
    remap_parts = {}
    for db, p in proofs.items():
        by_pid = {r["pid"]: r for r in p["spans_by_project"]}
        eu_by_pid = {r["pid"]: r for r in p["end_users"]}
        ts_by_pid = {r["pid"]: r for r in p["trace_sessions"]}
        for fx, f in fixtures.items():
            shape = SHAPES[fx]
            got = by_pid.get(f["project"], {})
            want = {
                "n_spans": shape["traces"] * shape["spans_per_trace"],
                "n_traces": shape["traces"],
                "n_users": shape["users"],
                "n_sessions": shape["users"] * shape["sessions_per_user"],
            }
            for key, value in want.items():
                if int(got.get(key, -1)) != value:
                    problems.append(f"{db} {fx} spans {key} {got.get(key)} != {value}")
            if int(eu_by_pid.get(f["project"], {}).get("n_users", -1)) != shape["users"]:
                problems.append(f"{db} {fx} end_users {eu_by_pid.get(f['project'])}")
            if int(ts_by_pid.get(f["project"], {}).get("n_rows", -1)) != shape["users"] * shape["sessions_per_user"]:
                problems.append(f"{db} {fx} trace_sessions {ts_by_pid.get(f['project'])}")
        if set(by_pid) != set(PROJECTS.values()):
            problems.append(f"{db} spans hold projects {sorted(by_pid)}")
        want_remap = {
            "end_user_id_remap": len(eu_remap) + (len(noise_eu) if db in NOISE_DBS else 0),
            "trace_session_id_remap": len(ts_remap) + (len(noise_ts) if db in NOISE_DBS else 0),
        }
        for table, n in want_remap.items():
            got_n = int(p["remap"][table][0]["n_rows"])
            if got_n != n:
                problems.append(f"{db} {table} FINAL rows {got_n} != {n}")
        parts = {r["table"]: int(r["part_count"]) for r in p["parts_by_table"]}
        remap_parts[db] = {t: parts.get(t) for t in REMAP_TABLES}
        for table in REMAP_TABLES:
            if db == MP_DB:
                if (parts.get(table) or 0) < MP_MIN_PARTS:
                    problems.append(f"{db} {table} has {parts.get(table)} active parts, expected >= {MP_MIN_PARTS}")
            elif parts.get(table) != 1:
                problems.append(f"{db} {table} has {parts.get(table)} active parts after OPTIMIZE FINAL, expected 1")
    layout = {db: [(r["partition"], int(r["part_count"]), int(r["part_rows"])) for r in p["parts_by_day"]] for db, p in proofs.items()}
    if not (layout["u_empty"] == layout["u_us"] == layout[MP_DB]):
        problems.append(f"spans part layout differs between clusters: {layout}")
    # Still quiet after the proof reads (same statement as the settle loop, so the dry run covers it).
    final_snap = rows(all_parts_sql())
    if final_snap != last_snap:
        problems.append("active parts changed after the merge settle (a merge ran during the proofs)")
    if problems:
        raise SystemExit("STOP seed proof failed: " + "; ".join(problems))

    result = {
        "anchor": iso(anchor),
        "window": [iso(window_start), iso(window_end)],
        "organization_id": ORG,
        "projects": dict(PROJECTS),
        "shapes": SHAPES,
        "expected_rows": EXPECTED_ROWS,
        "expected_first_page_ids": {fx: f["expected_first_page_ids"] for fx, f in fixtures.items()},
        "fixture_remap_rows": {"end_user_id_remap": len(eu_remap), "trace_session_id_remap": len(ts_remap)},
        "noise_dbs": list(NOISE_DBS),
        "noise_remap_rows": {"end_user_id_remap": len(noise_eu), "trace_session_id_remap": len(noise_ts)},
        "mp": {"db": MP_DB, "batches": MP_BATCHES, "min_parts": MP_MIN_PARTS},
        "remap_active_parts": remap_parts,
        "merges_settled_after_s": settled,
        "merge_settle": {
            "rule": f"{SETTLE_SAMPLES} consecutive samples {SETTLE_INTERVAL_S} s apart: 0 merges and an unchanged "
            "active-part snapshot of every table in all dbs",
            "samples_taken": n_samples,
            "parts_first_sample": first_snap,
            "parts_settled": last_snap,
        },
        "seed_seconds": round(time.monotonic() - t_start, 1),
        "proofs": proofs,
    }
    with open(out, "w") as fh:
        json.dump(result, fh, indent=1, default=str)
    for db, p in proofs.items():
        print(db, "spans", p["spans_by_project"], "remap", p["remap"], "parts", p["parts_by_table"], flush=True)
        print(db, "parts_by_day", p["parts_by_day"], flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
