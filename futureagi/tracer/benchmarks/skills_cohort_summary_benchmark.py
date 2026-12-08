r"""Time the cohort SQL (not HTTP or catalogue lookup) on the backend test VM.

From the repo root on the disposable VM::

    (cd futureagi && \
      docker compose -f docker-compose.test.yml -p futureagi-test up -d --wait test-clickhouse >&2 && \
      DJANGO_SETTINGS_MODULE=tfc.settings.test \
      FI_CH_TEST_SIDECAR_NATIVE_PORT=19000 FI_CH_TEST_SIDECAR_HTTP_PORT=18123 \
      uv run --frozen python -m tracer.benchmarks.skills_cohort_summary_benchmark --repeats 20) \
      > cohort-summary.json

Uses an owned test database with the v2 schema; both ports must prove the test
replica macro. The database is dropped on exit. Every execution counts (no
warm-up/discard or result cache). Exit 0 requires all eight p95s <= 3000 ms.
The 48h corpus rotates through 512 equally frequent skills: even the largest
24h window nominates ~610 loads of the selected version, within the unpaged
replay-key limit. Selectivity is the seeded version frequency; replay_keys
counts its in-window load keys before revisions or other filters reject them.
This is not a benchmark of over-limit cohorts.

Read-cost options to evaluate with EXPLAIN: revision-day pruning bounds the
load revision replay, not the winners read of complete traces. For winners,
check whether the trace_id bloom index helps the tuple IN (trace_id is not in
the primary key); consider discovering all member trace days, not just load
window days. Separately, check whether repeated skill_load_keys references
rerun discovery and whether evaluating that set once would save reads.
"""

import argparse
import json
import math
import os
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from time import perf_counter_ns
from uuid import uuid4

# Keep the same partition boundaries without aging the corpus past the spans TTL.
END = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
HISTORY_HOURS = 48
FANOUT = 8
SKILLS = 512
P95_LIMIT_MS = 3000
SKILL = "00000000-0000-4000-8000-000000000000"
VERSION = "10000000-0000-4000-8000-000000000000"
DIGEST = "sha256:" + sha256(b"0").hexdigest()

# Stream blocks inside ClickHouse; don't build millions of ORM objects or
# send them over the wire. A trace has one root, one load, and six children.
# Some loads have a higher-version correction (rename) or key-only deletion
# under another sorting key. They must not qualify on their original attrs.
_SEED = """
INSERT INTO spans (project_id, trace_id, id, parent_span_id, observation_type,
    service_name, name, start_time, latency_ms, status, cost, attrs_string,
    attributes_extra, created_at, updated_at, _version, is_deleted)
WITH intDiv(number, %(fanout)s) AS t, modulo(number, %(fanout)s) AS pos,
    modulo(t, %(skills)s) AS k, intDiv(t, %(skills)s) AS cycle,
    leftPad(toString(k), 12, '0') AS suffix,
    if(k = 0, '10000000-0000-4000-8000-000000000000',
       concat('10000000-0000-4000-8000-', suffix)) AS ver_id,
    arrayJoin(if(pos = 1 AND (modulo(t,31) = 0 OR modulo(t,37) = 0), [1,2], [1])) AS revision,
    fromUnixTimestamp64Micro(
        %(start_us)s + toInt64(intDiv(t * %(width_us)s, %(traces)s))
    ) AS loaded,
    loaded + toIntervalMicrosecond(if(pos = 0, -2000000, toInt64(pos) * 10000 - 10000)) AS started
SELECT toUUID(%(project)s), toString(reinterpretAsUUID(MD5(concat(%(project)s, toString(t))))),
    hex(number), if(pos = 0, '', hex(t * %(fanout)s)),
    multiIf(pos = 0, 'chain', pos = 1, 'tool', 'llm'), if(revision = 1, 'worker', 'updated-worker'),
    multiIf(revision = 2 AND modulo(t,31) = 0, '', revision = 2, 'skill.fetch',
            pos = 0, 'request', pos = 1, 'skill.load', 'llm.chat'),
    started, if(pos = 0, 2500 + modulo(t, 100), 20),
    if(pos = 0 AND modulo(t,13) = 0, 'ERROR', 'OK'), if(pos > 1, 0.004, 0.001),
    if(pos = 1 AND revision = 1,
       map('fi.skill.id', if(k = 0, '00000000-0000-4000-8000-000000000000',
                             concat('00000000-0000-4000-8000-', suffix)),
           'fi.skill.version_id', ver_id,
           'fi.skill.digest', concat('sha256:', lower(hex(SHA256(toString(k))))),
           'fi.skill.name', concat('skill-', toString(k)), 'fi.skill.load.evidence', 'delivered',
           'fi.skill.requested_label', if(modulo(cycle,4) < 2, 'stable', 'preview'),
           'gen_ai.agent.name', if(modulo(cycle,2) = 0, 'planner', 'reviewer')), map()),
    if(pos > 1, concat('{"fi.skills.version_ids":["', ver_id, '"]}'), '{}'),
    started, started + toIntervalSecond(revision - 1), revision, revision = 2 AND modulo(t,31) = 0
FROM numbers(%(spans)s)
"""


