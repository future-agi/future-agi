"""Dashboards, trace charts, Users, Sessions, SQL Workbench and dataset cells on
many rows of a real TrajectDB: each read is quick, and gives the numbers that are
counted here in Python from what was stored.

    pytest --noconftest -p no:django tracer/services/trajectdb/tests/test_w6_dash_users_sqlbench_speed_live.py

``W6_SCALE_SPANS`` (100,000) is how many spans are stored. A read may take
``W6_LIMIT_SECONDS`` (10, for a busy machine); most of them took over 30 s before,
or more memory than a query may use. The times are printed with ``-s``.

The server is started here on 127.0.0.1:14497 (``TRAJECTDB_W6_DASH_PORT``) with
its data in /tmp/fagi-w6-m3, and is killed with its data at the end. When either
is taken it uses others.
"""

# ruff: noqa: E402 - Django is set up before the imports that need it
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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import (
    UserListQueryBuilder,
    UserTimeSeriesQueryBuilder,
)
from tracer.services.trajectdb.query_builders import dashboard_view_helpers as boards
from tracer.services.trajectdb.query_builders import session_user_view_helpers as pages
from tracer.services.trajectdb.query_builders.graph_charts import GridChartReader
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
from tracer.sql_workbench.catalog import Scope
from tracer.sql_workbench.compiler import compile_query
from tracer.sql_workbench.examples import EXAMPLES

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W6_DASH_PORT", "14497"))
DATA = Path("/tmp/fagi-w6-m3")
SPANS = int(os.environ.get("W6_SCALE_SPANS", "100000"))
LIMIT = float(os.environ.get("W6_LIMIT_SECONDS", "10"))

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

START = datetime(2026, 12, 1, tzinfo=UTC)
DAYS = 4
END = START + timedelta(days=DAYS)
MS = timedelta(milliseconds=1)
PROJECT, OTHER, ORG = (
    str(uuid.uuid5(uuid.NAMESPACE_URL, f"w6-dash/{name}"))
    for name in ("project", "other", "org")
)
SIMULATED = "fi.simulator.call_execution_id"


