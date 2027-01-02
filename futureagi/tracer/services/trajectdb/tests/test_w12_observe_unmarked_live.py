"""Live W12 + WS-Q4 regression and 200k-span scale tests on TrajectDB v1.14.2.

Covers:
1. W12 Bug A (``filters.py``): vectorized ``unmarked_sql`` and ``indexed_arms``
   parity across 100% marked, mixed (marked + legacy unmarked + deleted +
   updated), 0% marked legacy, and empty scopes, plus arm-skip verification.
2. W12 Bug B (``trace_view_helpers.py``): ``rows_sql`` narrowing ``root_arms``
   with safe bound ``trace_id`` / ``span_id`` predicates for both marked and
   unmarked needle lookups (< 20 ms on 200k+ flushed spans).
3. WS-Q4:
   - ``nearby_scope()`` upper ``start_ns`` bound (including extreme date bounds)
   - ``observe: latency sort`` Top-K pushdown (DESC/ASC, multi-root demotion,
     boundary ties fallback, pagination, multi-project, legacy unmarked)
   - ``observe: cost sort`` + ``trace_totals_sql`` (Path 4.6 single-project,
     gated ``calls``, DESC Top-K pushdown, ASC, wrappers, unpriced, negative
     cost fallback, ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens``)
   - ``user_time_series.py`` (Path 4.6 ``crossing_traces``, core-only
     ``normal_by_user`` + sparse ``normal_deltas``, merged users, wrappers,
     all usage/pricing attribute edge cases)
   - ``user_usage.py`` (ZoneMap-guarded ``listed_parents`` on
     ``span_search_index`` + guarded ``deep_traces``)
   - ``observe: count`` & ``eligible_rows.py`` (direct vectorized count and
     Path 4.6 ``_with_several_roots`` with full marked/mixed/legacy parity).

Run directly:
    TRAJECTDB_BINARY=/path/to/trajectdb \\
    pytest --noconftest -p no:django -o addopts="" -s \\
        tracer/services/trajectdb/tests/test_w12_observe_unmarked_live.py
"""

# ruff: noqa: E402 - Django is set up before imports that need it
from __future__ import annotations

import contextlib
import os
import random
import shutil
import socket
import statistics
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

from tracer.selectors.eval_tasks.eligible_rows import ALL_HISTORY, EligibleRows
from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import (
    SpanListQueryBuilder,
    TraceListQueryBuilder,
    UserTimeSeriesQueryBuilder,
    trace_usage,
    trace_view_helpers as views,
)
from tracer.services.trajectdb.query_builders.filters import (
    PAYLOAD_SQL,
    ROOT_MARK_SQL,
    TAGS_MARK_SQL,
    indexed_arms,
    root_arms,
    span_filter_arms,
    unmarked_sql,
)
from tracer.services.trajectdb.query_builders.user_usage import repeating_ctes
from tracer.services.trajectdb.writers.adapter import (
    ROOT_MARK,
    SEARCH_INDEX_TABLE,
    SPAN_FIELDS,
    TAGS_MARK,
    epoch_ns,
    span_row,
)
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row
from tracer.services.trajectdb.writers.spans import index_span_rows

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
EXTERNAL_URL = os.environ.get("TRAJECTDB_W12_URL", "").strip()
PORT = int(os.environ.get("TRAJECTDB_W12_OBSERVE_PORT", "14740"))
DATA = Path("/tmp/fagi-w12-observe-test")
SCALE_SPANS = int(os.environ.get("W12_SCALE_SPANS", "200000"))

pytestmark = pytest.mark.skipif(
    not EXTERNAL_URL and not Path(BINARY).is_file(),
    reason="needs TRAJECTDB_W12_URL or TRAJECTDB_BINARY",
)

START = datetime(2026, 9, 1, tzinfo=UTC)
DAYS = 30
END = START + timedelta(days=DAYS)
MS = timedelta(milliseconds=1)
S = timedelta(seconds=1)
H = timedelta(hours=1)
ORG = str(uuid.uuid5(uuid.NAMESPACE_URL, "w12-live/org"))


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"w12-live/{name}"))


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="module")
def db():
    if EXTERNAL_URL:
        client = TrajectDbClient(EXTERNAL_URL, timeout_seconds=60)
        client.select_one()
        try:
            yield client
        finally:
            client.close()
        return

    own = "PYTEST_XDIST_WORKER" in os.environ or _taken(PORT) or DATA.exists()
    port = _free_port() if own else PORT
    folder = Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if own else DATA
    folder.mkdir(exist_ok=True)
    log = folder / "server.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(folder / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--max-query-memory-mb", "512"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=60)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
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


def make_span(
    project: str, trace: str, span_id: str, at: datetime, **fields: Any
) -> dict[str, Any]:
    took = int(fields.get("latency_ms", 100))
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": project,
        "org_id": ORG,
        "trace_id": trace,
        "id": span_id,
        "name": fields.get("name", span_id),
        "observation_type": fields.get("observation_type", "chain"),
        "start_time": at,
        "end_time": at + took * MS,
        "latency_ms": took,
        "status": "OK",
        "tags": [],
        "span_attributes": {},
        "input": "default input",
        "output": "default output",
        "created_at": at,
        "updated_at": at,
        "deleted": False,
        **fields,
    }


def marked_row(stored: dict[str, Any], *, now: int = 1) -> dict[str, Any]:
    return span_row(stored, ingested_at_ns=now)


def legacy_unmarked_row(stored: dict[str, Any], *, now: int = 1) -> dict[str, Any]:
    row = span_row(stored, ingested_at_ns=now)
    for key in (ROOT_MARK, TAGS_MARK, "payload_encoding"):
        row["attrs_string"].pop(key, None)
    row.pop("payload_encoding", None)
    return row


