"""Live TrajectDB scale and parity tests for WS-Q2 dashboard and trace-chart fixes.

Covers four production 10M-50M span bottlenecks against a real TrajectDB v1.14.2
node under a strict ``--max-query-memory-mb 512`` cap on 210k+ flushed spans:

1. ``DashboardQueryBuilder._of_roots`` & ``_from_spans``: pure marked vectorized
   Path 4.7 scan (no ``span_id IN (...)`` inside ``OR``), streaming DdSketch
   ``quantile(...)`` gate above ``_EXACT_QUANTILE_ROW_LIMIT``, and disjoint
   two-branch ``UNION ALL`` fallback for legacy unmarked roots.
2. ``ObserveChartReader`` & ``GridChartReader`` trace chart (4 statements):
   anti-filter + hash ``LEFT ANTI JOIN`` for ``TRACE_SIMULATION_EXCLUSION_FILTER``,
   single-pass Path 4.6 ``traffic_query``, and ``LEFT ANTI JOIN`` inside
   ``_scored_traces`` for combined filters.
3. ``DashboardQueryBuilder`` users breakdown chart: ``has_id_sql("user_id")``
   pushdown, single-project ``project_id`` omission, ``sum`` without dead
   ``weight``, and guarded ``curated_end_users`` remap join.
4. ``DashboardQueryBuilder._grouped``: trimmed per-aggregation accumulators
   (emitting only the aggregate(s) required by ``sum``/``avg``/``min``/``max``/``count``).

The server is started on ``127.0.0.1:14750`` (``TRAJECTDB_W12_DASH_PORT``, or a
free port if taken) using an isolated temp directory cleaned up on teardown.
"""

from __future__ import annotations

import contextlib
import math
import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import dashboard_view_helpers as dash
from tracer.services.trajectdb.query_builders.graph_charts import GridChartReader
from tracer.services.trajectdb.query_builders.merged_ids import NIL_ID
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    TRACE_SIMULATION_EXCLUSION_FILTER,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.adapter import (
    ROOT_MARK,
    SPAN_FIELDS,
    TAGS_MARK,
    epoch_ns,
    span_row,
)
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W12_DASH_PORT", "14750"))
SLACK = float(os.environ.get("TRAJECTDB_LIVE_TIMING_SLACK", "3.0"))

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(),
    reason=f"TrajectDB binary not found at {BINARY}; set TRAJECTDB_BINARY",
)

START = datetime(2026, 12, 1, tzinfo=UTC)
DAYS = 7
END = START + timedelta(days=DAYS)
MIXED_DAYS = 4
MIXED_END = START + timedelta(days=MIXED_DAYS)
MS = timedelta(milliseconds=1)

ORG = str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-wsq2/org"))
P_CLEAN = str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-wsq2/clean"))
P_MIXED = str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-wsq2/mixed"))
P_MULTI = str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-wsq2/multi"))
P_EMPTY = str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-wsq2/empty"))

CLEAN_TARGET_SPANS = 200_000
MODELS = ("gpt-4o", "gpt-4o-mini", "claude-3-5-sonnet", "gemini-2.5-pro", "llama-3.3-70b")
SIM_KEY = "fi.simulator.call_execution_id"
SIM_ORIGIN_KEY = "fi.simulation.origin"


