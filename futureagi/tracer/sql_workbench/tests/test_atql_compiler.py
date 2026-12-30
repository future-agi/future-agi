from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.sql_workbench.atql_compiler import (
    compile_atql,
    compile_tier1,
    compile_tier2,
    preflight_ownership,
)
from tracer.sql_workbench.catalog import Scope
from tracer.sql_workbench.compiler import UnsafeQuery, compile_query


@pytest.fixture
def scope():
    now = datetime.now(UTC).replace(microsecond=0)
    return Scope(uuid4(), uuid4(), uuid4(), now - timedelta(hours=1), now)


def test_sql_rewrites_are_native_to_trajectdb(scope):
    lag = compile_query("SELECT lag(latency_ms) OVER (ORDER BY start_time) FROM spans", scope)
    lead = compile_query("SELECT lead(latency_ms) OVER (ORDER BY start_time) FROM spans", scope)
    assert "LAG(" in lag and "lagInFrame" not in lag
    assert "LEAD(" in lead and "leadInFrame" not in lead
    assert "SUM(cost * latency_ms) / nullIf(SUM(latency_ms), 0)" in compile_query(
        "SELECT avgWeighted(cost, latency_ms) FROM spans", scope
    )
    assert "CASE WHEN COUNT(*) OVER" in compile_query(
        "SELECT percent_rank() OVER (PARTITION BY trace_id ORDER BY start_time) FROM spans",
        scope,
    )
    trimmed = compile_query("SELECT ltrim(name), rtrim(name) FROM spans", scope)
    assert "trimLeft" in trimmed and "trimRight" in trimmed


@pytest.mark.parametrize("predicate", ["TRAJECTORY 'llm -> tool'", "MATCHES 'timeout'", "SIMILAR_TO 'retry loop' TOP 25"])
def test_tier1_predicates_are_scoped_and_tabular(scope, predicate):
    result = compile_tier1(f"SELECT trace_id FROM spans WHERE {predicate}", scope)
    assert result.tier == 1 and result.tabular
    assert f"project_id = '{scope.project_id}'" in result.statement
    assert f"org_id = '{scope.organization_id}'" in result.statement
    assert "start_time >= toDateTime64(" in result.statement
    assert predicate in result.statement


def test_tier1_predicates_cannot_be_repurposed(scope):
    with pytest.raises(UnsafeQuery, match="Quoted identifiers"):
        compile_tier1('SELECT "trace_id" FROM spans', scope)
    with pytest.raises(UnsafeQuery, match="placeholder functions"):
        compile_tier1("SELECT trace_id FROM spans WHERE __tdb_atql_matches(0)", scope)
    with pytest.raises(UnsafeQuery):
        compile_tier1("SELECT TRAJECTORY('x') FROM spans", scope)
    with pytest.raises(UnsafeQuery):
        compile_tier1("SELECT trace_id FROM spans WHERE TRAJECTORY 'x' -- leak", scope)
    with pytest.raises(UnsafeQuery):
        compile_tier1("SELECT trace_id FROM spans JOIN traces ON spans.trace_id = traces.id WHERE MATCHES 'x'", scope)
    with pytest.raises(UnsafeQuery):
        compile_tier1("SELECT trace_id FROM spans WHERE SIMILAR_TO 'x' TOP 501", scope)


def test_quoted_atql_data_may_contain_comment_markers_but_comments_do_not(scope):
    compiled = compile_tier1("SELECT trace_id FROM spans WHERE MATCHES 'a--b'", scope)
    assert "MATCHES 'a--b'" in compiled.statement
    with pytest.raises(UnsafeQuery):
        compile_tier1("SELECT trace_id FROM spans WHERE MATCHES 'a' -- leak", scope)


def test_atql_function_arity_is_closed(scope):
    compile_tier1("SELECT PASS_AT_K(status, 3) FROM spans", scope)
    with pytest.raises(UnsafeQuery, match="pass_at_k takes 2"):
        compile_tier1("SELECT PASS_AT_K(status, 3, 4) FROM spans", scope)


@pytest.mark.parametrize(
    "statement, command, tabular",
    [
        ("SHOW TREE '1234567890123456'", "SHOW TREE", False),
        ("DIFF TRAJECTORIES '1234567890123456' VS 'abcdefabcdefabcd'", "DIFF TRAJECTORIES", False),
        ("ANALYZE VOICE 'session_1'", "ANALYZE VOICE", False),
        ("CLUSTER FAILURES K = 5", "CLUSTER", True),
    ],
)
def test_tier2_closed_grammar(scope, statement, command, tabular):
    result = compile_tier2(statement, scope)
    assert (result.command, result.tabular) == (command, tabular)


def test_cluster_where_rejects_set_operations(scope):
    with pytest.raises(UnsafeQuery, match="valid predicate"):
        compile_tier2("CLUSTER FAILURES K = 5 WHERE 1 = 1 UNION SELECT 2", scope)


@pytest.mark.parametrize(
    "statement",
    [
        "REPLAY 'trace'",
        "PROMOTE TO DATASET 'x'",
        "HYBRID SEARCH 'timeout'",
        "RECALL MEMORY 'x'",
        "ANALYZE CACHE 'x'",
        "MINE DPO 'x'",
        "SHOW LINEAGE 'x'",
        "DELETE FROM spans",
        "SET ROLE admin",
        "SHOW TREE 'x'; SELECT 1",
    ],
)
def test_tier2_denies_admin_mutating_and_multi_statement(scope, statement):
    with pytest.raises(UnsafeQuery):
        compile_atql(statement, scope)


class _OwnershipClient:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return type("Result", (), {"rows": self.rows})()


def test_ownership_oracle_is_uniform_for_missing_and_foreign_trace(scope):
    compiled = compile_tier2("SHOW TREE '1234567890123456'", scope)
    for rows in ([], [("different",)]):
        client = _OwnershipClient(rows)
        with pytest.raises(UnsafeQuery, match="^Trace not found$"):
            preflight_ownership(client, compiled, scope, "token")
        assert "curated_trace_sessions" not in client.calls[0][0][0]