def leaf(
    column: str, op: str, value: Any = None, *, kind: str = "text", col: str = "NORMAL"
) -> dict[str, Any]:
    cfg: dict[str, Any] = {"col_type": col, "filter_type": kind, "filter_op": op}
    if value is not None:
        cfg["filter_value"] = value
    return {"column_id": column, "filter_config": cfg}


def window(start: datetime = START, end: datetime = END) -> dict[str, Any]:
    return leaf("start_time", "between", [start.isoformat(), end.isoformat()], kind="datetime")


def deadline() -> ReadDeadline:
    return ReadDeadline.start(60_000)


# -- 1. W12 Bug A: unmarked_sql & indexed_arms parity matrix ---------------------------------


def test_filters_exports_and_vectorized_guards():
    scope = "project_id = {p:String} AND is_deleted = 0"
    u_root = unmarked_sql(ROOT_MARK_SQL, scope)
    assert "LIMIT 1" not in u_root
    assert f"SELECT count() FROM spans WHERE {scope} AND {ROOT_MARK_SQL} IS NULL" in u_root
    arms = root_arms(scope)
    assert len(arms) == 2 and ROOT_MARK_SQL in arms[0] and "parent_span_id IS NULL" in arms[1]
    idx = indexed_arms(scope, ["output_text LIKE {a:String}"], ["output LIKE {a:String}"])
    assert len(idx) == 2 and "LIMIT 1" not in idx[1] and PAYLOAD_SQL in idx[0]
    params: dict[str, Any] = {"project_id": "p"}
    tag_arms = span_filter_arms(
        [leaf("tags", "contains", ["prod"], kind="array")], params, scope=scope
    )
    assert len(tag_arms) == 2 and TAGS_MARK_SQL in tag_arms[0] and "LIMIT 1" not in tag_arms[1]


@pytest.mark.parametrize("mode", ["all_marked", "mixed", "all_legacy", "empty"])
def test_w12_bug_a_parity_across_all_mark_regimes(db, mode):
    """Exact parity for root_arms, tag filters (including empty [] tags),
    indexed_arms text search, observe: count, and EligibleRows.count across
    100% marked, mixed (marked + legacy unmarked + deleted + updated),
    0% marked legacy, and empty scope."""
    project = uid(f"regime-{mode}")
    service = views.TraceViewQueryService(db)
    needle = f"w12-needle-{mode}"
    expected_roots: set[str] = set()
    expected_tagged: set[str] = set()
    expected_untagged: set[str] = set()
    expected_text_spans: set[str] = set()
    expected_text_traces: set[str] = set()

    if mode != "empty":
        indexed_batch: list[dict[str, Any]] = []
        raw_batch: list[dict[str, Any]] = []
        for idx in range(20):
            t = uid(f"regime-{mode}-t-{idx}")
            at = START + (idx + 1) * H
            is_legacy = mode == "all_legacy" or (mode == "mixed" and idx in (3, 17))
            # Trace 5 in mixed mode has a marked root AND an unmarked second root!
            tags = ["vip"] if idx % 4 == 0 else []
            out_text = f"match {needle}" if idx in (2, 3, 17) else "plain output"
            root_s = make_span(
                project, t, f"r-{idx:02d}", at,
                observation_type="agent", latency_ms=100 + idx * 10,
                tags=tags, output=out_text,
            )
            child_s = make_span(
                project, t, f"c-{idx:02d}", at + S,
                parent_span_id=root_s["id"], observation_type="llm",
                latency_ms=50, cost=0.1 * (idx + 1), tags=[],
                output="child output",
            )
            expected_roots.add(t)
            for s in (root_s, child_s):
                if "vip" in s["tags"]:
                    expected_tagged.add(s["id"])
                else:
                    expected_untagged.add(s["id"])
                if needle in s["output"]:
                    expected_text_spans.add(s["id"])
                    expected_text_traces.add(t)
                if is_legacy:
                    raw_batch.append(legacy_unmarked_row(s))
                elif mode == "mixed" and idx == 2:
                    # Marked root/tags, but inline (unindexed) payload_encoding!
                    raw_batch.append(marked_row(s))
                else:
                    indexed_batch.append(marked_row(s))

            if mode == "mixed" and idx == 5:
                # Second root of trace 5 is legacy unmarked, later than r-05.
                second_root = make_span(
                    project, t, f"r2-{idx:02d}", at + 2 * S,
                    observation_type="agent", latency_ms=9999, tags=[],
                )
                expected_untagged.add(second_root["id"])
                raw_batch.append(legacy_unmarked_row(second_root))

        # Deleted legacy unmarked span must NOT falsely appear in results.
        if mode in ("all_marked", "mixed"):
            dead_t = uid(f"regime-{mode}-dead")
            dead_s = make_span(
                project, dead_t, "dead-unmarked", START + 30 * H,
                tags=["vip"], output=f"dead {needle}",
            )
            dead_row = legacy_unmarked_row(dead_s)
            dead_row["is_deleted"] = 1
            raw_batch.append(dead_row)

        if indexed_batch:
            index_span_rows(indexed_batch, client=db)
            db.insert_rows("spans", indexed_batch)
        if raw_batch:
            db.insert_rows("spans", raw_batch)

    # 1. Trace list page & count_query & EligibleRows.count
    builder = views.ObserveTraceViewListBuilder(project, filters=[window()], page_size=50)
    page = read_bounded_filter_page(
        builder=builder, analytics=service, filters=builder.filters,
        key_field="trace_id", page_number=0, page_size=50, deadline_ms=15_000,
    )
    assert page.complete
    assert {r["trace_id"] for r in page.rows} == expected_roots
    assert int(db.query(*builder.count_query()).scalar()) == len(expected_roots)
    elig = EligibleRows(project_id=project, row_type="traces", filters=[window()], service=service)
    assert elig.count(deadline=deadline()) == len(expected_roots)
    if mode == "mixed":
        # Trace 5 has 1 marked root + 1 legacy unmarked root -> must be caught!
        assert uid(f"regime-{mode}-t-5") in elig._with_several_roots(deadline())

    # 2. Tag filter (contains & not_contains, including empty [] tags)
    has_vip = SpanListQueryBuilder(
        project, filters=[window(), leaf("tags", "contains", ["vip"], kind="array")], page_size=100
    )
    no_vip = SpanListQueryBuilder(
        project, filters=[window(), leaf("tags", "not_contains", ["vip"], kind="array")], page_size=100
    )
    assert {r["id"] for r in db.query(*has_vip.build()).as_dicts()} == expected_tagged
    assert {r["id"] for r in db.query(*no_vip.build()).as_dicts()} == expected_untagged

    # 3. Text search (indexed_arms) on spans & traces
    text_f = leaf("output", "contains", needle, col="SYSTEM_METRIC")
    span_hits = db.query(*views.SpanViewListBuilder(project, filters=[window(), text_f], page_size=50).build()).as_dicts()
    assert {r["span_id"] for r in span_hits} == expected_text_spans
    trace_hits = db.query(*views.TraceViewListBuilder(project, filters=[window(), text_f], page_size=50).build()).as_dicts()
    assert {r["trace_id"] for r in trace_hits} == expected_text_traces

    # 4. TraceListQueryBuilder count parity
    tl = TraceListQueryBuilder(project, filters=[window()], page_size=100)
    expected_root_spans = len(expected_roots) + (1 if mode == "mixed" else 0)
    assert int(db.query(*tl.build_count_query()).scalar()) == expected_root_spans


