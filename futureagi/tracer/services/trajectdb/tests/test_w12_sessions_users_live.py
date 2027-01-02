"""WS-Q3 live regression tests for SessionPage and UserPage vectorized Path 4.0 rewrite.

Verifies on a real TrajectDB server (``--max-query-memory-mb 512``):
- SQL shape invariants: single-key Path 4.0 ``GROUP BY`` without shredded
  attributes on ``base_raw``, guarded remap CTEs, filtered ``fi.is_root = '1'``
  in ``_roots``/``_marked_roots``, lightweight ``SessionPage.series('latency')``,
  and deferred metrics in ``UserPage.page()``.
- Exact hand-computed semantic parity across merged sessions & users (including
  project-scoped and legacy empty-project remaps, plus unrelated remaps from
  another project), deleted spans/users, legacy unmarked spans, hybrid
  marked+unmarked traces, multi-root & rootless traces, repeating summary
  wrappers (with/without paid calls, unpriced summaries, reported-only tokens),
  ``fi.usage.contribution = 'none'`` / ``fi.usage.scope = 'turn'`` /
  ``fi.cost.kind = 'unknown'`` / ``estimated`` facts, multi-project sessions,
  sorting/filtering/cursor pagination, standalone ``page_metrics``, and empty
  windows.
- Scale parity & speed on 50,000+ spans (override via ``W12_WSQ3_SCALE_SPANS``).

    pytest --noconftest -p no:django -o addopts="" tracer/services/trajectdb/tests/test_w12_sessions_users_live.py
"""

# ruff: noqa: E402 - Django is set up before the imports that need it
from __future__ import annotations

import contextlib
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
from tracer.services.trajectdb.query_builders import session_user_view_helpers as h
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader
from tracer.services.trajectdb.writers.adapter import (
    ROOT_MARK,
    SPAN_FIELDS,
    TAGS_MARK,
    epoch_ns,
    span_row,
)
from tracer.services.trajectdb.writers.dimensions import (
    CuratedEndUser,
    CuratedSession,
    end_user_row,
    session_row,
)

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
SCALE_SPANS = int(os.environ.get("W12_WSQ3_SCALE_SPANS", "50000"))
LIMIT_SECONDS = float(os.environ.get("W12_WSQ3_LIMIT_SECONDS", "15"))

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
S = timedelta(seconds=1)
M = timedelta(minutes=1)
H = timedelta(hours=1)
DAY = timedelta(days=1)
MS = timedelta(milliseconds=1)


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"w12-wsq3-live/{name}"))


ORG = uid("org")
P1, P2, P_SCALE = uid("project-1"), uid("project-2"), uid("project-scale")

# Sessions: S_MERGED (S1 + S1_NEW merged via project-scoped remap),
# S_LEGACY_REMAP (S2 + S2_NEW merged via legacy project_id='' remap),
# S_WRAP (summary wrappers + unpriced summary + unpaid summary),
# S_MARKS (non-billable, reported-only tokens, unknown cost, extra priced),
# S_HYBRID (hybrid marked+unmarked roots, multi-root, rootless, child-before-root),
# S_SHARED (spans in both P1 and P2).
S1, S1_NEW = sorted([uid("s1-a"), uid("s1-b")])
S2, S2_NEW = sorted([uid("s2-a"), uid("s2-b")])
S_WRAP = uid("s-wrap")
S_MARKS = uid("s-marks")
S_HYBRID = uid("s-hybrid")
S_SHARED = uid("s-shared")

U1, U1_NEW = sorted([uid("u1-a"), uid("u1-b")])
U2, U2_NEW = sorted([uid("u2-a"), uid("u2-b")])
U_WRAP = uid("u-wrap")
U_MARKS = uid("u-marks")
U_HYBRID = uid("u-hybrid")
U_DELETED = uid("u-deleted")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _server():
    folder = Path(tempfile.mkdtemp(prefix="fagi-w12-wsq3-test-", dir="/tmp"))
    port, health = _free_port(), _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with (folder / "server.log").open("w") as log:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(folder / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{health}"]
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=30)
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


def _span(
    project: str,
    trace: str,
    span_id: str,
    at: datetime,
    took_ms: int = 1000,
    **fields: Any,
) -> dict[str, Any]:
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": project,
        "org_id": ORG,
        "trace_id": trace,
        "id": span_id,
        "name": fields.pop("name", span_id),
        "observation_type": fields.pop("observation_type", "chain"),
        "start_time": at,
        "end_time": at + timedelta(milliseconds=took_ms),
        "latency_ms": took_ms,
        "status": fields.pop("status", "OK"),
        "created_at": at,
        "updated_at": at,
        **fields,
    }


def f(column: str, op: str, value: Any = None, kind: str = "text", col: str = "") -> dict:
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
            "col_type": col,
        },
    }


WINDOW = f("created_at", "between", [T0 - H, T0 + 2 * DAY], "datetime")
EMPTY_WINDOW = f("created_at", "between", [T0 - 60 * DAY, T0 - 59 * DAY], "datetime")


def near(value: float) -> Any:
    return pytest.approx(value, rel=1e-9, abs=1e-9)