def _port_taken(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_ready(client: TrajectDbClient, proc: subprocess.Popen[Any], log_path: Path) -> None:
    for _ in range(300):
        if proc.poll() is not None:
            tail = log_path.read_text()[-2000:] if log_path.exists() else ""
            pytest.fail(f"TrajectDB exited early ({proc.returncode}):\n{tail}")
        with contextlib.suppress(TrajectDbError):
            client.select_one()
            return
        time.sleep(0.05)
    pytest.fail("TrajectDB did not become ready within 15s")


@pytest.fixture(scope="module")
def client() -> Iterator[TrajectDbClient]:
    data = Path(tempfile.mkdtemp(prefix="fagi-w12-wsq2-"))
    port = _free_port() if _port_taken(PORT) else PORT
    health = _free_port() if _port_taken(port + 1) else port + 1
    log_path = data / "server.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    log = log_path.open("w")
    proc = subprocess.Popen(
        [
            BINARY,
            "serve",
            "--data",
            str(data / "db"),
            "--bind",
            f"127.0.0.1:{port}",
            "--health-bind",
            f"127.0.0.1:{health}",
            "--allow-insecure-bind",
            "--max-query-memory-mb",
            "512",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
    )
    try:
        tdb = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=30)
        _wait_ready(tdb, proc, log_path)
        assert apply_schema(["--url", f"http://127.0.0.1:{port}"]) == 0
        yield tdb
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log.close()
        shutil.rmtree(data, ignore_errors=True)


def _exact_quantile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    idx = min(int(math.floor(len(ordered) * q)), len(ordered) - 1)
    return float(ordered[idx])


def _seed_clean(client: TrajectDbClient) -> dict[str, Any]:
    """200k+ 100%-marked flushed spans: 0 remaps, 1/3 unattributed users, 12 sim traces."""
    rng = random.Random("w12-wsq2-clean")
    users = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(1200)]
    user_names = {u: f"clean-user-{i:04d}" for i, u in enumerate(users)}
    sessions = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(2500)]

    client.insert_rows(
        "curated_end_users",
        [
            end_user_row(
                CuratedEndUser(P_CLEAN, u, ORG, user_names[u], "email", "h"),
                version_ns=5,
                first_seen=START,
            )
            for u in users
        ],
    )

    now = epoch_ns(END)
    batch: list[dict[str, Any]] = []
    roots_by_day: dict[int, list[float]] = defaultdict(list)
    roots_by_day_model: dict[tuple[int, str], list[float]] = defaultdict(list)
    cost_by_day_model: dict[tuple[int, str], float] = defaultdict(float)
    cost_by_day: dict[int, list[float]] = defaultdict(list)
    cost_by_day_user: dict[tuple[int, str], list[float]] = defaultdict(list)
    err_by_day: dict[int, list[int]] = defaultdict(list)
    # Non-sim trace chart aggregates
    chart_traffic: dict[int, int] = defaultdict(int)
    chart_spans: dict[int, int] = defaultdict(int)
    chart_tokens: dict[int, int] = defaultdict(int)
    chart_prompt: dict[int, int] = defaultdict(int)
    chart_completion: dict[int, int] = defaultdict(int)
    chart_cost: dict[int, float] = defaultdict(float)
    chart_latency: dict[int, float] = defaultdict(float)
    chart_errors: dict[int, int] = defaultdict(int)

    total_spans = 0
    traces_n = 0
    while total_spans < CLEAN_TARGET_SPANS:
        traces_n += 1
        tid = str(uuid.UUID(int=rng.getrandbits(128) | 1))
        # Keep every trace safely within its day so root/child share day cleanly.
        day_idx = rng.randrange(DAYS)
        offset_us = rng.randrange(1_000_000, 86_000_000_000)
        began = START + timedelta(days=day_idx, microseconds=offset_us)

        if traces_n % 3 == 0:
            uid = None if traces_n % 6 == 0 else NIL_ID
        else:
            uid = rng.choice(users)
        sid = rng.choice(sessions)
        n_children = rng.randint(7, 11)
        root_id = f"{traces_n * 32 + 1:016x}"
        root_took = rng.randint(40, 15_000)
        root_status = "ERROR" if traces_n % 20 == 0 else "OK"
        root_model = None if traces_n % 10 == 0 else rng.choice(MODELS)

        is_sim = traces_n <= 12
        sim_on_root = is_sim and traces_n <= 6
        sim_on_child = is_sim and traces_n > 6

        root_attrs = {SIM_KEY: f"sim-{traces_n}"} if sim_on_root else {}
        root_spec = {
            **dict.fromkeys(SPAN_FIELDS),
            "project_id": P_CLEAN,
            "org_id": ORG,
            "trace_id": tid,
            "id": root_id,
            "parent_span_id": None,
            "name": "agent",
            "observation_type": "agent",
            "model": root_model,
            "status": root_status,
            "start_time": began,
            "end_time": began + root_took * MS,
            "latency_ms": root_took,
            "cost": 0.0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "trace_session_id": sid,
            "end_user_id": uid,
            "span_attributes": root_attrs,
            "tags": ["prod"],
        }
        batch.append(span_row(root_spec, ingested_at_ns=now))
        total_spans += 1

        roots_by_day[day_idx].append(float(root_took))
        roots_by_day_model[(day_idx, root_model or "")].append(float(root_took))
        cost_by_day_model[(day_idx, root_model or "")] += 0.0
        cost_by_day[day_idx].append(0.0)
        err_by_day[day_idx].append(1 if root_status == "ERROR" else 0)
        if uid and uid != NIL_ID:
            cost_by_day_user[(day_idx, user_names[uid])].append(0.0)

        if not is_sim:
            chart_traffic[day_idx] += 1
            chart_spans[day_idx] += 1
            chart_latency[day_idx] += root_took
            chart_errors[day_idx] += 1 if root_status == "ERROR" else 0

        for step in range(n_children):
            at = began + (step + 1) * 5 * MS
            took = rng.randint(5, 2_000)
            is_llm = step % 2 == 0
            model = rng.choice(MODELS) if is_llm else None
            status = "ERROR" if rng.random() < 0.05 else "OK"
            prompt = rng.randint(40, 800) if is_llm else 0
            completion = rng.randint(10, 200) if is_llm else 0
            tokens = prompt + completion
            cost = rng.randint(1, 4096) / 65536.0 if is_llm else 0.0
            child_attrs = (
                {SIM_ORIGIN_KEY: "simulation"} if (sim_on_child and step == 0) else {}
            )
            child_spec = {
                **dict.fromkeys(SPAN_FIELDS),
                "project_id": P_CLEAN,
                "org_id": ORG,
                "trace_id": tid,
                "id": f"{traces_n * 32 + 2 + step:016x}",
                "parent_span_id": root_id,
                "name": "llm" if is_llm else "tool",
                "observation_type": "llm" if is_llm else "tool",
                "model": model,
                "status": status,
                "start_time": at,
                "end_time": at + took * MS,
                "latency_ms": took,
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": tokens,
                "cost": cost,
                "trace_session_id": sid,
                "end_user_id": uid,
                "span_attributes": child_attrs,
                "tags": ["prod"],
            }
            batch.append(span_row(child_spec, ingested_at_ns=now))
            total_spans += 1

            cost_by_day_model[(day_idx, model or "")] += cost
            cost_by_day[day_idx].append(cost)
            err_by_day[day_idx].append(1 if status == "ERROR" else 0)
            if uid and uid != NIL_ID:
                cost_by_day_user[(day_idx, user_names[uid])].append(cost)

            if not is_sim:
                chart_spans[day_idx] += 1
                chart_tokens[day_idx] += tokens
                chart_prompt[day_idx] += prompt
                chart_completion[day_idx] += completion
                chart_cost[day_idx] += cost
                chart_latency[day_idx] += took
                chart_errors[day_idx] += 1 if status == "ERROR" else 0

        if len(batch) >= 4000:
            client.insert_rows("spans", batch)
            batch = []
    if batch:
        client.insert_rows("spans", batch)

    return {
        "total_spans": total_spans,
        "traces_n": traces_n,
        "users": users,
        "user_names": user_names,
        "roots_by_day": roots_by_day,
        "roots_by_day_model": roots_by_day_model,
        "cost_by_day_model": cost_by_day_model,
        "cost_by_day": cost_by_day,
        "cost_by_day_user": cost_by_day_user,
        "err_by_day": err_by_day,
        "chart": {
            "traffic": chart_traffic,
            "spans": chart_spans,
            "tokens": chart_tokens,
            "prompt": chart_prompt,
            "completion": chart_completion,
            "cost": chart_cost,
            "latency": chart_latency,
            "errors": chart_errors,
        },
    }