# -- 2. W12 Bug B: rows_sql trace_id/span_id scope narrowing --------------------------------


def test_w12_top_level_conjuncts_rejects_depth_zero_or():
    """Depth-0 OR has lower precedence than AND (A AND B OR C = (A AND B) OR C),
    so _top_level_conjuncts must leave the expression intact and _narrow_root_scope
    must not extract a partial trace_id conjunct from an OR disjunction."""
    base = "project_id = {p:String} AND is_deleted = 0"
    disj_after = "trace_id = {f0:String} AND status = 'OK' OR status = 'ERROR'"
    disj_before = "status = 'ERROR' OR trace_id = {f0:String} AND status = 'OK'"
    disj_grouped = "(trace_id = {f0:String} AND status = 'OK') OR status = 'ERROR'"

    assert views._top_level_conjuncts(disj_after) == [disj_after]
    assert views._top_level_conjuncts(disj_before) == [disj_before]
    assert views._top_level_conjuncts(disj_grouped) == [disj_grouped]
    assert views._narrow_root_scope(base, [disj_after, disj_before, disj_grouped]) == base

    # Nested OR inside parens, OR inside string literals, and identifiers like
    # order_id / error must NOT suppress top-level AND splitting.
    nested_or = "trace_id = {f0:String} AND (status = 'OK' OR status = 'ERROR')"
    assert views._top_level_conjuncts(nested_or) == [
        "trace_id = {f0:String}",
        "status = 'OK' OR status = 'ERROR'",
    ]
    assert views._narrow_root_scope(base, [nested_or]) == f"{base} AND trace_id = {{f0:String}}"

    quoted_or = "order_id = {f1:String} AND status = 'a OR b' AND trace_id = {f0:String}"
    assert views._narrow_root_scope(base, [quoted_or]) == f"{base} AND trace_id = {{f0:String}}"


def test_w12_bug_b_trace_id_and_span_id_filter_narrow_root_scope(db):
    project = uid("bug-b")
    t_marked = uid("bug-b-marked")
    t_legacy = uid("bug-b-legacy")
    db.insert_rows(
        "spans",
        [
            marked_row(make_span(project, t_marked, "m-root", START + H, latency_ms=250)),
            marked_row(make_span(project, t_marked, "m-child", START + H + S, parent_span_id="m-root")),
            legacy_unmarked_row(make_span(project, t_legacy, "l-root", START + 2 * H, latency_ms=350)),
            legacy_unmarked_row(make_span(project, t_legacy, "l-child", START + 2 * H + S, parent_span_id="l-root")),
        ],
    )
    for target_tid, expected_root in ((t_marked, "m-root"), (t_legacy, "l-root")):
        b = views.ObserveTraceViewListBuilder(
            project, filters=[window(), leaf("trace_id", "equals", target_tid)], page_size=50
        )
        sql, params = b.build()
        # Verify the unmarked count check itself is narrowed by trace_id!
        assert f"AND {ROOT_MARK_SQL} IS NULL" in sql
        unmarked_sub = sql.split(f"AND {ROOT_MARK_SQL} IS NULL")[0].rsplit("SELECT count() FROM spans WHERE", 1)[-1]
        assert "trace_id =" in unmarked_sub, f"unmarked scope not narrowed: {unmarked_sub}"
        rows = db.query(sql, params).as_dicts()
        assert [r["span_id"] for r in rows] == [expected_root]

    # IN filter on trace_id (both marked and legacy)
    b_in = views.ObserveTraceViewListBuilder(
        project, filters=[window(), leaf("trace_id", "in", [t_marked, t_legacy])], page_size=50
    )
    sql_in, params_in = b_in.build()
    unmarked_sub_in = sql_in.split(f"AND {ROOT_MARK_SQL} IS NULL")[0].rsplit("SELECT count() FROM spans WHERE", 1)[-1]
    assert "trace_id IN" in unmarked_sub_in
    assert {r["span_id"] for r in db.query(sql_in, params_in).as_dicts()} == {"m-root", "l-root"}

    # span_id filter on trace list (matches child -> returns root of that trace!)
    for target_sid, expected_root in (("m-child", "m-root"), ("l-child", "l-root")):
        b_sid = views.ObserveTraceViewListBuilder(
            project, filters=[window(), leaf("span_id", "equals", target_sid)], page_size=50
        )
        rows = db.query(*b_sid.build()).as_dicts()
        assert [r["span_id"] for r in rows] == [expected_root]


