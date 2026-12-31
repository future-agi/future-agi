"""Simulation dashboard numbers against calls counted by hand, in ClickHouse.

The dashboard always runs these queries with ``exact_snapshot_dimensions``, which
joins five more tables. Two of them have a ``status`` of their own that differs
from the status of the call on purpose here, so a metric that reads the wrong
one gives a wrong number.
"""

import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

import pytest

from tracer.services.clickhouse.query_builders.simulation_dashboard import (
    SIMULATION_BREAKDOWN_COLUMNS,
    SIMULATION_FILTER_COLUMNS,
    SIMULATION_SYSTEM_METRICS,
    SimulationQueryBuilder,
)

pytestmark = pytest.mark.integration

ORG, WORKSPACE, OTHER_WORKSPACE = (UUID(int=n) for n in (1, 2, 3))
AGENT, VERSION_1, VERSION_2 = (UUID(int=n) for n in (10, 11, 12))
REFUND, BOOKING, FOREIGN = (UUID(int=n) for n in (20, 21, 22))
NIGHTLY, WEEKLY = (UUID(int=n) for n in (30, 31))
RUN_1, RUN_2 = (UUID(int=n) for n in (40, 41))
MONDAY, TUESDAY = datetime(2026, 3, 2), datetime(2026, 3, 3)
TABLES = (
    "simulate_agent_definition",
    "simulate_agent_version",
    "simulate_call_execution",
    "simulate_run_test",
    "simulate_scenarios",
    "simulate_test_execution",
)

# Column of each numeric metric and the number of the first Monday call. The calls
# 1 to 5 hold 1, 2, 3, 4 and 5 times that number and the sixth holds none, so the
# average is 3 times and the sum 15 times the number.
NUMERIC = {
    "duration": ("duration_seconds", 10),
    "response_time": ("response_time_ms", 100),
    "agent_latency": ("avg_agent_latency_ms", 7),
    "total_cost": ("cost_cents", 2),
    "stt_cost": ("stt_cost_cents", 3),
    "llm_cost": ("llm_cost_cents", 4),
    "tts_cost": ("tts_cost_cents", 5),
    "customer_cost": ("customer_cost_cents", 6),
    "overall_score": ("overall_score", 0.5),
    "message_count": ("message_count", 8),
    "user_interruptions": ("user_interruption_count", 9),
    "user_interruption_rate": ("user_interruption_rate", 0.25),
    "ai_interruptions": ("ai_interruption_count", 11),
    "ai_interruption_rate": ("ai_interruption_rate", 0.75),
    "user_wpm": ("user_wpm", 20),
    "bot_wpm": ("bot_wpm", 30),
    "stop_time_after_interruption": ("avg_stop_time_after_interruption_ms", 40),
}
# The first Monday call of each; the calls 2 and 3 hold 2 and 3 times that.
LATENCIES = {"stt_latency": 100, "tts_latency": 10, "llm_latency": 1}
PERSONA_FIELDS = (
    "gender",
    "age_group",
    "location",
    "profession",
    "personality",
    "communication_style",
    "accent",
    "language",
    "conversation_speed",
)


def _persona(name):
    fields = {"name": name, **{field: f"{name} {field}" for field in PERSONA_FIELDS}}
    return json.dumps({"row_data": {"persona": str(fields)}})