def _seed_mixed_and_multi(client: TrajectDbClient, clean_users: list[str]) -> dict[str, Any]:
    """Mixed legacy project (unmarked roots, rootless, multi-root, clock-skew,
    cross-day, repeating wrappers, child-marked sim, user remap) + P_MULTI."""
    rng = random.Random("w12-wsq2-mixed")
    users = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(40)]
    # Merge first 10 pairs in end_user_id_remap; survivor is min(old_id, new_id).
    remaps = []
    survivor_of: dict[str, str] = {}
    for i in range(0, 20, 2):
        old_id, new_id = sorted((users[i], users[i + 1]))
        remaps.append({"project_id": P_MIXED, "old_id": old_id, "new_id": new_id})
        survivor_of[old_id] = old_id
        survivor_of[new_id] = old_id
    client.insert_rows("end_user_id_remap", remaps)
    # Give every user a curated label; merged pairs share the survivor's label via max().
    curated = []
    label_by_survivor: dict[str, str] = {}
    for idx, u in enumerate(users):
        surv = survivor_of.get(u, u)
        # Only name the old_id (or both consistently) so max(label) is deterministic.
        name = f"mixed-user-{surv[:8]}"
        label_by_survivor[surv] = name
        curated.append(
            end_user_row(
                CuratedEndUser(P_MIXED, u, ORG, name, "email", "h"),
                version_ns=5,
                first_seen=START,
            )
        )
    # Multi-project overlap: reuse clean_users[0] in P_MULTI with a DIFFERENT label!
    shared_uid = clean_users[0]
    curated.append(
        end_user_row(
            CuratedEndUser(P_MULTI, shared_uid, ORG, "multi-only-label", "email", "h"),
            version_ns=5,
            first_seen=START,
        )
    )
    client.insert_rows("curated_end_users", curated)

    now = epoch_ns(MIXED_END)
    batch: list[dict[str, Any]] = []
    all_specs: list[dict[str, Any]] = []
    mixed_cost_by_day_user: dict[tuple[int, str], float] = defaultdict(float)

    def make_span(
        tid: str,
        sid: str,
        parent: str | None,
        start_time: datetime,
        took: int,
        *,
        obs: str = "llm",
        status: str = "OK",
        model: str | None = "gpt-4o",
        cost: float = 0.0,
        prompt: int = 0,
        completion: int = 0,
        uid: str | None = None,
        attrs: dict[str, Any] | None = None,
        repeats: bool = False,
        project_id: str = P_MIXED,
    ) -> dict[str, Any]:
        return {
            **dict.fromkeys(SPAN_FIELDS),
            "project_id": project_id,
            "org_id": ORG,
            "trace_id": tid,
            "id": sid,
            "parent_span_id": parent,
            "name": obs,
            "observation_type": obs,
            "model": model,
            "status": status,
            "start_time": start_time,
            "end_time": start_time + took * MS,
            "latency_ms": took,
            "cost": cost,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
            "end_user_id": uid,
            "span_attributes": dict(attrs or {}),
            "tags": ["legacy"],
            "_repeats": repeats,
        }

    # 1,000 mixed traces covering every edge case
    for n in range(1, 1001):
        tid = str(uuid.UUID(int=rng.getrandbits(128) | 1))
        day_idx = (n - 1) % MIXED_DAYS
        began = START + timedelta(days=day_idx, seconds=600 + (n % 5000))
        uid = users[n % len(users)] if n % 5 != 0 else None
        kind = n % 12
        root_id = f"{n * 16 + 1:016x}"
        root_took = rng.randint(50, 5000)
        root_status = "ERROR" if n % 17 == 0 else "OK"
        root_model = None if n % 7 == 0 else MODELS[n % len(MODELS)]

        trace_spans = [
            make_span(
                tid, root_id, None, began, root_took,
                obs="agent", status=root_status, model=root_model, uid=uid,
            )
        ]
        llm_cost = 0.0
        llm_prompt = 0
        llm_completion = 0
        for step in range(4):
            at = began + (step + 1) * 10 * MS
            took = rng.randint(10, 500)
            is_llm = step % 2 == 0
            p = rng.randint(20, 200) if is_llm else 0
            c = rng.randint(5, 50) if is_llm else 0
            cost = rng.randint(1, 512) / 65536.0 if is_llm else 0.0
            llm_cost += cost
            llm_prompt += p
            llm_completion += c
            trace_spans.append(
                make_span(
                    tid, f"{n * 16 + 2 + step:016x}", root_id, at, took,
                    obs="llm" if is_llm else "tool",
                    status="ERROR" if (step == 1 and n % 11 == 0) else "OK",
                    model="gpt-4o" if is_llm else None,
                    cost=cost, prompt=p, completion=c, uid=uid,
                )
            )

        if kind == 1:
            # Rootless trace: must be excluded by TRACE_SIMULATION_EXCLUSION_FILTER
            trace_spans.pop(0)
        elif kind == 2:
            # Multi-root trace: 2 roots, must be counted ONCE in traffic_query
            trace_spans.append(
                make_span(
                    tid, f"{n * 16 + 9:016x}", None, began + 500 * MS, 200,
                    obs="agent", status="OK", model="gpt-4o", uid=uid,
                )
            )
        elif kind == 3:
            # Clock-skew child starting 5 ms before root (force one across midnight Day 1 -> Day 0)
            if day_idx == 1 and n == 3:
                midnight = START + timedelta(days=1)
                trace_spans[0]["start_time"] = midnight + 2 * MS
                trace_spans[0]["end_time"] = midnight + (2 + root_took) * MS
                trace_spans[1]["start_time"] = midnight - 3 * MS
                trace_spans[1]["end_time"] = midnight + 50 * MS
            else:
                trace_spans[1]["start_time"] = began - 5 * MS
                trace_spans[1]["end_time"] = began + 45 * MS
        elif kind == 4 and day_idx < MIXED_DAYS - 1:
            # Cross-day trace: root on day_idx, child on day_idx + 1
            trace_spans[1]["start_time"] = began + timedelta(days=1)
            trace_spans[1]["end_time"] = began + timedelta(days=1) + 50 * MS
        elif kind == 5:
            # Repeating invoke_agent wrapper duplicating LLM usage
            trace_spans[0]["span_attributes"]["gen_ai.operation.name"] = "invoke_agent"
            trace_spans[0]["cost"] = llm_cost
            trace_spans[0]["prompt_tokens"] = llm_prompt
            trace_spans[0]["completion_tokens"] = llm_completion
            trace_spans[0]["total_tokens"] = llm_prompt + llm_completion
            trace_spans[0]["_repeats"] = True
        elif kind == 6:
            trace_spans[0]["span_attributes"][SIM_KEY] = f"mixed-sim-root-{n}"
        elif kind == 7:
            trace_spans[1]["span_attributes"][SIM_ORIGIN_KEY] = "simulation"

        for spec in trace_spans:
            spec["latency_ms"] = round((spec["end_time"] - spec["start_time"]) / MS)
            all_specs.append(spec)
            row = span_row(
                {k: v for k, v in spec.items() if not k.startswith("_")},
                ingested_at_ns=now,
            )
            if n % 6 == 0:
                del row["attrs_string"][ROOT_MARK], row["attrs_string"][TAGS_MARK]
            batch.append(row)
            s_day = (spec["start_time"] - START) // timedelta(days=1)
            if 0 <= s_day < MIXED_DAYS and spec["end_user_id"]:
                surv = survivor_of.get(spec["end_user_id"], spec["end_user_id"])
                mixed_cost_by_day_user[(s_day, label_by_survivor[surv])] += spec["cost"]

    # Insert 2 spans in P_MULTI with shared_uid to test multi-project label isolation
    multi_cost = 1.25
    batch.append(
        span_row(
            {
                k: v
                for k, v in make_span(
                    str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-wsq2/multi-t1")),
                    "000000000000aa01",
                    None,
                    START + timedelta(hours=2),
                    100,
                    cost=multi_cost,
                    uid=shared_uid,
                    project_id=P_MULTI,
                ).items()
                if not k.startswith("_")
            },
            ingested_at_ns=now,
        )
    )
    client.insert_rows("spans", batch)
    return {
        "specs": all_specs,
        "cost_by_day_user": mixed_cost_by_day_user,
        "multi_cost": multi_cost,
    }