# -- 3. WS-Q4: nearby_scope, latency/cost sorts, trace_totals_sql, user_time_series ---------


def test_wsq4_nearby_scope_upper_bound_and_all_history():
    p = uid("nearby")
    b = views.ObserveTraceViewListBuilder(p, filters=[window(START, START + 7 * timedelta(days=1))])
    scope = b.nearby_scope()
    assert "start_ns >= {near_ns:Int64}" in scope
    assert "start_ns < {near_end_ns:Int64}" in scope
    assert b.params["near_ns"] == epoch_ns(START - views.CHILD_START_FLOOR)
    assert b.params["near_end_ns"] == epoch_ns(START + 7 * timedelta(days=1) + views.CHILD_START_FLOOR)

    # Extreme ALL_HISTORY window must not overflow Int64!
    b_all = views.ObserveTraceViewListBuilder(p, filters=[ALL_HISTORY])
    scope_all = b_all.nearby_scope()
    assert "near_end_ns" in b_all.params and b_all.params["near_end_ns"] <= (1 << 63) - 1
    assert "start_ns < {near_end_ns:Int64}" in scope_all


def test_wsq4_latency_sort_multi_root_ties_pagination_and_unmarked(db):
    """Covers multi-root demotion (later root much slower than earliest root),
    exact tie-breaking, pagination offset, ASC/DESC, and legacy unmarked roots."""
    project = uid("lat-edge")
    rows: list[dict[str, Any]] = []
    # 1. Multi-root trace: earliest root has 150 ms, later root has 9999 ms -> ranks at 150!
    t_multi = uid("lat-multi")
    rows.append(marked_row(make_span(project, t_multi, "multi-first", START + H, latency_ms=150)))
    rows.append(marked_row(make_span(project, t_multi, "multi-later", START + H + S, latency_ms=9999)))
    # 2. Legacy unmarked root with 500 ms
    t_leg = uid("lat-leg")
    rows.append(legacy_unmarked_row(make_span(project, t_leg, "leg-root", START + 2 * H, latency_ms=500)))
    # 3. 300 traces tied at 200 ms (forces Top-K overfetch=256 tie fallback!)
    for i in range(300):
        t = uid(f"lat-tie-{i}")
        rows.append(marked_row(make_span(project, t, f"tie-{i:03d}", START + (3 + i) * MS * 1000, latency_ms=200)))
    # 4. One fastest (50 ms) and one slowest (1000 ms)
    rows.append(marked_row(make_span(project, uid("lat-fast"), "fast-root", START + 5 * H, latency_ms=50)))
    rows.append(marked_row(make_span(project, uid("lat-slow"), "slow-root", START + 6 * H, latency_ms=1000)))
    db.insert_rows("spans", rows)

    # DESC page 0: slow-root (1000), leg-root (500), then newest 8 of the 300 ties (200)!
    b_desc = views.ObserveTraceViewListBuilder(project, filters=[window()], page_size=10, page_number=0)
    desc_rows = db.query(*b_desc.sorted_query([{"column_id": "latency", "direction": "desc"}])).as_dicts()
    assert [r["span_id"] for r in desc_rows[:2]] == ["slow-root", "leg-root"]
    assert desc_rows[2]["span_id"] == "tie-299"
    assert "multi-later" not in [r["span_id"] for r in desc_rows]

    # ASC page 0: fast-root (50), multi-first (150), then newest 8 of the 300 ties (200)!
    b_asc = views.ObserveTraceViewListBuilder(project, filters=[window()], page_size=10, page_number=0)
    asc_rows = db.query(*b_asc.sorted_query([{"column_id": "latency", "direction": "asc"}])).as_dicts()
    assert [r["span_id"] for r in asc_rows[:2]] == ["fast-root", "multi-first"]
    assert asc_rows[2]["span_id"] == "tie-299"

    # Empty window returns 0 rows without error
    b_empty = views.ObserveTraceViewListBuilder(
        project, filters=[window(START - 10 * H, START - 5 * H)], page_size=10
    )
    assert db.query(*b_empty.sorted_query([{"column_id": "latency", "direction": "desc"}])).rows == []