# -- the server --------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="module")
def client():
    """A TrajectDB of our own; only the process started here is killed."""
    own = _taken(PORT) or DATA.exists()
    port = _free_port() if own else PORT
    folder = Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if own else DATA
    folder.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with (folder / "server.log").open("w") as log:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(folder / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--max-query-memory-mb", "512"],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=60)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail((folder / "server.log").read_text()[-2000:])
            with contextlib.suppress(TrajectDbError):
                client.select_one()
                break
            time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        assert apply_schema(["--url", f"http://127.0.0.1:{port}"]) == 0
        yield client
    finally:
        client.close()
        process.kill()
        process.wait()
        shutil.rmtree(folder, ignore_errors=True)


# -- the spans ----------------------------------------------------------------------


def _trace(rng: random.Random, number: int, users: list[str], sessions: list[str]):
    """One trace, as the application's own span dictionaries. Most are a root
    and what it called; ``number`` picks the others."""
    trace = str(uuid.UUID(int=rng.getrandbits(128) | 1))
    kind = number % 40
    owner = {
        "trace_session_id": rng.choice(sessions),
        "end_user_id": rng.choice(users) if number % 9 else None,
    }
    began = START + timedelta(
        microseconds=rng.randrange(DAYS * 86_400_000_000 - 600_000_000)
    )
    spans: list[dict[str, Any]] = []

    def span(
        name: str, at: datetime, took: int, parent: str | None, **fields: Any
    ) -> dict:
        one = {
            **dict.fromkeys(SPAN_FIELDS),
            "project_id": PROJECT, "org_id": ORG, "trace_id": trace,
            "id": f"{rng.getrandbits(64) | 1:016x}", "parent_span_id": parent,
            "name": name, "observation_type": "chain", "status": "OK",
            "start_time": at, "end_time": at + took * MS, "latency_ms": took,
            "input": "tell me about the invoice", "output": "it is paid",
            "span_attributes": {"tier": rng.choice(["gold", "silver"])}, "tags": ["a"],
            **owner, **fields,
        }  # fmt: skip
        spans.append(one)
        return one

    root = span("agent", began, 0, None, observation_type="agent")
    at = began + MS
    for step in range(rng.randint(3, 16)):
        took = rng.randint(5, 3000)
        if step % 2:
            span("search", at, took, root["id"], observation_type="tool",
                 status="ERROR" if rng.random() < 0.1 else "OK")  # fmt: skip
        else:
            prompt, completion = rng.randint(10, 900), rng.randint(1, 90)
            span("ask", at, took, root["id"], observation_type="llm",
                 model=rng.choice(["gpt-x", "gpt-y"]), prompt_tokens=prompt,
                 completion_tokens=completion, total_tokens=prompt + completion,
                 cost=rng.randint(1, 4000) / 65536)  # fmt: skip
        at += (took + 1) * MS
    took = round((at - began) / MS)
    root.update(end_time=began + took * MS, latency_ms=took)
    calls = [one for one in spans if one["observation_type"] == "llm"]
    if kind == 1:
        spans.pop(0)  # its root was never sent
    elif kind == 2:
        span("agent", at + 5 * MS, 700, None, observation_type="agent")
    elif kind == 3:
        spans[1]["start_time"] = began - 5 * MS  # another machine's clock
    elif kind == 4:
        spans[2]["end_time"] = at + 9000 * MS  # outlives the root
    elif kind in (5, 6, 7):
        # The root says again what the calls below it used. With another agent
        # span beside it, only the parents tell what repeats what.
        root["span_attributes"]["gen_ai.operation.name"] = "invoke_agent"
        for field in ("prompt_tokens", "completion_tokens", "total_tokens", "cost"):
            root[field] = sum(call[field] for call in calls)
        root["repeats"] = True
        if kind == 7:
            wrapped = span("helper", began + MS, 10, root["id"], observation_type="agent",
                           span_attributes={"gen_ai.operation.name": "invoke_agent"})  # fmt: skip
            calls[0]["parent_span_id"] = wrapped["id"]
            for field in ("prompt_tokens", "completion_tokens", "total_tokens", "cost"):
                wrapped[field] = calls[0][field]
            wrapped["repeats"] = True
    elif kind in (8, 9):
        (root if kind == 8 else spans[1])["span_attributes"][SIMULATED] = (
            f"run-{number}"
        )
    for one in spans:  # the server works a latency out from the two times
        one["latency_ms"] = round((one["end_time"] - one["start_time"]) / MS)
    return spans


@pytest.fixture(scope="module")
def stored(client) -> list[dict[str, Any]]:
    """The spans of ``PROJECT``. One in eight is stored without the marks of the
    writers, as an older version did."""
    rng = random.Random("w6-dash")
    users = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(1500)]
    sessions = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(5000)]
    client.insert_rows("curated_end_users", [
        end_user_row(CuratedEndUser(PROJECT, user, ORG, f"user-{n}", "email", "h"), version_ns=5,
                     first_seen=START + timedelta(hours=n % 48 - 12))
        for n, user in enumerate(users)
    ])  # fmt: skip
    # The second id of a user (a session) that a migration merged.
    for table, ids in (
        ("end_user_id_remap", users),
        ("trace_session_id_remap", sessions),
    ):
        client.insert_rows(table, [
            {"old_id": min(ids[n : n + 2]), "new_id": max(ids[n : n + 2]), "project_id": PROJECT, "version": 1}
            for n in range(0, 20, 2)
        ])  # fmt: skip
    spans: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    number, now = 0, epoch_ns(END)
    while len(spans) < SPANS:
        number += 1
        trace = _trace(rng, number, users, sessions)
        spans += trace
        for one in trace:
            row = span_row(
                {k: v for k, v in one.items() if k != "repeats"}, ingested_at_ns=now
            )
            if number % 8 == 0:
                del row["attrs_string"][ROOT_MARK], row["attrs_string"][TAGS_MARK]
            rows.append(row)
        if len(rows) >= 4000:
            client.insert_rows("spans", rows)
            rows = []
    foreign = {**spans[0], "project_id": OTHER, "id": "f" * 16, "latency_ms": 10**6}
    client.insert_rows("spans", [*rows, span_row(foreign, ingested_at_ns=now)])
    survivor = {
        ids[n + k]: min(ids[n : n + 2])
        for ids in (users, sessions) for n in range(0, 20, 2) for k in (0, 1)
    }  # fmt: skip
    for one in spans:
        one["user"] = survivor.get(one["end_user_id"], one["end_user_id"])
        one["session"] = survivor.get(one["trace_session_id"], one["trace_session_id"])
        one["day"] = (one["start_time"] - START) // timedelta(days=1)
    return spans


