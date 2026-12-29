"""Real-ClickHouse proof: Sessions cost/token charts equal the Sessions list.

The Sessions list (page hydration) sums the billable usage of every live
member span of a session, latest version. The cost and token charts read
``read_exact_session_system_graph``, whose usage used to come from root spans
only, so a session whose LLM children carry the usage (traceAI agent roots,
OpenRouter Broadcast roots) charted $0. Each session below sits alone in its
own hour bucket, so a chart point is that one session's value:

* ``children``: usage only on two LLM children; the root has cost 0 and no
  tokens. One child was re-versioned and one was tombstoned.
* ``root``: usage only on the root span.
* ``mixed``: usage on the root and on two LLM children, under an
  ``invoke_agent`` wrapper whose usage equals its children's (not counted
  twice) and beside a nonadditive source summary (not counted at all).
* ``unknown``: one LLM child has an unknown cost, so the session's cost is
  unknown, as in the list; its tokens still add up.

Every chart value is checked against hand-computed literals and against the
list's own hydration statement on the same store, for the date-only view and
for filtered views (a span-level leaf and a total-tokens filter). Another
tenant reuses the same ids with large costs and must not leak in.

The statement's bounds are checked on the live server too: its row and
execution caps reach ClickHouse, a row-cap overflow fails the chart, and a
held single-flight slot sends no second member pass.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.core.cache import cache
from django.test import override_settings

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse import exact_graph_reads as graph
from tracer.services.clickhouse.application_read_policy import (
    application_read_settings,
)
from tracer.services.clickhouse.read_budget import is_read_budget_error
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.exact_aggregation_cache import (
    ExactRefreshBusy,
    claim_single_flight_slot,
    release_single_flight_slot,
)
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import (  # noqa: F401 -- isolate root fixture mutators
    _REMAP_DDL,
    _SPANS_DDL,
    _drop_legacy_ch_spans_mvs,
    _ensure_test_score_tenant_column,
)

pytestmark = pytest.mark.integration
START = datetime(2026, 10, 21, tzinfo=UTC)
END = START + timedelta(hours=6)
# Literal oracle: (hour, cost, total, prompt, completion). Costs are
# binary-exact so equality needs no rounding.
TRUTH = {
    "children": (1, 0.75, 360, 300, 60),
    "root": (2, 1.5, 1000, 600, 400),
    "mixed": (3, 0.75, 350, 250, 100),
    "unknown": (4, None, 40, 30, 10),
}
METRIC_FIELDS = {
    "cost": 1,
    "total_cost": 1,
    "tokens": 2,
    "total_tokens": 2,
    "prompt_tokens": 3,
    "input_tokens": 3,
    "completion_tokens": 4,
    "output_tokens": 4,
}
SOURCE_COLUMNS = {
    1: "session_total_cost",
    2: "session_total_tokens",
    3: "session_prompt_tokens",
    4: "session_completion_tokens",
}


def _window():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [START.isoformat(), END.isoformat()],
        },
    }


def _system(column, filter_type, op, value):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": filter_type,
            "filter_op": op,
            "filter_value": value,
        },
    }


VIEWS = {
    "date_only": [_window()],
    # A span-level leaf: exact FINAL candidates and the scalar membership.
    "model": [_window(), _system("model", "text", "equals", "gpt-x")],
    # A post-aggregate filter on a member sum: the children session's roots
    # hold no tokens, so a root-only sum would drop it.
    "total_tokens": [
        _window(),
        _system("total_tokens", "number", "greater_than", 0),
    ],
}


@pytest.fixture(scope="module")
def store():
    with _ch_test_owned_database("test_session_member_usage_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(_SPANS_DDL)
            client.execute(_REMAP_DDL)
            client.execute("SYSTEM STOP MERGES spans")
            try:
                project = uuid4()
                session_ids = {
                    name: str(UUID(int=index + 1)) for index, name in enumerate(TRUTH)
                }
                rows = []

                def span(case, span_id, *, parent="root", **changes):
                    hour = TRUTH[case][0]
                    offset = len([row for row in rows if row["id"] != "root"])
                    start = START + timedelta(hours=hour, minutes=5, seconds=offset)
                    return {
                        "project_id": project,
                        "observation_type": "llm",
                        "service_name": "svc",
                        "start_time": start,
                        "trace_id": f"trace-{case}",
                        "id": span_id,
                        "parent_span_id": parent,
                        "name": "request",
                        "end_time": start + timedelta(seconds=1),
                        "trace_session_id": UUID(session_ids[case]),
                        "status": "OK",
                        "model": "",
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                        "total_tokens": 0,
                        "cost": 0.0,
                        "attrs_string": {},
                        "input": "synthetic input",
                        "is_deleted": 0,
                        "_version": 1,
                        **changes,
                    }

                def root(case, **changes):
                    return span(
                        case,
                        "root",
                        parent="",
                        **{"observation_type": "agent", "name": "agent-run", **changes},
                    )

                def usage(cost, prompt, completion):
                    return {
                        "cost": cost,
                        "prompt_tokens": prompt,
                        "completion_tokens": completion,
                        "total_tokens": prompt + completion,
                        "attrs_string": {"fi.cost.kind": "provider_reported"},
                    }

                # children: the root holds nothing; the LLM children hold it all.
                rows.append(root("children"))
                rows.append(
                    span("children", "c1", model="gpt-x", **usage(0.25, 100, 20))
                )
                stale = span("children", "c2", **usage(3.0, 900, 99))
                rows.append(stale)
                rows.append({**stale, **usage(0.5, 200, 40), "_version": 2})
                gone = span("children", "c3", **usage(4.0, 500, 500))
                rows.extend([gone, {**gone, "_version": 2, "is_deleted": 1}])

                # root: the root span is the LLM call.
                rows.append(
                    root(
                        "root",
                        observation_type="llm",
                        model="gpt-x",
                        **usage(1.5, 600, 400),
                    )
                )

                # mixed: root usage, an invoke_agent wrapper equal to its two
                # LLM children, and a nonadditive source summary.
                rows.append(
                    root("mixed", observation_type="chain", **usage(0.125, 30, 20))
                )
                rows.append(
                    span(
                        "mixed",
                        "wrapper",
                        observation_type="agent",
                        name="invoke_agent assistant",
                        **{
                            **usage(0.625, 220, 80),
                            "attrs_string": {"gen_ai.operation.name": "invoke_agent"},
                        },
                    )
                )
                rows.append(
                    span(
                        "mixed",
                        "m1",
                        parent="wrapper",
                        model="gpt-x",
                        **usage(0.25, 70, 30),
                    )
                )
                rows.append(
                    span("mixed", "m2", parent="wrapper", **usage(0.375, 150, 50))
                )
                rows.append(
                    span(
                        "mixed",
                        "summary",
                        observation_type="agent",
                        name="agent turn",
                        **{
                            **usage(9.0, 4000, 1000),
                            "attrs_string": {
                                "fi.usage.contribution": "none",
                                "fi.usage.scope": "turn",
                            },
                        },
                    )
                )

                # unknown: one known and one unknown-cost LLM child.
                rows.append(root("unknown"))
                rows.append(span("unknown", "k1", model="gpt-x", **usage(0.25, 5, 5)))
                rows.append(
                    span(
                        "unknown",
                        "u1",
                        **{
                            **usage(0.0, 25, 5),
                            "attrs_string": {"fi.cost.kind": "unknown"},
                        },
                    )
                )

                # The same ids in another tenant must add nothing.
                rows.extend(
                    [
                        {
                            **row,
                            "project_id": UUID(int=9999),
                            "cost": 100.0,
                            "total_tokens": 1_000_000,
                            "attrs_string": {"fi.cost.kind": "unknown"},
                        }
                        for row in list(rows)
                    ]
                )
                columns = list(rows[0])
                client.execute(
                    f"INSERT INTO spans ({', '.join(columns)}) VALUES",
                    [tuple(row[name] for name in columns) for row in rows],
                    settings={"optimize_on_insert": 0},
                )
                yield SimpleNamespace(
                    client=client, project=str(project), session_ids=session_ids
                )
            finally:
                client.execute("SYSTEM START MERGES spans")


class _LiveAnalytics:
    """Run the product's statements, sending the server caps they ask for."""

    supports_per_query_read_settings = True
    supports_server_rows_to_read_cap = True

    def __init__(self, client):
        self._client = client
        self.calls = []

    def execute_ch_query(
        self,
        query,
        params=None,
        *,
        timeout_ms=None,
        settings=None,
        server_execution_cap_ms=None,
        server_rows_to_read_cap=None,
    ):
        del timeout_ms
        sent = dict(settings or {})
        if server_execution_cap_ms is not None:
            sent["max_execution_time"] = server_execution_cap_ms / 1000.0
        if server_rows_to_read_cap is not None:
            sent["max_rows_to_read"] = server_rows_to_read_cap
        bound = {
            key: tuple(value) if isinstance(value, list) else value
            for key, value in (params or {}).items()
        }
        rows, columns = self._client.execute(
            query, bound, with_column_types=True, settings=sent
        )
        names = [name for name, _type in columns]
        self.calls.append(SimpleNamespace(sql=query, settings=sent))
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows], columns=names
        )


