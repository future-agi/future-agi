"""Live 200k+ flushed-span scale, parity & security tests for SQL Workbench WS-Q1.

Verifies that SQL Workbench queries over ``user_id`` / ``session_id`` (including
``sessions-per-user``, ``costly-users-ranked``, ``retention-cohorts``, NULL
group keys, ``IS NULL`` / ``IS NOT NULL``, ``COUNT(DISTINCT ...)``,
``uniqExactIf``, ``GROUP BY`` aliases/ordinals, ``HAVING``, ``ORDER BY``, ATQL
dialect switching, multi-project OIDC RLS isolation, and privacy redaction) run
on TrajectDB's vectorized ``SpanColumnarAgg`` fast path under a 512 MiB query
memory cap with exact Python ground-truth parity.
"""

from __future__ import annotations

import json
import os
import random
import time
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tfc.utils.trajectdb_auth import mint_project_token
from tracer.services.trajectdb.query_builders.tests.live_server import (
    BINARY,
    trajectdb,
)
from tracer.services.trajectdb.writers.adapter import ROOT_MARK, TAGS_MARK
from tracer.sql_workbench.atql_compiler import compile_atql
from tracer.sql_workbench.catalog import Scope
from tracer.sql_workbench.compiler import compile_query
from tracer.sql_workbench.examples import EXAMPLES
from tracer.sql_workbench.tests.test_atql_security_live import (
    KEYS,
    SECRET,
    server_options,
)

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

SPANS_A = int(os.environ.get("W12_SQLBENCH_SCALE_SPANS", "200000"))
SPANS_B = 10_000
LATENCY_LIMIT_S = float(os.environ.get("W12_SQLBENCH_LIMIT_SECONDS", "2.0"))

START = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
END = START + timedelta(days=7)
START_NS = int(START.timestamp()) * 10**9

ORG = uuid.UUID("11111111-1111-4111-8111-111111111111")
WS = uuid.UUID("22222222-2222-4222-8222-222222222222")
PROJ_A = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
PROJ_B = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")

EXAMPLES_BY_ID = {example.id: example.sql for example in EXAMPLES}
SECRET_WORD = "w12secretzebra"