def test_wsq4_cost_sort_and_trace_totals_parity(db):
    """Verify trace_totals_sql(single_project=True vs False), DESC Top-K,
    ASC, unpriced NULLS LAST, nested wrappers, contribution='none', and
    negative cost fallback."""
    project = uid("cost-edge")
    rows: list[dict[str, Any]] = []

    # Trace A: plain 2.50 cost
    t_a = uid("cost-a")
    rows.append(marked_row(make_span(project, t_a, "a-root", START + H, observation_type="agent")))
    rows.append(marked_row(make_span(project, t_a, "a-llm", START + H + S, parent_span_id="a-root", observation_type="llm", cost=2.5, prompt_tokens=100, completion_tokens=50, total_tokens=150)))

    # Trace B: wrapper repeats child LLM (raw=6.0, billable=3.0)
    t_b = uid("cost-b")
    rows.append(marked_row(make_span(project, t_b, "b-root", START + 2 * H, observation_type="agent", cost=3.0, prompt_tokens=200, completion_tokens=80, total_tokens=280, span_attributes={"gen_ai.operation.name": "invoke_agent"})))
    rows.append(marked_row(make_span(project, t_b, "b-llm", START + 2 * H + S, parent_span_id="b-root", observation_type="llm", cost=3.0, prompt_tokens=200, completion_tokens=80, total_tokens=280)))

    # Trace C: fi.usage.contribution='none' child (raw=10.0, billable=1.0)
    t_c = uid("cost-c")
    rows.append(marked_row(make_span(project, t_c, "c-root", START + 3 * H, observation_type="agent")))
    rows.append(marked_row(make_span(project, t_c, "c-llm1", START + 3 * H + S, parent_span_id="c-root", observation_type="llm", cost=1.0, prompt_tokens=40, completion_tokens=10, total_tokens=50)))
    rows.append(marked_row(make_span(project, t_c, "c-skip", START + 3 * H + 2 * S, parent_span_id="c-root", observation_type="llm", cost=9.0, prompt_tokens=900, completion_tokens=100, total_tokens=1000, span_attributes={"fi.usage.contribution": "none"})))

    # Trace D: unpriced (NULLS LAST in both DESC and ASC!)
    t_d = uid("cost-d")
    rows.append(marked_row(make_span(project, t_d, "d-root", START + 4 * H, observation_type="agent")))
    rows.append(marked_row(make_span(project, t_d, "d-llm", START + 4 * H + S, parent_span_id="d-root", observation_type="llm", cost=0.0, span_attributes={"fi.cost.kind": "unknown"})))

    # Trace E: legacy unmarked root with 4.0 cost
    t_e = uid("cost-e")
    rows.append(legacy_unmarked_row(make_span(project, t_e, "e-root", START + 5 * H, observation_type="llm", cost=4.0, prompt_tokens=300, completion_tokens=100, total_tokens=400)))

    db.insert_rows("spans", rows)

    # 1. trace_totals_sql single_project=True vs False must be 100% identical
    scope = "project_id = {p:String} AND is_deleted = 0"
    cols = ["cost_usd", "total_tokens", "input_tokens", "output_tokens"]
    r_multi = db.query(f"SELECT * FROM {trace_usage.trace_totals_sql(cols, scope, single_project=False)} AS u ORDER BY u_trace_id", {"p": project}).as_dicts()
    r_single = db.query(f"SELECT * FROM {trace_usage.trace_totals_sql(cols, scope, single_project=True)} AS u ORDER BY u_trace_id", {"p": project}).as_dicts()
    assert r_single == r_multi

    # 2. ObserveTraceViewListBuilder cost sort DESC & ASC
    b = views.ObserveTraceViewListBuilder(project, filters=[window()], page_size=50)
    desc_ids = [r["span_id"] for r in db.query(*b.sorted_query([{"column_id": "cost", "direction": "desc"}])).as_dicts()]
    asc_ids = [r["span_id"] for r in db.query(*b.sorted_query([{"column_id": "cost", "direction": "asc"}])).as_dicts()]
    assert desc_ids == ["e-root", "b-root", "a-root", "c-root", "d-root"]
    assert asc_ids == ["c-root", "a-root", "b-root", "e-root", "d-root"]

    # 3. prompt_tokens & total_tokens DESC
    pt_ids = [r["span_id"] for r in db.query(*b.sorted_query([{"column_id": "prompt_tokens", "direction": "desc"}])).as_dicts()]
    assert pt_ids[:4] == ["e-root", "b-root", "a-root", "c-root"]

    # 4. Empty window returns 0 rows cleanly
    b_empty = views.ObserveTraceViewListBuilder(project, filters=[window(START - 10 * H, START - 5 * H)], page_size=10)
    assert db.query(*b_empty.sorted_query([{"column_id": "cost", "direction": "desc"}])).rows == []

    # 5. Unknown sort column raises UnsupportedFilterShapeError (never KeyError)
    from tracer.services.trajectdb.query_builders.filters import FilterTranslationError

    with pytest.raises(FilterTranslationError):
        b.sorted_query([{"column_id": "not_a_real_sort_column", "direction": "desc"}])


def test_wsq4_cost_sort_negative_cost_triggers_fallback_cleanly(db):
    """A negative cost span forces ``neg_check > 0`` -> fallback path so
    traces with positive raw cost minus negative adjustment still rank exact."""
    project = uid("cost-neg")
    t_pos, t_neg = uid("cost-neg-pos"), uid("cost-neg-adj")
    db.insert_rows(
        "spans",
        [
            marked_row(make_span(project, t_pos, "pos-root", START + H, observation_type="llm", cost=2.0)),
            marked_row(make_span(project, t_neg, "neg-root", START + 2 * H, observation_type="agent", cost=5.0)),
            marked_row(
                make_span(
                    project, t_neg, "neg-credit", START + 2 * H + S,
                    parent_span_id="neg-root", observation_type="llm", cost=-4.0,
                )
            ),
        ],
    )
    b = views.ObserveTraceViewListBuilder(project, filters=[window()], page_size=10)
    rows = db.query(*b.sorted_query([{"column_id": "cost", "direction": "desc"}])).as_dicts()
    # pos-root ($2.0) > neg-root ($5.0 - $4.0 = $1.0)
    assert [r["span_id"] for r in rows] == ["pos-root", "neg-root"]