@pytest.fixture(scope="module")
def seeded(client: TrajectDbClient) -> dict[str, Any]:
    clean = _seed_clean(client)
    mixed = _seed_mixed_and_multi(client, clean["users"])
    client.command("OPTIMIZE TABLE spans FINAL")
    return {"clean": clean, "mixed": mixed}


def _board(
    client: TrajectDbClient,
    project_ids: list[str],
    metric_name: str,
    aggregation: str,
    *,
    breakdowns: tuple[str, ...] = (),
    end: datetime = END,
    include_period_aggregate: bool = False,
) -> tuple[str, list[dict[str, Any]], float]:
    cfg: dict[str, Any] = {
        "project_ids": project_ids,
        "organization_id": ORG,
        "workspace_id": "w",
        "granularity": "day",
        "time_range": {"custom_start": START.isoformat(), "custom_end": end.isoformat()},
        "metrics": [{"id": metric_name, "aggregation": aggregation}],
        "breakdowns": [{"name": b, "type": "system_metric"} for b in breakdowns],
    }
    builder = dash.DashboardQueryBuilder(cfg)
    builder.include_period_aggregate = include_period_aggregate
    sql, params, _ = builder.build_all_queries()[0]
    t0 = time.perf_counter()
    rows = client.query(sql, params, timeout_seconds=30).as_dicts()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return sql, rows, elapsed_ms


