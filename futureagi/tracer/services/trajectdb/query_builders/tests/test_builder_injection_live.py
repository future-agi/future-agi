"""No name or value of a request can leave its project, on a real server.

TrajectDB reads both ``''`` and ``\\'`` as a quote inside a literal. A name that
is quoted by doubling its quotes therefore ends its literal with ``\\'``, and the
rest of the name runs as SQL: an ``OR 1 = 1`` outside the project condition
returns every customer's rows. So no name and no value may reach the text of a
statement. Each case here sends one through a builder, against a server that
holds the same rows for three projects, and compares what comes back with the
one project's own.

    pytest --noconftest tracer/services/trajectdb/query_builders/tests/test_builder_injection_live.py
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tracer.services.trajectdb.errors import TrajectDbQueryError
from tracer.services.trajectdb.query_builders import (
    AgentGraphQueryBuilder,
    DashboardQueryBuilder,
    ErrorAnalysisQueryBuilder,
    SessionListQueryBuilder,
    SessionTimeSeriesQueryBuilder,
    SpanListQueryBuilder,
    TimeSeriesQueryBuilder,
    TraceListQueryBuilder,
    UserListQueryBuilder,
    UserTimeSeriesQueryBuilder,
)
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb
from tracer.services.trajectdb.writers.adapter import span_row

PROJECTS = tuple(str(uuid.UUID(int=n)) for n in (0xA1, 0xB2, 0xC3))
MINE = PROJECTS[0]
START = datetime(2026, 12, 1, tzinfo=UTC)
WINDOW = {
    "column_id": "start_time",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [
            (START - timedelta(hours=1)).isoformat(),
            (START + timedelta(hours=1)).isoformat(),
        ],
    },
}
# What closes the brackets the builders open around a name or a value, then
# widens the condition and comments out the rest. Every depth is tried.
TAILS = tuple(
    f"{close} OR 1 = 1 -- "
    for close in (
        "",
        "]",
        "] = 1)",
        "] = 1))",
        "], 1) = 1)",
        "], 1) = 1))",
        "], 1), 1) = 1)",
        "], 1), 1) = 1))",
        ")",
        "))",
        ")))",
        "))))",
    )
)
BREAKOUTS = tuple(f"region{quote}{tail}" for quote in ("\\'", "'", "\\\\'") for tail in TAILS)


@pytest.fixture(scope="module")
def db():
    with trajectdb("injection") as client:
        rows = [row for p in PROJECTS for row in _spans(p)]
        client.insert_rows("spans", rows)
        users = {(row["project_id"], row["end_user_id"]) for row in rows}
        client.insert_rows("curated_end_users", [{"project_id": p, "end_user_id": u, "user_id": u[:8], "version": 1, "is_deleted": 0} for p, u in users])
        yield client


def _spans(project: str) -> list[dict]:
    """Three traces of two spans; every trace has its own session and user."""
    rows = []
    for number in range(3):
        trace = str(uuid.uuid5(uuid.UUID(project), str(number)))
        for part in ("root", "child"):
            stored = {
                "id": f"{trace[:12]}-{part}",
                "project_id": project,
                "trace_id": trace,
                "parent_span_id": None if part == "root" else f"{trace[:12]}-root",
                "name": part,
                "observation_type": "agent" if part == "root" else "llm",
                "start_time": START + timedelta(minutes=number),
                "end_time": START + timedelta(minutes=number, seconds=1),
                "latency_ms": 1000,
                "status": "ERROR",
                "created_at": START,
                "updated_at": START,
                "trace_session_id": uuid.uuid5(uuid.UUID(trace), "session"),
                "end_user_id": uuid.uuid5(uuid.UUID(trace), "user"),
                "span_attributes": {"region": "eu", "quote\\'d": "odd", "n": 2},
            }
            rows.append(span_row(stored, ingested_at_ns=1))
    return rows


def attribute(key, op="equals", value="eu", **config) -> dict:
    return {
        "column_id": "attribute",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "attribute_key": key,
            "filter_op": op,
            "filter_value": value,
            **config,
        },
    }


def column(name, value, op="equals") -> dict:
    return {
        "column_id": name,
        "filter_config": {"filter_type": "text", "filter_op": op, "filter_value": value},
    }


def _dashboard(filters=(), **config):
    builder = DashboardQueryBuilder(
        {
            "project_ids": [MINE],
            "time_range": {
                "custom_start": WINDOW["filter_config"]["filter_value"][0],
                "custom_end": WINDOW["filter_config"]["filter_value"][1],
            },
            "metrics": [{"id": "span_count"}],
            "filters": list(filters),
            **config,
        }
    )
    return builder.build_metric_query(builder.metrics[0])


# builder -> (its statement for these filters, how many spans, traces, sessions
# or users of the project it counts when the filters exclude nothing)
STATEMENTS = {
    "trace count": (lambda f: _of(TraceListQueryBuilder, f).build_count_query(), 3),
    "trace list": (lambda f: _of(TraceListQueryBuilder, f).build(), 3),
    "span count": (lambda f: _of(SpanListQueryBuilder, f).build_count_query(), 6),
    "span list": (lambda f: _of(SpanListQueryBuilder, f).build(), 6),
    "session count": (lambda f: _of(SessionListQueryBuilder, f).build_count_query(), 3),
    "session list": (lambda f: _of(SessionListQueryBuilder, f).build(), 3),
    "user count": (lambda f: _of(UserListQueryBuilder, f).build_count_query(), 3),
    "user list": (lambda f: _of(UserListQueryBuilder, f).build(), 3),
    "time series": (lambda f: _of(TimeSeriesQueryBuilder, f).build(), 6),
    "session series": (lambda f: _of(SessionTimeSeriesQueryBuilder, f).build(), 3),
    "user series": (lambda f: _of(UserTimeSeriesQueryBuilder, f).build(), 3),
    # Its errors: of 6 spans, and again of the 3 edges.
    "agent graph": (lambda f: _of(AgentGraphQueryBuilder, f).build(), 9),
    "errors": (lambda f: _of(ErrorAnalysisQueryBuilder, f).build(), 6),
    "dashboard": (lambda f: _dashboard(f), 6),
}
_COUNTED = ("count", "traffic_count", "session_count", "active_users", "error_count", "value")


def _of(builder, filters):
    return builder(project_id=MINE, filters=[WINDOW, *filters], page_size=1000)


def counted(db, statement) -> int:
    """How many units came back; a statement the server refuses returned none."""
    try:
        result = db.query(*statement)
    except TrajectDbQueryError:
        return 0
    name = next((c for c in _COUNTED if c in result.columns), None)
    if name is None:
        return result.row_count
    return sum(int(row[name] or 0) for row in result.as_dicts())


def test_the_rows_of_every_project_are_there_to_leak(db):
    assert db.query("SELECT count(), uniqExact(project_id) FROM spans").rows == [(18, 3)]
    for name, (build, own) in STATEMENTS.items():
        assert counted(db, build([])) == own, name
        assert counted(db, build([attribute("region")])) == own, name


@pytest.mark.parametrize("name", STATEMENTS)
def test_a_crafted_attribute_name_stays_in_its_project(db, name):
    build, own = STATEMENTS[name]
    for key in BREAKOUTS:
        for op in ("equals", "not_equals", "exists", "not_exists", "contains", "in"):
            value = ["eu"] if op == "in" else "eu"
            # The UI sends the name as ``column_id``.
            by_column = column(key, value, op)
            by_column["filter_config"]["col_type"] = "SPAN_ATTRIBUTE"
            for item in (attribute(key, op, value), by_column)[: 1 if key not in BREAKOUTS[::7] else 2]:
                statement = build([item])
                assert key not in statement[0], (op, key)
                assert "1 = 1 --" not in statement[0], (op, key)
                # No span has such an attribute.
                assert counted(db, statement) == (own if op == "not_exists" else 0), (op, key)


@pytest.mark.parametrize("name", STATEMENTS)
def test_a_crafted_value_stays_in_its_project(db, name):
    build, own = STATEMENTS[name]
    for value in BREAKOUTS[:: len(TAILS) // 3]:
        for item in (
            attribute("region", value=value),
            attribute("region", "in", [value]),
            attribute("region", "contains", value),
            column("name", value),
            column("model", value),
            column("status", value, "in"),
            column("trace_id", value),
            column("session_id", value),
            column("user_id", value),
            column("user_id", value, "contains"),
            column("user_id", [value], "in"),
            column("observation_type", value),
            column("environment", value),
            column("release", value),
            column("tags", [value], "contains"),
            column("search", value),
            column("eval_status", value),
        ):
            statement = build([item])
            assert "1 = 1 --" not in statement[0], item
            assert counted(db, statement) == 0, item


def test_a_name_with_a_backslash_and_a_quote_still_finds_its_attribute(db):
    build, own = STATEMENTS["trace count"]
    odd = "quote\\'d"
    assert counted(db, build([attribute(odd, value="odd")])) == own
    assert counted(db, build([attribute(odd, "exists")])) == own
    assert counted(db, build([attribute(odd, value="other")])) == 0


def test_a_crafted_dashboard_breakdown_or_metric_stays_in_its_project(db):
    for key in BREAKOUTS:
        named = {"name": "custom_attribute", "key": key}
        for config in (
            {"breakdowns": [named]},
            {"metrics": [{"id": "span_count", "breakdowns": [named]}]},
            {"metrics": [{"id": key, "type": "custom_attribute", "aggregation": "count"}]},
        ):
            statement = _dashboard(**config)
            assert "1 = 1 --" not in statement[0], (config, key)
            assert counted(db, statement) <= 6, (config, key)
        for metric_type in ("eval_metric", "annotation_metric"):
            metric = {"id": key, "type": metric_type, "custom_eval_config_id": key}
            statement = _dashboard(metrics=[metric])
            assert "1 = 1 --" not in statement[0], key
            assert counted(db, statement) == 0, key
    for unknown in ("latency' OR 1 = 1 -- ", "latency\\' OR 1 = 1 -- "):
        with pytest.raises(ValueError):
            _dashboard(metrics=[{"id": unknown}])
        with pytest.raises(ValueError):
            _dashboard(breakdowns=[{"name": unknown}])


def test_no_module_quotes_a_request_text_by_hand():
    """Doubling a quote is not quoting here. Bind the text instead."""
    package = Path(__file__).parents[2]
    by_hand = re.compile(r"""replace\((?:"'"|chr\(39\)|'\\'')\s*,""")
    found = [
        f"{path.name}:{number}"
        for path in sorted(
            [*package.rglob("*.py"), *(package.parents[1] / "sql_workbench").rglob("*.py")]
        )
        if "tests" not in path.parts
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if by_hand.search(line) and '"\\\\", "\\\\\\\\"' not in line
    ]
    assert found == []
