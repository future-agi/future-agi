"""Charts and searches over 90 days and 200,000 spans of a real TrajectDB: the
numbers are the ones counted here in Python, after updates and deletes too, and
each read is quick.

    pytest --noconftest -p no:django -s tracer/services/trajectdb/tests/test_w9d_subsecond_rollups_and_needles_live.py

The store has nested agents that repeat the usage under them, voice calls, spans
that were sent again with other numbers and texts, tombstones, spans an older
writer stored without any mark, another project's spans, and a rare text in 3 of
them all.

Every read prints its time next to its target. It fails past ``W9D_SLACK`` (6)
times the target, since the machine that runs the tests may do other work; set 1
to hold it to the target itself. ``W9D_SPANS`` (200,000) is how many spans are
stored. The server is started here on 127.0.0.1:14616 (``TRAJECTDB_W9D_PORT``)
with 512 MB for a query and its data in /tmp/fagi-w9d; when either is taken it uses
others. Only the process started here is stopped, and its data is removed.
"""

# ruff: noqa: E402 - Django is set up before the imports that need it
from __future__ import annotations

import contextlib
import json
import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.trajectdb.apply_schema import DEFAULT_SCHEMA_DIR
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbConnectionError, TrajectDbError
from tracer.services.trajectdb.query_builders import (
    UserListQueryBuilder,
    UserTimeSeriesQueryBuilder,
)
from tracer.services.trajectdb.query_builders import dashboard_view_helpers as boards
from tracer.services.trajectdb.query_builders.filters import PAYLOAD_SQL
from tracer.services.trajectdb.query_builders.graph_charts import GridChartReader
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    SpanViewListBuilder,
    TraceViewListBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers import deletes
from tracer.services.trajectdb.writers.adapter import (
    MAX_INDEXED_BYTES,
    ROOT_MARK,
    SEARCH_INDEX_TABLE,
    SPAN_FIELDS,
    TAGS_MARK,
    epoch_ns,
    search_index_row,
    span_row,
)
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row
from tracer.services.trajectdb.writers.spans import index_span_rows, write_spans

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W9D_PORT", "14616"))
DATA = Path("/tmp/fagi-w9d")
SPANS = int(os.environ.get("W9D_SPANS", "200000"))
SLACK = float(os.environ.get("W9D_SLACK", "6"))

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

DAYS = 90
START = datetime(2026, 9, 7, tzinfo=UTC)  # a Monday
END = START + timedelta(days=DAYS)
MS = timedelta(milliseconds=1)
PROJECT, OTHER, ORG = (
    str(uuid.uuid5(uuid.NAMESPACE_URL, f"w9d/{name}"))
    for name in ("project", "other", "org")
)
NEEDLE = "Zebra-quasar_42%"
RARE_TAG = 'vip "gold", 1%'


# -- the server --------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def folder():
    own = DATA.exists()
    path = Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if own else DATA
    path.mkdir(exist_ok=True)
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(scope="module")
def client(folder):
    with socket.socket() as probe:
        taken = probe.connect_ex(("127.0.0.1", PORT)) == 0
    port = _free_port() if taken else PORT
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
            assert process.poll() is None, (folder / "server.log").read_text()[-2000:]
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


# -- the spans ----------------------------------------------------------------------


def _span(trace: str, span_id: int, at: datetime, took: int, **fields: Any) -> dict:
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": PROJECT, "org_id": ORG, "trace_id": trace,
        "id": f"{span_id:016x}", "name": "agent", "observation_type": "chain",
        "status": "OK", "start_time": at, "end_time": at + took * MS,
        "latency_ms": took, "input": "tell me about the invoice",
        "output": "it is paid", "span_attributes": {}, "tags": ["a"],
        "created_at": at, "updated_at": at, "repeats": False, **fields,
    }  # fmt: skip


USED = ("prompt_tokens", "completion_tokens", "total_tokens", "cost")


def _trace(rng: random.Random, number: int, users: list[str], sessions: list[str]):
    """A root and what it called. One in 20 says again what its calls used, and
    half of those have a second agent inside, which only its parent tells."""
    trace = str(uuid.UUID(int=rng.getrandbits(128) | 1))
    began = START + timedelta(microseconds=rng.randrange((DAYS * 86400 - 600) * 10**6))
    owner = {
        "trace_session_id": rng.choice(sessions),
        "end_user_id": rng.choice(users) if number % 9 else None,
    }
    ids = number * 64
    root = _span(trace, ids + 1, began, 0, observation_type="agent", **owner)
    spans, at = [root], began + MS
    for step in range(rng.randint(3, 16)):
        took = rng.randint(5, 3000)
        one = _span(
            trace, ids + 2 + step, at, took, parent_span_id=root["id"], **owner,
            status="ERROR" if rng.random() < 0.05 else "OK",
        )  # fmt: skip
        if step % 2:
            one |= {"name": "search", "observation_type": "tool"}
        else:
            prompt, completion = rng.randint(10, 900), rng.randint(1, 90)
            one |= {
                "name": "ask", "observation_type": "llm",
                "model": rng.choice(["gpt-x", "gpt-y"]), "prompt_tokens": prompt,
                "completion_tokens": completion, "total_tokens": prompt + completion,
                "cost": rng.randint(1, 4000) / 65536,
                "span_attributes": {
                    "gen_ai.server.time_to_first_token": rng.randint(1, 1600) / 8
                },
            }  # fmt: skip
        spans.append(one)
        at += (took + 1) * MS
    root["latency_ms"] = round((at - began) / MS)
    root["end_time"] = began + root["latency_ms"] * MS
    calls = [one for one in spans if one["observation_type"] == "llm"]
    if number % 20 == 7:
        root |= {name: sum(call[name] for call in calls) for name in USED}
        root["span_attributes"] = {"gen_ai.operation.name": "invoke_agent"}
        root["repeats"] = True
        if number % 40 == 7:
            helper = _span(
                trace, ids + 40, began + MS, 10, parent_span_id=root["id"],
                name="helper", observation_type="agent", repeats=True, **owner,
                span_attributes={"gen_ai.operation.name": "invoke_agent"},
                **{name: calls[0][name] for name in USED},
            )  # fmt: skip
            calls[0]["parent_span_id"] = helper["id"]
            spans.append(helper)
    elif number % 20 == 9:  # a voice call: its root has the talk, its turns do not
        root["observation_type"] = "conversation"
        root["span_attributes"] = {
            "call.talk_ratio": rng.randint(1, 40) / 8,
            "gen_ai.server.time_to_first_token": 1.5,
            "traceai.timing.server_ttft.unit": "s",
        }
        spans[1]["span_attributes"]["call.talk_ratio"] = 1.0
    return spans