def _day_ns(day_idx: int) -> int:
    return epoch_ns(START + timedelta(days=day_idx))


# -- 1. Dashboard latency p95 regression + DdSketch gate + mixed legacy roots -------------


def test_latency_p95_vectorized_exact_and_ddsketch_gate(
    client: TrajectDbClient, seeded: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    clean = seeded["clean"]
    sql, rows, elapsed_ms = _board(client, [P_CLEAN], "latency", "p95")
    # Pure marked arm must never contain span_id IN (...) which kicks queries off Path 4.7.
    assert "span_id IN" not in sql
    assert "root_gate" in sql
    assert "quantileExact(0.95)(duration_ms)" in sql
    assert "quantile(0.95)(duration_ms)" in sql

    got = {r["time_bucket"]: float(r["value"]) for r in rows}
    expected = {
        _day_ns(day): _exact_quantile(vals, 0.95)
        for day, vals in clean["roots_by_day"].items()
    }
    assert got == expected
    assert elapsed_ms < 500.0 * SLACK, f"p95 exact took {elapsed_ms:.1f} ms"

    # Lower threshold to exercise the streaming DdSketch arm live against 20k+ roots.
    monkeypatch.setattr(dash.DashboardQueryBuilder, "_EXACT_QUANTILE_ROW_LIMIT", 500)
    _, approx_rows, approx_ms = _board(client, [P_CLEAN], "latency", "p95")
    got_approx = {r["time_bucket"]: float(r["value"]) for r in approx_rows}
    assert set(got_approx) == set(expected)
    for bucket, exact_val in expected.items():
        rel_err = abs(got_approx[bucket] - exact_val) / max(exact_val, 1.0)
        assert rel_err < 0.02, f"bucket={bucket} exact={exact_val} approx={got_approx[bucket]}"
    assert approx_ms < 500.0 * SLACK, f"p95 DdSketch took {approx_ms:.1f} ms"

    # Non-root _from_spans quantile (cost p95) also switches cleanly across the threshold.
    monkeypatch.setattr(dash.DashboardQueryBuilder, "_EXACT_QUANTILE_ROW_LIMIT", 500_000)
    sql_cost, exact_cost_rows, _ = _board(client, [P_CLEAN], "cost", "p95")
    assert "span_gate" in sql_cost
    got_cost_exact = {r["time_bucket"]: float(r["value"]) for r in exact_cost_rows}
    exp_cost = {
        _day_ns(day): _exact_quantile(vals, 0.95)
        for day, vals in clean["cost_by_day"].items()
    }
    assert got_cost_exact == pytest.approx(exp_cost, rel=1e-9, abs=1e-12)

    monkeypatch.setattr(dash.DashboardQueryBuilder, "_EXACT_QUANTILE_ROW_LIMIT", 500)
    _, approx_cost_rows, _ = _board(client, [P_CLEAN], "cost", "p95")
    got_cost_approx = {r["time_bucket"]: float(r["value"]) for r in approx_cost_rows}
    assert set(got_cost_approx) == set(exp_cost)
    for bucket, exact_val in exp_cost.items():
        assert abs(got_cost_approx[bucket] - exact_val) <= max(exact_val * 0.025, 1e-4)


def test_latency_p95_period_aggregate_breakdown_and_mixed_unmarked(
    client: TrajectDbClient, seeded: dict[str, Any]
) -> None:
    clean = seeded["clean"]
    # include_period_aggregate=True ungrouped: exactly 1 period=1 row, exact value.
    _, rows, _ = _board(
        client, [P_CLEAN], "latency", "p95", include_period_aggregate=True
    )
    period_rows = [r for r in rows if r["is_period_aggregate"] == 1]
    assert len(period_rows) == 1
    all_roots = [v for vals in clean["roots_by_day"].values() for v in vals]
    assert float(period_rows[0]["value"]) == _exact_quantile(all_roots, 0.95)

    # Empty project with include_period_aggregate=True: still exactly 1 period=1 row (no dupes).
    _, empty_rows, _ = _board(
        client, [P_EMPTY], "latency", "p95", include_period_aggregate=True
    )
    assert len([r for r in empty_rows if r["is_period_aggregate"] == 1]) == 1
    assert len([r for r in empty_rows if r["is_period_aggregate"] == 0]) == 0

    # Breakdown by model (including empty/NULL model '') + include_period_aggregate=True.
    _, br_rows, _ = _board(
        client,
        [P_CLEAN],
        "latency",
        "p95",
        breakdowns=("model",),
        include_period_aggregate=True,
    )
    got_br = {
        (r["time_bucket"], r["breakdown_value"]): float(r["value"])
        for r in br_rows
        if r["is_period_aggregate"] == 0
    }
    exp_br = {
        (_day_ns(day), model): _exact_quantile(vals, 0.95)
        for (day, model), vals in clean["roots_by_day_model"].items()
    }
    assert got_br == exp_br
    assert "" in {model for _, model in got_br}

    # Mixed legacy unmarked project: exact parity on disjoint UNION ALL arm.
    mixed_specs = seeded["mixed"]["specs"]
    mixed_roots_by_day: dict[int, list[float]] = defaultdict(list)
    for spec in mixed_specs:
        if spec["parent_span_id"] is None:
            day_idx = (spec["start_time"] - START) // timedelta(days=1)
            if 0 <= day_idx < MIXED_DAYS:
                mixed_roots_by_day[day_idx].append(float(spec["latency_ms"]))
    _, m_rows, _ = _board(
        client,
        [P_MIXED],
        "latency",
        "p95",
        end=MIXED_END,
        include_period_aggregate=True,
    )
    got_mixed = {
        r["time_bucket"]: float(r["value"])
        for r in m_rows
        if r["is_period_aggregate"] == 0
    }
    exp_mixed = {
        _day_ns(day): _exact_quantile(vals, 0.95)
        for day, vals in mixed_roots_by_day.items()
    }
    assert got_mixed == exp_mixed
    m_period = [r for r in m_rows if r["is_period_aggregate"] == 1]
    assert len(m_period) == 1
    all_mixed = [v for vals in mixed_roots_by_day.values() for v in vals]
    assert float(m_period[0]["value"]) == _exact_quantile(all_mixed, 0.95)


# -- 2. Trace chart (4 statements): anti-filter, traffic_query, combined filters ----------


def test_trace_chart_four_statements_clean_and_mixed(
    client: TrajectDbClient, seeded: dict[str, Any]
) -> None:
    window_clean = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), END.isoformat()],
        },
    }
    service = TrajectDbQueryService(client)
    reader = GridChartReader(
        P_CLEAN, [window_clean, TRACE_SIMULATION_EXCLUSION_FILTER], "day", service=service
    )
    # SQL shape check: anti-filter path (Path 4.7, no Path 5 trace_id,b + no _scored_traces)
    sys_sql, _ = reader.system_metrics_query()
    marked_sql, _ = reader.marked_usage_query()
    traffic_sql, _ = reader.traffic_query()
    assert "sim_excluded" in sys_sql
    assert "GROUP BY t, b" not in sys_sql
    assert "LEFT ANTI JOIN" in marked_sql
    assert "sim_traces" in traffic_sql
    assert "SEMI LEFT JOIN" not in traffic_sql
    # Inverted filter_op (not_equals / is_not with False) must NOT hit exclusion fast path.
    for inverted_op in ("not_equals", "is_not"):
        inverted = {
            **TRACE_SIMULATION_EXCLUSION_FILTER,
            "filter_config": {
                **TRACE_SIMULATION_EXCLUSION_FILTER["filter_config"],
                "filter_op": inverted_op,
            },
        }
        assert not GridChartReader(
            P_CLEAN, [window_clean, inverted], "day", service=service
        )._is_simulation_exclusion_only()

    t0 = time.perf_counter()
    charts = reader.system_metrics()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 2000.0 * SLACK, f"clean trace chart took {elapsed_ms:.1f} ms"

    exp = seeded["clean"]["chart"]
    assert [p["traffic"] for p in charts["traffic"]] == [
        exp["traffic"][d] for d in range(DAYS)
    ]
    assert [p["value"] for p in charts["tokens"]] == [
        exp["tokens"][d] for d in range(DAYS)
    ]
    assert [p["value"] for p in charts["prompt_tokens"]] == [
        exp["prompt"][d] for d in range(DAYS)
    ]
    assert [p["value"] for p in charts["completion_tokens"]] == [
        exp["completion"][d] for d in range(DAYS)
    ]
    assert [p["value"] for p in charts["cost"]] == pytest.approx(
        [exp["cost"][d] / exp["spans"][d] for d in range(DAYS)], rel=1e-6, abs=1e-9
    )
    assert [p["value"] for p in charts["latency"]] == pytest.approx(
        [exp["latency"][d] / exp["spans"][d] for d in range(DAYS)], rel=1e-6, abs=1e-9
    )
    assert [p["value"] for p in charts["error_rate"]] == pytest.approx(
        [exp["errors"][d] * 100.0 / exp["spans"][d] for d in range(DAYS)],
        rel=1e-6,
        abs=1e-9,
    )

    # Mixed legacy dataset (rootless, multi-root, clock-skew midnight, cross-day, wrappers, unmarked)
    window_mixed = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), MIXED_END.isoformat()],
        },
    }
    by_trace: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for spec in seeded["mixed"]["specs"]:
        by_trace[spec["trace_id"]].append(spec)

    for status in (None, "OK", "ERROR"):
        filters = [window_mixed, TRACE_SIMULATION_EXCLUSION_FILTER]
        if status is not None:
            filters.append(
                {
                    "column_id": "status",
                    "filter_config": {
                        "col_type": "NORMAL",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": status,
                    },
                }
            )
        m_reader = GridChartReader(P_MIXED, filters, "day", service=service)
        if status is not None:
            # Combined filter uses LEFT ANTI JOIN directly in _scored_traces (not spans NOT IN)
            scored_sql, _ = m_reader.chosen_traces() or ("", {})
            assert "LEFT ANTI JOIN" in scored_sql

        m_charts = m_reader.system_metrics()
        kept = {
            tid: spans
            for tid, spans in by_trace.items()
            if any(
                s["parent_span_id"] is None and status in (None, s["status"])
                for s in spans
            )
            and not any(
                SIM_KEY in s["span_attributes"] or SIM_ORIGIN_KEY in s["span_attributes"]
                for s in spans
            )
        }
        exp_traffic: dict[int, int] = defaultdict(int)
        exp_day_spans: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for spans in kept.values():
            first_day = (min(s["start_time"] for s in spans) - START) // timedelta(days=1)
            if 0 <= first_day < MIXED_DAYS:
                exp_traffic[first_day] += 1
            for s in spans:
                s_day = (s["start_time"] - START) // timedelta(days=1)
                if 0 <= s_day < MIXED_DAYS:
                    exp_day_spans[s_day].append(s)

        assert [p["traffic"] for p in m_charts["traffic"]] == [
            exp_traffic[d] for d in range(MIXED_DAYS)
        ]
        assert [p["value"] for p in m_charts["tokens"]] == [
            sum(s["total_tokens"] for s in exp_day_spans[d] if not s["_repeats"])
            for d in range(MIXED_DAYS)
        ]
        assert [p["value"] for p in m_charts["cost"]] == pytest.approx(
            [
                (
                    sum(s["cost"] for s in exp_day_spans[d] if not s["_repeats"])
                    / len(exp_day_spans[d])
                    if exp_day_spans[d]
                    else 0
                )
                for d in range(MIXED_DAYS)
            ],
            rel=1e-6,
            abs=1e-9,
        )