def _calls():
    """Monday: 3 completed, 1 failed, 1 cancelled, 1 ongoing. Tuesday: 1 and 3."""
    monday = [
        # status, scenario, version, run, call type, persona, ended_reason
        ("completed", REFUND, VERSION_1, RUN_1, "voice", "Ana", "hangup"),
        ("completed", REFUND, VERSION_1, RUN_2, "voice", "Ana", "hangup"),
        ("failed", REFUND, VERSION_1, RUN_1, "voice", "Ana", "timeout"),
        ("cancelled", REFUND, VERSION_2, RUN_1, "text", "Bob", ""),
        ("completed", BOOKING, VERSION_2, RUN_2, "text", "Bob", None),
        ("ongoing", BOOKING, VERSION_2, RUN_2, "text", "Bob", None),
    ]
    tuesday = [
        ("completed", BOOKING, VERSION_2, RUN_2, "voice", "Bob", "hangup"),
        ("failed", BOOKING, VERSION_2, RUN_2, "voice", "Bob", "hangup"),
        ("failed", BOOKING, VERSION_2, RUN_2, "voice", "Bob", "hangup"),
        ("failed", BOOKING, VERSION_2, RUN_2, "voice", "Bob", "hangup"),
    ]
    rows = []
    for day, calls in ((MONDAY, monday), (TUESDAY, tuesday)):
        for index, call in enumerate(calls, start=1):
            status, scenario, version, run, kind, persona, ended = call
            row = {
                "id": UUID(int=1000 * day.day + index),
                "status": status,
                "scenario_id": scenario,
                "agent_version_id": version,
                "test_execution_id": run,
                "simulation_call_type": kind,
                "call_metadata": _persona(persona),
                "ended_reason": ended,
                "created_at": day.replace(hour=index),
            }
            if day is MONDAY and index <= 5:
                row.update({col: index * base for col, base in NUMERIC.values()})
                # Agent time to customer time 1, 1, 3, 3: 50, 50, 75, 75 percent.
                row["talk_ratio"] = (1.0, 1.0, 3.0, 3.0, 0.0)[index - 1]
            if day is MONDAY and index <= 3:
                row["customer_latency_metrics"] = json.dumps(
                    {
                        "systemMetrics": {
                            "transcriber": 100 * index,
                            "voice": 10 * index,
                            "model": index,
                        }
                    }
                )
            rows.append(row)

    first = rows[0]
    rows += [
        # None of these counts: deleted, removed at the source, before and after
        # the window, and a call of another workspace.
        {**first, "id": UUID(int=1), "deleted": 1},
        {**first, "id": UUID(int=2), "_peerdb_is_deleted": 1},
        {**first, "id": UUID(int=3), "created_at": datetime(2026, 3, 1, 23)},
        {**first, "id": UUID(int=4), "created_at": datetime(2026, 3, 4)},
        {**first, "id": UUID(int=5), "scenario_id": FOREIGN},
        # The failed call of Monday as it was before it ended.
        {**rows[2], "status": "ongoing", "_peerdb_version": 1},
    ]
    return rows


def _insert(client, table, rows):
    groups = defaultdict(list)
    for row in rows:
        row = {
            "created_at": MONDAY,
            "updated_at": MONDAY,
            "_peerdb_is_deleted": 0,
            "_peerdb_version": 2,
            **row,
        }
        groups[tuple(row)].append(tuple(row.values()))
    for columns, values in groups.items():
        client.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES", values)


