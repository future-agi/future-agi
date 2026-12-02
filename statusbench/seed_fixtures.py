"""TH-8459 status-seed bench fixture seeder (VM only, never in a PR).

Seeds the five fixture databases built by build_dbs.sh through the repo's own
test seeder ``tracer.tests._ch_seed.seed_ch_spans`` (the production ``adapt()``
row shape), with ``version_from_created_at=True`` so each row's ``_version`` is
its ``created_at`` in epoch nanoseconds. No hand-written span INSERT.

One project P, one service_name, observation_type 'llm', every span its own
root trace, latency_ms 1000 on every version (so the control request
``status = ERROR AND latency > 500`` selects exactly the latest-ERROR set).
ANCHOR is a whole second (now, truncated) written once; every span sits at
least 18 s inside its fixture's request window.

  S (sb_s) as carrybench S: 2,400 OK spans every 36 s over the newest 24 h,
     26 ERROR spans evenly over the same 24 h, nothing older. Two of the 26
     have an older OK version (latest ERROR: returned). Two extra spans have an
     older ERROR version and a latest OK version (not returned). Window 7 d.
  C (sb_c) the same 26 ERROR spans and 4 flip spans as S (same ids and
     timestamps), no OK spans. Window 7 d.
  G (sb_g) as carrybench G: 26 ERROR spans over 30 days, each with 50 OK spans
     at -588 s .. +588 s around it, no flips. Window 31 d.
  D (sb_d) dense: 20,000 spans one every 4.319 s over the newest 24 h, every
     5th ERROR (4,000 ERROR), no flips. Window 7 d.
  M (sb_m) mixed density over a 7 d window: 10,070 OK spans one every 60 s;
     120 ERROR spans one every 180 s in the newest 6 h; none from 6 h to 79 h
     back (a 73 h ERROR-free stretch, more than 3 days); 30 older ERROR spans
     evenly from 79 h to about 164 h back. No flips.

Older versions are inserted in their own statement, before the latest
versions, after build_dbs.sh stopped merges on each spans table, so both
versions stay physically present (an insert block is collapsed on insert).
Afterwards it proves from SQL alone (argMax over _version, independent of the
app) that the latest-ERROR id set equals the expected set, that the latest
ERROR-with-latency-above-500 set equals it too, that every flip id holds
exactly 2 physical rows, and that ids are unique per logical span.

SEED_DRYRUN=1 (run_all.sh step sql_dryrun_seed, on the EMPTY databases): runs
every read below once (with the generator's real id lists) and the eval-logger
CREATE TABLE IF NOT EXISTS (so the dry walks find the table the walks use),
inserts nothing, and requires every count to be 0 and every row list empty.

Every ClickHouse statement goes to 127.0.0.1:18123 (the test sidecar): reads
through HTTP with database=default (never attributed to a walk); inserts and
the eval-logger DDL through clickhouse-connect bound to the fixture database.
SQL rule: no alias equals a column name (aggregates are aliased s, d, l, n,
n_rows, n_ids, part_count, part_rows, partition_count, oldest, newest).

Usage: python seed_fixtures.py <out.json>
"""

import json
import os
import sys
from datetime import UTC, datetime, timedelta

import requests

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")
import django  # noqa: E402

django.setup()

import clickhouse_connect  # noqa: E402

from tracer.tests._ch_seed import (  # noqa: E402
    _ensure_ch_eval_logger_table,
    seed_ch_spans,
)

CH_HOST, CH_PORT = "127.0.0.1", 18123
CH = f"http://{CH_HOST}:{CH_PORT}/"
P = "00000000-0000-4000-8000-000000005342"
SERVICE = "statusbench-svc"
DBS = {"S": "sb_s", "C": "sb_c", "G": "sb_g", "D": "sb_d", "M": "sb_m"}
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
LATENCY_MS = 1000
LATENCY_GT_MS = 500
DRY = os.environ.get("SEED_DRYRUN", "") == "1"
LOG: list[dict] = []


def q(sql):
    # Harness reads run with current_database = default, so the driver's
    # query_log attribution (current_database = fixture db) never counts them.
    r = requests.post(CH, params={"database": "default"}, data=sql.encode(), timeout=300)
    LOG.append({"sql": sql[:600], "http_status": r.status_code, "result": r.text[:300]})
    if r.status_code != 200:
        raise SystemExit(f"STOP ClickHouse {r.status_code}: {r.text[:800]} (sql: {sql[:300]})")
    return r.text


def rows(sql):
    return [json.loads(x) for x in q(sql + " FORMAT JSONEachRow").splitlines() if x]