# -- 3. Users breakdown chart (pushdown, single-project, sum weight, remap parity) --------


def test_users_breakdown_chart_pushdown_single_and_multi_project(
    client: TrajectDbClient, seeded: dict[str, Any]
) -> None:
    # Single-project SQL shape check
    sql_sum, rows_sum, elapsed_ms = _board(
        client, [P_CLEAN], "cost", "sum", breakdowns=("user",)
    )
    assert f"user_id != '' AND user_id != '{NIL_ID}'" in sql_sum
    assert "AS weight" not in sql_sum
    assert "u.p =" not in sql_sum
    assert elapsed_ms < 1500.0 * SLACK, f"users chart took {elapsed_ms:.1f} ms"

    got_clean = {
        (r["time_bucket"], r["breakdown_value"]): float(r["value"]) for r in rows_sum
    }
    exp_clean = {
        (_day_ns(day), name): sum(vals)
        for (day, name), vals in seeded["clean"]["cost_by_day_user"].items()
    }
    assert set(got_clean) == set(exp_clean)
    assert got_clean == pytest.approx(exp_clean, rel=1e-6, abs=1e-9)

    # avg aggregation keeps weight and computes exact mean per user/day
    sql_avg, rows_avg, _ = _board(
        client, [P_CLEAN], "cost", "avg", breakdowns=("user",)
    )
    assert "AS weight" in sql_avg
    got_avg = {
        (r["time_bucket"], r["breakdown_value"]): float(r["value"]) for r in rows_avg
    }
    exp_avg = {
        (_day_ns(day), name): sum(vals) / len(vals)
        for (day, name), vals in seeded["clean"]["cost_by_day_user"].items()
    }
    assert set(got_avg) == set(exp_avg)
    assert got_avg == pytest.approx(exp_avg, rel=1e-6, abs=1e-9)

    # Populated end_user_id_remap parity on P_MIXED
    _, rows_mixed, _ = _board(
        client, [P_MIXED], "cost", "sum", breakdowns=("user",), end=MIXED_END
    )
    got_mixed = {
        (r["time_bucket"], r["breakdown_value"]): float(r["value"]) for r in rows_mixed
    }
    exp_mixed = {
        (_day_ns(day), name): val
        for (day, name), val in seeded["mixed"]["cost_by_day_user"].items()
    }
    assert set(got_mixed) == set(exp_mixed)
    assert got_mixed == pytest.approx(exp_mixed, rel=1e-6, abs=1e-9)

    # Multi-project widget keeps u.p join and separates labels for shared end_user_id
    sql_multi, rows_multi, _ = _board(
        client, [P_CLEAN, P_MULTI], "cost", "sum", breakdowns=("user",)
    )
    assert "u.p =" in sql_multi
    got_multi = {
        (r["time_bucket"], r["breakdown_value"]): float(r["value"]) for r in rows_multi
    }
    assert got_multi[(_day_ns(0), "multi-only-label")] == pytest.approx(
        seeded["mixed"]["multi_cost"], rel=1e-9
    )


