"""Empty-text attribute filters keep sub-second graph windows exact.

Accepting an empty-string text operand admits requests to exact graph
statements that bind their request window through clickhouse-driver, which
renders a ``datetime`` as ``'YYYY-MM-DD HH:MM:SS'`` and drops its
microseconds. A fractional window then truncates to whole seconds, and a
one-microsecond window reads as a complete zero. The eval graph statement
(trace, Session and Users contexts), the annotation graph membership reads
and the Users candidate-member window render a sub-second bound as exact
epoch microseconds; whole-second windows keep their historical text.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.clickhouse import exact_graph_reads, session_graph
from tracer.services.clickhouse.query_builders.base import (
    _unix_microseconds,
    exact_datetime_bounds_in_sql,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_exact_graph_filter_predicates,
    filters_compare_empty_text,
    latest_span_membership_source_sql,
)
from tracer.services.clickhouse.trace_name_sql import (
    TRACE_NAME_ROOT_TRACES_MARKER,
    tagged_trace_name_root_lookups,
)
from tracer.services.clickhouse.v2.query_builders.eval_metrics import (
    EvalMetricsQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.user_time_series import (
    UserDetailTimeSeriesQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)
from tracer.tests import test_graph_native_cost_coverage as graph_fixtures
from tracer.tests.test_graph_native_cost_coverage import (
    ORG,
    PROJECT,
    USER,
    NativeAnalytics,
    insert_span,
)

native_graph_db = graph_fixtures.native_graph_db

EVAL_CONFIG_ID = "33333333-3333-4333-8333-333333333333"
SESSION = "44444444-4444-4444-8444-444444444444"
OTHER_SESSION = "55555555-5555-4555-8555-555555555555"
OTHER_USER = "66666666-6666-4666-8666-666666666666"

T = datetime(2026, 10, 20, 12, tzinfo=UTC)
E = T + timedelta(milliseconds=500)
US = timedelta(microseconds=1)
MS = timedelta(milliseconds=1)

WHOLE_START = datetime(2026, 10, 20, 12)
WHOLE_END = datetime(2026, 10, 20, 13)
FRACTIONAL_START = datetime(2026, 10, 20, 12, 56, 54, 500000)
FRACTIONAL_END = FRACTIONAL_START + US

EXACT_START = "fromUnixTimestamp64Micro(%(start_date_exact_us)s, 'UTC')"
EXACT_END = "fromUnixTimestamp64Micro(%(end_date_exact_us)s, 'UTC')"
EXACT_SNAPSHOT_START = (
    "fromUnixTimestamp64Micro(%(snapshot_start_date_exact_us)s, 'UTC')"
)
EXACT_SNAPSHOT_END = "fromUnixTimestamp64Micro(%(snapshot_end_date_exact_us)s, 'UTC')"


def _window_filter(start: datetime, end: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start, end],
        },
    }


def _empty_text_filter(
    filter_type: str = "text", *, family: str = "SPAN_ATTRIBUTE"
) -> dict:
    return {
        "column_id": "stage",
        "filter_config": {
            "col_type": family,
            "filter_type": filter_type,
            "filter_op": "equals",
            "filter_value": "",
        },
    }


def _stage_filter(value: str = "prod") -> dict:
    return {
        "column_id": "stage",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": value,
        },
    }


def _exact_params(params: dict) -> list[str]:
    return sorted(name for name in params if name.endswith("_exact_us"))


# ---------------------------------------------------------------------------
# The rendering helper
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bounds_in_sql_keep_whole_second_text_and_params():
    params = {"start_date": WHOLE_START, "end_date": WHOLE_END}
    query = "x >= %(start_date)s AND x < %(end_date)s AND y >= %(start_date)s"

    rendered = exact_datetime_bounds_in_sql(query, params, ("start_date", "end_date"))

    assert rendered == query
    assert params == {"start_date": WHOLE_START, "end_date": WHOLE_END}


@pytest.mark.unit
def test_bounds_in_sql_render_every_fractional_occurrence_exactly():
    params = {
        "start_date": FRACTIONAL_START,
        "end_date": FRACTIONAL_END,
        "snapshot_start_date": FRACTIONAL_START,
    }
    query = "x >= %(start_date)s AND x < %(end_date)s AND y >= %(start_date)s"

    rendered = exact_datetime_bounds_in_sql(
        query, params, ("start_date", "end_date", "snapshot_start_date")
    )

    assert "%(start_date)s" not in rendered
    assert "%(end_date)s" not in rendered
    assert rendered.count(EXACT_START) == 2
    assert rendered.count(EXACT_END) == 1
    assert params["start_date_exact_us"] == _unix_microseconds(FRACTIONAL_START)
    assert params["end_date_exact_us"] == _unix_microseconds(FRACTIONAL_END)
    # A bound the statement never references binds nothing new.
    assert "snapshot_start_date_exact_us" not in params


# ---------------------------------------------------------------------------
# Eval graph statement
# ---------------------------------------------------------------------------


def _eval_builder(start, end, **kwargs) -> EvalMetricsQueryBuilderV2:
    kwargs.setdefault(
        "trace_membership_identity_scope",
        f"AND trace_id IN ({exact_graph_reads._eval_partition_trace_ids_sql()})",
    )
    return EvalMetricsQueryBuilderV2(
        custom_eval_config_id=EVAL_CONFIG_ID,
        project_id=PROJECT,
        start_date=start,
        end_date=end,
        interval="hour",
        eval_output_type="SCORE",
        eval_name="quality",
        **kwargs,
    )


def _session_candidate_membership() -> tuple[str, dict]:
    # The Session/Users readers embed this candidate subquery verbatim; its
    # window binds the eval builder's own ``start_date``/``end_date``.
    return (
        "SELECT trace_id FROM candidates WHERE trace_id IN ("
        f"{exact_graph_reads._eval_partition_trace_ids_sql()})",
        {},
    )


@pytest.mark.unit
@pytest.mark.parametrize("context", ["trace", "session"])
def test_whole_second_eval_graph_keeps_dev_statement(context):
    if context == "trace":
        kwargs = {"filters": [_empty_text_filter()], "observe_type": "trace"}
    else:
        sql, params = _session_candidate_membership()
        kwargs = {
            "filters": [],
            "session_trace_membership_sql": sql,
            "session_trace_membership_params": params,
        }

    query, params = _eval_builder(WHOLE_START, WHOLE_END, **kwargs).build()

    assert "created_at >= %(start_date)s" in query
    assert "created_at < %(end_date)s" in query
    if context == "trace":
        assert "start_time >= %(snapshot_start_date)s" in query
        assert "start_time < %(snapshot_end_date)s" in query
    else:
        assert "candidate_eval.created_at >= %(start_date)s" in query
    assert "_exact_us" not in query
    assert _exact_params(params) == []


@pytest.mark.unit
def test_whole_second_scalar_eval_keeps_historical_membership_shape():
    query, params = _eval_builder(
        WHOLE_START,
        WHOLE_END,
        filters=[_stage_filter()],
        observe_type="trace",
    ).build()

    # The winner replay is fractional-window compatibility work. A regular
    # scalar graph request must retain origin/dev's direct membership subquery,
    # not silently pay the new FINAL replay for every leaf.
    assert "SELECT trace_id FROM spans WHERE" in query
    assert "winner.1 AS trace_id" not in query
    assert params["start_date"] == WHOLE_START
    assert params["end_date"] == WHOLE_END
    assert params["snapshot_start_date"] == WHOLE_START
    assert params["snapshot_end_date"] == WHOLE_END
    assert "prod" in params.values()


@pytest.mark.unit
def test_whole_second_annotation_scalar_keeps_historical_membership_shape():
    predicate, predicate_params = exact_graph_reads._compile_membership_filter(
        project_id=PROJECT,
        filters=[_stage_filter()],
        observe_type="trace",
        exact_trace_membership=False,
    )
    analytics = _CapturingAnalytics()
    exact_graph_reads._matching_trace_ids(
        analytics=analytics,
        project_id=PROJECT,
        trace_ids=("trace",),
        start_date=WHOLE_START,
        end_date=WHOLE_END,
        predicate=predicate,
        predicate_params=predicate_params,
        timeout_ms=1000,
        settings={},
    )
    ((query, params),) = analytics.calls

    assert "SELECT trace_id FROM spans WHERE" in query
    assert query.count("FROM spans FINAL") == 1
    assert params["snapshot_start_date"] == WHOLE_START
    assert params["snapshot_end_date"] == WHOLE_END
    assert "prod" in params.values()


@pytest.mark.unit
def test_fractional_annotation_scalar_replay_is_scoped_to_score_batch():
    predicate, predicate_params = exact_graph_reads._compile_membership_filter(
        project_id=PROJECT,
        filters=[_stage_filter()],
        observe_type="trace",
        exact_trace_membership=True,
        trace_membership_identity_scope="AND trace_id IN %(candidate_trace_ids)s",
    )

    assert "winner.1 AS trace_id" in predicate
    assert "AND trace_id IN %(candidate_trace_ids)s" in predicate
    assert "prod" in predicate_params.values()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"filter_type": "text", "filter_op": "equals", "filter_value": ""}, True),
        (
            {"filter_type": "string", "filter_op": "not_equals", "filter_value": ""},
            True,
        ),
        ({"filter_type": "text", "filter_op": "in", "filter_value": ["a", ""]}, True),
        ({"filterType": "text", "filterOp": "not_in", "filterValue": [""]}, True),
        ({"filter_type": "text", "filter_op": "equals", "filter_value": "prod"}, False),
        # The compiler rejects "" for these, so they keep the historical SQL.
        ({"filter_type": "text", "filter_op": "contains", "filter_value": ""}, False),
        ({"filter_type": "number", "filter_op": "equals", "filter_value": ""}, False),
        ({"filter_type": "boolean", "filter_op": "in", "filter_value": [""]}, False),
        # The compiler's type aliases and casing.
        ({"filter_type": "Text", "filter_op": "equals", "filter_value": ""}, True),
        ({"filter_type": "str", "filter_op": "equals", "filter_value": ""}, True),
    ],
)
def test_empty_text_detection_follows_the_compiler_rule(config, expected):
    filters = [{"column_id": "stage", "filter_config": config}]
    assert filters_compare_empty_text(filters) is expected


@pytest.mark.unit
def test_trace_compiler_defaults_to_the_historical_subquery():
    predicate, _ = compile_exact_graph_filter_predicates(
        [_stage_filter()], project_id=PROJECT, observe_type="trace"
    )
    assert "winner.1 AS trace_id" not in predicate


@pytest.mark.unit
@pytest.mark.parametrize(
    ("window", "filters", "expected"),
    [
        ((WHOLE_START, WHOLE_END), [_stage_filter()], False),
        ((FRACTIONAL_START, FRACTIONAL_END), [_stage_filter()], True),
        ((WHOLE_START, WHOLE_END), [_empty_text_filter()], True),
    ],
    ids=["whole-second", "subsecond", "empty-text"],
)
def test_annotation_graph_routes_trace_membership_by_request(
    monkeypatch, window, filters, expected
):
    from tracer.tests.test_exact_aggregation_contract import _ScoreListManager

    compiled = []
    original = exact_graph_reads._compile_membership_filter

    def capture(**kwargs):
        if kwargs["observe_type"] == "trace":
            compiled.append(kwargs["exact_trace_membership"])
        return original(**kwargs)

    monkeypatch.setattr(exact_graph_reads, "_compile_membership_filter", capture)
    monkeypatch.setattr(
        exact_graph_reads,
        "Score",
        SimpleNamespace(no_workspace_objects=_ScoreListManager([])),
    )
    monkeypatch.setattr(
        exact_graph_reads,
        "get_annotation_labels_for_project",
        lambda *_: SimpleNamespace(get=lambda **_: SimpleNamespace(name="quality")),
    )
    exact_graph_reads.read_exact_annotation_graph(
        analytics=_CapturingAnalytics(),
        project_id=PROJECT,
        filters=[_window_filter(*window), *filters],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": "float"},
        observe_type="trace",
    )
    # The Score-batch trace predicate and the span-attached Score predicate
    # take the same route.
    assert compiled == [expected, expected]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("window", "filters", "expected"),
    [
        ((WHOLE_START, WHOLE_END), [_stage_filter()], False),
        ((FRACTIONAL_START, FRACTIONAL_END), [_stage_filter()], True),
        ((WHOLE_START, WHOLE_END), [_empty_text_filter()], True),
    ],
    ids=["whole-second", "subsecond", "empty-text"],
)
def test_session_trace_leaves_route_by_request(monkeypatch, window, filters, expected):
    routes = []
    original = exact_graph_reads._session_membership_plan

    def capture(**kwargs):
        routes.append(kwargs.get("exact_trace_membership", False))
        return original(**kwargs)

    monkeypatch.setattr(exact_graph_reads, "_session_membership_plan", capture)
    exact_graph_reads._session_aggregate_source_sql(
        project_id=PROJECT,
        filters=filters,
        start_date=window[0],
        end_date=window[1],
        include_trace_ids=False,
        candidate_trace_ids_param="candidate_trace_ids",
    )
    assert routes == [expected]


@pytest.mark.unit
@pytest.mark.parametrize("observe_type", ["trace", "span"])
def test_fractional_eval_graph_window_and_membership_are_exact(observe_type):
    query, params = _eval_builder(
        FRACTIONAL_START,
        FRACTIONAL_END,
        filters=[_empty_text_filter()],
        observe_type=observe_type,
    ).build()

    assert f"created_at >= {EXACT_START}" in query
    assert f"created_at < {EXACT_END}" in query
    assert f"start_time >= {EXACT_SNAPSHOT_START}" in query
    assert f"start_time < {EXACT_SNAPSHOT_END}" in query
    if observe_type == "trace":
        # The winner replay is scoped to the finite eval-owner population.
        assert "candidate_eval.trace_id" in query
    for name in ("start_date", "end_date", "snapshot_start_date", "snapshot_end_date"):
        assert f"%({name})s" not in query
    assert params["start_date_exact_us"] == _unix_microseconds(FRACTIONAL_START)
    assert params["end_date_exact_us"] == _unix_microseconds(FRACTIONAL_END)
    assert params["snapshot_start_date_exact_us"] == _unix_microseconds(
        FRACTIONAL_START
    )
    assert params["snapshot_end_date_exact_us"] == _unix_microseconds(FRACTIONAL_END)


@pytest.mark.unit
def test_fractional_eval_graph_candidate_subquery_is_exact():
    sql, membership_params = _session_candidate_membership()

    query, params = _eval_builder(
        FRACTIONAL_START,
        FRACTIONAL_END,
        filters=[],
        session_trace_membership_sql=sql,
        session_trace_membership_params=membership_params,
    ).build()

    assert f"candidate_eval.created_at >= {EXACT_START}" in query
    assert f"candidate_eval.created_at < {EXACT_END}" in query
    assert "%(start_date)s" not in query
    assert "%(end_date)s" not in query
    assert _exact_params(params) == ["end_date_exact_us", "start_date_exact_us"]


# ---------------------------------------------------------------------------
# Users candidate-member window
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize("filter_type", ["text", "json"])
def test_user_trace_membership_window_is_exact_only_when_fractional(filter_type):
    def membership(start, end):
        return exact_graph_reads._user_trace_membership_sql(
            project_id=PROJECT,
            filters=[_window_filter(start, end), _empty_text_filter(filter_type)],
            start_date=start,
            end_date=end,
            candidate_trace_ids_param="candidate_trace_ids",
        )

    query, params, _ = membership(WHOLE_START, WHOLE_END)
    assert "candidate_member.start_time >= %(snapshot_start_date)s" in query
    assert "candidate_member.start_time < %(snapshot_end_date)s" in query
    assert "snapshot_start_date_exact_us" not in params

    query, params, _ = membership(FRACTIONAL_START, FRACTIONAL_END)
    assert f"candidate_member.start_time >= {EXACT_SNAPSHOT_START}" in query
    assert f"candidate_member.start_time < {EXACT_SNAPSHOT_END}" in query
    assert params["snapshot_start_date_exact_us"] == _unix_microseconds(
        FRACTIONAL_START
    )
    assert params["snapshot_end_date_exact_us"] == _unix_microseconds(FRACTIONAL_END)


# ---------------------------------------------------------------------------
# Annotation graph membership reads
# ---------------------------------------------------------------------------


def _annotation_predicate(reader) -> tuple[str, dict]:
    # An empty-text operand always takes the winner replay in production
    # (``_needs_exact_trace_membership``), whatever the window.
    return exact_graph_reads._compile_membership_filter(
        project_id=PROJECT,
        filters=[_empty_text_filter()],
        observe_type=reader,
        exact_trace_membership=True,
    )


class _CapturingAnalytics:
    def __init__(self):
        self.calls = []

    def execute_ch_query(self, query, params, **_kwargs):
        self.calls.append((query, dict(params)))
        return SimpleNamespace(data=[], columns=[])


@pytest.mark.unit
@pytest.mark.parametrize("reader", ["trace", "span"])
def test_annotation_membership_window_is_exact_only_when_fractional(reader):
    predicate, predicate_params = _annotation_predicate(reader)

    def read(start, end):
        analytics = _CapturingAnalytics()
        common = {
            "analytics": analytics,
            "project_id": PROJECT,
            "start_date": start,
            "end_date": end,
            "predicate": predicate,
            "predicate_params": predicate_params,
            "timeout_ms": 1000,
            "settings": {},
        }
        if reader == "trace":
            exact_graph_reads._matching_trace_ids(trace_ids=("t",), **common)
        else:
            exact_graph_reads._matching_span_ids(span_ids=("s",), **common)
        ((query, params),) = analytics.calls
        return query, params

    query, params = read(WHOLE_START, WHOLE_END)
    assert "winner.3 >= %(snapshot_start_date)s" in query
    assert "winner.3 < %(snapshot_end_date)s" in query
    assert _exact_params(params) == []

    query, params = read(FRACTIONAL_START, FRACTIONAL_END)
    assert f"winner.3 >= {EXACT_SNAPSHOT_START}" in query
    assert f"winner.3 < {EXACT_SNAPSHOT_END}" in query
    assert f"toStartOfHour(toDateTime64({EXACT_SNAPSHOT_START}, 6, 'UTC'))" in query
    assert "%(snapshot_start_date)s" not in query
    assert "%(snapshot_end_date)s" not in query
    assert params["snapshot_start_date_exact_us"] == _unix_microseconds(
        FRACTIONAL_START
    )
    assert params["snapshot_end_date_exact_us"] == _unix_microseconds(FRACTIONAL_END)


@pytest.mark.unit
@pytest.mark.parametrize("reader", ["trace", "span"])
def test_whole_second_annotation_membership_keeps_origin_sql_and_params(reader):
    """The exact-bound pass is a no-op for each historical membership read."""

    identity_field = "trace_id" if reader == "trace" else "id"
    candidate_param = (
        "candidate_trace_ids" if reader == "trace" else "candidate_span_ids"
    )
    candidate_values = ("trace",) if reader == "trace" else ("span",)
    source = latest_span_membership_source_sql(
        predicate="1",
        identity_scope=f"AND {identity_field} IN %({candidate_param})s",
    )
    expected_source = f"""
        SELECT winner.1 AS trace_id, winner.2 AS id, winner.5 AS matched
        FROM (
            SELECT tuple(trace_id, id, start_time, is_deleted,
                         toUInt8(1)) AS membership_state
            FROM spans FINAL
            PREWHERE project_id = toUUID(%(project_id)s)
              AND toStartOfHour(start_time) >=
                  toStartOfHour(toDateTime64(%(snapshot_start_date)s, 6, 'UTC'))
              AND toStartOfHour(start_time) <
                  toDateTime64(%(snapshot_end_date)s, 6, 'UTC')
              AND {identity_field} IN %({candidate_param})s
        )
        ARRAY JOIN [membership_state] AS winner
        WHERE winner.3 >= %(snapshot_start_date)s
          AND winner.3 < %(snapshot_end_date)s AND winner.4 = 0
    """
    assert source == expected_source

    analytics = _CapturingAnalytics()
    common = {
        "analytics": analytics,
        "project_id": PROJECT,
        "start_date": WHOLE_START,
        "end_date": WHOLE_END,
        "predicate": "1",
        "predicate_params": {},
        "timeout_ms": 1000,
        "settings": {},
    }
    if reader == "trace":
        exact_graph_reads._matching_trace_ids(
            trace_ids=candidate_values,
            **common,
        )
        expected_query = f"""
        SELECT DISTINCT trace_id
        FROM ({expected_source})
        WHERE matched
        """
    else:
        exact_graph_reads._matching_span_ids(
            span_ids=candidate_values,
            **common,
        )
        expected_query = f"""
        SELECT
            id,
            uniqExact(trace_id) AS identity_count,
            max(membership.matched) AS matched
        FROM ({expected_source}) AS membership
        GROUP BY id
        """
    ((query, params),) = analytics.calls
    assert query == expected_query
    assert params == {
        "project_id": PROJECT,
        "start_date": WHOLE_START,
        "end_date": WHOLE_END,
        "snapshot_start_date": WHOLE_START,
        "snapshot_end_date": WHOLE_END,
        candidate_param: candidate_values,
    }


# ---------------------------------------------------------------------------
# Executed on the CH25 sidecar
# ---------------------------------------------------------------------------


def _trace(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"empty-text-subsecond/{name}"))


# (span id, span start, eval created_at, stage, session, user). Every span is
# the root of its own trace. Eval ``created_at`` is DateTime64(3), so the row
# just after the window is one millisecond late.
ROWS = [
    ("a", E - MS, E - MS, "", SESSION, USER),
    ("b", E, E, "", SESSION, USER),
    ("c", E + US, E + MS, "", SESSION, USER),
    ("x", E, E, "prod", OTHER_SESSION, OTHER_USER),
]

# window -> (bounds, matching traces). Only the empty-text rows match; the
# whole-second window is the control that dev already counted.
WINDOWS = {
    "one-microsecond": ((E, E + US), {"b"}),
    "fractional-both-edges": ((E, E + 2 * MS), {"b", "c"}),
    "whole-second": ((T, T + timedelta(seconds=1)), {"a", "b", "c"}),
}

_EVAL_LOGGER_DDL = """
CREATE TABLE tracer_eval_logger_v2
(
    id UUID,
    trace_id Nullable(UUID),
    observation_span_id Nullable(String),
    trace_session_id Nullable(UUID),
    target_type LowCardinality(String) DEFAULT 'span',
    custom_eval_config_id UUID,
    output_bool Nullable(UInt8),
    output_float Nullable(Float64),
    output_str Nullable(String),
    output_str_list String DEFAULT '[]',
    error UInt8 DEFAULT 0,
    created_at DateTime64(3, 'UTC'),
    updated_at DateTime64(3, 'UTC'),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
)
ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (custom_eval_config_id, created_at, id)
"""


def _seed(client) -> None:
    client.execute(
        "INSERT INTO end_users (project_id, end_user_id, organization_id, version, is_deleted) VALUES",
        [(PROJECT, OTHER_USER, ORG, 1, 0)],
    )
    for span_id, start, _, stage, session, user in ROWS:
        row = {
            "project_id": PROJECT,
            "end_user_id": user,
            "trace_session_id": session,
            "trace_id": _trace(span_id),
            "id": span_id,
            "parent_span_id": "",
            "name": "chat",
            "observation_type": "llm",
            "service_name": "",
            "start_time": start,
            "attrs_string": {"stage": stage},
            "_version": 2,
            "is_deleted": 0,
        }
        client.execute(
            f"INSERT INTO spans ({', '.join(row)}) VALUES", [tuple(row.values())]
        )


@pytest.fixture
def unmerged_stage_rows(native_graph_db):
    client = native_graph_db
    client.execute("SYSTEM STOP MERGES spans")
    try:
        # Insert the obsolete empty version separately so both parts exist
        # when the production membership subquery runs.
        insert_span(
            client,
            trace=_trace("x"),
            span_id="x",
            start=E,
            attrs={"stage": ""},
            user=OTHER_USER,
            version=1,
        )
        _seed(client)
        assert client.execute("SELECT count() FROM spans WHERE id = 'x'") == [(2,)]
        yield client
    finally:
        client.execute("SYSTEM START MERGES spans")


@pytest.mark.integration
@pytest.mark.parametrize("reader", ["trace", "span"])
@pytest.mark.parametrize("window", sorted(WINDOWS))
def test_annotation_membership_counts_empty_text_in_the_exact_window(
    unmerged_stage_rows, reader, window
):
    client = unmerged_stage_rows
    (start, end), expected = WINDOWS[window]
    predicate, predicate_params = _annotation_predicate(reader)
    common = {
        "analytics": NativeAnalytics(client),
        "project_id": PROJECT,
        "start_date": start,
        "end_date": end,
        "predicate": predicate,
        "predicate_params": predicate_params,
        "timeout_ms": 10_000,
        "settings": {},
    }

    if reader == "trace":
        actual = exact_graph_reads._matching_trace_ids(
            trace_ids=tuple(_trace(span_id) for span_id, *_ in ROWS), **common
        )
        assert actual == {_trace(span_id) for span_id in expected}
    else:
        actual = exact_graph_reads._matching_span_ids(
            span_ids=tuple(span_id for span_id, *_ in ROWS), **common
        )
        assert actual == expected


@pytest.mark.integration
def test_trace_annotation_counts_only_the_empty_winner(
    unmerged_stage_rows, monkeypatch
):
    from tracer.tests.test_exact_aggregation_contract import _ScoreListManager

    # Stub PostgreSQL metadata and the two trace-attached Scores, not the CH
    # membership predicate or query. Different ratings identify the winner.
    scores = [
        {
            "trace_id": _trace(span),
            "observation_span_id": None,
            "created_at": E.replace(tzinfo=None),
            "value": {"rating": rating},
        }
        for span, rating in [("b", 4), ("x", 1)]
    ]
    monkeypatch.setattr(
        exact_graph_reads,
        "Score",
        SimpleNamespace(no_workspace_objects=_ScoreListManager(scores)),
    )
    monkeypatch.setattr(
        exact_graph_reads,
        "get_annotation_labels_for_project",
        lambda *_: SimpleNamespace(get=lambda **_: SimpleNamespace(name="quality")),
    )
    graph = exact_graph_reads.read_exact_annotation_graph(
        analytics=NativeAnalytics(unmerged_stage_rows),
        project_id=PROJECT,
        filters=[_window_filter(E, E + US), _empty_text_filter()],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": "float"},
        observe_type="trace",
    )
    assert graph["query_status"] == "complete"
    assert [(p["primary_traffic"], p["value"]) for p in graph["data"]] == [(1, 4)]


def _stage_op_filter(op: str, value: str | None, column: str = "stage") -> dict:
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _span_attached_scores(owning_trace: bool) -> list[dict]:
    # One Score attached to a span of each trace. A span-only Score carries no
    # trace id, so only the span-membership statement can decide it.
    return [
        {
            "trace_id": _trace(span) if owning_trace else None,
            "observation_span_id": span,
            "created_at": E.replace(tzinfo=None),
            "value": {"rating": rating},
        }
        for span, rating in [("b", 4), ("x", 1)]
    ]


def _stub_annotation_metadata(monkeypatch, scores: list[dict]) -> None:
    from tracer.tests.test_exact_aggregation_contract import _ScoreListManager

    monkeypatch.setattr(
        exact_graph_reads,
        "Score",
        SimpleNamespace(no_workspace_objects=_ScoreListManager(scores)),
    )
    monkeypatch.setattr(
        exact_graph_reads,
        "get_annotation_labels_for_project",
        lambda *_: SimpleNamespace(get=lambda **_: SimpleNamespace(name="quality")),
    )


@pytest.mark.integration
@pytest.mark.parametrize("owning_trace", [True, False], ids=["with-trace", "span-only"])
@pytest.mark.parametrize(
    ("stage_filter", "window", "expected"),
    [
        # The new empty-text operand in a one-microsecond window.
        (_stage_op_filter("equals", ""), (E, E + US), [(1, 4)]),
        # An ordinary non-empty filter dev already served, made sub-second.
        (_stage_op_filter("equals", "prod"), (E, E + US), [(1, 1)]),
        (_stage_op_filter("not_equals", ""), (E, E + US), [(1, 1)]),
        # is_null compiles to a negated ``trace_id NOT IN (...)`` leaf: it must
        # be decided on each span's own trace, never pass vacuously because
        # that trace fell outside the replay scope.
        (_stage_op_filter("is_null", None), (E, E + US), []),
        (_stage_op_filter("is_null", None, "region"), (E, E + US), [(2, 2.5)]),
        # Whole-second control on the historical builder.
        (_stage_op_filter("equals", "prod"), (T, T + timedelta(seconds=1)), [(1, 1)]),
    ],
    ids=[
        "empty-text-subsecond",
        "non-empty-subsecond",
        "not-equals-empty",
        "is-null-present-key",
        "is-null-absent-key",
        "whole-second",
    ],
)
def test_trace_annotation_counts_span_attached_scores(
    unmerged_stage_rows, monkeypatch, owning_trace, stage_filter, window, expected
):
    # In a trace graph a span-attached Score counts when its span's owning
    # trace matches: b's winner is "", x's winner is "prod" (its obsolete ""
    # version is still unmerged). No span has a "region" attribute.
    _stub_annotation_metadata(monkeypatch, _span_attached_scores(owning_trace))
    graph = exact_graph_reads.read_exact_annotation_graph(
        analytics=NativeAnalytics(unmerged_stage_rows),
        project_id=PROJECT,
        filters=[_window_filter(*window), stage_filter],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": "float"},
        observe_type="trace",
    )
    assert graph["query_status"] == "complete"
    counted = [
        (p["primary_traffic"], p["value"])
        for p in graph["data"]
        if p["primary_traffic"]
    ]
    assert counted == expected


@pytest.mark.unit
@pytest.mark.parametrize("owning_trace", [True, False], ids=["with-trace", "span-only"])
@pytest.mark.parametrize(
    "stage_filter",
    [_stage_op_filter("equals", ""), _stage_op_filter("is_null", None)],
    ids=["empty-text", "is-null"],
)
def test_annotation_graph_binds_every_placeholder(
    monkeypatch, owning_trace, stage_filter
):
    import re

    _stub_annotation_metadata(monkeypatch, _span_attached_scores(owning_trace))
    analytics = _CapturingAnalytics()
    exact_graph_reads.read_exact_annotation_graph(
        analytics=analytics,
        project_id=PROJECT,
        filters=[_window_filter(E, E + US), stage_filter],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": "float"},
        observe_type="trace",
    )
    assert analytics.calls
    for query, params in analytics.calls:
        assert set(re.findall(r"%\((\w+)\)s", query)) <= set(params)


def _user_annotation_on_browse(analytics, monkeypatch, *, trace_id=None):
    _stub_annotation_metadata(
        monkeypatch,
        [
            {
                "trace_id": trace_id,
                "observation_span_id": "browse-root",
                "created_at": T.replace(tzinfo=None),
                "value": {"rating": 4},
            }
        ],
    )
    trace_name_filter = {
        "column_id": "trace_name",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "checkout",
        },
    }
    return exact_graph_reads.read_exact_annotation_graph(
        analytics=analytics,
        project_id=PROJECT,
        filters=[_window_filter(T, T + timedelta(seconds=1)), trace_name_filter],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": "float"},
        observe_type="trace",
        aggregation_context="user",
    )


@pytest.mark.unit
def test_user_annotation_span_and_trace_queries_share_the_full_window_selector(
    monkeypatch,
):
    analytics = _CapturingAnalytics()
    _user_annotation_on_browse(analytics, monkeypatch, trace_id=_trace("browse"))
    (trace_sql, trace_params), (span_sql, span_params) = analytics.calls
    assert trace_params["candidate_trace_ids"] == (_trace("browse"),)
    assert span_params["candidate_span_ids"] == ("browse-root",)

    ((_, _, _, lookup),) = tagged_trace_name_root_lookups(span_sql)
    assert "AND (1 = 1)" in lookup
    assert TRACE_NAME_ROOT_TRACES_MARKER not in span_sql

    # Account for the two ways to seed candidate traces. Only the outer span
    # identity check should still reference the batch, never the root lookup.
    span_sql = span_sql.replace(
        f"({exact_graph_reads._span_batch_trace_ids_sql()})", "%(candidate_trace_ids)s"
    )
    assert span_sql.count("id IN %(candidate_span_ids)s") == 1

    def user_selector(sql):
        tail = sql.split("toUInt8(trace_id IN (", 1)[1]
        return tail.rsplit("))) AS membership_state", 1)[0]

    assert user_selector(span_sql) == user_selector(trace_sql).replace(
        TRACE_NAME_ROOT_TRACES_MARKER, "(1 = 1)"
    )


@pytest.mark.integration
def test_user_span_only_annotation_counts_when_sibling_trace_matches(
    native_graph_db, monkeypatch
):
    for name in ("browse", "checkout"):
        insert_span(
            native_graph_db,
            trace=_trace(name),
            span_id=f"{name}-root",
            name=name,
            start=T,
        )
    graph = _user_annotation_on_browse(NativeAnalytics(native_graph_db), monkeypatch)
    assert graph["query_status"] == "complete"
    assert [(p["primary_traffic"], p["value"]) for p in graph["data"]] == [(1, 4)]


def _setup_eval_logger(client, settings, monkeypatch, output_type):
    client.execute(_EVAL_LOGGER_DDL)
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    config = SimpleNamespace(
        name="quality",
        eval_template=SimpleNamespace(
            config={"output": output_type}, choices=["accepted"]
        ),
    )
    monkeypatch.setattr(
        exact_graph_reads.CustomEvalConfig.objects,
        "select_related",
        lambda *_args: SimpleNamespace(get=lambda **_kwargs: config),
    )


@pytest.mark.integration
@pytest.mark.parametrize("aggregation_context", ["trace", "session", "user"])
@pytest.mark.parametrize("window", sorted(WINDOWS))
def test_eval_graph_counts_empty_text_in_the_exact_window(
    unmerged_stage_rows, monkeypatch, settings, aggregation_context, window
):
    client = unmerged_stage_rows
    _setup_eval_logger(client, settings, monkeypatch, "SCORE")
    client.execute(
        "INSERT INTO tracer_eval_logger_v2 (id, trace_id, observation_span_id, "
        "trace_session_id, custom_eval_config_id, output_float, created_at, "
        "updated_at) VALUES",
        [
            (
                str(uuid.uuid4()),
                _trace(span_id),
                span_id,
                session,
                EVAL_CONFIG_ID,
                0.0 if span_id == "x" else 1.0,
                created_at,
                created_at,
            )
            for span_id, _, created_at, _, session, _ in ROWS
        ],
    )
    (start, end), expected = WINDOWS[window]

    graph = exact_graph_reads.read_exact_eval_graph(
        analytics=NativeAnalytics(client),
        project_id=PROJECT,
        filters=[_window_filter(start, end), _empty_text_filter()],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": "SCORE"},
        observe_type="trace",
        aggregation_context=aggregation_context,
    )

    assert graph["query_status"] == "complete"
    assert [(p["primary_traffic"], p["value"]) for p in graph["data"]] == [
        (len(expected), 100)
    ]


@pytest.mark.integration
@pytest.mark.parametrize("output_type", ["SCORE", "PASS_FAIL", "CHOICES"])
@pytest.mark.parametrize("observe_type", ["span", "trace"])
def test_eval_graph_distinguishes_scored_siblings_in_one_microsecond(
    native_graph_db, settings, monkeypatch, output_type, observe_type
):
    client = native_graph_db
    _setup_eval_logger(client, settings, monkeypatch, output_type)
    trace = _trace("siblings")
    insert_span(client, trace=trace, span_id="root", start=E)
    for name, stage in [("hit", ""), ("miss", "prod")]:
        insert_span(
            client,
            trace=trace,
            span_id=name,
            start=E,
            parent="root",
            attrs={"stage": stage},
        )
        client.execute(
            "INSERT INTO tracer_eval_logger_v2 (id, trace_id, observation_span_id, "
            "custom_eval_config_id, output_float, output_bool, output_str_list, created_at, updated_at) VALUES",
            [
                (
                    str(uuid.uuid4()),
                    trace,
                    name,
                    EVAL_CONFIG_ID,
                    0.25,
                    int(name == "hit"),
                    '["accepted"]' if name == "hit" else "[]",
                    E,
                    E,
                )
            ],
        )
    graph = exact_graph_reads.read_exact_eval_graph(
        analytics=NativeAnalytics(client),
        project_id=PROJECT,
        filters=[_window_filter(E, E + US), _empty_text_filter()],
        interval="hour",
        req_data_config={"id": EVAL_CONFIG_ID, "output_type": output_type},
        observe_type=observe_type,
    )
    assert graph["query_status"] == "complete"
    count = 1 if observe_type == "span" else 2
    value = 25 if output_type == "SCORE" else 100 / count
    assert [(p["primary_traffic"], p["value"]) for p in graph["data"]] == [
        (count, value)
    ]


@pytest.mark.integration
@pytest.mark.parametrize("route", ["exact-trace", "user-detail"])
def test_graph_counts_stored_empty_text_in_one_microsecond(native_graph_db, route):
    _seed(native_graph_db)
    analytics = NativeAnalytics(native_graph_db)
    filters = [_window_filter(E, E + US), _empty_text_filter()]
    if route == "exact-trace":
        # The original false complete-zero regression: enumerate matching
        # trace IDs, aggregate their contributions, then format the graph.
        graph = exact_graph_reads.read_exact_system_graph(
            analytics=analytics,
            project_id=PROJECT,
            filters=filters,
            interval="hour",
            metric_id="latency",
            observe_type="trace",
        )
        assert graph["query_complete"] is True
        assert sum(point["primary_traffic"] for point in graph["data"]) == 1
    else:
        # Same user and exact same start as the empty match. A lost attribute
        # predicate counts both; a truncated replay end excludes this hour.
        insert_span(
            native_graph_db, span_id="nonempty", start=E, attrs={"stage": "prod"}
        )
        query, params = UserDetailTimeSeriesQueryBuilderV2(
            project_id=PROJECT,
            organization_id=ORG,
            end_user_id=USER,
            filters=filters,
            interval="hour",
        ).build()
        rows = analytics.execute_ch_query(query, params).data
        assert [row["trace_count"] for row in rows] == [1]


@pytest.mark.unit
def test_raw_time_named_attribute_is_not_a_session_window():
    filters = [
        _window_filter(E, E + US),
        {**_empty_text_filter(), "column_id": "start_time"},
    ]
    assert not session_graph._has_only_positive_window_filters(filters)
    with pytest.raises(ValueError, match="positive datetime filters"):
        session_graph.SessionRollupTimeSeriesQueryBuilder(
            project_id=PROJECT,
            filters=filters,
            metric_id="session_count",
        ).build()


@pytest.mark.integration
@pytest.mark.parametrize("reader", ["span", "trace", "voice"])
def test_filtered_list_page_count_and_id_windows(native_graph_db, reader):
    # A raw text attribute can have the same spelling as a native time bound.
    # Its presence must also keep the trace count off the time-only rollup.
    key = "start_time"
    filters = [_window_filter(E, E + US), {**_empty_text_filter(), "column_id": key}]
    cls = {
        "span": SpanListQueryBuilderV2,
        "trace": TraceListQueryBuilderV2,
        "voice": VoiceCallListQueryBuilderV2,
    }[reader]
    builder = cls(project_id=PROJECT, filters=filters)
    client = native_graph_db
    client.execute("ALTER TABLE spans ADD COLUMN created_at DateTime64(6, 'UTC')")
    for span, event, arrival, attrs in [
        ("event", E, E + US, {key: ""}),
        ("arrival", E - US, E, {key: ""}),
        ("late", E + US, E + US, {key: ""}),
        ("missing", E, E, {}),
        ("non-empty", E, E, {key: "prod"}),
    ]:
        client.execute(
            "INSERT INTO spans (project_id, observation_type, trace_id, id, start_time, created_at, attrs_string, _version) VALUES",
            [(PROJECT, "conversation", span, span, event, arrival, attrs, 1)],
        )
    if reader == "trace":
        assert client.execute(*builder.build_count_query()) == [(1,)]
    rows = NativeAnalytics(client).execute_ch_query(*builder.build()).data
    assert [row["trace_id"] for row in rows] == ["event"]
    assert client.execute(*builder.build_count_query()) == [(1,)]
    assert client.execute(*builder.build_id_query()) == [("event",)]
    assert client.execute(
        *builder.build_id_query(created_at_floor=E, created_at_ceiling=E + US)
    ) == [("arrival",)]
    if reader == "span":
        # Progressive list pages add a separate lower bound to the base window.
        wider = cls(
            project_id=PROJECT, filters=[_window_filter(E - US, E + US), filters[1]]
        )
        page = NativeAnalytics(client).execute_ch_query(*wider.build(since=E)).data
        assert [row["id"] for row in page] == ["event"]


@pytest.mark.integration
def test_bounded_trace_reader_keeps_empty_text_subsecond_window(native_graph_db):
    """The view's bounded reader, not only legacy build(), honors both leaves."""

    client = native_graph_db
    client.execute("ALTER TABLE spans ADD COLUMN created_at DateTime64(6, 'UTC')")
    rows = [
        ("event", E, E, {"stage": ""}),
        ("non-empty", E, E, {"stage": "prod"}),
        ("outside", E + US, E + US, {"stage": ""}),
    ]
    for span, event, arrival, attrs in rows:
        client.execute(
            "INSERT INTO spans (project_id, observation_type, trace_id, id, "
            "start_time, created_at, attrs_string, _version) VALUES",
            [(PROJECT, "conversation", span, span, event, arrival, attrs, 1)],
        )

    filters = [_window_filter(E, E + US), _empty_text_filter()]
    # Match the public Observe view: its typed-Map coordinate classifier is
    # enabled by default, rather than the private internal-scan shortcut.
    builder = ObserveTraceListQueryBuilderV2(
        project_id=PROJECT,
        filters=filters,
        page_size=10,
    )
    assert builder.supports_bounded_filter_scan()
    page = read_bounded_filter_page(
        builder=builder,
        analytics=NativeAnalytics(client),
        filters=filters,
        key_field="trace_id",
        page_number=0,
        page_size=10,
        deadline_ms=10_000,
        max_seed_attempts=4,
        max_candidates=50,
        max_query_count=16,
    )

    assert page.complete, page.error_code
    assert [row["trace_id"] for row in page.rows] == ["event"]


@pytest.mark.integration
@pytest.mark.parametrize("family", ["SPAN_ATTRIBUTE", "SYSTEM_METRIC"])
def test_legacy_attribute_fallback_uses_the_same_exact_window(native_graph_db, family):
    client = native_graph_db
    _seed(client)
    insert_span(client, span_id="nonempty", start=E, attrs={"stage": "prod"})
    filters = [_window_filter(E, E + US), _empty_text_filter(family=family)]
    trace = TraceListQueryBuilderV2(project_id=PROJECT, filters=filters)
    assert client.execute(*trace.build_count_query()) == [(1,)]
    assert client.execute(*trace.build_id_query()) == [(_trace("b"),)]
    user = UserDetailTimeSeriesQueryBuilderV2(
        project_id=PROJECT,
        organization_id=ORG,
        end_user_id=USER,
        filters=filters,
        interval="hour",
    )
    assert [
        r["trace_count"]
        for r in NativeAnalytics(client).execute_ch_query(*user.build()).data
    ] == [1]