def iso(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def span(kind, n, start, status, version):
    """One logical span version. kind: 2-hex class code; n: ordinal.

    Both versions of a flip share every collapse-key column (project_id,
    observation_type, service_name, start_time/hour, trace_id, id); only status
    and created_at (hence _version) differ.
    """
    sid = f"{kind}{n:014x}"
    return {
        "id": sid,
        "trace_id": f"00000000-0000-4000-8000-{kind}{n:010x}",
        "project_id": P,
        "parent_span_id": None,
        "name": "statusbench-llm",
        "observation_type": "llm",
        "status": status,
        "start_time": start,
        "end_time": start + timedelta(seconds=1),
        "latency_ms": LATENCY_MS,
        "model": "gpt-4o",
        "provider": "openai",
        "input": "",
        "output": "",
        "resource_attributes": {"service.name": SERVICE},
        # _version := created_at in ns; older version 1 s, latest 2 s after start.
        "created_at": start + timedelta(seconds=version),
        "updated_at": start + timedelta(seconds=version),
    }


def error_set(anchor):
    """The 26 ERROR spans and 4 flip spans shared by S and C (carrybench generator)."""
    step = 86400 / 26
    older, latest, flip_in, flip_out = [], [], [], []
    for j in range(26):
        start = anchor - timedelta(seconds=(j + 0.5) * step) + timedelta(seconds=7)
        s = span("e0", j, start, "ERROR", 2)
        latest.append(s)
        if j in (3, 17):
            older.append(span("e0", j, start, "OK", 1))
            flip_in.append(s["id"])
    for k, j in enumerate((5, 20)):
        start = anchor - timedelta(seconds=(j + 0.5) * step) + timedelta(seconds=900)
        older.append(span("f1", k, start, "ERROR", 1))
        s = span("f1", k, start, "OK", 2)
        latest.append(s)
        flip_out.append(s["id"])
    return older, latest, flip_in, flip_out


def build(name, anchor):
    """Returns (older, latest, flip_in, flip_out, window)."""
    older, latest, flip_in, flip_out = [], [], [], []
    if name in ("S", "C"):
        older, latest, flip_in, flip_out = error_set(anchor)
        if name == "S":
            for i in range(2400):
                latest.append(span("a0", i, anchor - timedelta(seconds=(i + 0.5) * 36), "OK", 2))
        window = (anchor - 7 * DAY, anchor)
    elif name == "G":
        step = 30 * 86400 / 26
        for j in range(26):
            center = anchor - timedelta(seconds=(j + 0.5) * step)
            latest.append(span("e0", j, center, "ERROR", 2))
            for k in range(50):
                offset = -600 + (k + 0.5) * 24
                latest.append(span("a0", j * 50 + k, center + timedelta(seconds=offset), "OK", 2))
        window = (anchor - 31 * DAY, anchor)
    elif name == "D":
        for i in range(20000):
            start = anchor - timedelta(milliseconds=18000 + i * 4319)
            if i % 5 == 0:
                latest.append(span("e0", i, start, "ERROR", 2))
            else:
                latest.append(span("a0", i, start, "OK", 2))
        window = (anchor - 7 * DAY, anchor)
    elif name == "M":
        for i in range(10070):
            latest.append(span("a0", i, anchor - timedelta(seconds=30 + i * 60), "OK", 2))
        for j in range(120):
            latest.append(span("e0", j, anchor - timedelta(seconds=47 + j * 180), "ERROR", 2))
        older_step = (88 * 3600) / 30
        for k in range(30):
            start = anchor - 79 * HOUR - timedelta(seconds=13 + k * older_step)
            latest.append(span("e1", k, start, "ERROR", 2))
        window = (anchor - 7 * DAY, anchor)
    else:
        raise SystemExit(f"STOP unknown fixture {name}")
    return older, latest, sorted(flip_in), sorted(flip_out), window


def expected_order(latest):
    """Latest-ERROR ids newest first (start_time DESC, id DESC): the published order."""
    errs = [s for s in latest if s["status"] == "ERROR"]
    errs.sort(key=lambda s: (s["start_time"], s["id"]), reverse=True)
    return [s["id"] for s in errs]


def truth_sql(db):
    return (
        f"SELECT id FROM (SELECT id, argMax(status, _version) AS s, argMax(is_deleted, _version) AS d "
        f"FROM {db}.spans WHERE project_id = toUUID('{P}') GROUP BY id) "
        "WHERE lowerUTF8(s) = 'error' AND d = 0 ORDER BY id"
    )


def truth_latency_sql(db):
    return (
        f"SELECT id FROM (SELECT id, argMax(status, _version) AS s, argMax(is_deleted, _version) AS d, "
        f"argMax(latency_ms, _version) AS l FROM {db}.spans WHERE project_id = toUUID('{P}') GROUP BY id) "
        f"WHERE lowerUTF8(s) = 'error' AND d = 0 AND l > {LATENCY_GT_MS} ORDER BY id"
    )


def shape_sql(db):
    return (
        f"SELECT count() AS n_rows, uniqExact(id) AS n_ids, min(start_time) AS oldest, max(start_time) AS newest "
        f"FROM {db}.spans WHERE project_id = toUUID('{P}')"
    )


def parts_sql(db):
    return (
        "SELECT count() AS part_count, sum(rows) AS part_rows, uniqExact(partition) AS partition_count "
        f"FROM system.parts WHERE database = '{db}' AND table = 'spans' AND active"
    )


def merges_sql(db):
    return f"SELECT count() AS n FROM system.merges WHERE database = '{db}' AND table = 'spans'"


def flips_sql(db, flips):
    id_list = ", ".join(f"'{i}'" for i in flips)
    return f"SELECT id, count() AS n FROM {db}.spans WHERE id IN ({id_list}) GROUP BY id"


def main(out):
    anchor = datetime.now(UTC).replace(microsecond=0)
    result = {
        "dry_run": DRY,
        "anchor": iso(anchor),
        "project_id": P,
        "service_name": SERVICE,
        "latency_gt_ms": LATENCY_GT_MS,
        "fixtures": {},
    }
    for name, db in DBS.items():
        older, latest, flip_in, flip_out, window = build(name, anchor)
        times = [s["start_time"] for s in latest]
        if not (window[0] + timedelta(seconds=18) <= min(times) and max(times) <= window[1] - timedelta(seconds=18)):
            raise SystemExit(f"STOP {name}: a span falls within 18 s of the window edge")
        ids = [s["id"] for s in latest]
        if len(set(ids)) != len(ids):
            raise SystemExit(f"STOP {name}: generator produced duplicate ids")
        order = expected_order(latest)
        expected = sorted(order)
        if q(f"SELECT count() FROM {db}.spans").strip() != "0":
            raise SystemExit(f"STOP {db}.spans is not empty before seeding")
        client = clickhouse_connect.get_client(
            host=CH_HOST, port=CH_PORT, username="default", password="", database=db
        )
        n_old = n_new = 0
        try:
            current = client.command("SELECT currentDatabase()")
            LOG.append({"sql": f"clickhouse_connect database={db}: SELECT currentDatabase()", "result": current})
            if current != db:
                raise SystemExit(f"STOP client is not bound to {db}")
            # Production default eval table (settings.CH25_EVAL_LOGGER_TABLE), single-node DDL. Also in the dry
            # run: the dry walks' page reads must find it (CREATE TABLE IF NOT EXISTS; the seed repeats it).
            _ensure_ch_eval_logger_table(client)
            LOG.append({"sql": f"clickhouse_connect database={db}: _ensure_ch_eval_logger_table", "result": "ok"})
            if not DRY:
                n_old = seed_ch_spans(older, client=client, version_from_created_at=True) if older else 0
                n_new = seed_ch_spans(latest, client=client, version_from_created_at=True)
        finally:
            client.close()
        physical = int(q(f"SELECT count() FROM {db}.spans").strip())
        if physical != n_old + n_new:
            raise SystemExit(f"STOP {db}: {physical} physical rows, inserted {n_old + n_new}")
        truth = [r["id"] for r in rows(truth_sql(db))]
        truth_lat = [r["id"] for r in rows(truth_latency_sql(db))]
        shape = rows(shape_sql(db))
        flips = flip_in + flip_out
        versions = {}
        if flips:
            versions = {r["id"]: int(r["n"]) for r in rows(flips_sql(db, flips))}
        parts = rows(parts_sql(db))
        merges = rows(merges_sql(db))
        if DRY:
            if truth or truth_lat or versions or int(shape[0]["n_rows"]) != 0 or int(parts[0]["part_count"]) != 0:
                raise SystemExit(f"STOP dry run: {db} is not empty")
        else:
            if truth != expected:
                raise SystemExit(f"STOP {db}: latest-ERROR ids from SQL ({len(truth)}) != expected ({len(expected)})")
            if truth_lat != expected:
                raise SystemExit(
                    f"STOP {db}: latest-ERROR latency>{LATENCY_GT_MS} ids ({len(truth_lat)}) != expected ({len(expected)})"
                )
            if int(shape[0]["n_ids"]) != len(latest):
                raise SystemExit(f"STOP {db}: {shape[0]['n_ids']} distinct ids, generated {len(latest)}")
            if any(versions.get(i) != 2 for i in flips):
                raise SystemExit(f"STOP {db}: flip spans do not hold 2 physical versions: {versions}")
        result["fixtures"][name] = {
            "db": db,
            "window": [iso(window[0]), iso(window[1])],
            "expected_order": order,
            "expected_order_latency": order,
            "expected_count": len(order),
            "flip_in_ids": flip_in,
            "flip_out_ids": flip_out,
            "logical_spans": len(latest),
            "older_versions": n_old,
            "physical_rows": physical,
            "newest_start": iso(max(times)),
            "oldest_start": iso(min(times)),
            "shape": shape,
            "parts": parts,
            "running_merges": merges,
        }
        print(name, db, "dry" if DRY else "seeded", "logical", len(latest), "physical", physical,
              "expected", len(order), "flips", len(flips), parts, flush=True)
    result["statements"] = LOG
    with open(out, "w") as fh:
        json.dump(result, fh, indent=1)


if __name__ == "__main__":
    main(sys.argv[1])