@pytest.fixture(scope="module")
def env():
    with _server() as client:
        now = epoch_ns(T0 + 3 * DAY)
        raw_spans: list[tuple[dict[str, Any], bool]] = []

        def add(one: dict[str, Any], *, unmarked: bool = False) -> None:
            raw_spans.append((one, unmarked))

        # 1) Merged session S1/S1_NEW + merged user U1/U1_NEW, sharing a trace across raw ids!
        t_shared_raw = uid("t-merged-shared")
        add(
            _span(
                P1, t_shared_raw, "m-root", T0, 4000,
                trace_session_id=S1, end_user_id=U1,
                status="ERROR",
            )
        )
        add(
            _span(
                P1, t_shared_raw, "m-llm", T0 + S, 1000,
                parent_span_id="m-root", observation_type="llm", model="gpt-x",
                prompt_tokens=10, completion_tokens=5, total_tokens=15, cost=0.2,
                trace_session_id=S1_NEW, end_user_id=U1_NEW,
                status="ERROR",
            )
        )
        add(
            _span(
                P1, t_shared_raw, "m-guard", T0 + 2 * S, 100,
                parent_span_id="m-root", observation_type="guardrail",
                trace_session_id=S1_NEW, end_user_id=U1_NEW,
            )
        )
        # Second trace on day 2 under S1_NEW / U1_NEW (unmarked legacy!)
        t_u1_day2 = uid("t-u1-day2")
        add(
            _span(
                P1, t_u1_day2, "u1d2-root", T0 + DAY, 2000,
                observation_type="llm", model="gpt-y",
                prompt_tokens=6, completion_tokens=4, total_tokens=10, cost=0.3,
                trace_session_id=S1_NEW, end_user_id=U1_NEW,
            ),
            unmarked=True,
        )

        # 2) Legacy empty-project remap S2/S2_NEW + U2/U2_NEW
        t_s2 = uid("t-s2")
        add(
            _span(
                P1, t_s2, "s2-root", T0 + 2 * M, 1500,
                observation_type="llm", model="gpt-x",
                prompt_tokens=8, completion_tokens=2, total_tokens=10, cost=0.1,
                trace_session_id=S2_NEW, end_user_id=U2_NEW,
            )
        )

        # 3) Repeating summary wrappers in S_WRAP / U_WRAP:
        # 3a) pydantic_ai.agent.run WITH paid LLM call + unpriced summary -> both cost & unpriced deducted!
        t_w1 = uid("t-wrap-pydantic")
        add(
            _span(
                P1, t_w1, "w1-root", T0 + 5 * M, 3000,
                name="pydantic_ai.agent.run", observation_type="agent",
                prompt_tokens=20, completion_tokens=10, total_tokens=30, cost=1.0,
                span_attributes={"fi.cost.kind": "unknown"},
                trace_session_id=S_WRAP, end_user_id=U_WRAP,
            )
        )
        add(
            _span(
                P1, t_w1, "w1-llm", T0 + 5 * M + S, 1000,
                parent_span_id="w1-root", observation_type="llm", model="gpt-x",
                prompt_tokens=20, completion_tokens=10, total_tokens=30, cost=1.0,
                trace_session_id=S_WRAP, end_user_id=U_WRAP,
            )
        )
        # 3b) invoke_agent WITH paid LLM call + reported-only tokens on summary -> deducted!
        t_w2 = uid("t-wrap-invoke-paid")
        add(
            _span(
                P1, t_w2, "w2-root", T0 + 6 * M, 2000,
                observation_type="agent",
                prompt_tokens=0, completion_tokens=0, total_tokens=0, cost=0.4,
                span_attributes={
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.usage.total_tokens": 14,
                },
                trace_session_id=S_WRAP, end_user_id=U_WRAP,
            )
        )
        add(
            _span(
                P1, t_w2, "w2-llm", T0 + 6 * M + S, 500,
                parent_span_id="w2-root", observation_type="llm", model="gpt-x",
                prompt_tokens=10, completion_tokens=4, total_tokens=14, cost=0.4,
                trace_session_id=S_WRAP, end_user_id=U_WRAP,
            )
        )
        # 3c) invoke_agent with NO paid LLM call -> MUST NOT be deducted!
        t_w3 = uid("t-wrap-invoke-unpaid")
        add(
            _span(
                P1, t_w3, "w3-root", T0 + 7 * M, 1000,
                observation_type="agent",
                prompt_tokens=5, completion_tokens=3, total_tokens=8, cost=0.25,
                span_attributes={"gen_ai.operation.name": "invoke_agent"},
                trace_session_id=S_WRAP, end_user_id=U_WRAP,
            )
        )

        # 4) Usage marks in S_MARKS / U_MARKS:
        t_marks = uid("t-marks")
        # 4a) Non-billable turn summary (contribution='none', scope='turn'): excluded from usage & observed_request_count, counts in source_summaries
        add(
            _span(
                P1, t_marks, "mk-root", T0 + 10 * M, 2500,
                observation_type="llm", model="gpt-x",
                prompt_tokens=100, completion_tokens=50, total_tokens=150, cost=9.99,
                span_attributes={
                    "fi.usage.contribution": "none",
                    "fi.usage.scope": "turn",
                },
                trace_session_id=S_MARKS, end_user_id=U_MARKS,
            )
        )
        # 4b) Reported-only tokens (total_tokens=0, gen_ai.usage.total_tokens=13), billable
        add(
            _span(
                P1, t_marks, "mk-reported", T0 + 10 * M + S, 500,
                parent_span_id="mk-root", observation_type="llm", model="gpt-x",
                prompt_tokens=0, completion_tokens=0, total_tokens=0, cost=0.5,
                span_attributes={"gen_ai.usage.total_tokens": 13},
                trace_session_id=S_MARKS, end_user_id=U_MARKS,
            )
        )
        # 4c) Non-billable reported-only tokens (must NOT be added!)
        add(
            _span(
                P1, t_marks, "mk-reported-none", T0 + 10 * M + 2 * S, 100,
                parent_span_id="mk-root", observation_type="llm",
                prompt_tokens=0, completion_tokens=0, total_tokens=0, cost=0.0,
                span_attributes={
                    "gen_ai.usage.total_tokens": 99,
                    "fi.usage.contribution": "none",
                },
                trace_session_id=S_MARKS, end_user_id=U_MARKS,
            )
        )
        # 4d) Unpriced LLM call (fi.cost.kind='unknown')
        add(
            _span(
                P1, t_marks, "mk-unpriced", T0 + 10 * M + 3 * S, 100,
                parent_span_id="mk-root", observation_type="llm",
                prompt_tokens=4, completion_tokens=1, total_tokens=5, cost=0.0,
                span_attributes={"fi.cost.kind": "unknown"},
                trace_session_id=S_MARKS, end_user_id=U_MARKS,
            )
        )
        # 4e) Non-LLM extra priced span (total_tokens=0, cost=0, fi.cost.kind='estimated')
        add(
            _span(
                P1, t_marks, "mk-extra-priced", T0 + 10 * M + 4 * S, 100,
                parent_span_id="mk-root", observation_type="chain",
                prompt_tokens=0, completion_tokens=0, total_tokens=0, cost=0.0,
                span_attributes={"fi.cost.kind": "estimated"},
                trace_session_id=S_MARKS, end_user_id=U_MARKS,
            )
        )

        # 5) Root latency edge cases in S_HYBRID / U_HYBRID:
        # 5a) Multi-root marked trace (2 marked roots: 1200ms earlier, 9000ms later)
        t_multi = uid("t-multi-root")
        add(
            _span(
                P1, t_multi, "mr-1", T0 + 20 * M, 1200,
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            )
        )
        add(
            _span(
                P1, t_multi, "mr-2", T0 + 20 * M + 5 * S, 9000,
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            )
        )
        # 5b) Hybrid trace: 1 unmarked root at T0+25M (600ms) + 1 marked root at T0+25M+2S (8000ms)
        t_hyb = uid("t-hybrid-root")
        add(
            _span(
                P1, t_hyb, "hyb-old", T0 + 25 * M, 600,
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            ),
            unmarked=True,
        )
        add(
            _span(
                P1, t_hyb, "hyb-new", T0 + 25 * M + 2 * S, 8000,
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            )
        )
        # 5c) Rootless trace + child starting before root in another trace
        t_rootless = uid("t-rootless")
        add(
            _span(
                P1, t_rootless, "rl-child", T0 + 30 * M, 7777,
                parent_span_id="missing-root",
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            )
        )
        t_skew = uid("t-child-before-root")
        add(
            _span(
                P1, t_skew, "sk-root", T0 + 35 * M, 3000,
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            )
        )
        add(
            _span(
                P1, t_skew, "sk-early-child", T0 + 35 * M - S, 50,
                parent_span_id="sk-root",
                trace_session_id=S_HYBRID, end_user_id=U_HYBRID,
            )
        )

        # 6) Deleted user + deleted span
        t_del = uid("t-deleted-user")
        add(
            _span(
                P1, t_del, "del-u-root", T0 + 40 * M, 1000,
                observation_type="llm", cost=5.0, total_tokens=50,
                trace_session_id=S_SHARED, end_user_id=U_DELETED,
            )
        )
        t_dead_span = uid("t-dead-span")
        dead_dict = _span(
            P1, t_dead_span, "dead-1", T0 + 45 * M, 5000,
            observation_type="llm", cost=99.0, total_tokens=999,
            trace_session_id=S_WRAP, end_user_id=U_WRAP,
        )
        add(dead_dict)

        # 7) Multi-project shared session S_SHARED across P1 and P2
        t_p2 = uid("t-shared-p2")
        add(
            _span(
                P2, t_p2, "p2-root", T0 + 41 * M, 2000,
                observation_type="llm", prompt_tokens=3, completion_tokens=2,
                total_tokens=5, cost=0.15,
                trace_session_id=S_SHARED, end_user_id=U1,
            )
        )

        rows = []
        for s, unmarked in raw_spans:
            row = span_row(s, ingested_at_ns=now)
            if unmarked:
                row["attrs_string"].pop(ROOT_MARK, None)
                row["attrs_string"].pop(TAGS_MARK, None)
            rows.append(row)
        tomb = span_row({**dead_dict, "updated_at": T0 + 2 * DAY}, ingested_at_ns=now + 1000)
        tomb["is_deleted"] = 1
        rows.append(tomb)
        client.insert_rows("spans", rows)

        client.insert_rows(
            "trace_session_id_remap",
            [
                {"old_id": S1, "new_id": S1_NEW, "project_id": P1, "version": 1},
                {"old_id": S2, "new_id": S2_NEW, "project_id": "", "version": 1},
            ],
        )
        client.insert_rows(
            "end_user_id_remap",
            [
                {"old_id": U1, "new_id": U1_NEW, "project_id": P1, "version": 1},
                {"old_id": U2, "new_id": U2_NEW, "project_id": "", "version": 1},
            ],
        )
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(P1, u, ORG, name, "email", f"h-{name}"),
                    version_ns=5,
                    first_seen=T0 - DAY,
                )
                for u, name in (
                    (U1, "alice"),
                    (U2, "bob"),
                    (U_WRAP, "carol"),
                    (U_MARKS, "dave"),
                    (U_HYBRID, "erin"),
                    (U_DELETED, "gone"),
                )
            ]
            + [
                {
                    **end_user_row(
                        CuratedEndUser(P1, U_DELETED, ORG, "gone", "email", "h-gone"),
                        version_ns=10,
                        first_seen=T0 - DAY,
                    ),
                    "is_deleted": 1,
                }
            ],
        )
        client.insert_rows(
            "curated_trace_sessions",
            [
                session_row(CuratedSession(P1, sid, name), version_ns=5, first_seen=T0)
                for sid, name in (
                    (S1, "s1"),
                    (S2, "s2"),
                    (S_WRAP, "s-wrap"),
                    (S_MARKS, "s-marks"),
                    (S_HYBRID, "s-hybrid"),
                    (S_SHARED, "s-shared"),
                )
            ],
        )

        # 8) Scale project P_SCALE (50k+ spans, 0 remaps of its own — tests active_rmap
        # short-circuiting even though P1 inserted legacy project_id='' remap rows!).
        rng = random.Random("w12-wsq3-scale-v1")
        scale_users = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(400)]
        scale_sessions = [str(uuid.UUID(int=rng.getrandbits(128) | 1)) for _ in range(1200)]
        client.insert_rows(
            "curated_end_users",
            [
                end_user_row(
                    CuratedEndUser(P_SCALE, u, ORG, f"su-{i}", "email", f"sh{i}"),
                    version_ns=5,
                    first_seen=T0 - DAY,
                )
                for i, u in enumerate(scale_users)
            ],
        )
        scale_spans: list[dict[str, Any]] = []
        batch: list[dict[str, Any]] = []
        n = 0
        while len(scale_spans) < SCALE_SPANS:
            n += 1
            tr_id = str(uuid.UUID(int=rng.getrandbits(128) | 1))
            sess = rng.choice(scale_sessions)
            usr = rng.choice(scale_users) if n % 10 else None
            began = T0 + timedelta(microseconds=rng.randrange(2 * 86_400_000_000 - 300_000_000))
            tr: list[dict[str, Any]] = []
            root = _span(
                P_SCALE, tr_id, f"{rng.getrandbits(64) | 1:016x}", began, 0,
                observation_type="agent", name="agent",
                trace_session_id=sess, end_user_id=usr,
            )
            tr.append(root)
            at = began + MS
            for step in range(rng.randint(4, 10)):
                took = rng.randint(5, 1500)
                if step % 2:
                    tr.append(
                        _span(
                            P_SCALE, tr_id, f"{rng.getrandbits(64) | 1:016x}", at, took,
                            parent_span_id=root["id"], observation_type="tool", name="tool",
                            status="ERROR" if rng.random() < 0.1 else "OK",
                            trace_session_id=sess, end_user_id=usr,
                        )
                    )
                else:
                    pt, ct = rng.randint(10, 500), rng.randint(5, 100)
                    tr.append(
                        _span(
                            P_SCALE, tr_id, f"{rng.getrandbits(64) | 1:016x}", at, took,
                            parent_span_id=root["id"], observation_type="llm", name="ask",
                            model=rng.choice(["gpt-x", "gpt-y"]),
                            prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct,
                            cost=rng.randint(1, 2000) / 65536,
                            trace_session_id=sess, end_user_id=usr,
                        )
                    )
                at += (took + 1) * MS
            root_took = round((at - began) / MS)
            root["end_time"] = began + root_took * MS
            root["latency_ms"] = root_took
            if n % 25 == 0:
                tr.append(
                    _span(
                        P_SCALE, tr_id, f"{rng.getrandbits(64) | 1:016x}", at + 2 * MS, 400,
                        observation_type="agent", name="agent-2",
                        trace_session_id=sess, end_user_id=usr,
                    )
                )
            elif n % 25 == 1:
                calls = [x for x in tr if x["observation_type"] == "llm"]
                root["name"] = "pydantic_ai.agent.run"
                for k in ("prompt_tokens", "completion_tokens", "total_tokens", "cost"):
                    root[k] = sum(c[k] or 0 for c in calls)
                root["_repeats"] = True
            for one in tr:
                row = span_row({k: v for k, v in one.items() if k != "_repeats"}, ingested_at_ns=now)
                if n % 20 == 0:
                    row["attrs_string"].pop(ROOT_MARK, None)
                    row["attrs_string"].pop(TAGS_MARK, None)
                batch.append(row)
            scale_spans.extend(tr)
            if len(batch) >= 5000:
                client.insert_rows("spans", batch)
                batch = []
        if batch:
            client.insert_rows("spans", batch)

        yield client, TrajectDbQueryService(client), scale_spans