# -- asking ---------------------------------------------------------------------------


def ask(
    client, label: str, sql: str, params: dict[str, Any] | None = None
) -> list[dict]:
    """The rows of a read, which has to end within the limit."""
    began = time.monotonic()
    rows = client.query(sql, params, timeout_seconds=LIMIT).as_dicts()
    print(f"\n{label}: {(time.monotonic() - began) * 1000:.0f} ms", end="")
    return rows


def chosen(column: str, op: str, value: Any, kind: str = "text") -> dict[str, Any]:
    config = {"filter_type": kind, "filter_op": op, "filter_value": value}
    return {"column_id": column, "filter_config": config}


WINDOW = chosen(
    "created_at", "between", [START.isoformat(), END.isoformat()], "datetime"
)


def near(value: float) -> Any:
    return pytest.approx(value, rel=1e-9, abs=1e-9)


def by_trace(spans) -> dict[str, list[dict]]:
    grouped = defaultdict(list)
    for one in spans:
        grouped[one["trace_id"]].append(one)
    return grouped


def is_root(one: dict[str, Any]) -> bool:
    return one["parent_span_id"] is None


# -- charts and dashboards --------------------------------------------------------------


@pytest.mark.parametrize("status", [None, "ERROR", "OK"])
def test_the_trace_chart_is_quick_and_counts_what_is_there(client, stored, status):
    """The default view leaves simulated traces out. Its four statements took
    over 25 s each for 100,000 spans."""
    filters = [WINDOW, TRACE_SIMULATION_EXCLUSION_FILTER]
    if status:
        filters.append(chosen("status", "equals", status))
    kept = {
        trace: spans
        for trace, spans in by_trace(stored).items()
        if any(is_root(one) and status in (None, one["status"]) for one in spans)
        and not any(SIMULATED in one["span_attributes"] for one in spans)
    }
    spans, traffic = defaultdict(list), defaultdict(int)
    for trace in kept.values():
        traffic[
            (min(one["start_time"] for one in trace) - START) // timedelta(days=1)
        ] += 1
        for one in trace:
            spans[one["day"]].append(one)

    class Service(TrajectDbQueryService):
        def execute(self, sql, params=None, **options):
            return super().execute(
                sql, params, **{**options, "timeout_ms": int(LIMIT * 1000)}
            )

    began = time.monotonic()
    charts = GridChartReader(
        PROJECT, filters, "day", service=Service(client)
    ).system_metrics()
    print(
        f"\ntrace chart, status {status}: {(time.monotonic() - began) * 1000:.0f} ms",
        end="",
    )

    def series(name: str) -> list[Any]:
        return [point.get("value", point.get("traffic")) for point in charts[name]]

    def each(value) -> list[Any]:
        return [near(value(spans[day])) if spans[day] else 0 for day in range(DAYS)]

    def used(day: list[dict], field: str) -> float:
        return sum(one[field] or 0 for one in day if not one.get("repeats"))

    assert series("traffic") == [traffic[day] for day in range(DAYS)]
    assert series("tokens") == each(lambda day: used(day, "total_tokens"))
    assert series("cost") == each(lambda day: used(day, "cost") / len(day))
    assert series("latency") == each(
        lambda day: sum(s["latency_ms"] for s in day) / len(day)
    )
    assert series("error_rate") == each(
        lambda day: 100 * sum(s["status"] == "ERROR" for s in day) / len(day)
    )
    if status == "ERROR":
        assert sum(traffic.values()) == 0  # no root failed