def _scope(project: uuid.UUID) -> Scope:
    return Scope(ORG, WS, project, START, END, ())


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    """200k+ flushed spans across two isolated projects + exact Python truth."""
    with trajectdb(
        "sql-w12-scale", *server_options(tmp_path_factory), api_key=KEYS["admin"]
    ) as admin:
        rng = random.Random(2027)
        users_a = [f"user-a-{i:04d}" for i in range(400)]
        sessions_a = [f"sess-a-{i:04d}" for i in range(1600)]
        users_b = [f"theirs-u-{i:04d}" for i in range(80)]
        sessions_b = [f"theirs-s-{i:04d}" for i in range(200)]

        # Exact Python ground truth for Project A
        by_user_sessions: dict[str | None, set[str]] = defaultdict(set)
        by_user_spans: dict[str | None, int] = defaultdict(int)
        by_user_cost: dict[str | None, float] = defaultdict(float)
        by_user_days: dict[str, set[str]] = defaultdict(set)
        all_sessions: set[str] = set()
        null_user_spans = 0
        null_session_spans = 0
        non_null_user_sessions: set[str] = set()

        def insert_project(
            proj: uuid.UUID,
            users: list[str],
            sessions: list[str],
            total: int,
            record_truth: bool,
        ) -> None:
            nonlocal null_user_spans, null_session_spans
            proj_s = str(proj)
            org_s = str(ORG)
            batch_size = 10_000
            for base in range(0, total, batch_size):
                rows: list[dict[str, Any]] = []
                for idx in range(base, min(base + batch_size, total)):
                    # ~15% empty user_id, ~15% empty session_id, including overlap
                    uid = "" if (idx % 20) in (0, 1, 2) else users[rng.randrange(len(users))]
                    sid = (
                        ""
                        if ((idx // 3) % 20) in (0, 1, 2)
                        else sessions[rng.randrange(len(sessions))]
                    )
                    day_offset = rng.randrange(7)
                    sec_in_day = rng.randrange(86400)
                    start_ns = START_NS + (day_offset * 86400 + sec_in_day) * 10**9
                    dur_ms = rng.randint(5, 1500)
                    cost = rng.randint(1, 5000) / 100_000.0
                    row: dict[str, Any] = {
                        "project_id": proj_s,
                        "org_id": org_s,
                        "trace_id": f"{proj_s[:8]}-0000-4000-8000-{idx // 4:012x}",
                        "span_id": f"{proj_s[:4]}-{idx:08x}",
                        "name": "llm_call",
                        "observation_type": "llm",
                        "model": "gpt-4o" if idx % 2 == 0 else "claude-3-5",
                        "provider": "openai" if idx % 2 == 0 else "anthropic",
                        "start_ns": start_ns,
                        "end_ns": start_ns + dur_ms * 10**6,
                        "trace_session_id": sid,
                        "end_user_id": uid,
                        "input_tokens": 100,
                        "output_tokens": 50,
                        "cost_usd": cost,
                        "status": "OK" if idx % 10 else "ERROR",
                        "is_deleted": 0,
                        "_version": 1,
                    }
                    if idx < 10 and record_truth:
                        row["output"] = (
                            f"answer https://rec.example/{SECRET_WORD}-{idx}.wav"
                        )
                        row["attrs_string"] = {
                            "locale": "en",
                            ROOT_MARK: "1",
                            TAGS_MARK: json.dumps([f"{SECRET_WORD}-tag"]),
                            "recording_url": f"https://rec.example/{SECRET_WORD}.wav",
                        }
                        row["attributes_extra"] = json.dumps(
                            {"raw_log": {"secret": SECRET_WORD}}
                        )
                    rows.append(row)
                    if record_truth:
                        u_key = uid or None
                        by_user_spans[u_key] += 1
                        by_user_cost[u_key] += cost
                        if sid:
                            by_user_sessions[u_key].add(sid)
                            all_sessions.add(sid)
                            if uid:
                                non_null_user_sessions.add(sid)
                        else:
                            null_session_spans += 1
                        if uid:
                            day_str = (START + timedelta(days=day_offset)).strftime(
                                "%Y-%m-%d"
                            )
                            by_user_days[uid].add(day_str)
                        else:
                            null_user_spans += 1
                admin.insert_rows("spans", rows)

        insert_project(PROJ_A, users_a, sessions_a, SPANS_A, record_truth=True)
        insert_project(PROJ_B, users_b, sessions_b, SPANS_B, record_truth=False)

        known_users_a = {uid: f"{uid}@example.com" for uid in users_a[:200]}
        admin.insert_rows(
            "curated_end_users",
            [
                {
                    "project_id": str(PROJ_A),
                    "org_id": str(ORG),
                    "end_user_id": uid,
                    "user_id": ext,
                    "first_seen": "2026-12-01 00:00:00.000000",
                    "version": 1,
                }
                for uid, ext in known_users_a.items()
            ]
            + [
                {
                    "project_id": str(PROJ_B),
                    "org_id": str(ORG),
                    "end_user_id": uid,
                    "user_id": f"{uid}@other.example",
                    "first_seen": "2026-12-01 00:00:00.000000",
                    "version": 1,
                }
                for uid in users_b
            ],
        )

        # Flush memtable into on-disk columnar segments.
        admin.command("FLUSH")
        assert int(admin.query("SELECT count() FROM spans").scalar()) == SPANS_A + SPANS_B

        token_a = mint_project_token(PROJ_A, secret=SECRET)
        token_b = mint_project_token(PROJ_B, secret=SECRET)

        def run_sql(
            sql: str,
            *,
            project: uuid.UUID = PROJ_A,
            token: str | None = None,
            dialect: str = "sql",
        ):
            if dialect == "atql":
                compiled = compile_atql(sql, _scope(project)).statement
            else:
                compiled = compile_query(sql, _scope(project))
            auth = token or (token_a if project == PROJ_A else token_b)
            t0 = time.monotonic()
            res = admin.query(
                compiled, auth_token=auth, dialect="standard", timeout_seconds=30
            )
            elapsed_s = time.monotonic() - t0
            return compiled, res.rows, elapsed_s

        yield {
            "admin": admin,
            "run_sql": run_sql,
            "token_a": token_a,
            "token_b": token_b,
            "by_user_sessions": by_user_sessions,
            "by_user_spans": by_user_spans,
            "by_user_cost": by_user_cost,
            "by_user_days": by_user_days,
            "known_users_a": known_users_a,
            "all_sessions": all_sessions,
            "null_user_spans": null_user_spans,
            "null_session_spans": null_session_spans,
            "non_null_user_sessions": non_null_user_sessions,
            "users_a": users_a,
        }


def test_sessions_per_user_vectorized_scale_and_parity(seeded):
    compiled, rows, elapsed_s = seeded["run_sql"](EXAMPLES_BY_ID["sessions-per-user"])
    assert elapsed_s < LATENCY_LIMIT_S, f"sessions-per-user took {elapsed_s:.3f}s"
    # Verify vectorized shape: no _read_apart, no span_id in spans, no project_id in GROUP BY.
    assert "plain_" not in compiled
    assert "span_id" not in compiled
    assert "uniqExactIf(session_id, session_id <> '')" in compiled
    assert "WHERE user_id <> ''" in compiled
    assert "GROUP BY user_id)" in compiled
    assert "theirs" not in json.dumps(rows, default=str)

    expected = sorted(
        (
            (
                uid,
                seeded["known_users_a"].get(uid),
                len(seeded["by_user_sessions"][uid]),
                seeded["by_user_spans"][uid],
            )
            for uid in seeded["by_user_spans"]
            if uid is not None
        ),
        key=lambda r: (-r[2], -r[3], r[0]),
    )[:100]
    assert rows == expected


def test_costly_users_ranked_vectorized_scale_and_parity(seeded):
    compiled, rows, elapsed_s = seeded["run_sql"](EXAMPLES_BY_ID["costly-users-ranked"])
    assert elapsed_s < LATENCY_LIMIT_S, f"costly-users-ranked took {elapsed_s:.3f}s"
    assert "plain_" not in compiled
    assert "WHERE user_id <> ''" in compiled
    assert "GROUP BY user_id)" in compiled
    assert "theirs" not in json.dumps(rows, default=str)

    ranked = sorted(
        (
            (uid, seeded["by_user_cost"][uid], seeded["by_user_spans"][uid])
            for uid in seeded["by_user_spans"]
            if uid is not None
        ),
        key=lambda r: (-r[1], r[0]),
    )
    total_cost = sum(r[1] for r in ranked)
    assert len(rows) == 50
    for idx, (row, (uid, cost, cnt)) in enumerate(zip(rows, ranked[:50], strict=True)):
        assert row[0] == uid
        assert row[1] == pytest.approx(round(cost, 6), abs=1e-5)
        assert row[2] == cnt
        assert row[3] == idx + 1
        assert row[4] == pytest.approx(round(cost / total_cost, 4), abs=1e-4)


def test_retention_cohorts_vectorized_scale_and_parity(seeded):
    compiled, rows, elapsed_s = seeded["run_sql"](EXAMPLES_BY_ID["retention-cohorts"])
    assert elapsed_s < LATENCY_LIMIT_S, f"retention-cohorts took {elapsed_s:.3f}s"
    assert "plain_" not in compiled
    assert "span_id" not in compiled
    assert "GROUP BY user_id, active_day)" in compiled

    day_counts: dict[int, int] = defaultdict(int)
    for uid in seeded["known_users_a"]:
        for day_str in seeded["by_user_days"].get(uid, ()):
            delta = (datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=UTC) - START).days
            day_counts[delta] += 1
    expected = [("2026-12-01", d, day_counts[d]) for d in sorted(day_counts)]
    assert rows == expected


def test_null_group_keys_and_predicates_exact_parity(seeded):
    # 1. GROUP BY user_id WITHOUT WHERE user_id IS NOT NULL preserves NULL group key.
    compiled, rows, elapsed_s = seeded["run_sql"](
        """SELECT user_id, count() AS n, count(DISTINCT session_id) AS s
        FROM spans
        GROUP BY user_id
        ORDER BY n DESC, user_id
        LIMIT 10"""
    )
    assert elapsed_s < LATENCY_LIMIT_S
    assert "plain_" not in compiled
    assert rows[0] == (
        None,
        seeded["null_user_spans"],
        len(seeded["by_user_sessions"][None]),
    )

    # 2. ORDER BY user_id ASC and DESC preserve NULL ordering.
    _, asc_rows, _ = seeded["run_sql"](
        "SELECT user_id, count() AS n FROM spans GROUP BY user_id ORDER BY user_id ASC LIMIT 3"
    )
    assert asc_rows[0] == (None, seeded["null_user_spans"])
    assert asc_rows[1][0] == "user-a-0000"

    _, desc_rows, _ = seeded["run_sql"](
        "SELECT user_id, count() AS n FROM spans GROUP BY user_id ORDER BY user_id DESC LIMIT 3"
    )
    assert desc_rows[0][0] == "user-a-0399"

    # 3. WHERE user_id IS NULL + aggregate NULL counts.
    compiled_null, null_rows, elapsed_null = seeded["run_sql"](
        "SELECT count() AS n, count(DISTINCT session_id) AS s FROM spans WHERE user_id IS NULL"
    )
    assert elapsed_null < LATENCY_LIMIT_S
    assert "WHERE user_id = ''" in compiled_null
    assert null_rows == [
        (seeded["null_user_spans"], len(seeded["by_user_sessions"][None]))
    ]

    compiled_agg, agg_rows, elapsed_agg = seeded["run_sql"](
        """SELECT count() AS total,
                  count(user_id) AS named_u,
                  count(DISTINCT user_id) AS uniq_u,
                  count(DISTINCT session_id) AS uniq_s,
                  uniqExact(session_id) AS ue_s,
                  uniqExactIf(session_id, user_id IS NOT NULL) AS ue_s_named,
                  countIf(user_id IS NOT NULL) AS nn_u,
                  countIf(session_id IS NULL) AS null_s
           FROM spans"""
    )
    assert elapsed_agg < LATENCY_LIMIT_S
    assert "plain_" not in compiled_agg
    named_users = sum(1 for u in seeded["by_user_spans"] if u is not None)
    assert agg_rows == [
        (
            SPANS_A,
            SPANS_A - seeded["null_user_spans"],
            named_users,
            len(seeded["all_sessions"]),
            len(seeded["all_sessions"]),
            len(seeded["non_null_user_sessions"]),
            SPANS_A - seeded["null_user_spans"],
            seeded["null_session_spans"],
        )
    ]


def test_aliases_ordinals_having_raw_ids_and_fallbacks(seeded):
    # GROUP BY alias and ordinal + HAVING
    _, alias_rows, _ = seeded["run_sql"](
        """SELECT user_id AS u, count() AS n
           FROM spans
           GROUP BY u
           HAVING user_id IS NULL"""
    )
    assert alias_rows == [(None, seeded["null_user_spans"])]

    _, ord_rows, _ = seeded["run_sql"](
        """SELECT user_id, count() AS n
           FROM spans
           WHERE user_id IS NOT NULL
           GROUP BY 1
           HAVING user_id <> 'user-a-0000'
           ORDER BY user_id ASC
           LIMIT 2"""
    )
    assert [r[0] for r in ord_rows] == ["user-a-0001", "user-a-0002"]

    # raw_user_id / raw_session_id
    compiled_raw, raw_rows, _ = seeded["run_sql"](
        """SELECT raw_user_id, count(DISTINCT raw_session_id) AS s
           FROM spans
           WHERE raw_user_id IS NOT NULL
           GROUP BY raw_user_id
           ORDER BY s DESC, raw_user_id
           LIMIT 5"""
    )
    assert "plain_" not in compiled_raw
    expected_top5 = sorted(
        (
            (uid, len(seeded["by_user_sessions"][uid]))
            for uid in seeded["by_user_spans"]
            if uid is not None
        ),
        key=lambda r: (-r[1], r[0]),
    )[:5]
    assert raw_rows == expected_top5

    # Positive literal comparisons (=, !=, IN, NOT IN) respect SQL 3-valued logic.
    target = "user-a-0000"
    target_cnt = seeded["by_user_spans"][target]
    non_null_total = SPANS_A - seeded["null_user_spans"]
    _, eq_rows, _ = seeded["run_sql"](
        f"SELECT count() FROM spans WHERE user_id = '{target}'"
    )
    assert eq_rows == [(target_cnt,)]

    _, neq_rows, _ = seeded["run_sql"](
        f"SELECT count() FROM spans WHERE user_id != '{target}'"
    )
    assert neq_rows == [(non_null_total - target_cnt,)]

    _, not_in_rows, _ = seeded["run_sql"](
        f"SELECT count() FROM spans WHERE user_id NOT IN ('{target}', 'user-a-0001')"
    )
    assert not_in_rows == [
        (non_null_total - target_cnt - seeded["by_user_spans"]["user-a-0001"],)
    ]

    # Fallbacks: explicit empty-string compare & NOT (=) must keep exact SQL NULL semantics!
    _, empty_eq_rows, _ = seeded["run_sql"](
        "SELECT count() FROM spans WHERE user_id = ''"
    )
    assert empty_eq_rows == [(0,)]

    _, not_eq_rows, _ = seeded["run_sql"](
        f"SELECT count() FROM spans WHERE NOT (user_id = '{target}')"
    )
    assert not_eq_rows == [(non_null_total - target_cnt,)]

    _, min_rows, _ = seeded["run_sql"]("SELECT min(user_id) FROM spans")
    assert min_rows == [("user-a-0000",)]


def test_multi_project_isolation_atql_and_privacy_preserved(seeded):
    # Cross-tenant isolation: running Project A's compiled SQL with Project B's token yields 0 rows!
    for example_id in ("sessions-per-user", "costly-users-ranked", "retention-cohorts"):
        _, foreign_rows, _ = seeded["run_sql"](
            EXAMPLES_BY_ID[example_id], project=PROJ_A, token=seeded["token_b"]
        )
        assert foreign_rows == [], example_id

    # Project B sees only its own data.
    _, rows_b, _ = seeded["run_sql"](EXAMPLES_BY_ID["costly-users-ranked"], project=PROJ_B)
    assert rows_b and all(str(r[0]).startswith("theirs-u-") for r in rows_b)

    # ATQL dialect switching with user_id / session_id vectorized rewrite.
    _, atql_rows, elapsed_atql = seeded["run_sql"](
        """SELECT user_id, count(DISTINCT session_id) AS s
           FROM spans
           WHERE TRAJECTORY 'LLM' AND user_id IS NOT NULL
           GROUP BY user_id
           ORDER BY s DESC, user_id
           LIMIT 5""",
        dialect="atql",
    )
    assert elapsed_atql < LATENCY_LIMIT_S
    expected_top5 = sorted(
        (
            (uid, len(seeded["by_user_sessions"][uid]))
            for uid in seeded["by_user_spans"]
            if uid is not None
        ),
        key=lambda r: (-r[1], r[0]),
    )[:5]
    assert atql_rows == expected_top5

    # Privacy & internal attribute stripping preserved on the same store.
    for query in (
        "SELECT output_text, attrs_string FROM spans LIMIT 20",
        f"SELECT attrs_string['{ROOT_MARK}'], attrs_string['{TAGS_MARK}'] FROM spans LIMIT 20",
        "SELECT count() FROM spans WHERE toString(attrs_string) LIKE '%w12secretzebra%'",
    ):
        _, priv_rows, _ = seeded["run_sql"](query)
        assert SECRET_WORD not in json.dumps(priv_rows, default=str)
        assert ROOT_MARK not in json.dumps(priv_rows, default=str)
        assert TAGS_MARK not in json.dumps(priv_rows, default=str)


def test_wsq1_p1_alias_filter_and_project_id_regressions_live(seeded):
    """Live TrajectDB regression parity for all 4 WS-Q1 P1 fixes + tenant isolation."""
    admin = seeded["admin"]
    proj_p1 = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
    day1_ns = START_NS
    day2_ns = START_NS + 86400 * 10**9
    admin.insert_rows(
        "spans",
        [
            {
                "project_id": str(proj_p1),
                "org_id": str(ORG),
                "trace_id": "p1-t1",
                "span_id": "p1-s1",
                "name": "llm_call",
                "observation_type": "llm",
                "model": "GPT-4",
                "provider": "openai",
                "start_ns": day1_ns + 10 * 10**9,
                "end_ns": day1_ns + 11 * 10**9,
                "trace_session_id": "p1-sess1",
                "end_user_id": "alice",
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_usd": 1.0,
                "status": "ERROR",
                "is_deleted": 0,
                "_version": 1,
            },
            {
                "project_id": str(proj_p1),
                "org_id": str(ORG),
                "trace_id": "p1-t2",
                "span_id": "p1-s2",
                "name": "llm_call",
                "observation_type": "llm",
                "model": "gpt-4",
                "provider": "openai",
                "start_ns": day1_ns + 20 * 10**9,
                "end_ns": day1_ns + 21 * 10**9,
                "trace_session_id": "",
                "end_user_id": "",
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_usd": 2.0,
                "status": "ERROR",
                "is_deleted": 0,
                "_version": 1,
            },
            {
                "project_id": str(proj_p1),
                "org_id": str(ORG),
                "trace_id": "p1-t3",
                "span_id": "p1-s3",
                "name": "llm_call",
                "observation_type": "llm",
                "model": "gpt-4",
                "provider": "openai",
                "start_ns": day2_ns + 10 * 10**9,
                "end_ns": day2_ns + 11 * 10**9,
                "trace_session_id": "p1-sess2",
                "end_user_id": "anon",
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_usd": 3.0,
                "status": "OK",
                "is_deleted": 0,
                "_version": 1,
            },
        ],
    )
    admin.command("FLUSH")
    tok_p1 = mint_project_token(proj_p1, secret=SECRET)

    def run_p1(sql: str, *, token: str = tok_p1):
        return seeded["run_sql"](sql, project=proj_p1, token=token)

    # P1 #1: User-authored non-identity aliases in grouped spans CTEs
    cases = [
        (
            "WITH d AS (SELECT toStartOfDay(start_time) AS start_time, count() AS n "
            "FROM spans GROUP BY start_time) SELECT * FROM d ORDER BY start_time",
            [(day1_ns, 2), (day2_ns, 1)],
        ),
        (
            "WITH d AS (SELECT lower(model) AS model, count() AS n "
            "FROM spans GROUP BY model) SELECT * FROM d",
            [("gpt-4", 3)],
        ),
        (
            "WITH d AS (SELECT lower(model) AS model, count() AS n "
            "FROM spans GROUP BY model HAVING model = 'gpt-4') SELECT * FROM d",
            [("gpt-4", 3)],
        ),
        (
            "WITH d AS (SELECT model AS status, count() AS n "
            "FROM spans WHERE status = 'ERROR' GROUP BY model HAVING status = 'gpt-4') "
            "SELECT * FROM d",
            [("GPT-4", 1)],
        ),
        (
            "SELECT user_id, lower(model) AS model, count() AS n "
            "FROM spans GROUP BY user_id, model ORDER BY user_id",
            [(None, "gpt-4", 1), ("alice", "gpt-4", 1), ("anon", "gpt-4", 1)],
        ),
        # P1 #2: Non-bare expressions aliased AS user_id
        (
            "SELECT coalesce(user_id, 'anon') AS u, count() AS n "
            "FROM spans GROUP BY u ORDER BY u",
            [("alice", 1), ("anon", 2)],
        ),
        (
            "SELECT coalesce(user_id, 'anon') AS user_id, count() AS n "
            "FROM spans GROUP BY user_id ORDER BY user_id",
            [("alice", 1), ("anon", 2)],
        ),
        (
            "WITH d AS (SELECT coalesce(user_id, 'anon') AS user_id, count() AS n "
            "FROM spans GROUP BY user_id) SELECT * FROM d ORDER BY user_id",
            [("alice", 1), ("anon", 2)],
        ),
        (
            "WITH d AS (SELECT toStartOfDay(start_time) AS user_id, count() AS n "
            "FROM spans GROUP BY user_id) SELECT * FROM d ORDER BY user_id",
            [(day1_ns, 2), (day2_ns, 1)],
        ),
        # P1 #3: COUNT / COUNT(DISTINCT) with FILTER (WHERE ...)
        (
            "SELECT count(user_id) FILTER (WHERE status = 'ERROR') AS c FROM spans",
            [(1,)],
        ),
        (
            "SELECT count(DISTINCT user_id) FILTER (WHERE status = 'ERROR') AS c FROM spans",
            [(1,)],
        ),
        (
            "SELECT user_id, count(session_id) FILTER (WHERE status = 'ERROR') AS c "
            "FROM spans GROUP BY user_id ORDER BY user_id",
            [(None, 0), ("alice", 1), ("anon", 0)],
        ),
        # P1 #4: User aliases colliding with internal __sql_project_id / __sql_col_0
        (
            "SELECT user_id, count() AS __sql_project_id "
            "FROM spans GROUP BY user_id ORDER BY user_id",
            [(None, 1), ("alice", 1), ("anon", 1)],
        ),
        (
            "WITH d AS (SELECT model, count() AS __sql_project_id "
            "FROM spans GROUP BY model) SELECT * FROM d ORDER BY model",
            [("GPT-4", 1), ("gpt-4", 2)],
        ),
        (
            "SELECT user_id, count() AS __sql_col_0 "
            "FROM spans GROUP BY user_id ORDER BY user_id",
            [(None, 1), ("alice", 1), ("anon", 1)],
        ),
        # ORDER BY user_id IS NULL keeps raw empty check alongside nullable key
        (
            "SELECT user_id, count() AS n FROM spans "
            "GROUP BY user_id ORDER BY user_id IS NULL, user_id",
            [("alice", 1), ("anon", 1), (None, 1)],
        ),
    ]
    for sql, expected in cases:
        _, rows, _ = run_p1(sql)
        assert rows == expected, f"{sql!r}: got {rows!r}, expected {expected!r}"
        # Foreign tenant token must never see proj_p1 rows.
        _, foreign_rows, _ = run_p1(sql, token=seeded["token_b"])
        assert foreign_rows in ([], [(0,)]), f"tenant leak on {sql!r}: {foreign_rows!r}"