# -- SQL shape guardrails (prevent Path 5 regressions) ---------------------------------


def test_sql_shapes_use_path40_and_sparse_deltas():
    sp = h.SessionPage(project_ids=[P1], filters=[WINDOW])
    b = sp._start()
    base_sql = sp._base(b)
    s_base_raw = base_sql.split("base_raw AS (", 1)[1].split("active_rmap AS (", 1)[0]
    assert "GROUP BY k" in s_base_raw
    assert "GROUP BY raw, tid" not in s_base_raw
    assert "attributes[" not in s_base_raw
    assert "active_rmap" in base_sql
    assert "usage_delta" in base_sql

    # Latency series skips usage_delta and toStartOfMinute completely when unfiltered
    lat_sql, _ = sp.series("latency", "day")
    assert "usage_delta" not in lat_sql
    assert "toStartOfMinute" not in lat_sql
    assert "attributes['fi.is_root'] = '1'" in lat_sql

    # _marked_roots filters WHERE fi.is_root = '1' before grouping
    mr = sp._marked_roots(sp._scope(sp._start()))
    assert "countIf(" not in mr
    assert "attributes['fi.is_root'] = '1'" in mr

    # UserPage._base uses single-key GROUP BY k without shredded attributes in base_raw
    up = h.UserPage(organization_id=ORG, project_ids=[P1], filters=[WINDOW])
    ubase = up._base(up._start())
    u_base_raw = ubase.split("base_raw AS (", 1)[1].split("active_rmap AS (", 1)[0]
    assert "GROUP BY k" in u_base_raw
    assert "GROUP BY raw, tid" not in u_base_raw
    assert "attributes[" not in u_base_raw
    assert "active_rmap" in ubase
    assert "usage_delta" in ubase

    # UserPage.page defers unreferenced metric groups to paged rows
    paged_sql, _ = up.page(
        limit=25,
        metrics=["num_sessions", "avg_session_duration", "avg_trace_latency", "num_active_days"],
    )
    assert "page_raw_ids" in paged_sql
    assert "row_number() OVER" in paged_sql

    # Unsupported sort column raises UnsupportedBoundedUserListQuery (never KeyError)
    with pytest.raises(h.UnsupportedBoundedUserListQuery):
        h.UserPage(
            organization_id=ORG,
            project_ids=[P1],
            filters=[WINDOW],
            sort_params=[{"column_id": "unknown"}],
        )
    up_bad = h.UserPage(organization_id=ORG, project_ids=[P1], filters=[WINDOW])
    up_bad.sort_params = [{"column_id": "unknown"}]
    with pytest.raises(h.UnsupportedBoundedUserListQuery):
        up_bad.page(limit=10)