def board(
    client, name: str, aggregation: str, *breakdowns: str, filters: list | None = None
):
    metric = {
        "id": name,
        "name": name,
        "type": "system_metric",
        "aggregation": aggregation,
    }
    widget = boards.DashboardQueryBuilder({
        "project_ids": [PROJECT], "organization_id": ORG, "workspace_id": "w",
        "granularity": "day", "metrics": [metric], "filters": filters or [],
        "time_range": {"custom_start": START.isoformat(), "custom_end": END.isoformat()},
        "breakdowns": [{"name": one, "type": "system_metric"} for one in breakdowns],
    })  # fmt: skip
    rows = ask(
        client,
        f"dashboard {name} {aggregation} {breakdowns}",
        *widget.build_metric_query(metric),
    )
    day = epoch_ns(START), 86_400 * 10**9
    return {
        ((row["time_bucket"] - day[0]) // day[1], row.get("breakdown_value")): row[
            "value"
        ]
        for row in rows
    }


def p95(values: list[float]) -> float:
    return sorted(values)[math.floor(0.95 * len(values))]


def test_latency_widgets_read_every_root_and_nothing_else(client, stored):
    """Two roots of a trace are two, one without a root has none, and a child
    that starts before its root is none: marked by the writer or not."""
    roots = defaultdict(list)
    for one in filter(is_root, stored):
        roots[one["day"]].append(one["latency_ms"])
    assert board(client, "latency", "p95") == {
        (day, None): p95(took) for day, took in roots.items()
    }
    assert board(client, "latency", "avg") == {
        (day, None): near(sum(took) / len(took)) for day, took in roots.items()
    }
    assert board(client, "latency", "count", "status") == {
        (day, "OK"): len(took) for day, took in roots.items()
    }
    # A filter is on the root itself: none of them called a model.
    where = {"metric_type": "system_metric", "metric_name": "model", "operator": "equal_to",
             "value": "gpt-x", "source": "traces"}  # fmt: skip
    assert board(client, "latency", "avg", filters=[where]) == {}


def test_widgets_by_user_and_session_fit_the_memory_of_a_query(client, stored):
    """They read a computed column of every span next to a join: 512 MB were not
    enough for 200,000 spans."""
    users, sessions, cost = defaultdict(set), defaultdict(set), defaultdict(float)
    for one in stored:
        sessions[one["day"]].add(one["session"])
        cost[one["day"], one["session"]] += one["cost"] or 0
        if one["user"]:
            users[one["day"]].add(one["user"])
    assert board(client, "user_count", "count") == {
        (d, None): len(u) for d, u in users.items()
    }
    assert board(client, "session_count", "count") == {
        (d, None): len(s) for d, s in sessions.items()
    }
    assert board(client, "cost", "sum", "session") == {
        key: near(v) for key, v in cost.items()
    }


# -- users and sessions ---------------------------------------------------------------------