def _chart(store, metric_id, filters):
    analytics = _LiveAnalytics(store.client)
    payload = graph.read_exact_session_system_graph(
        analytics=analytics,
        project_id=store.project,
        filters=filters,
        interval="hour",
        metric_id=metric_id,
    )
    points = {}
    for point in payload["data"]:
        stamp = datetime.fromisoformat(str(point["timestamp"]))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        points[stamp.astimezone(UTC)] = point
    return payload, points, analytics


def _list_usage(store):
    """The Sessions list's own hydration of the same sessions."""

    builder = SessionListQueryBuilderV2(project_id=store.project, filters=[_window()])
    sql, params = builder.build_page_hydration_query(list(store.session_ids.values()))
    rows, columns = store.client.execute(
        sql, params, with_column_types=True, settings=application_read_settings()
    )
    names = [column[0] for column in columns]
    return {
        str(row["session_id"]): (row["total_cost"], row["total_tokens"])
        for row in (dict(zip(names, values, strict=True)) for values in rows)
    }


def _session_rows(store, filters):
    sql, params = graph._session_aggregate_source_sql(
        project_id=store.project,
        filters=filters,
        start_date=START,
        end_date=END,
        include_trace_ids=False,
        anchor_by_session_start=True,
        lean_graph_source=True,
        member_usage=True,
    )
    rows, columns = store.client.execute(
        f"SELECT * FROM ({sql})",
        {
            **params,
            "start_date": START,
            "end_date": END,
            "start_date_us": graph._unix_microseconds(START),
            "end_date_us": graph._unix_microseconds(END),
        },
        with_column_types=True,
    )
    names = [column[0] for column in columns]
    return {
        str(row["session_id"]): row
        for row in (dict(zip(names, values, strict=True)) for values in rows)
    }