# -- Exact semantics on edge cases -----------------------------------------------------


def test_session_page_exact_edge_case_parity(env):
    _, service, _ = env
    page = h.SessionPage(project_ids=[P1], filters=[WINDOW])
    by_id = {r["session_id"]: r for r in h.read_rows(service, page.page(limit=50))}
    assert set(by_id) == {S1, S2, S_WRAP, S_MARKS, S_HYBRID, S_SHARED}

    # S1: merged S1 + S1_NEW across 2 traces (t_shared_raw + t_u1_day2 unmarked)
    assert by_id[S1]["project_id"] == P1
    assert by_id[S1]["project_count"] == 1
    assert by_id[S1]["traces_count"] == 2
    assert by_id[S1]["total_cost"] == near(0.5)
    assert by_id[S1]["total_tokens"] == 25
    assert by_id[S1]["observed_request_count"] == 2
    assert by_id[S1]["source_summary_present"] == 0
    assert by_id[S1]["session_start"] == T0
    assert by_id[S1]["session_end"] == T0 + DAY + 2 * S

    # S2: merged via legacy empty-project remap
    assert (by_id[S2]["total_cost"], by_id[S2]["total_tokens"], by_id[S2]["traces_count"]) == (
        near(0.1), 10, 1,
    )

    # S_WRAP: pydantic_ai (cost 1.0 + unpriced deducted), invoke_agent paid (0.4 + 14 tok deducted),
    # invoke_agent unpaid (0.25 + 8 tok KEPT), deleted span ignored!
    assert by_id[S_WRAP]["traces_count"] == 3
    assert by_id[S_WRAP]["total_cost"] == near(1.65)
    assert by_id[S_WRAP]["total_tokens"] == 52
    assert by_id[S_WRAP]["observed_request_count"] == 2

    # S_MARKS: non-billable turn summary excluded (source_summary_present=1, observed_request_count=2),
    # reported-only 13 added, non-billable reported-only 99 ignored, unpriced -> total_cost=None
    assert by_id[S_MARKS]["total_cost"] is None
    assert by_id[S_MARKS]["total_tokens"] == 18
    assert by_id[S_MARKS]["source_summary_present"] == 1
    assert by_id[S_MARKS]["observed_request_count"] == 2

    # Count matches
    assert h.read_rows(service, page.count()) == [{"total": 6, "max_project_count": 1}]

    # Multi-project P1 + P2: S_SHARED spans both projects
    multi = h.SessionPage(project_ids=[P1, P2], filters=[WINDOW])
    m_rows = {r["session_id"]: r for r in h.read_rows(service, multi.page(limit=50))}
    assert m_rows[S_SHARED]["project_id"] == min(P1, P2)
    assert m_rows[S_SHARED]["project_count"] == 2
    assert m_rows[S_SHARED]["traces_count"] == 2
    assert m_rows[S_SHARED]["total_cost"] == near(5.15)
    assert m_rows[S_SHARED]["total_tokens"] == 55
    assert h.read_rows(service, multi.count()) == [{"total": 6, "max_project_count": 2}]