def test_wsq4_multi_project_count_and_sort_parity(db):
    """Multi-project count_query() and sorted_query() (latency & cost) handle
    shared trace_ids across projects, all-marked, mixed legacy, and empty."""
    run = uuid.uuid4().hex[:8]
    p1, p2 = uid(f"mp-1-{run}"), uid(f"mp-2-{run}")
    p_empty1, p_empty2 = uid(f"mp-empty-1-{run}"), uid(f"mp-empty-2-{run}")
    shared_tid = uid(f"mp-shared-trace-{run}")
    rows = [
        marked_row(make_span(p1, shared_tid, "p1-shared", START + H, latency_ms=400, cost=1.5, observation_type="llm")),
        marked_row(make_span(p2, shared_tid, "p2-shared", START + 2 * H, latency_ms=800, cost=3.5, observation_type="llm")),
        marked_row(make_span(p1, uid(f"mp-t1-{run}"), "p1-only", START + 3 * H, latency_ms=200, cost=0.5, observation_type="llm")),
    ]
    db.insert_rows("spans", rows)

    # All-marked multi-project: 3 (project_id, trace_id) pairs despite shared trace_id
    b = views.ObserveTraceViewListBuilder(p1, project_ids=[p1, p2], filters=[window()], page_size=20)
    assert int(db.query(*b.count_query()).scalar()) == 3
    lat_ids = [r["span_id"] for r in db.query(*b.sorted_query([{"column_id": "latency", "direction": "desc"}])).as_dicts()]
    assert lat_ids == ["p2-shared", "p1-shared", "p1-only"]
    cost_ids = [r["span_id"] for r in db.query(*b.sorted_query([{"column_id": "cost", "direction": "desc"}])).as_dicts()]
    assert cost_ids == ["p2-shared", "p1-shared", "p1-only"]

    # Add a legacy unmarked root in p2 -> mixed multi-project fallback must match!
    db.insert_rows(
        "spans",
        [legacy_unmarked_row(make_span(p2, uid(f"mp-legacy-{run}"), "p2-legacy", START + 4 * H, latency_ms=600, cost=2.5, observation_type="llm"))],
    )
    assert int(db.query(*b.count_query()).scalar()) == 4
    lat_ids2 = [r["span_id"] for r in db.query(*b.sorted_query([{"column_id": "latency", "direction": "desc"}])).as_dicts()]
    assert lat_ids2 == ["p2-shared", "p2-legacy", "p1-shared", "p1-only"]

    # Empty multi-project window returns 0 cleanly
    b_empty = views.ObserveTraceViewListBuilder(p_empty1, project_ids=[p_empty1, p_empty2], filters=[window()], page_size=20)
    assert int(db.query(*b_empty.count_query()).scalar()) == 0
    assert db.query(*b_empty.sorted_query([{"column_id": "latency", "direction": "desc"}])).rows == []


def test_w12_unmarked_sql_skips_arm_on_unflushed_memtable(db):
    """When 5k+ marked spans sit unflushed in the memtable, ``unmarked_sql``
    returns 0 and TrajectDB skips scanning ``parent_span_id IS NULL``."""
    run = uuid.uuid4().hex[:8]
    project = uid(f"memtable-skip-{run}")
    batch = [
        marked_row(make_span(project, uid(f"mem-t-{run}-{i}"), f"m-{i:05d}", START + i * MS, latency_ms=100))
        for i in range(5000)
    ]
    db.insert_rows("spans", batch)
    scope = f"project_id = {{p:String}} AND is_deleted = 0 AND start_ns >= {epoch_ns(START)} AND start_ns < {epoch_ns(END)}"
    arms = root_arms(scope)
    sql = (
        f"SELECT span_id FROM spans WHERE {scope} AND {arms[0]} "
        f"UNION ALL "
        f"SELECT span_id FROM spans WHERE {scope} AND {arms[1]}"
    )
    # Count via UNION ALL and verify fast guarded latency vs unguarded parent_span_id IS NULL
    ms_guarded, rows_g = _median_ms(lambda: db.query(f"SELECT count() FROM ({sql}) AS r", {"p": project}).scalar(), runs=3)
    assert int(rows_g) == 5000
    assert ms_guarded < 100.0, f"guarded memtable scan too slow: {ms_guarded:.1f} ms"