@pytest.mark.parametrize("view", VIEWS)
def test_every_session_row_equals_the_literals_and_the_list(store, view):
    listed = _list_usage(store)
    rows = _session_rows(store, VIEWS[view])

    assert set(rows) == set(store.session_ids.values())
    for name, session_id in store.session_ids.items():
        _hour, cost, total, prompt, completion = TRUTH[name]
        row = rows[session_id]
        assert row["session_total_cost"] == cost, name
        assert row["session_total_tokens"] == total, name
        assert row["session_prompt_tokens"] == prompt, name
        assert row["session_completion_tokens"] == completion, name
        # The same totals as the Sessions list shows for this session.
        assert listed[session_id] == (cost, total), name
        # Roots still own the trace count.
        assert row["session_traces"] == 1, name


@pytest.mark.parametrize("view", VIEWS)
@pytest.mark.parametrize("metric_id", METRIC_FIELDS)
def test_every_cost_and_token_chart_point_equals_the_session_list(
    store, view, metric_id
):
    listed = _list_usage(store)
    payload, points, analytics = _chart(store, metric_id, VIEWS[view])

    assert payload["query_complete"] is True and payload["query_sampled"] is False
    field = METRIC_FIELDS[metric_id]
    for name, session_id in store.session_ids.items():
        hour = TRUTH[name][0]
        point = points[START + timedelta(hours=hour)]
        assert point["primary_traffic"] == 1, (name, point)
        expected = TRUTH[name][field]
        if expected is None:
            # Unknown cost in the session: the point is unknown, not a
            # partial sum, exactly as the list shows no total for it.
            assert point["value"] is None, (name, point)
            assert listed[session_id][0] is None
        else:
            assert point["value"] == pytest.approx(expected, abs=1e-12), (name, point)
        if field == 1:
            assert listed[session_id][0] == expected
        elif field == 2:
            assert listed[session_id][1] == expected
    # Buckets with no session have a sum, 0, and no average.
    of_nothing = None if metric_id == "cost" else 0.0
    assert points[START]["value"] == of_nothing
    assert points[START + timedelta(hours=5)]["value"] == of_nothing
    # The statement carried the member pass and its caps.
    graph_calls = [
        call for call in analytics.calls if "session_member_usage AS (" in call.sql
    ]
    assert graph_calls
    for call in graph_calls:
        assert call.settings["max_rows_to_read"] == 250_000_000
        # min(remaining wall, member execution cap of 60 s).
        assert 0 < call.settings["max_execution_time"] <= 60.0
        assert call.settings["read_overflow_mode"] == "throw"