def test_session_series_latency_and_metrics_exact(env):
    _, service, _ = env
    page = h.SessionPage(project_ids=[P1], filters=[WINDOW])

    # All 6 sessions start on day 1 (2026-12-01):
    # S1 roots: 4000 (marked) + 2000 (unmarked) -> avg 3000
    # S2 roots: 1500 -> avg 1500
    # S_WRAP roots: 3000 + 2000 + 1000 -> avg 2000
    # S_MARKS roots: 2500 -> avg 2500
    # S_HYBRID roots: 1200 + 9000 + 600 (unmarked) + 8000 + 3000 -> avg 4360 (rootless trace has no root)
    # S_SHARED roots: 1000 -> avg 1000
    expected_lat = (3000 + 1500 + 2000 + 2500 + 4360 + 1000) / 6
    rows = h.read_rows(service, page.series("latency", "day"))
    assert len(rows) == 1
    assert rows[0]["traffic"] == 6
    assert rows[0]["value"] == near(expected_lat)

    # Latency series WITH a usage filter (falls back cleanly to full _base)
    filtered = h.SessionPage(
        project_ids=[P1], filters=[WINDOW, f("total_cost", "is_null", kind="number")]
    )
    f_rows = h.read_rows(service, filtered.series("latency", "day"))
    assert len(f_rows) == 1
    assert (f_rows[0]["traffic"], f_rows[0]["value"]) == (1, near(2500.0))

    # Latency series WITH an EMPTY_IS_ANOTHER filter (needs spans_count on _light_base):
    # S2 has only one span with model='gpt-x', so the other 5 sessions match.
    model_not = h.SessionPage(
        project_ids=[P1], filters=[WINDOW, f("model", "not_equals", "gpt-x")]
    )
    mn_rows = h.read_rows(service, model_not.series("latency", "day"))
    assert len(mn_rows) == 1
    assert mn_rows[0]["traffic"] == 5
    assert mn_rows[0]["value"] == near((3000 + 2000 + 2500 + 4360 + 1000) / 5)

    # Other lightweight series metrics
    assert h.read_rows(service, page.series("session_count", "day"))[0]["value"] == 6
    assert h.read_rows(service, page.series("total_traces_count", "day"))[0]["value"] == 12
    assert h.read_rows(service, page.series("error_rate", "day"))[0]["value"] == near(100 / 6)