def seed(client, project, spans):
    traces = spans // FANOUT
    start = END - timedelta(hours=HISTORY_HOURS)
    parameters = {
        "project": project,
        "spans": spans,
        "traces": traces,
        "fanout": FANOUT,
        "skills": SKILLS,
        "start_us": int(start.timestamp()) * 1_000_000,
        "width_us": HISTORY_HOURS * 3600 * 1_000_000,
    }
    client.execute(_SEED, parameters)
    physical = client.execute(
        "SELECT count() FROM spans WHERE project_id = toUUID(%(project)s)",
        {"project": project},
    )[0][0]
    # The distinct service key on revisions keeps both physical rows present,
    # even after a background merge. Fail instead of timing a partial seed.
    extra = sum(1 for trace in range(traces) if trace % 31 == 0 or trace % 37 == 0)
    if physical != spans + extra:
        raise ValueError(f"Expected {spans + extra} physical rows, found {physical}")
    return physical


def statement(project, hours, filter_count):
    from tracer.services.clickhouse.v2.query_builders.trace_skills import (
        TraceSkillsQueryBuilder,
    )

    leaves = [
        ("version_id", VERSION),
        ("agent", "planner"),
        ("requested_label", "stable"),
    ]
    filters = [
        {
            "column_id": f"skill.{field}",
            "group": 0,
            "filter_config": {
                "col_type": "SKILL",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": value,
            },
        }
        for field, value in leaves[:filter_count]
    ]
    return TraceSkillsQueryBuilder(
        project_ids=[project], start=END - timedelta(hours=hours), end=END
    ).build_summary(filters=filters, verified_identities=[(SKILL, VERSION, DIGEST)])


def _replay_keys(spans, hours):
    traces = spans // FANOUT
    return [
        t
        for t in range(0, traces, SKILLS)
        if t * HISTORY_HOURS >= (HISTORY_HOURS - hours) * traces
    ]