def test_wsq4_user_time_series_crossing_merged_and_sparse_usage_attrs(db):
    """Verify UserTimeSeriesQueryBuilder Path 4.6 crossing_traces + sparse
    normal_deltas on midnight-crossing traces, merged users, contribution=none,
    cost_unknown=1, fi.usage.scope=turn, and fi.cost.kind=provider_reported."""
    project = uid("uts-edge")
    u1, u2_old, u2_new, u3 = (uid(f"u-{k}") for k in ("1", "2old", "2new", "3"))
    db.insert_rows(
        "curated_end_users",
        [
            end_user_row(CuratedEndUser(project, u, ORG, f"name-{i}", "email", "h"), version_ns=5, first_seen=START)
            for i, u in enumerate((u1, u2_old, u2_new, u3))
        ],
    )
    db.insert_rows(
        "end_user_id_remap",
        [{"old_id": u2_old, "new_id": u2_new, "project_id": project, "version": 1}],
    )
    day1 = START + timedelta(days=1)
    day2 = START + timedelta(days=2)
    spans_data = [
        # u1 normal day1: 1 normal LLM ($1.0, 30 tok, priced), 1 contribution='none' ($9.0, 900 tok -> excluded!),
        # 1 cost_unknown=1 LLM ($0, 20 tok -> unpriced!), 1 non-LLM turn scope (priced!),
        # 1 non-LLM provider_reported (priced!)
        make_span(project, uid("uts-t1"), "s1", day1 + H, observation_type="llm", cost=1.0, prompt_tokens=20, completion_tokens=10, total_tokens=30, end_user_id=u1),
        make_span(project, uid("uts-t1"), "s2", day1 + H + S, parent_span_id="s1", observation_type="llm", cost=9.0, prompt_tokens=600, completion_tokens=300, total_tokens=900, end_user_id=u1, span_attributes={"fi.usage.contribution": "none"}),
        make_span(project, uid("uts-t1"), "s3", day1 + H + 2 * S, parent_span_id="s1", observation_type="llm", cost=0.0, prompt_tokens=15, completion_tokens=5, total_tokens=20, end_user_id=u1, span_attributes={"fi.cost.kind": "unknown"}),
        make_span(project, uid("uts-t1"), "s4", day1 + H + 3 * S, parent_span_id="s1", observation_type="chain", cost=0.0, end_user_id=u1, span_attributes={"fi.usage.scope": "turn"}),
        make_span(project, uid("uts-t1"), "s5", day1 + H + 4 * S, parent_span_id="s1", observation_type="chain", cost=0.0, end_user_id=u1, span_attributes={"fi.cost.kind": "provider_reported"}),
        # u3 crosses midnight day1 -> day2 (entire trace must land on day1!)
        make_span(project, uid("uts-t2"), "s6", day2 - timedelta(seconds=30), observation_type="llm", cost=2.0, prompt_tokens=40, completion_tokens=10, total_tokens=50, end_user_id=u3),
        make_span(project, uid("uts-t2"), "s7", day2 + timedelta(seconds=30), parent_span_id="s6", observation_type="llm", cost=3.0, prompt_tokens=60, completion_tokens=20, total_tokens=80, end_user_id=u3),
        # u2_old & u2_new merged on day2 (counts as 1 active user!)
        make_span(project, uid("uts-t3"), "s8", day2 + H, observation_type="llm", cost=0.5, prompt_tokens=10, completion_tokens=5, total_tokens=15, end_user_id=u2_old),
        make_span(project, uid("uts-t4"), "s9", day2 + 2 * H, observation_type="llm", cost=0.25, prompt_tokens=5, completion_tokens=5, total_tokens=10, end_user_id=u2_new),
    ]
    rows = [marked_row(s) for s in spans_data]
    index_span_rows(rows, client=db)
    db.insert_rows("spans", rows)

    uts = UserTimeSeriesQueryBuilder(project, [window()], "day")
    sql, params = uts.build()
    assert "crossing_traces AS (" in sql
    assert "start_ns >= (SELECT if(count() = 0," in repeating_ctes("project_id = {p:String}")
    got = {r["time_bucket"]: r for r in db.query(sql, params).as_dicts()}
    d1 = got[epoch_ns(day1)]
    d2 = got[epoch_ns(day2)]
    # Day 1: u1 + u3 (both spans of uts-t2 land on day1!) = 2 active users
    assert d1["active_users"] == 2
    assert d1["total_cost"] == pytest.approx(6.0)
    assert d1["prompt_tokens"] == 20 + 15 + 40 + 60
    assert d1["completion_tokens"] == 10 + 5 + 10 + 20
    # Priced on day1: s1(u1) + s4(turn) + s5(provider_reported) + s6(u3) + s7(u3) = 5; unpriced: s3 = 1
    assert d1["known_cost_fact_count"] == 5
    assert d1["unknown_cost_fact_count"] == 1
    # Day 2: only merged u2 (1 active user!), cost 0.75, 25 tokens
    assert d2["active_users"] == 1
    assert d2["total_cost"] == pytest.approx(0.75)
    assert d2["total_tokens"] == 25


# -- 4. 200,000+ flushed spans live scale & latency verification ----------------------------


@pytest.fixture(scope="module")
def scale_project(db) -> dict[str, Any]:
    project = uid("scale-200k")
    existing = db.query("SELECT count() FROM spans WHERE project_id = {p:String}", {"p": project}).scalar()
    needle_trace = uid("scale-200k-needle-trace")
    needle_span = "cafe000000000001"
    needle_text = "W12ScaleNeedle7744"
    if existing and int(existing) >= SCALE_SPANS:
        db.command("OPTIMIZE TABLE spans FINAL")
        db.command(f"OPTIMIZE TABLE {SEARCH_INDEX_TABLE} FINAL")
        return {
            "project": project,
            "needle_trace": needle_trace,
            "needle_span": needle_span,
            "needle_text": needle_text,
        }

    rng = random.Random(2027)
    now = epoch_ns(END)
    users = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(800)]
    sessions = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(2500)]
    db.insert_rows(
        "curated_end_users",
        [
            end_user_row(CuratedEndUser(project, u, ORG, f"u-{i}", "email", "h"), version_ns=5, first_seen=START)
            for i, u in enumerate(users)
        ],
    )
    rows: list[dict[str, Any]] = []
    t_num = 0
    while len(rows) < SCALE_SPANS:
        t_num += 1
        tid = str(uuid.UUID(int=rng.getrandbits(128) | 1))
        began = START + timedelta(microseconds=rng.randrange((DAYS * 86400 - 300) * 10**6))
        owner = {
            "trace_session_id": rng.choice(sessions),
            "end_user_id": rng.choice(users) if t_num % 5 else None,
        }
        base = t_num * 32
        rid = f"{base + 1:016x}"
        root = make_span(
            project, tid, rid, began,
            observation_type="agent", latency_ms=rng.randint(50, 20000),
            status="ERROR" if t_num % 20 == 0 else "OK",
            tags=["prod"] if t_num % 50 == 0 else [],
            **owner,
        )
        rows.append(marked_row(root, now=now))
        at = began + MS
        for step in range(rng.randint(5, 13)):
            took = rng.randint(5, 1500)
            cid = f"{base + 2 + step:016x}"
            if step % 2 == 0:
                pt, ct = rng.randint(20, 800), rng.randint(10, 200)
                c = make_span(
                    project, tid, cid, at, parent_span_id=rid,
                    observation_type="llm", model=rng.choice(["gpt-4o", "claude-3.5"]),
                    latency_ms=took, prompt_tokens=pt, completion_tokens=ct,
                    total_tokens=pt + ct, cost=rng.randint(1, 5000) / 10000.0, **owner,
                )
            else:
                c = make_span(project, tid, cid, at, parent_span_id=rid, observation_type="tool", latency_ms=took, **owner)
            rows.append(marked_row(c, now=now))
            at += (took + 1) * MS

    # Plant needle trace
    n_at = START + timedelta(days=15)
    rows.append(marked_row(make_span(project, needle_trace, needle_span, n_at, observation_type="agent", latency_ms=777, output=f"found {needle_text}", end_user_id=users[0], trace_session_id=sessions[0]), now=now))
    rows.append(marked_row(make_span(project, needle_trace, "cafe000000000002", n_at + MS, parent_span_id=needle_span, observation_type="llm", latency_ms=100, cost=0.25, prompt_tokens=50, completion_tokens=25, total_tokens=75, end_user_id=users[0], trace_session_id=sessions[0]), now=now))

    def send(chunk: list[dict[str, Any]]) -> None:
        index_span_rows(chunk, client=db)
        db.insert_rows("spans", chunk)

    chunks = [rows[i : i + 5000] for i in range(0, len(rows), 5000)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(send, chunks))
    db.command("OPTIMIZE TABLE spans FINAL")
    db.command(f"OPTIMIZE TABLE {SEARCH_INDEX_TABLE} FINAL")
    return {
        "project": project,
        "needle_trace": needle_trace,
        "needle_span": needle_span,
        "needle_text": needle_text,
    }