def test_user_page_exact_edge_case_parity_and_deferred_metrics(env):
    client, service, _ = env
    metrics = ["num_sessions", "avg_session_duration", "avg_trace_latency", "num_active_days"]

    # Default sort (all 4 metrics deferred to paged rows)
    page = h.UserPage(organization_id=ORG, project_ids=[P1], filters=[WINDOW])
    rows = h.read_rows(service, page.page(limit=50, metrics=metrics))
    by_id = {r["end_user_id"]: r for r in rows}
    # U_DELETED is excluded!
    assert set(by_id) == {U1, U2, U_WRAP, U_MARKS, U_HYBRID}
    assert all(r["total_count"] == 5 for r in rows)

    # U1 (merged U1 + U1_NEW):
    # - 2 traces (t_shared_raw had spans under BOTH U1 and U1_NEW, error in BOTH -> num_traces_with_errors=1!)
    # - 1 guardrail trace, 2 llm calls, 2 active days (T0 and T0+DAY), 1 session (S1)
    # - avg_trace_latency: (4000 + 2000) / 2 = 3000.0
    u1 = by_id[U1]
    assert u1["user_id"] == "alice"
    assert u1["num_traces"] == 2
    assert u1["num_traces_with_errors"] == 1
    assert u1["num_guardrails_triggered"] == 1
    assert u1["num_llm_calls"] == 2
    assert u1["total_cost"] == near(0.5)
    assert u1["total_tokens"] == 25
    assert u1["input_tokens"] == 16
    assert u1["output_tokens"] == 9
    assert u1["known_cost_fact_count"] == 2
    assert u1["unknown_cost_fact_count"] == 0
    assert u1["num_sessions"] == 1
    assert u1["num_active_days"] == 2
    assert u1["avg_trace_latency"] == near(3000.0)

    # U_WRAP: wrappers deducted properly, unpaid kept, deleted span ignored
    uw = by_id[U_WRAP]
    assert uw["num_traces"] == 3
    assert uw["total_cost"] == near(1.65)
    assert uw["total_tokens"] == 52
    assert uw["known_cost_fact_count"] == 3
    assert uw["unknown_cost_fact_count"] == 0
    assert uw["avg_trace_latency"] == near(2000.0)

    # U_MARKS: known_cost=0.5 (exposed as total_cost), known_cost_fact_count=2 (mk-reported + mk-extra-priced),
    # unknown_cost_fact_count=1 (mk-unpriced), total_tokens=18 (13 + 5), num_llm_calls=4 (all kind='LLM')
    um = by_id[U_MARKS]
    assert um["total_cost"] == near(0.5)
    assert um["known_cost_fact_count"] == 2
    assert um["unknown_cost_fact_count"] == 1
    assert um["total_tokens"] == 18
    assert um["num_llm_calls"] == 4

    # U_HYBRID:
    # - t_multi: first root is 1200ms (not 9000ms)
    # - t_hyb: hybrid marked(8000ms) + unmarked(600ms) -> first root is 600ms!
    # - t_rootless: no root -> excluded from avg_trace_latency
    # - t_skew: child before root ignored -> root is 3000ms
    # Mean: (1200 + 600 + 3000) / 3 = 1600.0!
    assert by_id[U_HYBRID]["avg_trace_latency"] == near(1600.0)

    # Mixed early + deferred metrics: sort by avg_trace_latency DESC (early), defer num_sessions & num_active_days
    sorted_page = h.UserPage(
        organization_id=ORG,
        project_ids=[P1],
        filters=[WINDOW],
        sort_params=[{"column_id": "avg_trace_latency", "direction": "desc"}],
    )
    sorted_rows = h.read_rows(service, sorted_page.page(limit=50, metrics=metrics))
    assert [r["end_user_id"] for r in sorted_rows] == [U1, U_MARKS, U_WRAP, U_HYBRID, U2]
    assert {r["end_user_id"]: r["num_active_days"] for r in sorted_rows}[U1] == 2

    # Cursor pagination with deferred metrics preserves exact order and totals
    p_first = h.read_rows(service, page.page(limit=2, metrics=metrics))
    last = p_first[-1]
    p_rest = h.read_rows(
        service,
        page.page(limit=10, before=(last["last_active"], last["end_user_id"]), metrics=metrics),
    )
    assert [r["end_user_id"] for r in p_first + p_rest] == [r["end_user_id"] for r in rows]

    # Standalone page_metrics (especially by_day / by_session / by_latency)
    raw = page.raw_ids(TrajectDbSpanReader(client), [U1, U_HYBRID])
    for group in ("by_day", "by_session", "by_latency"):
        m_rows = {r["end_user_id"]: r for r in h.read_rows(service, page.page_metrics(group, raw))}
        assert set(m_rows) == {U1, U_HYBRID}
        if group == "by_day":
            assert m_rows[U1]["num_active_days"] == 2
        elif group == "by_latency":
            assert m_rows[U_HYBRID]["avg_trace_latency"] == near(1600.0)

    # Single-user lookup by either old or new merged id
    for asked in (U1, U1_NEW):
        one = h.read_rows(
            service,
            h.UserPage(
                organization_id=ORG, project_ids=[P1], filters=[WINDOW], end_user_id=asked
            ).page(limit=5, metrics=metrics),
        )
        assert len(one) == 1 and one[0]["end_user_id"] == U1

    # Activity-leaf cursor ordering with deferred metrics
    act_page = h.UserPage(
        organization_id=ORG,
        project_ids=[P1],
        filters=[WINDOW, f("model", "equals", "gpt-x")],
    )
    leaves = act_page.activity_leaves()
    assert leaves == [1]
    act_rows = h.read_rows(service, act_page.page(limit=10, activity_leaf=leaves[0], metrics=metrics))
    assert [r["end_user_id"] for r in act_rows] == [U_MARKS, U_WRAP, U2, U1]
    assert {r["end_user_id"]: r["num_active_days"] for r in act_rows}[U1] == 2