def expected_traces(spans, hours, filter_count):
    return sum(
        t % 31 != 0 and t % 37 != 0 and (filter_count == 1 or (t // SKILLS) % 4 == 0)
        for t in _replay_keys(spans, hours)
    )


def measure(client, project, spans, hours, filter_count, repeats):
    from tracer.services.clickhouse.application_read_policy import (
        application_read_settings,
    )
    from tracer.services.clickhouse.query_builders.filters import (
        SKILL_REPLAY_BATCH_SIZE,
    )

    sql, params = statement(project, hours, filter_count)
    expected = expected_traces(spans, hours, filter_count)
    active_parts, active_merges = client.execute(
        "SELECT (SELECT count() FROM system.parts "
        "WHERE database = currentDatabase() AND table = 'spans' AND active), "
        "(SELECT count() FROM system.merges "
        "WHERE database = currentDatabase() AND table = 'spans')"
    )[0]
    settings = application_read_settings({"log_queries": 1, "use_query_cache": 0})
    wall_ms = {}
    for _ in range(repeats):
        query_id = f"skills-cohort-{uuid4().hex}"
        start = perf_counter_ns()
        rows = client.execute(sql, params, query_id=query_id, settings=settings)
        wall_ms[query_id] = (perf_counter_ns() - start) / 1_000_000
        if not expected or len(rows) != 1 or rows[0][:2] != (expected, 0):
            raise ValueError(
                f"{query_id}: expected {expected} complete traces, got {rows!r}"
            )

    client.execute("SYSTEM FLUSH LOGS")
    logged = client.execute(
        "SELECT query_id, read_rows, read_bytes, memory_usage, query_duration_ms "
        "FROM system.query_log "
        "WHERE type = 'QueryFinish' AND is_initial_query AND query_id IN %(ids)s",
        {"ids": tuple(wall_ms)},
    )
    if len(logged) != repeats or {row[0] for row in logged} != set(wall_ms):
        raise RuntimeError("Missing or duplicate QueryFinish metrics")

    def percentiles(values):
        ordered = sorted(values)
        return {f"p{p}": ordered[math.ceil(p * repeats / 100) - 1] for p in (50, 95)}

    return {
        "spans": spans,
        "window_hours": hours,
        "skill_filters": filter_count,
        "matched_traces": expected,
        "selectivity": 1 / SKILLS,
        "replay_keys": len(_replay_keys(spans, hours)),
        "replay_key_limit": SKILL_REPLAY_BATCH_SIZE,
        "active_parts_at_start": active_parts,
        "active_merges_at_start": active_merges,
        "wall_ms": percentiles(wall_ms.values()),
        "server_ms": percentiles(row[4] for row in logged),
        "read_rows": percentiles(row[1] for row in logged),
        "read_bytes": percentiles(row[2] for row in logged),
        "peak_memory_bytes": percentiles(row[3] for row in logged),
        "slowest_query_id": max(wall_ms, key=wall_ms.__getitem__),
    }


def run(repeats):
    import django

    django.setup()
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_native_client,
        _ch_test_owned_database,
    )

    cases, projects = [], []
    with _ch_test_owned_database("test_skills_benchmark_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            for spans in (1_000_000, 5_000_000):
                project = str(uuid4())
                physical = seed(client, project, spans)
                projects.append(
                    {"id": project, "spans": spans, "physical_rows": physical}
                )
            for seeded in projects:
                for hours in (1, 24):
                    for count in (1, 3):
                        cases.append(
                            measure(
                                client,
                                seeded["id"],
                                seeded["spans"],
                                hours,
                                count,
                                repeats,
                            )
                        )
    return {
        "repeats": repeats,
        "p95_limit_ms": P95_LIMIT_MS,
        "passed": all(case["wall_ms"]["p95"] <= P95_LIMIT_MS for case in cases),
        "projects": projects,
        "cases": cases,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=20)
    args = parser.parse_args()
    if args.repeats <= 0:
        parser.error("--repeats must be positive")
    if os.environ.get("DJANGO_SETTINGS_MODULE") != "tfc.settings.test" or not all(
        os.environ.get(key)
        for key in ("FI_CH_TEST_SIDECAR_NATIVE_PORT", "FI_CH_TEST_SIDECAR_HTTP_PORT")
    ):
        parser.error(
            "Use the test settings and name both CI sidecar ports (see module docstring)."
        )
    from pytest import skip

    try:
        with redirect_stdout(sys.stderr):
            summary = run(args.repeats)
    except skip.Exception as exc:
        parser.exit(2, f"Benchmark unavailable: {exc}\n")
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    return int(not summary["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