class Store:
    """What the store has to show: the live spans of ``PROJECT``."""

    def __init__(self) -> None:
        self.live: dict[tuple[str, str], dict[str, Any]] = {}
        self.needles: set[tuple[str, str]] = set()

    def put(self, one: dict[str, Any]) -> None:
        self.live[one["trace_id"], one["id"]] = one

    @property
    def spans(self) -> list[dict[str, Any]]:
        return list(self.live.values())


def _row(one: dict[str, Any], now: int) -> dict[str, Any]:
    return span_row({k: v for k, v in one.items() if k != "repeats"}, ingested_at_ns=now)


def _unmarked(row: dict[str, Any]) -> dict[str, Any]:
    """The row as a writer from before the marks and the index stored it."""
    for name in (ROOT_MARK, TAGS_MARK, "payload_encoding"):
        row["attrs_string"].pop(name)
    row.pop("payload_encoding")
    return row


@pytest.fixture(scope="module")
def store(client) -> Store:
    rng, now, store = random.Random("w9d"), epoch_ns(END), Store()
    users = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(1500)]
    sessions = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(5000)]
    client.insert_rows("curated_end_users", [
        end_user_row(CuratedEndUser(PROJECT, user, ORG, f"user-{n}", "email", "h"),
                     version_ns=5, first_seen=START)
        for n, user in enumerate(users)
    ])  # fmt: skip
    traces: list[list[dict[str, Any]]] = []
    while sum(map(len, traces)) < SPANS:
        traces.append(_trace(rng, len(traces) + 1, users, sessions))
    # The rare text: 3 spans of 200,000, one of them stored without a mark.
    for n, (number, side, text) in enumerate((
        (len(traces) // 3 // 200 * 200 + 5, "output", f"it says {NEEDLE} here"),
        (len(traces) // 2 // 200 * 200 + 5, "input", json.dumps(f"é\n{NEEDLE}")),
        (len(traces) // 5 // 200 * 200 - 1, "output", f"legacy {NEEDLE}"),
    )):  # fmt: skip
        one = traces[number][1]
        one[side] = text
        one["tags"] = [RARE_TAG, "a"] if n < 2 else ["a"]
        store.needles.add((one["trace_id"], one["id"]))
    # The same text where nobody may find it: another project, a span that was sent
    # again without it, and one that is a tombstone.
    foreign = {**traces[11][1], "project_id": OTHER, "output": NEEDLE, "cost": 900.0}
    changed, dead = traces[33], traces[44][1]
    changed[1]["output"] = f"first {NEEDLE}"
    dead["output"] = NEEDLE
    dead["tags"] = [RARE_TAG]

    fresh: list[dict[str, Any]] = []
    older: list[dict[str, Any]] = []
    for number, trace in enumerate(traces, 1):
        for one in trace:
            store.put(one)
            row = _row(one, now)
            older.append(_unmarked(row)) if number % 200 == 0 else fresh.append(row)

    def send(rows: list[dict[str, Any]]) -> None:
        index_span_rows(rows, client=client)
        client.insert_rows("spans", rows)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(send, [fresh[n : n + 4000] for n in range(0, len(fresh), 4000)]))
    client.insert_rows("spans", older)
    send([_row(foreign, now)])

    # Sent again, by the writer the application uses: other numbers and texts.
    # Not in a trace whose agent repeats its calls: it would repeat them no more.
    spoiled = {trace[0]["trace_id"] for trace in traces if trace[0]["repeats"]}
    calls = [
        changed[1],
        *(t[1] for t in traces[50:1050] if t[0]["trace_id"] not in spoiled),
    ]
    updates = [
        {**one, "status": "ERROR", "cost": 0.25, "output": "corrected",
         "updated_at": END + timedelta(seconds=1)}
        for one in calls if one["observation_type"] == "llm"
    ]  # fmt: skip
    # An older state that arrives late changes nothing.
    late = [{**one, "cost": 700.0, "updated_at": END} for one in updates[1:50]]
    for sent in (updates, late):
        write_spans(
            [{k: v for k, v in one.items() if k != "repeats"} for one in sent],
            client=client,
        )
    for one in updates:
        store.put(one)
    # Tombstones from elsewhere, which leave their rows in the index.
    tombs = [dead, *(trace[1] for trace in traces[1100:1400] if trace[0]["trace_id"] not in spoiled)]
    client.insert_rows("spans", [
        {**_row(one, now), "_version": epoch_ns(END) + 1, "is_deleted": 1} for one in tombs
    ])  # fmt: skip
    for one in tombs:
        store.live.pop((one["trace_id"], one["id"]))
    # And the ways the application erases.
    gone = [trace[0]["trace_id"] for trace in traces[1500:1510]]
    deletes.delete_traces(PROJECT, gone, client=client)
    single = [trace[1] for trace in traces[1600:1603] if not trace[0]["repeats"]]
    deletes.delete_spans([(PROJECT, o["trace_id"], o["id"]) for o in single], client=client)
    for key in [key for key in store.live if key[0] in set(gone)]:
        store.live.pop(key)
    for one in single:
        store.live.pop((one["trace_id"], one["id"]))
    client.command("OPTIMIZE TABLE spans FINAL")
    client.command(f"OPTIMIZE TABLE {SEARCH_INDEX_TABLE} FINAL")
    print(f"\n{len(store.live)} live spans in {len(traces)} traces over {DAYS} days")
    return store


# -- asking ---------------------------------------------------------------------------


def ask(client, label: str, target_ms: int, statement) -> list[dict[str, Any]]:
    """The rows of a read, which has to be quick the first time it is asked."""
    sql, params = statement
    began = time.monotonic()
    rows = client.query(sql, params, timeout_seconds=30).as_dicts()
    took = (time.monotonic() - began) * 1000
    print(f"\n  {label}: {took:.0f} ms (target {target_ms})", end="")
    assert took < target_ms * SLACK, f"{label} took {took:.0f} ms"
    return rows


def chosen(column: str, op: str, value: Any, kind: str = "text", source: str = "") -> dict:
    config = {"filter_type": kind, "filter_op": op, "filter_value": value}
    return {"column_id": column, "filter_config": {**config, "col_type": source}}


WINDOW = chosen("created_at", "between", [START.isoformat(), END.isoformat()], "datetime")


def near(value: Any) -> Any:
    return pytest.approx(value, rel=1e-9, abs=1e-9)


def bucket_of(at: datetime, granularity: str) -> int:
    day = at.replace(hour=0, minute=0, second=0, microsecond=0)
    start = {
        "hour": at.replace(minute=0, second=0, microsecond=0),
        "day": day,
        "week": day - timedelta(days=day.weekday()),
        "month": day.replace(day=1),
    }[granularity]
    return epoch_ns(start)


def is_root(one: dict[str, Any]) -> bool:
    return one["parent_span_id"] is None


# -- dashboards --------------------------------------------------------------------------


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[min(int(0.95 * len(ordered)), len(ordered) - 1)]


def _talk(one: dict[str, Any]) -> float | None:
    ratio = one["span_attributes"].get("call.talk_ratio")
    if ratio is None or not is_root(one):
        return None
    return round(ratio / (ratio + 1) * 100, 2)


def _ttft(one: dict[str, Any]) -> float | None:
    held = one["span_attributes"]
    value = held.get("gen_ai.server.time_to_first_token")
    seconds = held.get("traceai.timing.server_ttft.unit") == "s"
    return value * 1000 if value and seconds else value


# A metric and its aggregation -> the value of a span (None for none), and what
# is made of the values of a bucket.
METRICS = {
    ("span_count", "count"): (lambda o: o["id"], len),
    ("trace_count", "count"): (lambda o: o["trace_id"], lambda v: len(set(v))),
    ("error_rate", "avg"): (lambda o: 100.0 * (o["status"] == "ERROR"), _mean),
    ("error_rate", "sum"): (lambda o: o["status"] == "ERROR", sum),
    ("total_tokens", "sum"): (lambda o: o["total_tokens"] or 0, sum),
    ("prompt_tokens", "sum"): (lambda o: o["prompt_tokens"] or 0, sum),
    ("completion_tokens", "sum"): (lambda o: o["completion_tokens"] or 0, sum),
    ("cost", "sum"): (lambda o: o["cost"] or 0, sum),
    ("cost", "avg"): (lambda o: o["cost"] or 0, _mean),
    ("latency", "avg"): (lambda o: o["latency_ms"] if is_root(o) else None, _mean),
    ("latency", "max"): (lambda o: o["latency_ms"] if is_root(o) else None, max),
    ("latency", "p95"): (lambda o: o["latency_ms"] if is_root(o) else None, _p95),
    ("time_to_first_token", "avg"): (_ttft, _mean),
    ("time_to_first_token", "max"): (_ttft, max),
    ("agent_talk_percentage", "avg"): (_talk, _mean),
}


def widget(metric: str, aggregation: str, granularity: str = "day", breakdowns=(), filters=()):
    return boards.DashboardQueryBuilder({
        "project_ids": [PROJECT], "organization_id": ORG, "workspace_id": "w",
        "granularity": granularity, "filters": list(filters),
        "metrics": [{"id": metric, "aggregation": aggregation}],
        "time_range": {"custom_start": START.isoformat(), "custom_end": END.isoformat()},
        "breakdowns": [{"name": one, "type": "system_metric"} for one in breakdowns],
    }).build_all_queries()[0][:2]  # fmt: skip


def counted(spans, metric, aggregation, granularity="day", label=None) -> dict:
    of_span, of_bucket = METRICS[metric, aggregation]
    held = defaultdict(list)
    for one in spans:
        if (value := of_span(one)) is not None:
            key = bucket_of(one["start_time"], granularity)
            held[(key, label(one)) if label else key].append(value)
    return {key: near(of_bucket(values)) for key, values in held.items()}


@pytest.mark.parametrize(("metric", "aggregation"), METRICS)
def test_ninety_days_of_a_metric(client, store, metric, aggregation):
    """No drift: what was sent again counts once and as it is now, and what was
    deleted, in any way, not at all."""
    statement = widget(metric, aggregation)
    rows = ask(client, f"{metric} {aggregation}", 200, statement)
    shown = {row["time_bucket"]: row["value"] for row in rows}
    assert shown == counted(store.spans, metric, aggregation)


@pytest.mark.parametrize("granularity", ["hour", "week", "month"])
@pytest.mark.parametrize("metric", [("cost", "sum"), ("trace_count", "count"), ("latency", "avg")])
def test_other_buckets(client, store, metric, granularity):
    rows = ask(client, f"{metric[0]} by {granularity}", 200, widget(*metric, granularity))
    shown = {row["time_bucket"]: row["value"] for row in rows}
    assert shown == counted(store.spans, *metric, granularity)


@pytest.mark.parametrize("metric", [
    ("cost", "sum"), ("error_rate", "avg"), ("trace_count", "count"), ("latency", "avg"),
    ("latency", "p95"),
])  # fmt: skip
def test_by_model(client, store, metric):
    """A span without a model is under the empty label, however it is stored."""
    rows = ask(client, f"{metric[0]} by model", 200, widget(*metric, breakdowns=["model"]))
    shown = {(row["time_bucket"], row["breakdown_value"]): row["value"] for row in rows}
    assert shown == counted(store.spans, *metric, label=lambda one: one["model"] or "")


def test_by_user_and_with_filters(client, store):
    def rule(name, operator, value):
        return {"metric_type": "system_metric", "metric_name": name, "operator": operator, "value": value}

    rows = ask(client, "errors by user", 1000, widget("error_rate", "avg", breakdowns=["user"]))
    named = {u["end_user_id"]: u["user_id"] for u in client.query(
        "SELECT end_user_id, user_id FROM curated_end_users WHERE project_id = {p:String}", {"p": PROJECT}
    ).as_dicts()}  # fmt: skip
    of_users = [one for one in store.spans if one["end_user_id"]]
    shown = {(row["time_bucket"], row["breakdown_value"]): row["value"] for row in rows}
    assert shown == counted(of_users, "error_rate", "avg", label=lambda one: named[one["end_user_id"]])
    for label, filters, keep in (
        ("one model", [rule("model", "equal_to", "gpt-x")], lambda o: o["model"] == "gpt-x"),
        ("no failure", [rule("status", "not_equal_to", "ERROR")], lambda o: o["status"] != "ERROR"),
        ("slow", [rule("latency", "greater_than", 500)], lambda o: o["latency_ms"] > 500),
        ("rare tag", [rule("tag", "contains", [RARE_TAG])], lambda o: RARE_TAG in o["tags"]),
        ("not the tag", [rule("tag", "not_contains", [RARE_TAG])], lambda o: RARE_TAG not in o["tags"]),
    ):
        rows = ask(client, f"cost, {label}", 200, widget("cost", "sum", filters=filters))
        shown = {row["time_bucket"]: row["value"] for row in rows}
        assert shown == counted(filter(keep, store.spans), "cost", "sum"), label


def test_no_view_is_fed_by_the_spans():
    """On 1.14.2 every erasure would build it again from all spans, 30 s for one
    trace of 2,000,000 spans, and a read of it takes longer than one of them."""
    statements = "".join(
        line
        for path in DEFAULT_SCHEMA_DIR.glob("*.sql")
        for line in path.read_text().splitlines(keepends=True)
        if not line.lstrip().startswith("--")
    )
    views = [part.split(";")[0] for part in statements.split("CREATE MATERIALIZED VIEW")[1:]]
    assert views and not any("FROM spans" in view for view in views)


# -- the rare text -------------------------------------------------------------------------


def found(client, builder, label: str, target: int, *filters) -> set:
    lister = builder(PROJECT, filters=[WINDOW, *filters], page_size=50)
    rows = ask(client, label, target, lister.build())
    assert all(row["project_id"] == PROJECT for row in rows)
    return {(row["trace_id"], row["span_id"]) for row in rows}


def text(column: str, value: str) -> dict:
    return chosen(column, "contains", value, source="SYSTEM_METRIC")


@pytest.mark.parametrize("needle", [NEEDLE, "ebra-quasar_42%", "a-quasar", "_42%"])
def test_the_needles_are_found_and_nothing_else(client, store, needle):
    """In 3 of 200,000 spans. Not the span that lost the text when it was sent
    again, nor the tombstone, nor the other project's, whose texts are all still
    in the index or were."""
    inputs = {k for k in store.needles if needle in (store.live[k]["input"] or "")}
    outputs = store.needles - inputs
    assert len(inputs) == 1 and len(outputs) == 2
    listed = lambda *f: found(client, SpanViewListBuilder, f"spans with {needle!r}", 200, *f)  # noqa: E731
    assert listed(text("output", needle)) == outputs
    assert listed(text("input", needle)) == inputs
    assert listed(text("input_output", needle.upper())) == store.needles
    assert listed(text("output", needle), text("input", "invoice")) == outputs
    # A trace is listed when any of its spans has the text.
    traces = found(client, TraceViewListBuilder, f"traces with {needle!r}", 200, text("input_output", needle))
    assert {trace for trace, _ in traces} == {trace for trace, _ in store.needles}


def test_case_and_absence(client, store):
    lower = NEEDLE.lower()
    assert found(client, SpanViewListBuilder, "other case", 200, text("output", lower)) == set()
    assert found(client, SpanViewListBuilder, "nowhere", 200, text("output", "no such text")) == set()
    without = SpanViewListBuilder(
        PROJECT, filters=[WINDOW, chosen("output", "not_contains", "paid", source="SYSTEM_METRIC")], page_size=1000
    )
    rows = client.query(*without.build(), timeout_seconds=60).as_dicts()
    assert {row["span_id"] for row in rows} <= {o["id"] for o in store.spans if "paid" not in o["output"]}


def test_a_common_text_fills_the_newest_page(client, store):
    builder = SpanViewListBuilder(PROJECT, filters=[WINDOW, text("output", "paid")], page_size=50)
    rows = ask(client, "a text of most spans", 1000, builder.build())
    times = sorted((epoch_ns(o["start_time"]) for o in store.spans if "paid" in o["output"]), reverse=True)
    assert [row["start_ns"] for row in rows] == times[:50]


# -- users and calls -------------------------------------------------------------------------


def test_users_with_nested_agents(client, store):
    """An agent span that repeats the usage under it does not count twice, also
    where only the parents tell which one it is."""
    window = {**WINDOW, "column_id": "start_time"}
    assert sum(one["repeats"] for one in store.spans) > 100
    began: dict[str, datetime] = {}
    of_user: dict[str, list[dict]] = defaultdict(list)
    for one in store.spans:
        if one["end_user_id"]:
            of_user[one["end_user_id"]].append(one)
            began[one["trace_id"]] = min(began.get(one["trace_id"], END), one["start_time"])
    days: dict[int, dict[str, Any]] = defaultdict(lambda: {"users": set(), "cost": 0.0, "tokens": 0})
    for user, spans in of_user.items():
        for one in spans:
            day = days[bucket_of(began[one["trace_id"]], "day")]
            day["users"].add(user)
            if not one["repeats"]:
                day["cost"] += one["cost"] or 0
                day["tokens"] += one["total_tokens"] or 0
    rows = ask(client, "users over time", 500, UserTimeSeriesQueryBuilder(PROJECT, [window], "day").build())
    assert {row["time_bucket"]: (row["active_users"], row["total_cost"], row["total_tokens"]) for row in rows} == {
        day: (len(held["users"]), near(held["cost"]), held["tokens"]) for day, held in days.items()
    }
    rows = ask(client, "users list", 500, UserListQueryBuilder(
        PROJECT, filters=[window], page_size=40, organization_id=ORG,
        sort_params=[{"column_id": "total_tokens", "direction": "desc"}],
    ).build())  # fmt: skip
    tokens = {u: sum(o["total_tokens"] or 0 for o in s if not o["repeats"]) for u, s in of_user.items()}
    assert [row["total_tokens"] for row in rows] == sorted(tokens.values(), reverse=True)[:40]
    for row in rows:
        spans = of_user[row["end_user_id"]]
        first: dict[str, dict] = {}
        for one in spans:
            held = first.get(one["trace_id"])
            if held is None or (one["start_time"], -one["latency_ms"]) < (held["start_time"], -held["latency_ms"]):
                first[one["trace_id"]] = one
        assert row["num_traces"] == len(first)
        assert row["cost_known_subtotal"] == near(sum(o["cost"] or 0 for o in spans if not o["repeats"]))
        assert row["avg_trace_latency"] == pytest.approx(_mean([o["latency_ms"] for o in first.values()]), abs=0.01)


def test_voice_charts(client, store):
    calls = [one for one in store.spans if one["observation_type"] == "conversation"]
    assert len(calls) > 100
    reader = GridChartReader(PROJECT, [WINDOW], "day", grain="voice", service=TrajectDbQueryService(client))
    times: dict[str, float] = {}

    def timed(label, read):
        began = time.monotonic()
        answer = read()
        times[label] = (time.monotonic() - began) * 1000
        print(f"\n  voice {label}: {times[label]:.0f} ms (target 500)", end="")
        assert times[label] < 500 * SLACK
        return answer

    def expected(value) -> dict[str, Any]:
        days = defaultdict(list)
        for one in calls:
            days[one["start_time"].date().isoformat()].append(value(one))
        return {day: near(_mean(values)) for day, values in days.items()}

    def points(series, name="value") -> dict[str, Any]:
        return {p["timestamp"][:10]: p[name] for p in series if p[name] not in (None, 0)}

    assert points(timed("talk", lambda: reader.derived_metric("agent_talk_percentage"))) == expected(_talk)
    assert points(timed("time to first token", lambda: reader.derived_metric("time_to_first_token"))) == expected(_ttft)
    charts = timed("system metrics", reader.system_metrics)
    traffic = {p["timestamp"][:10]: p["traffic"] for p in charts["traffic"] if p["traffic"]}
    assert sum(traffic.values()) == len(calls)


# -- the index -----------------------------------------------------------------------------------


def _marks(client, trace: str) -> dict[str, str]:
    rows = client.query(
        f"SELECT span_id, {PAYLOAD_SQL} AS mark FROM spans WHERE project_id = {{p:String}} AND trace_id = {{t:String}}",
        {"p": PROJECT, "t": trace},
    ).as_dicts()
    return {row["span_id"]: row["mark"] for row in rows}


def _of(trace: str, number: int, **fields: Any) -> dict[str, Any]:
    one = _span(trace, number, END - timedelta(hours=1), 5, **fields)
    one.pop("repeats")
    return one


def test_a_span_is_marked_only_when_its_texts_are_whole_in_the_index(client, store):
    trace, needle = str(uuid.uuid4()), f"plover {uuid.uuid4().hex}"
    long = "x" * MAX_INDEXED_BYTES + needle
    forged = {"payload_encoding": "indexed"}
    write_spans([
        _of(trace, 1, output=needle), _of(trace, 2, output=long),
        _of(trace, 3, output=f'"a" and {needle} "b"', span_attributes=forged),
    ], client=client)  # fmt: skip
    ids = {name: f"{name:016x}" for name in (1, 2, 3)}
    assert _marks(client, trace) == {ids[1]: "indexed", ids[2]: "inline", ids[3]: "inline"}
    wanted = {(trace, one) for one in ids.values()}
    assert found(client, SpanViewListBuilder, "long and odd texts", 1000, text("output", needle)) == wanted
    deletes.delete_traces(PROJECT, [trace], client=client)


class _NoIndex:
    """The client of a server whose index takes nothing."""

    def __init__(self, client) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def insert_rows(self, table: str, rows: Any, **kwargs: Any) -> int:
        if table == SEARCH_INDEX_TABLE:
            raise TrajectDbConnectionError("refused")
        return self._client.insert_rows(table, rows, **kwargs)


def test_a_failed_index_loses_no_span_and_no_hit(client, store):
    trace, needle = str(uuid.uuid4()), f"plover {uuid.uuid4().hex}"
    assert write_spans([_of(trace, 1, output=needle)], client=_NoIndex(client)) == 1
    assert _marks(client, trace) == {f"{1:016x}": "inline"}
    assert found(client, SpanViewListBuilder, "not indexed", 1000, text("output", needle)) == {(trace, f"{1:016x}")}
    # Sent again with the index there, it is.
    newer = _of(trace, 1, output=needle, updated_at=END)
    write_spans([newer], client=client)
    assert _marks(client, trace) == {f"{1:016x}": "indexed"}
    deletes.delete_traces(PROJECT, [trace], client=client)


def test_a_parent_that_only_the_span_knows(client, store):
    """The proof of nested agents reads parents from the index. A span that is not
    in it, whatever it says of itself, has its parent read from the span."""
    nested = next(
        one["trace_id"] for one in store.spans if one["name"] == "helper" and one["end_user_id"]
    )
    window = {**WINDOW, "column_id": "start_time"}
    ask_series = lambda: client.query(  # noqa: E731
        *UserTimeSeriesQueryBuilder(PROJECT, [window], "day").build(), timeout_seconds=30
    ).rows
    before = ask_series()
    client.command(
        f"DELETE FROM {SEARCH_INDEX_TABLE} WHERE project_id = {{p:String}} AND trace_id = {{t:String}}",
        {"p": PROJECT, "t": nested},
    )
    assert client.query(
        f"SELECT count() FROM {SEARCH_INDEX_TABLE} WHERE trace_id = {{t:String}}", {"t": nested}
    ).scalar() == 0
    client.command("SYSTEM FLUSH LOGS")
    assert [tuple(map(near, row)) for row in before] == [tuple(row) for row in ask_series()]
    rows = [_row(one, 1) for key, one in store.live.items() if key[0] == nested]
    client.insert_rows(SEARCH_INDEX_TABLE, [search_index_row(row)[0] for row in rows])


@pytest.mark.parametrize("way", ["trace", "clear", "span", "marked deleted", "age"])
def test_an_erased_span_leaves_no_text_in_the_index(client, store, folder, way):
    project = str(uuid.uuid4())
    trace, secret = str(uuid.uuid4()), f"secret{uuid.uuid4().hex}"
    one = {**_of(trace, 1, input=secret, output=f"it is {secret}"), "project_id": project}
    kept = {**_of(trace, 2, output="kept"), "project_id": project}
    if way == "age":
        one |= {"start_time": START, "end_time": START}
    write_spans([one, kept], client=client)

    def left() -> list[dict]:
        return client.query(
            f"SELECT span_id, input_text FROM {SEARCH_INDEX_TABLE} WHERE project_id = {{p:String}}", {"p": project}
        ).as_dicts()

    assert {row["span_id"] for row in left()} == {one["id"], kept["id"]}
    if way == "trace":
        deletes.delete_traces(project, [trace], client=client)
    elif way == "clear":
        deletes.clear_traces(project, [trace], client=client)
    elif way == "span":
        deletes.delete_spans([(project, trace, one["id"])], client=client)
    elif way == "marked deleted":
        write_spans([{**one, "deleted": True}], client=client)
    else:
        deletes.expire_project(project, START + timedelta(days=1), timeout_seconds=30, client=client)
    remains = set() if way in ("trace", "clear") else {kept["id"]}
    assert {row["span_id"] for row in left()} == remains
    client.command(f"OPTIMIZE TABLE {SEARCH_INDEX_TABLE} FINAL")
    held = [
        path for path in (folder / "db" / "custom_tables").rglob("*")
        if path.is_file() and SEARCH_INDEX_TABLE in str(path) and secret.encode() in path.read_bytes()
    ]  # fmt: skip
    assert held == []


# -- the cells of a workspace ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cells(client) -> dict[str, Any]:
    """500,000 cells in 50 datasets. One dataset, one column and one row in 50 are
    deleted, one row was never mirrored, and one cell in 97 is deleted."""
    total = int(os.environ.get("W9D_CELLS", "500000"))
    name = lambda *parts: str(uuid.uuid5(uuid.NAMESPACE_OID, "-".join(map(str, parts))))  # noqa: E731
    base = {"_peerdb_version": 8, "_peerdb_is_deleted": 0, "deleted": False, "created_at": "2026-09-08 10:00:00+00"}
    client.insert_rows("pg_model_hub_dataset", [
        {**base, "id": name("d", d), "name": f"ds{d}", "workspace_id": "w" if d < 48 else "other", "deleted": d == 47}
        for d in range(50)
    ])  # fmt: skip
    client.insert_rows("pg_model_hub_column", [
        {**base, "id": name("k", d, k), "dataset_id": name("d", d), "name": f"k{k}", "source": "", "deleted": (d, k) == (0, 9)}
        for d in range(50) for k in range(10)
    ])  # fmt: skip
    per = total // 500
    client.insert_rows("pg_model_hub_row", (
        {**base, "id": name("r", d, r), "dataset_id": name("d", d), "deleted": r % 50 == 0}
        for d in range(50) for r in range(per) if r != 7
    ))  # fmt: skip
    truth = {"cells": 0, "failed": 0, "per_day": defaultdict(int)}

    def rows():
        for i in range(total):
            d, k, r = i % 50, i // 50 % 10, i // 500
            dead, failed, day = i % 97 == 0, i % 11 == 0, 8 + i % 15
            if d < 47 and (d, k) != (0, 9) and r % 50 and r != 7 and not dead:
                truth["cells"] += 1
                truth["failed"] += failed
                truth["per_day"][epoch_ns(datetime(2026, 9, day, tzinfo=UTC))] += 1
            yield {
                **base, "id": name("c", i), "deleted": dead, "dataset_id": name("d", d), "column_id": name("k", d, k),
                "row_id": name("r", d, r), "value": "some cell text " * 4, "status": "error" if failed else "pass",
                "created_at": f"2026-09-{day:02d} 10:00:00+00",
            }  # fmt: skip

    client.insert_rows("pg_model_hub_cell", rows())
    for table in ("dataset", "column", "row", "cell"):
        client.command(f"OPTIMIZE TABLE pg_model_hub_{table} FINAL")
    return {**truth, "name": name}


def test_every_cell_of_a_workspace(client, cells):
    """It needed more memory than the 512 MB of a query, so the widget was an
    error. A deleted dataset, column, row or cell, a row that is not known and the
    other workspace's datasets are in no number."""
    def ask_cells(metric, aggregation, **config):
        builder = boards.DatasetQueryBuilder({
            "workspace_id": "w", "organization_id": ORG, "granularity": "day", "metrics": [], **config,
            "time_range": {"custom_start": START.isoformat(), "custom_end": END.isoformat()},
        })  # fmt: skip
        metric = metric if isinstance(metric, dict) else {"id": metric, "name": metric, "type": "system_metric"}
        label = f"cells, {metric['id']} {aggregation} {[b['name'] for b in config.get('breakdowns', [])]}"
        return ask(client, label, 500, builder.build_metric_query({**metric, "aggregation": aggregation}))

    by = lambda name: {"breakdowns": [{"name": name, "type": "system_metric", "source": "datasets"}]}  # noqa: E731
    rows = ask_cells("row_count", "count")
    assert {row["time_bucket"]: row["value"] for row in rows} == dict(cells["per_day"])
    rows = ask_cells("row_count", "count", **by("cell_status"))
    assert sum(row["value"] for row in rows if row["breakdown_value"] == "error") == cells["failed"]
    rows = ask_cells("row_count", "count", **by("dataset"))
    assert {row["breakdown_value"] for row in rows} == {f"ds{d}" for d in range(47)}
    assert sum(row["value"] for row in rows) == cells["cells"]
    rows = ask_cells("cell_error_rate", "avg")
    share = sum(row["value"] * cells["per_day"][row["time_bucket"]] for row in rows) / 100
    assert share == near(cells["failed"])
    one = {"type": "custom_column", "id": "one", "name": "one", "column_id": cells["name"]("k", 3, 2), "data_type": "boolean"}
    small = sum(row["value"] for row in ask_cells(one, "count"))
    gone = {**one, "column_id": cells["name"]("k", 0, 9)}
    assert 0 < small < cells["cells"] / 400 and ask_cells(gone, "count") == []


def test_dataset_cells_enforce_dataset_bound_parents_and_deletes(client):
    """Codex P0-1 regression: every dataset read path (whole-workspace CTE plan,
    explicit dataset_ids ``_cells`` path, and ``cell_status_values_query``) must
    reject cross-dataset columns/rows, NULL parent dataset_id, hard-deleted,
    soft-deleted, and missing parents fail-closed."""
    ws = f"w-iso-{uuid.uuid4().hex[:8]}"
    other_ws = f"w-iso-other-{uuid.uuid4().hex[:8]}"
    uid = lambda tag: str(uuid.uuid5(uuid.NAMESPACE_OID, f"{ws}/{tag}"))  # noqa: E731
    base = {
        "_peerdb_version": 10,
        "_peerdb_is_deleted": 0,
        "deleted": False,
        "created_at": "2026-09-10 10:00:00+00",
    }
    client.insert_rows("pg_model_hub_dataset", [
        {**base, "id": uid("ds_a"), "name": "ds_a", "workspace_id": ws},
        {**base, "id": uid("ds_b"), "name": "ds_b", "workspace_id": ws},
        {**base, "id": uid("ds_other"), "name": "ds_other", "workspace_id": other_ws},
        {**base, "id": uid("ds_soft"), "name": "ds_soft", "workspace_id": ws, "deleted": True},
        {**base, "id": uid("ds_hard"), "name": "ds_hard", "workspace_id": ws, "_peerdb_is_deleted": 1},
    ])
    client.insert_rows("pg_model_hub_column", [
        {**base, "id": uid("col_a"), "dataset_id": uid("ds_a"), "name": "col_a", "source": ""},
        {**base, "id": uid("col_b"), "dataset_id": uid("ds_b"), "name": "col_b", "source": ""},
        {**base, "id": uid("col_other"), "dataset_id": uid("ds_other"), "name": "col_other", "source": ""},
        {**base, "id": uid("col_null_ds"), "dataset_id": None, "name": "col_null", "source": ""},
        {**base, "id": uid("col_soft"), "dataset_id": uid("ds_a"), "name": "col_soft", "source": "", "deleted": True},
        {**base, "id": uid("col_hard"), "dataset_id": uid("ds_a"), "name": "col_hard", "source": "", "_peerdb_is_deleted": 1},
    ])
    client.insert_rows("pg_model_hub_row", [
        {**base, "id": uid("row_a"), "dataset_id": uid("ds_a")},
        {**base, "id": uid("row_b"), "dataset_id": uid("ds_b")},
        {**base, "id": uid("row_other"), "dataset_id": uid("ds_other")},
        {**base, "id": uid("row_null_ds"), "dataset_id": None},
        {**base, "id": uid("row_soft"), "dataset_id": uid("ds_a"), "deleted": True},
        {**base, "id": uid("row_hard"), "dataset_id": uid("ds_a"), "_peerdb_is_deleted": 1},
    ])
    cell_base = {**base, "value": "v"}
    client.insert_rows("pg_model_hub_cell", [
        # Valid control cell in ds_b (shares row_b with malformed cross_row_same_ws below!)
        {**cell_base, "id": uid("valid_b"), "dataset_id": uid("ds_b"), "column_id": uid("col_b"), "row_id": uid("row_b"), "status": "valid_b"},
        # Cross-dataset column (same workspace, other workspace, NULL col.dataset_id)
        {**cell_base, "id": uid("bad_col_same_ws"), "dataset_id": uid("ds_a"), "column_id": uid("col_b"), "row_id": uid("row_a"), "status": "LEAK_COL_SAME_WS"},
        {**cell_base, "id": uid("bad_col_other_ws"), "dataset_id": uid("ds_a"), "column_id": uid("col_other"), "row_id": uid("row_a"), "status": "LEAK_COL_OTHER_WS"},
        {**cell_base, "id": uid("bad_col_null_ds"), "dataset_id": uid("ds_a"), "column_id": uid("col_null_ds"), "row_id": uid("row_a"), "status": "LEAK_COL_NULL_DS"},
        {**cell_base, "id": uid("bad_col_null_row"), "dataset_id": uid("ds_a"), "column_id": uid("col_b"), "row_id": None, "status": "LEAK_COL_NULL_ROW"},
        # Cross-dataset row (same workspace, other workspace, NULL row.dataset_id, deleted=None)
        {**cell_base, "id": uid("bad_row_same_ws"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_b"), "status": "LEAK_ROW_SAME_WS"},
        {**cell_base, "id": uid("bad_row_other_ws"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_other"), "status": "LEAK_ROW_OTHER_WS"},
        {**cell_base, "id": uid("bad_row_null_ds"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_null_ds"), "status": "LEAK_ROW_NULL_DS"},
        {**cell_base, "id": uid("bad_row_null_del"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_b"), "deleted": None, "status": "LEAK_ROW_NULL_DEL"},
        # Soft-deleted, hard-deleted, and missing parents
        {**cell_base, "id": uid("bad_ds_soft"), "dataset_id": uid("ds_soft"), "column_id": uid("col_a"), "row_id": uid("row_a"), "status": "LEAK_DS_SOFT"},
        {**cell_base, "id": uid("bad_ds_hard"), "dataset_id": uid("ds_hard"), "column_id": uid("col_a"), "row_id": uid("row_a"), "status": "LEAK_DS_HARD"},
        {**cell_base, "id": uid("bad_ds_missing"), "dataset_id": uid("ds_missing"), "column_id": uid("col_a"), "row_id": uid("row_a"), "status": "LEAK_DS_MISSING"},
        {**cell_base, "id": uid("bad_col_soft"), "dataset_id": uid("ds_a"), "column_id": uid("col_soft"), "row_id": uid("row_a"), "status": "LEAK_COL_SOFT"},
        {**cell_base, "id": uid("bad_col_hard"), "dataset_id": uid("ds_a"), "column_id": uid("col_hard"), "row_id": uid("row_a"), "status": "LEAK_COL_HARD"},
        {**cell_base, "id": uid("bad_col_missing"), "dataset_id": uid("ds_a"), "column_id": uid("col_missing"), "row_id": uid("row_a"), "status": "LEAK_COL_MISSING"},
        {**cell_base, "id": uid("bad_row_soft"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_soft"), "status": "LEAK_ROW_SOFT"},
        {**cell_base, "id": uid("bad_row_hard"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_hard"), "status": "LEAK_ROW_HARD"},
        {**cell_base, "id": uid("bad_row_missing"), "dataset_id": uid("ds_a"), "column_id": uid("col_a"), "row_id": uid("row_missing"), "status": "LEAK_ROW_MISSING"},
    ])

    def query_by_status(**scope: Any) -> dict[str, int]:
        builder = boards.DatasetQueryBuilder({
            "organization_id": ORG, "granularity": "day", "metrics": [],
            "breakdowns": [{"name": "cell_status", "type": "system_metric", "source": "datasets"}],
            "time_range": {"custom_start": START.isoformat(), "custom_end": END.isoformat()},
            **scope,
        })
        rows = client.query(*builder.build_metric_query({
            "id": "row_count", "name": "row_count", "type": "system_metric", "aggregation": "count",
        })).as_dicts()
        return {row["breakdown_value"]: row["value"] for row in rows}

    # ds_a has ONLY invalid/cross-dataset/deleted-parent cells -> must return 0 cells!
    assert query_by_status(dataset_ids=[uid("ds_a")], workspace_id=ws) == {}
    # Explicit dataset_ids across all ds in ws -> ONLY valid_b counts!
    assert query_by_status(
        dataset_ids=[uid("ds_a"), uid("ds_b"), uid("ds_soft"), uid("ds_hard"), uid("ds_other")],
        workspace_id=ws,
    ) == {"valid_b": 1}
    # Whole-workspace CTE path -> ONLY valid_b counts (0 leaks, valid_b preserved)!
    assert query_by_status(workspace_id=ws) == {"valid_b": 1}
    # cell_status_values_query -> ONLY valid_b!
    statuses = [row["val"] for row in client.query(*boards.cell_status_values_query(ws)).as_dicts()]
    assert statuses == ["valid_b"]