@pytest.fixture(scope="module")
def clickhouse():
    from conftest import _ch_test_native_client, _ch_test_owned_database
    from tracer.services.clickhouse.schema import (
        SCHEMA_DDL_STATEMENTS,
        _to_single_node_engine,
    )

    ddl = dict(SCHEMA_DDL_STATEMENTS)
    owned = {"organization_id": ORG, "workspace_id": WORKSPACE}
    with (
        _ch_test_owned_database("test_simulation_numbers_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        for table in TABLES:
            client.execute(_to_single_node_engine(ddl[table]))
        _insert(
            client,
            "simulate_scenarios",
            [
                {
                    **owned,
                    "id": scenario,
                    "name": name,
                    "scenario_type": kind,
                    "status": "completed",
                    "workspace_id": workspace,
                }
                for scenario, name, kind, workspace in (
                    (REFUND, "Refund", "script", WORKSPACE),
                    (BOOKING, "Booking", "graph", WORKSPACE),
                    (FOREIGN, "Foreign", "script", OTHER_WORKSPACE),
                )
            ],
        )
        _insert(
            client,
            "simulate_agent_definition",
            [{**owned, "id": AGENT, "agent_name": "Helpdesk"}],
        )
        _insert(
            client,
            "simulate_agent_version",
            [
                {
                    **owned,
                    "id": version,
                    "version_number": number,
                    "agent_definition_id": AGENT,
                    "status": "active",
                }
                for number, version in ((1, VERSION_1), (2, VERSION_2))
            ],
        )
        _insert(
            client,
            "simulate_run_test",
            [
                {**owned, "id": NIGHTLY, "name": "Nightly"},
                {**owned, "id": WEEKLY, "name": "Weekly"},
            ],
        )
        _insert(
            client,
            "simulate_test_execution",
            [
                {"id": RUN_1, "run_test_id": NIGHTLY, "status": "failed"},
                {"id": RUN_2, "run_test_id": WEEKLY, "status": "completed"},
            ],
        )
        _insert(client, "simulate_call_execution", _calls())
        yield client


def _query(client, name, aggregation, *, breakdown=None, filters=(), exact=True):
    config = {
        "source": "simulation",
        "granularity": "day",
        "time_range": {
            "custom_start": MONDAY.replace(tzinfo=UTC).isoformat(),
            "custom_end": datetime(2026, 3, 4, tzinfo=UTC).isoformat(),
        },
        "metrics": [
            {"name": name, "type": "system_metric", "aggregation": aggregation}
        ],
        "filters": [{"metric_type": "system_metric", **item} for item in filters],
        "breakdowns": (
            [{"name": breakdown, "type": "system_metric"}] if breakdown else []
        ),
    }
    if exact:
        config.update(workspace_id=str(WORKSPACE), exact_snapshot_dimensions=True)
    ((sql, params, _info),) = SimulationQueryBuilder(config).build_all_queries()
    return client.execute(sql, params)


def _by_day(rows):
    """{(day of the month, breakdown value): number}, without the value if none."""
    return {
        (bucket.day, *labels) if labels else bucket.day: value
        for bucket, *labels, value in rows
    }


@pytest.mark.parametrize(
    "name,aggregation,monday,tuesday",
    [
        ("success_rate", "avg", 50, 25),  # 3 of 6, 1 of 4
        ("failure_rate", "avg", 100 / 3, 75),  # 2 of 6 with the cancelled one, 3 of 4
        ("success_rate", "sum", 3, 1),
        ("failure_rate", "sum", 2, 3),
        ("success_rate", "count", 6, 4),
        ("call_count", "count", 6, 4),
        ("call_count", "sum", 6, 4),
    ],
)
def test_rates_are_the_share_of_the_calls(
    clickhouse, name, aggregation, monday, tuesday
):
    assert _by_day(_query(clickhouse, name, aggregation)) == pytest.approx(
        {2: monday, 3: tuesday}
    )


def test_rates_without_the_joined_tables_count_every_workspace(clickhouse):
    """The plain query has no joins; the foreign completed call then counts too."""
    success = _by_day(_query(clickhouse, "success_rate", "avg", exact=False))
    assert success == pytest.approx({2: 400 / 7, 3: 25})


def test_rates_split_by_a_joined_name(clickhouse):
    by_scenario = _by_day(
        _query(clickhouse, "success_rate", "avg", breakdown="scenario")
    )
    assert by_scenario == pytest.approx(
        {(2, "Refund"): 50, (2, "Booking"): 50, (3, "Booking"): 25}
    )
    by_run = _by_day(_query(clickhouse, "failure_rate", "avg", breakdown="simulation"))
    assert by_run == pytest.approx(
        {(2, "Nightly"): 200 / 3, (2, "Weekly"): 0, (3, "Weekly"): 75}
    )


def test_rates_of_filtered_calls(clickhouse):
    refund = {"metric_name": "scenario", "operator": "equal_to", "value": "Refund"}
    rows = _query(clickhouse, "failure_rate", "avg", filters=[refund])
    assert _by_day(rows) == pytest.approx({2: 50})


@pytest.mark.parametrize("name", NUMERIC)
def test_numeric_metrics_read_their_own_column(clickhouse, name):
    base = NUMERIC[name][1]
    assert _by_day(_query(clickhouse, name, "avg"))[2] == pytest.approx(3 * base)
    assert _by_day(_query(clickhouse, name, "sum"))[2] == pytest.approx(15 * base)


@pytest.mark.parametrize(
    "name,average",
    [
        ("stt_latency", 200),
        ("tts_latency", 20),
        ("llm_latency", 2),
        ("talk_ratio", 62.5),
    ],
)
def test_calls_without_a_measurement_do_not_pull_the_average_down(
    clickhouse, name, average
):
    assert _by_day(_query(clickhouse, name, "avg"))[2] == pytest.approx(average)


# Calls of Monday per value; Tuesday has 4 calls of the value named last.
BREAKDOWNS = {
    "simulation": ({"Nightly": 3, "Weekly": 3}, "Weekly"),
    "run_test": ({"Nightly": 3, "Weekly": 3}, "Weekly"),
    "test_execution": ({str(RUN_1): 3, str(RUN_2): 3}, str(RUN_2)),
    "scenario": ({"Refund": 4, "Booking": 2}, "Booking"),
    "scenario_type": ({"script": 4, "graph": 2}, "graph"),
    "agent_definition": ({"Helpdesk": 6}, "Helpdesk"),
    "agent_version": ({"Helpdesk v1": 3, "Helpdesk v2": 3}, "Helpdesk v2"),
    "call_type": ({"voice": 3, "text": 3}, "voice"),
    "ended_reason": ({"hangup": 2, "timeout": 1, "": 1, None: 2}, "hangup"),
    "persona": ({"Ana": 3, "Bob": 3}, "Bob"),
    **{
        f"persona_{field}": ({f"Ana {field}": 3, f"Bob {field}": 3}, f"Bob {field}")
        for field in PERSONA_FIELDS
    },
}


@pytest.mark.parametrize("name", BREAKDOWNS)
def test_breakdowns_count_the_calls_of_each_value(clickhouse, name):
    monday, tuesday = BREAKDOWNS[name]
    rows = _query(clickhouse, "call_count", "count", breakdown=name)
    expected = {(2, value): count for value, count in monday.items()}
    assert _by_day(rows) == {**expected, (3, tuesday): 4}

    # As a metric the same property counts its distinct values that are not empty,
    # and as a filter it keeps the calls of one value.
    distinct = _by_day(_query(clickhouse, name, "count_distinct"))
    assert distinct == {2: len([value for value in monday if value]), 3: 1}
    keep = {"metric_name": name, "operator": "equal_to", "value": tuesday}
    kept = _by_day(_query(clickhouse, "call_count", "count", filters=[keep]))
    assert kept == {2: monday[tuesday], 3: 4}


def test_breakdown_by_status_reads_the_status_of_the_call(clickhouse):
    rows = _query(clickhouse, "call_count", "count", breakdown="status")
    assert _by_day(rows) == {
        (2, "completed"): 3,
        (2, "failed"): 1,
        (2, "cancelled"): 1,
        (2, "ongoing"): 1,
        (3, "completed"): 1,
        (3, "failed"): 3,
    }
    assert _by_day(_query(clickhouse, "status", "count_distinct")) == {2: 4, 3: 2}
    failed = {"metric_name": "status", "operator": "equal_to", "value": "failed"}
    rows = _query(clickhouse, "call_count", "count", filters=[failed])
    assert _by_day(rows) == {2: 1, 3: 3}


@pytest.mark.parametrize("name", [*NUMERIC, *LATENCIES, "talk_ratio"])
def test_numeric_filters_keep_the_calls_above_a_number(clickhouse, name):
    if name in NUMERIC:
        above, calls = 3 * NUMERIC[name][1], 2  # calls 4 and 5
    elif name == "talk_ratio":
        above, calls = 1, 2  # the stored ratio, not the percentage
    else:
        above, calls = LATENCIES[name], 2  # calls 2 and 3
    keep = {"metric_name": name, "operator": "greater_than", "value": above}
    rows = _query(clickhouse, "call_count", "count", filters=[keep])
    assert _by_day(rows) == {2: calls}


def test_every_property_of_the_builder_is_counted_above():
    numeric = {*NUMERIC, *LATENCIES, "talk_ratio"}
    named = {*BREAKDOWNS, "status"}
    assert set(SIMULATION_BREAKDOWN_COLUMNS) == named
    assert set(SIMULATION_FILTER_COLUMNS) == named | numeric
    rates = {"call_count", "success_rate", "failure_rate"}
    assert set(SIMULATION_SYSTEM_METRICS) == named | numeric | rates


@pytest.mark.unit
def test_no_property_reads_status_without_its_table():
    for expression in (
        *(expression for _, expression in SIMULATION_SYSTEM_METRICS.values()),
        *SIMULATION_BREAKDOWN_COLUMNS.values(),
        *SIMULATION_FILTER_COLUMNS.values(),
    ):
        assert not re.search(r"(?<![\w.'])status\b", expression)