# -- 4. Trimmed _grouped() aggregates -----------------------------------------------------


def test_grouped_trims_unused_aggregates_and_preserves_parity(
    client: TrajectDbClient, seeded: dict[str, Any]
) -> None:
    clean = seeded["clean"]

    # cost sum by model: only sum(cost_usd), no min/max/count(cost_usd)/count()
    sql_sum, rows_sum, _ = _board(
        client, [P_CLEAN], "cost", "sum", breakdowns=("model",)
    )
    assert "sum(cost_usd) AS total" in sql_sum
    assert "min(cost_usd)" not in sql_sum
    assert "max(cost_usd)" not in sql_sum
    assert "count(cost_usd)" not in sql_sum
    assert "count() AS n" not in sql_sum

    got_cm = {
        (r["time_bucket"], r["breakdown_value"]): float(r["value"]) for r in rows_sum
    }
    exp_cm = {
        (_day_ns(day), model): val
        for (day, model), val in clean["cost_by_day_model"].items()
    }
    assert set(got_cm) == set(exp_cm)
    assert got_cm == pytest.approx(exp_cm, rel=1e-6, abs=1e-9)

    # cost count: only count() AS n (does not even touch cost_usd!)
    sql_cnt, rows_cnt, _ = _board(client, [P_CLEAN], "cost", "count")
    assert "count() AS n" in sql_cnt
    assert "sum(cost_usd)" not in sql_cnt
    assert "min(cost_usd)" not in sql_cnt
    assert "max(cost_usd)" not in sql_cnt
    assert {r["time_bucket"]: int(r["value"]) for r in rows_cnt} == {
        _day_ns(day): len(vals) for day, vals in clean["cost_by_day"].items()
    }

    # cost min / max / avg: each emits only its required fact(s)
    sql_min, rows_min, _ = _board(client, [P_CLEAN], "cost", "min")
    assert "min(cost_usd) AS low" in sql_min and "max(cost_usd)" not in sql_min
    assert {r["time_bucket"]: float(r["value"]) for r in rows_min} == pytest.approx(
        {_day_ns(day): min(vals) for day, vals in clean["cost_by_day"].items()},
        rel=1e-9,
        abs=1e-12,
    )

    sql_max, rows_max, _ = _board(client, [P_CLEAN], "cost", "max")
    assert "max(cost_usd) AS high" in sql_max and "min(cost_usd)" not in sql_max
    assert {r["time_bucket"]: float(r["value"]) for r in rows_max} == pytest.approx(
        {_day_ns(day): max(vals) for day, vals in clean["cost_by_day"].items()},
        rel=1e-9,
        abs=1e-12,
    )

    sql_avg, rows_avg, _ = _board(client, [P_CLEAN], "cost", "avg")
    assert "sum(cost_usd) AS total" in sql_avg and "count(cost_usd) AS held" in sql_avg
    assert "min(cost_usd)" not in sql_avg and "max(cost_usd)" not in sql_avg
    assert {r["time_bucket"]: float(r["value"]) for r in rows_avg} == pytest.approx(
        {
            _day_ns(day): sum(vals) / len(vals)
            for day, vals in clean["cost_by_day"].items()
        },
        rel=1e-6,
        abs=1e-12,
    )

    # error_rate sum & avg: trimmed facts and exact parity
    sql_esum, rows_esum, _ = _board(client, [P_CLEAN], "error_rate", "sum")
    assert "countIf(status = 'ERROR') AS total" in sql_esum
    assert "AS held" not in sql_esum and "AS n" not in sql_esum
    assert {r["time_bucket"]: float(r["value"]) for r in rows_esum} == {
        _day_ns(day): float(sum(vals)) for day, vals in clean["err_by_day"].items()
    }

    sql_eavg, rows_eavg, _ = _board(client, [P_CLEAN], "error_rate", "avg")
    assert "countIf(status = 'ERROR') AS total" in sql_eavg
    assert "count() AS held" in sql_eavg and "AS n" not in sql_eavg
    assert {r["time_bucket"]: float(r["value"]) for r in rows_eavg} == pytest.approx(
        {
            _day_ns(day): sum(vals) * 100.0 / len(vals)
            for day, vals in clean["err_by_day"].items()
        },
        rel=1e-6,
        abs=1e-9,
    )