def test_empty_window_edge_cases(env):
    _, service, _ = env
    sp = h.SessionPage(project_ids=[P1], filters=[EMPTY_WINDOW])
    assert h.read_rows(service, sp.page()) == []
    assert h.read_rows(service, sp.count())[0]["total"] == 0
    assert h.read_rows(service, sp.series("latency", "day")) == []
    assert h.read_rows(service, sp.series("total_cost", "day")) == []
    assert h.read_rows(service, sp.series("session_count", "day")) == []

    up = h.UserPage(organization_id=ORG, project_ids=[P1], filters=[EMPTY_WINDOW])
    metrics = ["num_sessions", "avg_session_duration", "avg_trace_latency", "num_active_days"]
    assert h.read_rows(service, up.page(limit=50)) == []
    assert h.read_rows(service, up.page(limit=50, metrics=metrics)) == []


def test_scale_50k_exact_parity_and_speed(env):
    _, service, spans = env
    w_scale = f("created_at", "between", [T0 - H, T0 + 3 * DAY], "datetime")

    # Hand-computed ground truth
    sess_cost: dict[str, float] = defaultdict(float)
    sess_tokens: dict[str, int] = defaultdict(int)
    sess_traces: dict[str, set[str]] = defaultdict(set)
    sess_start: dict[str, datetime] = {}
    sess_roots: dict[str, list[int]] = defaultdict(list)

    user_cost: dict[str, float] = defaultdict(float)
    user_traces: dict[str, set[str]] = defaultdict(set)
    user_err_traces: dict[str, set[str]] = defaultdict(set)
    user_roots: dict[str, dict[str, list[tuple[datetime, str, int]]]] = defaultdict(
        lambda: defaultdict(list)
    )

    for one in spans:
        sid = one["trace_session_id"]
        usr = one["end_user_id"]
        tid = one["trace_id"]
        sess_traces[sid].add(tid)
        if sid not in sess_start or one["start_time"] < sess_start[sid]:
            sess_start[sid] = one["start_time"]
        if not one.get("_repeats"):
            sess_cost[sid] += one["cost"] or 0.0
            sess_tokens[sid] += one["total_tokens"] or 0
        if one["parent_span_id"] is None:
            sess_roots[sid].append(one["latency_ms"])
        if usr:
            user_traces[usr].add(tid)
            if one["status"] == "ERROR":
                user_err_traces[usr].add(tid)
            if not one.get("_repeats"):
                user_cost[usr] += one["cost"] or 0.0
            if one["parent_span_id"] is None:
                user_roots[usr][tid].append((one["start_time"], one["id"], one["latency_ms"]))

    # 1) SessionPage.page sorted by total_cost DESC
    sp_cost = h.SessionPage(
        project_ids=[P_SCALE],
        filters=[w_scale],
        sort_params=[{"column_id": "total_cost", "direction": "desc"}],
    )
    t0 = time.monotonic()
    s_rows = h.read_rows(service, sp_cost.page(limit=30))
    assert time.monotonic() - t0 < LIMIT_SECONDS
    expected_top_s = sorted(
        sess_cost, key=lambda sid: (round(sess_cost[sid], 12), sid), reverse=True
    )[:30]
    assert [r["session_id"] for r in s_rows] == expected_top_s
    assert s_rows[0]["total_count"] == len(sess_traces)
    for r in s_rows:
        sid = r["session_id"]
        assert r["total_cost"] == near(sess_cost[sid])
        assert r["total_tokens"] == sess_tokens[sid]
        assert r["traces_count"] == len(sess_traces[sid])

    # 2) SessionPage.series("latency", "day")
    sp = h.SessionPage(project_ids=[P_SCALE], filters=[w_scale])
    t0 = time.monotonic()
    lat_rows = h.read_rows(service, sp.series("latency", "day"))
    assert time.monotonic() - t0 < LIMIT_SECONDS
    day_means: dict[datetime, list[float]] = defaultdict(list)
    day_traffic: dict[datetime, int] = defaultdict(int)
    for sid, first in sess_start.items():
        day = first.replace(hour=0, minute=0, second=0, microsecond=0)
        day_traffic[day] += 1
        if sess_roots[sid]:
            day_means[day].append(sum(sess_roots[sid]) / len(sess_roots[sid]))
    assert [(r["value"], r["traffic"]) for r in lat_rows] == [
        (near(sum(day_means[d]) / len(day_means[d])), day_traffic[d])
        for d in sorted(day_traffic)
    ]

    # 3) UserPage.page sorted by avg_trace_latency DESC + deferred metrics
    u_mean_lat = {
        u: sum(sorted(v)[0][2] for v in traces.values()) / len(traces)
        for u, traces in user_roots.items()
    }
    up_lat = h.UserPage(
        organization_id=ORG,
        project_ids=[P_SCALE],
        filters=[w_scale],
        sort_params=[{"column_id": "avg_trace_latency", "direction": "desc"}],
    )
    t0 = time.monotonic()
    u_rows = h.read_rows(
        service,
        up_lat.page(limit=30, metrics=["avg_trace_latency", "num_sessions", "num_active_days"]),
    )
    assert time.monotonic() - t0 < LIMIT_SECONDS
    expected_top_u = sorted(
        u_mean_lat.items(), key=lambda item: (item[1], item[0]), reverse=True
    )[:30]
    assert [(r["end_user_id"], r["avg_trace_latency"]) for r in u_rows] == [
        (u, near(lat)) for u, lat in expected_top_u
    ]
    for r in u_rows:
        u = r["end_user_id"]
        assert r["total_cost"] == near(user_cost[u])
        assert r["num_traces"] == len(user_traces[u])
        assert r["num_traces_with_errors"] == len(user_err_traces[u])
        assert r["num_sessions"] >= 1
        assert r["num_active_days"] >= 1