def _took(spans, owner: str) -> dict[Any, list[list[int]]]:
    """Per owner and trace the latencies of the owner's roots, first one first."""
    found: dict[Any, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for one in filter(is_root, spans):
        if one[owner]:
            found[one[owner]][one["trace_id"]].append(
                (one["start_time"], one["id"], one["latency_ms"])
            )
    return {
        k: [[t[2] for t in sorted(v)] for v in traces.values()]
        for k, traces in found.items()
    }


def test_the_users_page_sorts_all_users_by_their_latency(client, stored):
    mean = {
        user: sum(first[0] for first in traces) / len(traces)
        for user, traces in _took(stored, "user").items()
    }
    sort = [{"column_id": "avg_trace_latency", "direction": "desc"}]
    page = pages.UserPage(
        project_ids=[PROJECT], organization_id=ORG, filters=[WINDOW], sort_params=sort
    )
    rows = ask(
        client, "users by latency", *page.page(limit=50, metrics=["avg_trace_latency"])
    )
    best = sorted(mean.items(), key=lambda item: (item[1], item[0]), reverse=True)[:50]
    assert [(row["end_user_id"], row["avg_trace_latency"]) for row in rows] == [
        (user, near(took)) for user, took in best
    ]
    assert rows[0]["total_count"] == len({one["user"] for one in stored} - {None})
    # The same of a page's users alone, by every id their spans can have.
    ids = [user for user, _ in best[:20]]
    raw = {one["end_user_id"] for one in stored if one["user"] in ids}
    alone = ask(
        client, "latency of 20 users", *page.page_metrics("by_latency", sorted(raw))
    )
    assert {r["end_user_id"]: r["avg_trace_latency"] for r in alone} == {
        u: near(mean[u]) for u in ids
    }


def test_the_latency_chart_of_the_sessions(client, stored):
    began, took = {}, _took(stored, "session")
    for one in stored:
        began[one["session"]] = min(began.get(one["session"], END), one["start_time"])
    means, traffic = defaultdict(list), defaultdict(int)
    for session, first in began.items():
        day = (first - START) // timedelta(days=1)
        traffic[day] += 1
        roots = [ms for trace in took.get(session, []) for ms in trace]
        if roots:
            means[day].append(sum(roots) / len(roots))
    page = pages.SessionPage(project_ids=[PROJECT], filters=[WINDOW])
    rows = ask(client, "session latency chart", *page.series("latency", "day"))
    assert [(row["value"], row["traffic"]) for row in rows] == [
        (near(sum(means[day]) / len(means[day])), traffic[day])
        for day in sorted(traffic)
    ]


def _usage(spans, key) -> dict[Any, list[float]]:
    """Per key what its spans used, without those that repeat others' usage."""
    used: dict[Any, list[float]] = defaultdict(lambda: [0, 0, 0.0])
    for one in spans:
        if one["user"] and not one.get("repeats"):
            total = used[key(one)]
            total[0] += one["prompt_tokens"] or 0
            total[1] += one["completion_tokens"] or 0
            total[2] += one["cost"] or 0
    return used


def test_the_user_list_and_chart_leave_repeated_usage_out(client, stored):
    """Whether an agent span repeats what it wraps is settled by sums, and by
    the parents only where two such spans are in one trace."""
    window = {**WINDOW, "column_id": "start_time"}
    sort = [{"column_id": "total_cost", "direction": "desc"}]
    builder = UserListQueryBuilder(
        PROJECT, filters=[window], page_size=40, organization_id=ORG, sort_params=sort
    )
    rows = ask(client, "user list", *builder.build())
    used = _usage(stored, lambda one: one["user"])
    best = sorted(
        used, key=lambda user: (round(used[user][2], 12), user), reverse=True
    )[:40]
    assert [row["end_user_id"] for row in rows] == best
    for row in rows:
        prompt, completion, cost = used[row["end_user_id"]]
        assert (row["input_tokens"], row["output_tokens"]) == (prompt, completion)
        assert row["total_cost"] == near(cost)

    points = ask(
        client,
        "user chart",
        *UserTimeSeriesQueryBuilder(PROJECT, [window], "day").build(),
    )
    # A trace counts on the day its first span of that user starts.
    first: dict[str, datetime] = {}
    for one in stored:
        if one["user"]:
            first[one["trace_id"]] = min(
                first.get(one["trace_id"], END), one["start_time"]
            )
    days = _usage(
        stored, lambda one: (first[one["trace_id"]] - START) // timedelta(days=1)
    )
    assert [(p["prompt_tokens"], p["completion_tokens"]) for p in points] == [
        tuple(days[day][:2]) for day in sorted(days)
    ]
    assert [p["total_cost"] for p in points] == [
        near(days[day][2]) for day in sorted(days)
    ]


# -- SQL Workbench ------------------------------------------------------------------------------


def workbench(client, text: str) -> list[dict[str, Any]]:
    text = next((example.sql for example in EXAMPLES if example.id == text), text)
    scope = Scope(uuid.UUID(ORG), uuid.UUID(int=7), uuid.UUID(PROJECT), START, END)
    return ask(client, f"workbench {text[:40]!r}", compile_query(text, scope))


def test_the_sessions_per_user_example_answers(client, stored):
    seen: dict[str, list[Any]] = defaultdict(lambda: [set(), 0])
    for one in stored:
        if one["end_user_id"]:
            seen[one["end_user_id"]][0].add(one["trace_session_id"])
            seen[one["end_user_id"]][1] += 1
    names = {
        row["end_user_id"]: row["user_id"]
        for row in client.query(
            "SELECT end_user_id, user_id FROM curated_end_users WHERE first_seen >= '2026-12-01 00:00:00'"
        ).as_dicts()
    }
    assert 0 < len(names) < len(seen)  # some users were first seen before the window
    expected = sorted(
        (
            (user, names.get(user), len(sessions), n)
            for user, (sessions, n) in seen.items()
        ),
        key=lambda row: (-row[2], -row[3], row[0]),
    )[:100]
    rows = workbench(client, "sessions-per-user")
    assert [tuple(row.values()) for row in rows] == expected
    # The form it had, with every span joined, gives the same rows.
    joined = workbench(
        client,
        """SELECT s.user_id AS user_id, u.external_id AS name,
        count(DISTINCT s.session_id) AS session_count, count() AS span_count
        FROM spans AS s LEFT JOIN users AS u ON s.user_id = u.id WHERE s.user_id IS NOT NULL
        GROUP BY s.user_id, u.external_id
        ORDER BY session_count DESC, span_count DESC, s.user_id LIMIT 100""",
    )
    assert [tuple(row.values()) for row in joined] == expected


def test_a_span_without_a_user_has_none_in_the_workbench(client, stored):
    nobody = sum(one["end_user_id"] is None for one in stored)
    assert workbench(
        client, "SELECT count() AS n FROM spans WHERE user_id IS NULL"
    ) == [{"n": nobody}]
    [row] = workbench(
        client,
        "SELECT count() AS n, count(user_id) AS named, uniqExact(session_id) AS s FROM spans",
    )
    assert tuple(row.values()) == (
        len(stored),
        len(stored) - nobody,
        len({s["trace_session_id"] for s in stored}),
    )
    cost = defaultdict(float)
    for one in stored:
        if one["end_user_id"]:
            cost[one["end_user_id"]] += one["cost"] or 0
    rows = workbench(client, "costly-users-ranked")
    assert len(rows) == 50
    assert [row["total_cost"] for row in rows] == [
        pytest.approx(value, abs=1e-6)
        for value in sorted(cost.values(), reverse=True)[:50]
    ]


# -- the cells of a dataset -----------------------------------------------------------------------


def test_the_cells_of_one_dataset_are_found_by_their_ids(client):
    """The mirror writes a DELETE with the id alone and a cell that moves with
    its new dataset. ``dataset_cell_ids`` keeps the old ids; no widget may."""
    made = {
        "_peerdb_is_deleted": 0,
        "deleted": False,
        "created_at": "2026-12-02 10:00:00+00",
    }
    client.insert_rows("pg_model_hub_dataset", [
        {**made, "id": f"d{n}", "_peerdb_version": 8, "name": f"set {n}", "workspace_id": "w"} for n in range(20)
    ])  # fmt: skip
    client.insert_rows("pg_model_hub_column", [
        {**made, "id": f"k{n}", "dataset_id": f"d{n}", "_peerdb_version": 8, "name": "col k"}
        for n in range(20)
    ])
    for start in range(0, 100_000, 10_000):
        client.insert_rows(
            "pg_model_hub_row",
            [
                {**made, "id": f"r{n}", "dataset_id": f"d{n % 20}", "_peerdb_version": 8}
                for n in range(start, start + 10_000)
            ],
        )

    def cell(n: int, version: int, **fields: Any) -> dict[str, Any]:
        return {**made, "id": f"c{n:06}", "_peerdb_version": version, "dataset_id": f"d{n % 20}",
                "column_id": f"k{n % 20}", "row_id": f"r{n}", "value": "x" * 60, "status": "pass", **fields}  # fmt: skip

    for start in range(0, 100_000, 10_000):
        client.insert_rows(
            "pg_model_hub_cell", [cell(n, 8) for n in range(start, start + 10_000)]
        )
    client.insert_rows("pg_model_hub_cell", [
        cell(3, 16, value="changed"), cell(23, 16, dataset_id="d4", column_id="k4", row_id="r4"), cell(43, 16, deleted=True),
        {"id": "c000063", "_peerdb_version": 16, "_peerdb_is_deleted": 1},
    ])  # fmt: skip

    def count(**scope: Any) -> int:
        widget = boards.DatasetQueryBuilder({
            "granularity": "day", "metrics": [], "organization_id": ORG,
            "time_range": {"custom_start": START.isoformat(), "custom_end": END.isoformat()}, **scope,
        })  # fmt: skip
        source = boards._Relation(widget._cells(bind := boards.Bind(), START, END))
        rows = ask(
            client,
            f"dataset cells {scope}",
            f"SELECT count() AS n {source.render()[1]}",
            bind.params,
        )
        return rows[0]["n"]

    assert count(dataset_ids=["d3"], workspace_id="w") == 5000 - 3
    assert count(dataset_ids=["d4"], workspace_id="w") == 5000 + 1
    assert count(dataset_ids=["d3", "d4"]) == 10_000 - 2
    assert count(workspace_id="w") == 100_000 - 2
    assert count(workspace_id="another") == 0
    sql, params = boards.cell_status_values_query("w")
    assert ask(client, "cell statuses", sql, params) == [{"val": "pass"}]
    listed = client.query(
        "SELECT count() FROM dataset_cell_ids WHERE dataset_id = 'd3' AND id = 'c000063'"
    )
    assert listed.scalar() == 1  # still a hint there


def test_what_was_deleted_in_postgres_is_in_no_widget_and_not_in_the_view(client):
    """A tombstone may be a whole row, with ``deleted`` false or NULL as it was. A
    deleted parent has none for its cells: it looks like a parent not copied yet."""
    row = {"_peerdb_version": 8, "_peerdb_is_deleted": 0, "deleted": False,
           "created_at": "2026-12-02 10:00:00+00"}  # fmt: skip
    gone = {"_peerdb_version": 16, "_peerdb_is_deleted": 1}
    client.insert_rows(
        "pg_model_hub_dataset",
        [{**row, "name": "set", "workspace_id": "tomb", "id": f"t-{own}"} for own in ("kept", "gone", "back")],
    )
    client.insert_rows(
        "pg_model_hub_column",
        [
            {**row, "name": "col", "id": f"t-{own}", "dataset_id": f"t-{own}"}
            for own in ("kept", "gone", "back")
        ]
        + [{**row, "name": "col", "id": "t-col-gone", "dataset_id": "t-kept"}],
    )
    client.insert_rows(
        "pg_model_hub_row",
        [
            {**row, "id": f"t-{own}", "dataset_id": f"t-{own}"}
            for own in ("kept", "gone", "back")
        ]
        + [{**row, "id": "t-row-gone", "dataset_id": "t-kept"}],
    )
    kept = {"dataset_id": "t-kept", "column_id": "t-kept", "row_id": "t-kept"}
    cells = {
        "shown": kept,
        "tombstone": kept,
        "tombstone-null": kept,
        "tombstone-id": kept,
        "of-dataset": {"dataset_id": "t-gone", "column_id": "t-gone", "row_id": "t-gone"},
        "of-column": {**kept, "column_id": "t-col-gone"},
        "of-row": {**kept, "row_id": "t-row-gone"},
        "of-back": dict.fromkeys(kept, "t-back"),
        "ahead": {**kept, "row_id": "t-not-copied-yet"},
    }

    def cell(own: str, **fields: Any) -> dict[str, Any]:
        return {**row, **cells[own], "id": f"t-{own}", "value": "7", "status": own, **fields}

    client.insert_rows("pg_model_hub_cell", [cell(own) for own in cells])

    def in_the_view() -> set[str]:
        rows = client.query("SELECT status FROM dataset_cells WHERE id LIKE 't-%'").rows
        return {status for (status,) in rows}

    def in_widgets(**scope: Any) -> dict[str, float]:
        widget = boards.DatasetQueryBuilder({
            "granularity": "month", "organization_id": ORG,
            "metrics": [], "workflow": "dataset",
            "breakdowns": [{"type": "system_metric", "name": "cell_status", "source": "datasets"}],
            "time_range": {"custom_start": START.isoformat(), "custom_end": END.isoformat()}, **scope,
        })  # fmt: skip
        sql, params = widget.build_metric_query(
            {"type": "system_metric", "name": "row_count", "aggregation": "count"}
        )
        rows = client.query(sql, params).as_dicts()
        return {one["breakdown_value"]: one["value"] for one in rows}

    assert in_the_view() == {*cells} - {"ahead"}
    assert {*in_widgets(workspace_id="tomb")} == {*cells} - {"ahead"}

    client.insert_rows(
        "pg_model_hub_cell",
        [
            cell("tombstone", **gone),
            cell("tombstone-null", **gone, deleted=None),
            {"id": "t-tombstone-id", **gone},
        ],
    )
    client.insert_rows(
        "pg_model_hub_dataset",
        [{**row, **gone, "id": "t-gone"}, {**gone, "id": "t-back"}],
    )
    client.insert_rows(
        "pg_model_hub_dataset",
        [{**row, "id": "t-back", "workspace_id": "tomb", "_peerdb_version": 24}],
    )
    for table, dead_id in (("column", "t-col-gone"), ("row", "t-row-gone")):
        client.insert_rows(
            f"pg_model_hub_{table}",
            [{**row, **gone, "id": dead_id}, {**gone, "id": "t-back"}],
        )
        client.insert_rows(
            f"pg_model_hub_{table}",
            [{**row, "id": "t-back", "dataset_id": "t-back", "_peerdb_version": 24}],
        )
    # An older version that comes late does not bring a cell back.
    client.insert_rows("pg_model_hub_cell", [cell("tombstone")])

    # Fail-closed live-parent checks exclude cells whose dataset, column, or
    # row was hard-deleted (whether before or after schema upgrade) or absent.
    live = {"shown", "of-back"}
    assert in_the_view() == live
    assert in_widgets(workspace_id="tomb") == dict.fromkeys(live, 1)
    # Explicitly naming a hard-deleted dataset also excludes its cells.
    named = in_widgets(dataset_ids=["t-kept", "t-gone", "t-back"])
    assert named == dict.fromkeys(live, 1)
    sql, params = boards.cell_status_values_query("tomb")
    assert {one["val"] for one in client.query(sql, params).as_dicts()} == live