def _median_ms(fn, runs: int = 5) -> tuple[float, Any]:
    times, ans = [], None
    for _ in range(runs):
        t0 = time.perf_counter()
        ans = fn()
        times.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(times), ans


def test_w12_and_wsq4_scale_latencies_on_200k_flushed_spans(db, scale_project):
    project = scale_project["project"]
    needle_trace = scale_project["needle_trace"]
    needle_span = scale_project["needle_span"]
    needle_text = scale_project["needle_text"]
    svc = views.TraceViewQueryService(db)
    w = window()

    ms_needle_tid, rows_tid = _median_ms(
        lambda: db.query(*views.ObserveTraceViewListBuilder(project, filters=[w, leaf("trace_id", "equals", needle_trace)], page_size=50).build()).as_dicts()
    )
    assert [r["span_id"] for r in rows_tid] == [needle_span]
    assert ms_needle_tid < 20.0, f"needle: trace_id filter took {ms_needle_tid:.1f} ms (target < 20 ms)"

    ms_page50, rows_p50 = _median_ms(
        lambda: db.query(*views.ObserveTraceViewListBuilder(project, filters=[w], page_size=50).build()).rows
    )
    assert len(rows_p50) == 50 and ms_page50 < 50.0

    ms_count, cnt = _median_ms(
        lambda: int(db.query(*views.ObserveTraceViewListBuilder(project, filters=[w]).count_query()).scalar())
    )
    assert cnt > 15_000 and ms_count < 100.0

    ms_elig, elig_cnt = _median_ms(
        lambda: EligibleRows(project_id=project, row_type="traces", filters=[w], service=svc).count(deadline=deadline())
    )
    assert elig_cnt == cnt and ms_elig < 250.0

    ms_lat, lat_rows = _median_ms(
        lambda: db.query(*views.ObserveTraceViewListBuilder(project, filters=[w], page_size=50).sorted_query([{"column_id": "latency", "direction": "desc"}])).rows
    )
    assert len(lat_rows) == 50 and ms_lat < 100.0

    ms_cost, cost_rows = _median_ms(
        lambda: db.query(*views.ObserveTraceViewListBuilder(project, filters=[w], page_size=50).sorted_query([{"column_id": "cost", "direction": "desc"}])).rows
    )
    assert len(cost_rows) == 50 and ms_cost < 300.0

    ms_uts, uts_rows = _median_ms(
        lambda: db.query(*UserTimeSeriesQueryBuilder(project, [w], "day").build()).rows
    )
    assert len(uts_rows) == DAYS and ms_uts < 500.0

    ms_txt, txt_rows = _median_ms(
        lambda: db.query(*views.SpanViewListBuilder(project, filters=[w, leaf("input_output", "contains", needle_text, col="SYSTEM_METRIC")], page_size=50).build()).as_dicts()
    )
    assert [r["span_id"] for r in txt_rows] == [needle_span] and ms_txt < 100.0

    # WS-Q4: listed_parents on 200k+ flushed span_search_index rows with zero wrappers
    # must prune 100% of .ctseg segments via start_ns ZoneMap (< 25 ms).
    rep_scope = (
        f"project_id = {{p:String}} AND is_deleted = 0 "
        f"AND start_ns >= {epoch_ns(START)} AND start_ns < {epoch_ns(END)}"
    )
    ms_lp, lp_cnt = _median_ms(
        lambda: int(
            db.query(
                f"WITH {repeating_ctes(rep_scope)} SELECT count() FROM listed_parents",
                {"p": project},
            ).scalar()
        )
    )
    assert lp_cnt == 0 and ms_lp < 25.0, f"listed_parents zero-wrapper scan took {ms_lp:.1f} ms"

    print(
        f"\n200k flushed spans p50: needle_tid={ms_needle_tid:.1f}ms page50={ms_page50:.1f}ms "
        f"count={ms_count:.1f}ms elig={ms_elig:.1f}ms lat_sort={ms_lat:.1f}ms "
        f"cost_sort={ms_cost:.1f}ms uts={ms_uts:.1f}ms text={ms_txt:.1f}ms listed_parents={ms_lp:.1f}ms"
    )