def test_the_columns_callers_read_keep_their_names_and_types(store):
    sql, params = graph._session_aggregate_source_sql(
        project_id=store.project,
        filters=[_window()],
        start_date=START,
        end_date=END,
        include_trace_ids=True,
        anchor_by_session_start=True,
        lean_graph_source=True,
        member_usage=True,
    )
    _rows, columns = store.client.execute(
        f"SELECT * FROM ({sql}) LIMIT 0",
        {
            **params,
            "start_date_us": graph._unix_microseconds(START),
            "end_date_us": graph._unix_microseconds(END),
        },
        with_column_types=True,
    )
    types = dict(columns)
    assert types["session_total_cost"] == "Nullable(Float64)"
    for column in (
        "session_total_tokens",
        "session_prompt_tokens",
        "session_completion_tokens",
    ):
        assert types[column] == "Int64", column
    assert set(SOURCE_COLUMNS.values()) <= set(types)
    for column in (
        "session_id",
        "session_start",
        "session_end",
        "session_avg_latency",
        "session_traces",
        "session_has_error",
        "session_duration",
        "session_trace_ids",
    ):
        assert column in types, column


def _member_slot_key(store):
    return graph._session_member_slot_key(
        project_id=store.project, start_date=START, end_date=END
    )


def test_a_row_cap_overflow_fails_the_chart_instead_of_publishing(store):
    # Below the registered minimum on purpose: override_settings bypasses the
    # import-time range check, so the live server must stop at five rows.
    with override_settings(EXACT_GRAPH_SESSION_MEMBER_MAX_ROWS_TO_READ=5):
        with pytest.raises(ServerException) as raised:
            _chart(store, "total_cost", [_window()])
    assert raised.value.code in {
        ErrorCodes.TOO_MANY_ROWS,
        ErrorCodes.TOO_MANY_ROWS_OR_BYTES,
    }
    assert is_read_budget_error(raised.value)
    # The single-flight slot was released on the failure.
    assert cache.get(_member_slot_key(store)) is None


def test_a_held_slot_runs_no_second_member_pass_on_the_server(store):
    key = _member_slot_key(store)
    held = claim_single_flight_slot(key, timeout_seconds=60)
    try:
        analytics = _LiveAnalytics(store.client)
        with pytest.raises(ExactRefreshBusy):
            graph.read_exact_session_system_graph(
                analytics=analytics,
                project_id=store.project,
                filters=[_window()],
                interval="hour",
                metric_id="tokens",
            )
        assert analytics.calls == []
        # A root-only chart of the same window still runs.
        _payload, _points, latency = _chart(store, "latency", [_window()])
        assert latency.calls
    finally:
        assert release_single_flight_slot(key, held) is True
