"""Bugs the Observe builders had, each on a real server with known rows.

TrajectDB answers a wrong column or an empty table with 200 and no rows, so
every number here is compared with one worked out by hand.

    pytest --noconftest tracer/services/trajectdb/query_builders/tests/test_builder_regressions_live.py
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.trajectdb import graph_dispatch
from tracer.services.trajectdb.query_builders import (
    AgentGraphQueryBuilder,
    AnnotationGraphQueryBuilder,
    DashboardQueryBuilder,
    DatasetQueryBuilder,
    ErrorAnalysisQueryBuilder,
    EvalMetricsQueryBuilder,
    InvalidMetricCombinationError,
    MonitorMetricsQueryBuilder,
    SessionListQueryBuilder,
    SessionTimeSeriesQueryBuilder,
    SimulationQueryBuilder,
    SpanListQueryBuilder,
    TimeSeriesQueryBuilder,
    TraceListQueryBuilder,
    UserListQueryBuilder,
    UserTimeSeriesQueryBuilder,
    VoiceCallListQueryBuilder,
    compile_filters,
)
from tracer.services.trajectdb.query_builders.base import (
    BaseQueryBuilder,
    datetime_to_ns,
)
from tracer.services.trajectdb.query_builders.eval_metrics import (
    normalize_eval_output_type,
    selected_pass_fail_value,
)
from tracer.services.trajectdb.query_builders.eval_status import (
    non_terminal_eval_marker,
)
from tracer.services.trajectdb.query_builders.filters import (
    FilterTranslationError,
    UnknownFilterColumnError,
)
from tracer.services.trajectdb.query_builders.graph_monetary_usage import (
    graph_monetary_rows_sql,
)
from tracer.services.trajectdb.query_builders.session_detail import (
    SessionDetailQueryBuilder,
)
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb
from tracer.services.trajectdb.query_builders.trace_usage import (
    usage_aggregate_sql,
    usage_rows_sql,
)
from tracer.services.trajectdb.writers.adapter import span_row

T0 = datetime(2026, 12, 1, tzinfo=UTC)
H, M, S = timedelta(hours=1), timedelta(minutes=1), timedelta(seconds=1)
END = T0 + timedelta(days=1)


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"builder-regressions/{name}"))


def span(project, trace, name, at=T0 + M, **fields) -> dict:
    parent = fields.pop("parent", None)
    latency = fields.pop("latency_ms", 1000)
    stored = {
        "id": f"{trace}-{name}",
        "project_id": uid(project),
        "trace_id": uid(trace),
        "parent_span_id": parent and f"{trace}-{parent}",
        "name": fields.pop("called", name),
        "observation_type": "llm",
        "start_time": at,
        "end_time": at + timedelta(milliseconds=latency),
        "latency_ms": latency,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        **fields,
    }
    tokens = stored.get("prompt_tokens", 0) + stored.get("completion_tokens", 0)
    return span_row({"total_tokens": tokens, **stored}, ingested_at_ns=1)


def mirrored(at=T0 + M, **fields) -> dict:
    """A row as ``pg-mirror`` stores it: times are text with their offset."""
    text = f"{at:%Y-%m-%d %H:%M:%S.%f}+00"
    return {
        "id": str(uuid.uuid4()),
        "_peerdb_version": 1,
        "created_at": text,
        "updated_at": text,
        "deleted": False,
        **fields,
    }


@pytest.fixture(scope="module")
def db():
    with trajectdb("regressions") as client:
        yield client


def read(db, statement) -> list[dict]:
    return db.query(*statement).as_dicts()


def when(op, value) -> dict:
    return {
        "column_id": "start_time",
        "filter_config": {"filter_type": "datetime", "filter_op": op, "filter_value": value},
    }


def only(column, op, value=None, **config) -> dict:
    return {
        "column_id": column,
        "filter_config": {"filter_op": op, "filter_value": value, **config},
    }


DAY = when("between", [T0.isoformat(), END.isoformat()])
ALL_STATEMENTS = {
    "traces": lambda p: TraceListQueryBuilder(p, filters=[DAY]).build(),
    "trace count": lambda p: TraceListQueryBuilder(p, filters=[DAY]).build_count_query(),
    "spans": lambda p: SpanListQueryBuilder(p, filters=[DAY]).build(),
    "sessions": lambda p: SessionListQueryBuilder(p, filters=[DAY]).build(),
    "session count": lambda p: SessionListQueryBuilder(p, filters=[DAY]).build_count_query(),
    "users": lambda p: UserListQueryBuilder(p, filters=[DAY]).build(),
    "user count": lambda p: UserListQueryBuilder(p, filters=[DAY]).build_count_query(),
    "voice calls": lambda p: VoiceCallListQueryBuilder(p, filters=[DAY]).build(),
    "time series": lambda p: TimeSeriesQueryBuilder(p, [DAY]).build(),
    "session series": lambda p: SessionTimeSeriesQueryBuilder(p, [DAY]).build(),
    "user series": lambda p: UserTimeSeriesQueryBuilder(p, [DAY]).build(),
    "agent graph": lambda p: AgentGraphQueryBuilder(p, [DAY]).build(),
    "errors": lambda p: ErrorAnalysisQueryBuilder(p, [DAY]).build(),
    "session detail": lambda p: SessionDetailQueryBuilder(p, session_ids=[uid("s")]).build(),
    "monitor": lambda p: MonitorMetricsQueryBuilder(p).build_metric_value_query("count_of_errors", T0, END),
    "llm filter": lambda p: SpanListQueryBuilder(p, filters=[DAY, only("observation_type", "equals", "llm")]).build_count_query(),
    "attribute filter": lambda p: SpanListQueryBuilder(p, filters=[DAY, only("attribute", "equals", "us", attribute_key="region")]).build_count_query(),
}


# -- time -----------------------------------------------------------------------


def test_a_bound_is_exact_to_the_microsecond():
    at = datetime(2026, 12, 1, 1, 2, 3, 123457, tzinfo=UTC)
    exact = int(at.replace(microsecond=0).timestamp()) * 10**9 + 123457 * 1000
    assert datetime_to_ns(at) == exact
    assert datetime_to_ns(at.isoformat()) == exact
    # A float cannot hold it.
    assert int(at.timestamp() * 1e9) != exact


@pytest.fixture(scope="module")
def minutes(db):
    """One trace a minute for ten minutes, and one 999 ns into minute 4."""
    rows = [span("minutes", f"minute-{n}", "root", T0 + n * M) for n in range(10)]
    late = span("minutes", "late", "root", T0 + 4 * M)
    late["start_ns"] = datetime_to_ns(T0 + 4 * M) + 999
    del late["start_time"]
    db.insert_rows("spans", [*rows, late])


@pytest.mark.parametrize(
    ("filters", "found"),
    [
        ([when("not_between", [T0 + 2 * M, T0 + 8 * M])], {0, 1, 8, 9}),
        ([when("not_between", [T0 + 2 * M, T0 + 8 * M]), DAY], {0, 1, 8, 9}),
        ([when("between", [T0 + 2 * M, T0 + 4 * M])], {2, 3}),
        ([when("equals", T0 + 4 * M)], {4, "late"}),
        ([when("not_equals", T0 + 4 * M), DAY], {0, 1, 2, 3, 5, 6, 7, 8, 9}),
        ([when("greater_than", T0 + 4 * M), DAY], {5, 6, 7, 8, 9}),
        ([when("greater_than_or_equal", T0 + 4 * M), DAY], {4, 5, 6, 7, 8, 9, "late"}),
        ([when("less_than", T0 + 4 * M), DAY], {0, 1, 2, 3}),
        ([when("less_than_or_equal", T0 + 4 * M), DAY], {0, 1, 2, 3, 4, "late"}),
        # A second filter narrows the window and never widens it.
        ([when("between", [T0, T0 + 2 * M]), DAY], {0, 1}),
        ([when("between", [T0, T0 + 2 * M]), when("between", [T0 + 5 * M, END])], set()),
        ([when("is_null", None)], set()),
    ],
)
def test_time_filters(db, minutes, filters, found):
    # A range without a lower bound reads the last 30 days.
    builder = TraceListQueryBuilder(uid("minutes"), filters=filters)
    if not any(BaseQueryBuilder.is_datetime_filter(f) and f is DAY for f in filters):
        builder.start_date = max(builder.start_date, T0 - timedelta(days=60))
        if "not_between" in str(filters):
            builder.start_date, builder.end_date = T0 - H, END
    ids = {uid(n if n == "late" else f"minute-{n}") for n in found}
    assert {row["trace_id"] for row in read(db, builder.build())} == ids
    assert read(db, builder.build_count_query())[0]["count"] == len(ids)


# -- filters ----------------------------------------------------------------------


def test_an_unknown_column_is_a_clean_error_in_either_mode():
    for strict in (True, False):
        with pytest.raises(UnknownFilterColumnError, match="no_such_column") as refused:
            compile_filters([only("no_such_column", "equals", "x")], strict=strict)
        assert isinstance(refused.value, (ValueError, FilterTranslationError))
    with pytest.raises(ValueError):
        TraceListQueryBuilder("p", filters=[only("no_such_column", "equals", "x")]).build()


def test_a_malformed_value_matches_nothing_or_raises():
    bad = [only("cost", "between", [1])]
    assert compile_filters(bad)[0] == "(0 = 1)"
    with pytest.raises(FilterTranslationError):
        compile_filters(bad, strict=True)


@pytest.fixture(scope="module")
def typed(db):
    values = {"two": 2, "five": "5", "yes": True, "no": False, "text": "abc"}
    rows = [
        span("typed", name, "root", model=name, span_attributes={"v": value})
        for name, value in values.items()
    ]
    rows.append(span("typed", "none", "root", span_attributes={"other": 1}))
    rows.append(span("typed", "tool", "root", observation_type="tool", model=None))
    db.insert_rows("spans", rows)


@pytest.mark.parametrize(
    ("item", "found"),
    [
        (only("attribute", "greater_than", "1", attribute_key="v", filter_type="number"), {"two", "five"}),
        (only("attribute", "equals", 2, attribute_key="v"), {"two"}),
        (only("attribute", "equals", "abc", attribute_key="v"), {"text"}),
        (only("attribute", "equals", "true", attribute_key="v", filter_type="boolean"), {"yes"}),
        (only("attribute", "equals", False, attribute_key="v"), {"no"}),
        (only("attribute", "in", ["abc", "5"], attribute_key="v"), {"text", "five"}),
        (only("attribute", "exists", attribute_key="v"), {"two", "five", "yes", "no", "text"}),
        (only("attribute", "not_exists", attribute_key="v"), {"none", "tool"}),
        # A negated one needs the attribute to be there, as it always did.
        (only("attribute", "not_equals", "abc", attribute_key="v"), {"two", "five", "yes", "no"}),
        (only("attribute", "not_in", ["abc", "5"], attribute_key="v"), {"two", "yes", "no"}),
        (only("attribute", "not_contains", "b", attribute_key="v"), {"two", "five", "yes", "no"}),
        (only("attribute", "not_in", ["ABC", 2], attribute_key="v", attribute_value_types=["text", "number"]), {"five", "yes", "no"}),
        # Text has no case. Its wildcards are letters.
        (only("attribute", "equals", "ABC", attribute_key="v"), {"text"}),
        (only("attribute", "contains", "B", attribute_key="v"), {"text"}),
        (only("attribute", "starts_with", "A", attribute_key="v"), {"text"}),
        (only("attribute", "ends_with", "bC", attribute_key="v"), {"text"}),
        (only("attribute", "contains", "%", attribute_key="v"), set()),
        (only("attribute", "equals", "a_c", attribute_key="v"), set()),
        (only("model", "equals", "TWO"), {"two"}),
        (only("model", "not_in", ["TWO", "Five"]), {"yes", "no", "text", "none", "tool"}),
        (only("observation_type", "contains", "OO"), {"tool"}),
        # The UI names the attribute in ``column_id``.
        (only("v", "equals", "abc", col_type="SPAN_ATTRIBUTE"), {"text"}),
        (only("v", "greater_than", 1, col_type="SPAN_ATTRIBUTE", filter_type="number"), {"two", "five"}),
        ({**only("v", "equals", "abc"), "property_id": "custom_attribute:v"}, {"text"}),
        (only("status", "equals", "OK", col_type="SPAN_ATTRIBUTE"), set()),
        # And never matches one: this was true of every span without a value.
        (only("trace_name", "equals", "x"), set()),
        (only("observation_type", "equals", "tool"), {"tool"}),
        (only("observation_type", "in", ["tool", "agent"]), {"tool"}),
        (only("observation_type", "not_equals", "llm"), {"tool"}),
    ],
)
def test_filters_on_typed_and_missing_values(db, typed, item, found):
    builder = TraceListQueryBuilder(uid("typed"), filters=[DAY, item])
    assert {row["trace_id"] for row in read(db, builder.build())} == set(map(uid, found))


# -- simulated traces -----------------------------------------------------------------


def test_simulated_traces_are_left_out_or_shown_alone(db):
    mark = {"fi.simulator.call_execution_id": uid("call")}
    origin = {"fi.simulation.origin": "simulate"}
    kinds = {"observation_type": "conversation"}
    db.insert_rows(
        "spans",
        [
            span("simulated", "real", "root", **kinds),
            span("simulated", "by-call", "root", span_attributes=mark, **kinds),
            span("simulated", "by-origin", "root", resource_attributes=origin, **kinds),
        ],
    )
    for builder in (TraceListQueryBuilder, VoiceCallListQueryBuilder):
        for wanted, found in (
            ("exclude", {"real"}),
            ("only", {"by-call", "by-origin"}),
            ("include", {"real", "by-call", "by-origin"}),
        ):
            page = builder(uid("simulated"), filters=[DAY], simulation_filter=wanted)
            traces = {row["trace_id"] for row in read(db, page.build())}
            assert traces == set(map(uid, found)), (builder, wanted)
            assert read(db, page.build_count_query())[0]["count"] == len(found)


# -- lists, sessions, users -------------------------------------------------------------


def known_user(project, end_user, name, organization="org", **fields) -> dict:
    return {
        "project_id": uid(project), "org_id": organization, "end_user_id": str(end_user),
        "user_id": name, "user_id_type": "email", "user_id_hash": f"#{name}",
        "first_seen": "2026-11-30 00:00:00.000000", "version": 1, "is_deleted": 0, **fields,
    }


def test_sessions_and_users_add_up(db):
    alice, bob = uuid.UUID(uid("alice")), uuid.UUID(uid("bob"))
    one, two = uuid.UUID(uid("one")), uuid.UUID(uid("two"))
    use = {"prompt_tokens": 3, "completion_tokens": 4, "cost": 0.1}
    db.insert_rows(
        "spans",
        [
            span("people", "t1", "root", T0 + M, trace_session_id=one, end_user_id=alice, **use),
            span("people", "t1", "tool", T0 + 2 * M, parent="root", observation_type="tool", status="ERROR", trace_session_id=one, end_user_id=alice, **use),
            span("people", "t2", "root", T0 + 3 * M, trace_session_id=one, end_user_id=alice, **use),
            span("people", "t3", "root", T0 + 4 * M, trace_session_id=two, end_user_id=bob, **use),
            span("people", "t4", "root", T0 + 5 * M),
        ],
    )
    db.insert_rows("curated_end_users", [known_user("people", alice, "alice"), known_user("people", bob, "bob")])
    project = uid("people")
    sessions = read(db, SessionListQueryBuilder(project, filters=[DAY], sort_params=[{"column_id": "total_cost", "order": "desc"}]).build())
    assert [(r["session_id"], r["num_traces"], r["num_spans"], r["total_tokens"], r["total_cost"], r["end_user_id"]) for r in sessions] == [
        (uid("one"), 2, 3, 21, 0.3, uid("alice")),
        (uid("two"), 1, 1, 7, 0.1, uid("bob")),
    ]
    assert sessions[0]["first_seen"] == datetime_to_ns(T0 + M)
    assert sessions[0]["last_active"] == datetime_to_ns(T0 + 3 * M + S)
    users = read(db, UserListQueryBuilder(project, filters=[DAY]).build())
    assert [(r["user_id"], r["end_user_id"], r["num_sessions"], r["num_traces"], r["num_spans"], r["total_tokens"], r["total_cost"]) for r in users] == [
        ("bob", uid("bob"), 1, 1, 1, 7, 0.1),
        ("alice", uid("alice"), 1, 2, 3, 21, 0.3),
    ]
    detail = SessionDetailQueryBuilder(project, session_ids=[uid("one")])
    [whole] = read(db, detail.build())
    assert (whole["total_traces"], whole["total_tokens"], whole["total_cost"]) == (2, 21, 0.3)
    traces = read(db, detail.build_traces_query(limit=5, offset=0))
    assert [(r["trace_id"], r["tool_count"], r["failed_tool_count"]) for r in traces] == [(uid("t1"), 1, 1), (uid("t2"), 0, 0)]


# -- usage --------------------------------------------------------------------------------


def test_an_agent_span_that_repeats_its_calls_counts_once(db):
    """The rule of ``why_decompose.usage_ctes``, on the shapes it decides."""
    agent = {"observation_type": "agent", "span_attributes": {"gen_ai.operation.name": "invoke_agent"}}

    def use(prompt, completion, cost):
        return {"prompt_tokens": prompt, "completion_tokens": completion, "cost": cost}

    db.insert_rows(
        "spans",
        [
            # 30 tokens in two calls, repeated by the agent, and again above it.
            span("usage", "repeats", "outer", **agent, **use(10, 20, 0.3)),
            span("usage", "repeats", "agent", parent="outer", **agent, **use(10, 20, 0.3)),
            span("usage", "repeats", "call-1", parent="agent", **use(4, 8, 0.1)),
            span("usage", "repeats", "call-2", parent="agent", **use(6, 12, 0.2)),
            # The agent used something of its own: it adds up.
            span("usage", "differs", "agent", **agent, **use(11, 20, 0.3)),
            span("usage", "differs", "call", parent="agent", **use(10, 20, 0.3)),
            # It says itself that it adds nothing.
            span("usage", "says so", "root", observation_type="chain", span_attributes={"fi.usage.contribution": "none"}, **use(5, 5, 0.5)),
            span("usage", "says so", "call", parent="root", **use(5, 5, 0.5)),
        ],
    )
    params = {"p": uid("usage")}
    where = "project_id = {p:String} AND is_deleted = 0"
    rows = {r["trace_id"]: r for r in read(db, (graph_monetary_rows_sql(where=where), params))}
    counted = {name: (rows[uid(name)]["input_tokens"], rows[uid(name)]["output_tokens"], rows[uid(name)]["total_tokens"], rows[uid(name)]["total_cost"]) for name in ("repeats", "differs", "says so")}
    assert counted == {"repeats": (10, 20, 30, 0.3), "differs": (21, 40, 61, 0.6), "says so": (5, 5, 10, 0.5)}
    [total] = read(db, (f"SELECT {usage_aggregate_sql(alias='u')} FROM {usage_rows_sql(where)} AS u", params))
    assert (total["total_tokens"], total["total_cost"], total["unknown_cost_count"]) == (101, 1.4, 0)


# -- evals and annotations ------------------------------------------------------------------

CONFIG, SCORES, CHOICES, FOREIGN = (uid(n) for n in ("config", "scores", "choices", "foreign"))
LABEL, THUMBS = uid("label"), uid("thumbs")


@pytest.fixture(scope="module")
def evals(db):
    """Two traces of the project, one of another, and evals on all of them."""
    user = uuid.UUID(uid("eval-user"))
    db.insert_rows(
        "spans",
        [
            span("evals", "e1", "root", end_user_id=user),
            span("evals", "e1", "child", parent="root", end_user_id=user),
            span("evals", "e2", "root"),
            span("other", "o1", "root"),
        ],
    )

    def row(config, trace, at=T0 + M, **fields):
        return mirrored(at, custom_eval_config_id=config, trace_id=trace and uid(trace), target_type="trace", status="completed", error=False, **fields)

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            row(CONFIG, "e1", output_bool=True, eval_explanation="fine"),
            row(CONFIG, "e1", output_bool=False, observation_span_id="e1-child"),
            row(CONFIG, "e2", output_bool=True),
            row(CONFIG, "e2", T0 + H, output_bool=True),
            # None of these is a result of this project.
            row(CONFIG, "e2", output_bool=False, deleted=True),
            {**row(CONFIG, "e2", output_bool=None), "status": "pending"},
            {**row(CONFIG, "e2", output_bool=False), "error": True},
            row(CONFIG, "o1", output_bool=False),
            row(FOREIGN, "o1", output_bool=True),
            row(SCORES, "e1", output_float=0.5),
            row(SCORES, "e2", output_float=1.0),
            row(CHOICES, "e1", output_str_list='["red", "blue"]'),
            row(CHOICES, "e2", output_str_list='["red"]'),
            row(CHOICES, "e2", output_str="green"),
        ],
    )

    def note(label, value, project="evals", **fields):
        return mirrored(label_id=label, trace_id=uid("e1"), observation_span_id="e1-root", tracer_project_id=uid(project), value=json.dumps(value), annotator_id="a", **fields)

    db.insert_rows(
        "pg_model_hub_score",
        [
            note(LABEL, {"value": 3}),
            note(LABEL, {"rating": 5}, notes="good"),
            note(LABEL, {"value": 1}, deleted=True),
            note(LABEL, {"value": 1}, project="other"),
            note(THUMBS, {"value": "up"}),
            note(THUMBS, {"value": "down"}),
            note(THUMBS, {"value": "up"}),
        ],
    )


def test_the_eval_graph_reads_the_mirrored_rows(db, evals):
    def graph(config, output, **options):
        builder = EvalMetricsQueryBuilder(config, uid("evals"), T0, END, eval_output_type=output, **options)
        rows = read(db, builder.build())
        return [(r["time_bucket"], r["value"], r["sample_count"]) for r in rows]

    first, second = datetime_to_ns(T0), datetime_to_ns(T0 + H)
    passed = graph(CONFIG, "Pass/Fail")
    assert passed == [(first, pytest.approx(200 / 3), 3), (second, 100.0, 1)]
    failed = graph(CONFIG, "Pass/Fail", pass_fail_value="Failed")
    assert failed == [(first, pytest.approx(100 / 3), 3), (second, 0.0, 1)]
    assert graph(SCORES, "score", interval="day") == [(first, 75.0, 2)]
    assert graph(CHOICES, "choices") == [(first, "blue", 1), (first, "green", 1), (first, "red", 2)]
    # Another customer's config, and none at all.
    assert graph(FOREIGN, "Pass/Fail") == graph("", "Pass/Fail") == []


def test_the_page_evals_are_those_of_the_projects_configs(db, evals):
    kwargs = {"filters": [DAY], "eval_config_ids": [CONFIG], "annotation_label_ids": [LABEL]}
    traces = TraceListQueryBuilder(uid("evals"), **kwargs)
    rows = read(db, traces.build_eval_query([uid("e1"), uid("e2")]))
    assert len(rows) == 6  # each live row, a pending and a failed one included
    assert {r["name"] for r in rows} == {CONFIG}
    assert [r["rationale"] for r in rows if r["rationale"]] == ["fine"]
    counts = read(db, traces.build_eval_query([uid("e1")], count_mode=True))
    assert counts == [{"trace_id": uid("e1"), "eval_count": 2}]
    spans = SpanListQueryBuilder(uid("evals"), **kwargs)
    [one] = read(db, spans.build_eval_query(["e1-child"]))
    assert (one["span_id"], one["pass"], one["status"]) == ("e1-child", False, "completed")
    notes = read(db, traces.build_annotation_query([uid("e1")]))
    assert sorted(r["value_num"] for r in notes) == [3.0, 5.0]
    assert read(db, spans.build_annotation_query(["e1-root"], annotation_label_ids=[THUMBS]))[0]["value_cat"] in {"up", "down"}
    # An eval counts once, however many spans its trace has.
    users = UserListQueryBuilder(uid("evals"), filters=[DAY], eval_config_ids=[CONFIG])
    assert read(db, users.build_eval_query([uid("eval-user")])) == [{"user_id": uid("eval-user"), "eval_count": 2}]
    # Without a config the table would answer for every customer.
    for builder in (TraceListQueryBuilder, SpanListQueryBuilder, UserListQueryBuilder):
        assert builder(uid("evals"), filters=[DAY]).build_eval_query([uid("e1")]) == ("", {})


def test_the_annotation_graph_reads_annotations(db, evals):
    def graph(label, **options):
        [row] = read(db, AnnotationGraphQueryBuilder(uid("evals"), label, start_date=T0, end_date=END, **options).build())
        return row

    stars = graph(LABEL)
    assert (stars["value"], stars["count"], stars["annotation"]) == (4.0, 2, LABEL)
    thumbs = graph(THUMBS, output_type="bool")
    assert (thumbs["value"], thumbs["pass_count"], thumbs["fail_count"]) == (pytest.approx(200 / 3), 2, 1)
    assert graph(THUMBS, output_type="bool", value="false")["value"] == pytest.approx(100 / 3)


def _dashboard(db, metric, project="evals", **config):
    window = {"custom_start": T0.isoformat(), "custom_end": END.isoformat()}
    builder = DashboardQueryBuilder({"project_ids": [uid(project)], "time_range": window, "metrics": [metric], **config})
    [(sql, params, _)] = builder.build_all_queries()
    return [row["value"] for row in read(db, (sql, params))]


def test_dashboard_eval_and_annotation_metrics(db, evals):
    verdicts = {"type": "eval_metric", "custom_eval_config_id": CONFIG, "output_type": "Pass/Fail"}
    assert _dashboard(db, verdicts) == [75.0]
    assert _dashboard(db, {**verdicts, "aggregation": "count"}) == [4]
    assert _dashboard(db, {"type": "eval_metric", "id": SCORES}) == [75.0]
    assert _dashboard(db, {"type": "annotation_metric", "id": LABEL}) == [4.0]
    # A config id comes from the request: another customer's reads nothing.
    assert _dashboard(db, {"type": "eval_metric", "id": FOREIGN, "output_type": "Pass/Fail"}) == []
    with pytest.raises(InvalidMetricCombinationError):
        _dashboard(db, verdicts, breakdowns=[{"name": "model"}])


def test_an_unknown_breakdown_is_refused_and_a_missing_value_is_named(db, typed):
    for name in ("no_such_breakdown", "", "attribute"):
        with pytest.raises(ValueError):
            _dashboard(db, {"id": "span_count"}, breakdowns=[{"name": name}])
    window = {"custom_start": T0.isoformat(), "custom_end": END.isoformat()}
    builder = DashboardQueryBuilder({"project_ids": [uid("typed")], "time_range": window, "metrics": [{"id": "span_count"}], "breakdowns": [{"name": "attribute", "key": "v"}]})
    [(sql, params, info)] = builder.build_all_queries()
    [metric] = builder.format_results([(info, read(db, (sql, params)))])
    series = {name: points[0]["value"] for name, points in metric["series"].items()}
    assert series.pop("(not set)") == 2
    assert sum(series.values()) == 5
    assert "total" not in series


# -- monitors ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def watched(db):
    """Hours 0, 1 and 2 with 10, 20 and 60 tokens and 1, 1 and 4 errors."""
    rows = []
    for hour, (errors, tokens) in enumerate(((1, 10), (1, 20), (4, 60))):
        for n in range(5):
            rows.append(
                span(
                    "watched",
                    f"w{hour}{n}",
                    "root",
                    T0 + hour * H + n * M,
                    observation_type="tool" if n == 0 else "llm",
                    status="ERROR" if n < errors else "OK",
                    latency_ms=100 * (n + 1),
                    provider="openai" if n < 3 else "azure",
                    prompt_tokens=tokens if n == 0 else 0,
                    trace_session_id=uuid.UUID(uid(f"watched-{hour}-{n % 2}")),
                )
            )
    db.insert_rows("spans", rows)


def test_a_baseline_is_a_mean_and_a_deviation(db, watched):
    monitor = MonitorMetricsQueryBuilder(uid("watched"))
    stop = T0 + 3 * H

    def value(metric, start=T0, end=stop):
        return read(db, monitor.build_metric_value_query(metric, start, end))[0]["value"]

    def stats(metric, start=T0, end=stop, **options):
        [row] = read(db, monitor.build_historical_stats_query(metric, start, end, **options))
        assert set(row) == {"mean", "stddev"}
        return row["mean"], row["stddev"]

    assert value("token_usage") == 90
    assert value("count_of_errors") == 6
    # Over the hours: 10, 20, 60 and 1, 1, 4; the sample deviation.
    assert stats("token_usage") == (30.0, pytest.approx(math.sqrt(700)))
    assert stats("count_of_errors", interval_kind="hour") == (2.0, pytest.approx(math.sqrt(3)))
    # Whole windows that end where the evaluated one does.
    assert stats("token_usage", bucket_seconds=3 * 3600) == (90.0, 0)
    # Shorter than one window: widened to it, not to nothing.
    assert stats("token_usage", T0 + 2.5 * H, bucket_seconds=3 * 3600) == (90.0, 0)
    # A rate is a share, and its baseline is over the same units.
    assert value("error_rates_for_function_calling") == 1.0
    share = 3 / 12
    assert value("llm_api_failure_rates") == share
    assert stats("llm_api_failure_rates") == (share, pytest.approx(math.sqrt(share * (1 - share))))
    assert value("span_response_time") == 300.0
    assert stats("span_response_time") == (300.0, pytest.approx(math.sqrt(20000)))
    # Sessions 0-0, 1-0, 2-0 and 2-1 have an error; 0-1 and 1-1 do not.
    assert value("error_free_session_rates") == pytest.approx(2 / 6)
    assert value("service_provider_error_rates", end=T0 + 2 * H) == 0.5
    # No data is no value, so nothing fires on it.
    assert value("token_usage", stop, stop + H) is None
    assert value("span_response_time", stop, stop + H) is None
    assert stats("span_response_time", stop, stop + H) == (None, None)
    assert stats("token_usage", stop, stop + H) == (0, 0)


def test_monitor_filters_and_series(db, watched):
    end = T0 + 3 * H
    tools = MonitorMetricsQueryBuilder(uid("watched"), {"observation_type": ["tool"]})
    [row] = read(db, tools.build_metric_value_query("count_of_errors", T0, end))
    assert row["value"] == 3
    nothing = MonitorMetricsQueryBuilder(uid("watched"), {"observation_type": []})
    assert read(db, nothing.build_metric_value_query("count_of_errors", T0, end)) == [{"value": 0}]
    series = read(db, tools.build_time_series_query("token_usage", T0, end, 3600))
    assert series == [{"timestamp": datetime_to_ns(T0 + n * H), "value": v} for n, v in enumerate((10, 20, 60))]
    rates = read(db, MonitorMetricsQueryBuilder(uid("watched")).build_time_series_query("span_response_time", T0, end, 3600))
    assert [r["value"] for r in rates] == [300.0, 300.0, 300.0]


def test_an_eval_monitor_reads_its_config(db, evals):
    """It once took the length of a project list that was None."""

    def monitor(config, output, wanted=None):
        return MonitorMetricsQueryBuilder(uid("evals"), eval_config_id=config, eval_output_type=output, threshold_metric_value=wanted)

    def value(builder):
        return read(db, builder.build_metric_value_query("evaluation_metrics", T0, END))[0]["value"]

    assert value(monitor(CONFIG, "PASS_FAIL", "Passed")) == 0.75
    assert value(monitor(CONFIG, "PASS_FAIL", "Failed")) == 0.25
    assert value(monitor(SCORES, "SCORE")) == 0.75
    assert value(monitor(CHOICES, "CHOICES", "red")) == pytest.approx(2 / 3)
    assert value(monitor(FOREIGN, "PASS_FAIL", "Passed")) is None
    assert value(monitor(None, "SCORE")) is None
    [stats] = read(db, monitor(SCORES, "SCORE").build_historical_stats_query("evaluation_metrics", T0, END))
    assert stats == {"mean": 0.75, "stddev": 0.25}
    series = read(db, monitor(CONFIG, "PASS_FAIL", "Passed").build_time_series_query("evaluation_metrics", T0, END, 3600))
    assert [r["value"] for r in series] == [pytest.approx(2 / 3), 1.0]


# -- tenants of the mirrored dashboards --------------------------------------------------------


@pytest.fixture(scope="module")
def tenants(db):
    for org in ("org-a", "org-b"):
        db.insert_rows("pg_model_hub_dataset", [mirrored(organization_id=org, workspace_id=f"{org}-w", name=org) | {"id": f"{org}-data"}])
        db.insert_rows("pg_simulate_run_test", [mirrored(organization_id=org, workspace_id=f"{org}-w", name=org) | {"id": f"{org}-test"}])
        db.insert_rows("pg_simulate_test_execution", [mirrored(run_test_id=f"{org}-test") | {"id": f"{org}-run"}])
    cells = {"org-a": ["1", "0", "pass"], "org-b": ["1"] * 5}
    calls = {"org-a": ["completed", "completed", "failed", "cancelled"], "org-b": ["completed"] * 7}
    db.insert_rows("pg_model_hub_column", [mirrored(name="c") | {"id": "c"}])
    db.insert_rows("pg_model_hub_row", [mirrored() | {"id": f"r{n}"} for n in range(max(map(len, cells.values())))])
    db.insert_rows("pg_model_hub_cell", [mirrored(dataset_id=f"{org}-data", row_id=f"r{n}", column_id="c", value=v) for org, values in cells.items() for n, v in enumerate(values)])
    db.insert_rows("pg_model_hub_cell", [mirrored(dataset_id="org-a-data", row_id="r0", column_id="c", value="1", deleted=True)])
    db.insert_rows("pg_simulate_call_execution", [mirrored(test_execution_id=f"{org}-run", status=s, duration_seconds=10 * (n + 1)) for org, states in calls.items() for n, s in enumerate(states)])


WINDOW = {"time_range": {"custom_start": T0.isoformat(), "custom_end": END.isoformat()}}


def test_dataset_metrics_stay_in_the_tenant(db, tenants):
    def value(metric="cell_count", **config):
        builder = DatasetQueryBuilder({**WINDOW, "metrics": [{"id": metric}], **config})
        return [row["value"] for row in read(db, builder.build_all_queries()[0][:2])]

    both = {"dataset_ids": ["org-a-data", "org-b-data"]}
    assert value(organization_id="org-a", **both) == [3]
    assert value(workspace_id="org-b-w", **both) == [5]
    assert value("pass_rate", organization_id="org-a", **both) == [pytest.approx(200 / 3)]
    # Another tenant's dataset id, and a workspace of another organization.
    assert value(organization_id="org-a", dataset_id="org-b-data") == []
    assert value(organization_id="org-a", workspace_id="org-b-w", **both) == []
    with pytest.raises(ValueError, match="organization or a workspace"):
        value(**both)
    with pytest.raises(ValueError, match="unknown dataset metric"):
        value("payload", organization_id="org-a", **both)


def test_simulation_metrics_stay_in_the_tenant(db, tenants):
    def value(metric="call_count", **config):
        builder = SimulationQueryBuilder({**WINDOW, "metrics": [{"id": metric}], **config})
        return [row["value"] for row in read(db, builder.build_all_queries()[0][:2])]

    assert value(organization_id="org-a") == [4]
    assert value(workspace_id="org-b-w") == [7]
    assert value("success_rate", organization_id="org-a") == [50.0]
    assert value("failure_rate", organization_id="org-a") == [50.0]
    assert value("duration", organization_id="org-a") == [25.0]
    assert value(organization_id="nobody") == []
    assert value(organization_id="org-a", workspace_id="org-b-w") == []
    with pytest.raises(ValueError, match="organization or a workspace"):
        value()


# -- pure helpers --------------------------------------------------------------------------------


def test_eval_output_names_and_verdicts():
    names = {"Pass/Fail": "PASS_FAIL", "score": "SCORE", "choices": "CHOICES", "CHOICE": "CHOICES", "float": "SCORE", "bool": "PASS_FAIL", "str_list": "CHOICES", "other": "SCORE", None: "SCORE"}
    assert {name: normalize_eval_output_type(name) for name in names} == names
    assert not any(map(selected_pass_fail_value, (False, "Failed", "fail", "false", 0, "0", "no")))
    assert all(map(selected_pass_fail_value, (True, None, "Passed", "true", 1)))


def test_the_marker_reads_the_counts_of_a_row():
    counts = {"pending_count": 1, "running_count": 2, "skipped_count": 1, "skipped_reason": "no input"}
    assert non_terminal_eval_marker(counts) == {"status": "skipped", "skipped_reason": "no input"}
    assert non_terminal_eval_marker({**counts, "skipped_count": 0}) == {"status": "running"}
    assert non_terminal_eval_marker({"pending_count": 1}) == {"status": "pending"}
    assert non_terminal_eval_marker({"status": "pending"}) is None


def test_only_a_complete_or_a_pending_graph_is_published(db, minutes):
    publishable = graph_dispatch.graph_payload_is_publishable
    graph = graph_dispatch.fetch_system_metric_graph_ch(analytics=db, project_id=uid("minutes"), filters=[DAY], interval="day", metric_id="traffic")
    pending = {"query_status": "pending", "query_complete": False, "query_sampled": False, "query_refreshing": True, "data": []}
    for allow_sampled in (True, False):
        for payload in (graph, [graph, graph], pending):
            assert publishable(payload, allow_sampled=allow_sampled)
        for payload in (
            graph_dispatch.degraded_graph_response("traffic", TimeoutError()),
            {**graph, "query_status": "sampled"},
            {**graph, "query_sampled": True},
            {**graph, "error": "x"},
            {**pending, "data": [1]},
            [graph, None],
            {"data": []},
        ):
            assert not publishable(payload, allow_sampled=allow_sampled)


# -- speed ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ALL_STATEMENTS)
def test_a_statement_keeps_the_columnar_form(name):
    """Any of these alone makes the server read every span whole."""
    sql, _ = ALL_STATEMENTS[name]("p")
    assert not re.search(r"\bspans\s+AS\s+\w+", sql), "a table alias"
    assert not re.search(r"\bs\.\w", sql), "a qualified column"
    for slow in ("ifNull(is_deleted", "sumKahan", "toDateTime(", " observation_type =", "ifNull(attributes["):
        assert slow not in sql, slow
    assert "is_deleted = 0" in sql


def test_the_statements_are_fast_on_many_spans(db):
    """What took 2 to 4 s on this many spans. The bound is far above the 5 to
    60 ms they take, so a busy machine passes, and far below the slow form."""
    project = uid("many")
    rows = [
        span("many", f"m{n // 5}", f"s{n % 5}", T0 + (n // 5) * 8 * S, parent="s0" if n % 5 else None, trace_session_id=uuid.UUID(int=n // 25 + 1), end_user_id=uuid.UUID(int=n // 250 + 1), model="gpt", cost=0.01, prompt_tokens=5, span_attributes={"region": "us"}, observation_type="llm" if n % 5 else "agent")
        for n in range(40_000)
    ]
    db.insert_rows("spans", rows)
    # Some rows of the other tests came without every column. Compaction puts
    # such a table back on the columnar path; production writers never leave it.
    db.command("OPTIMIZE TABLE spans FINAL")

    def best(statement):
        times = []
        for _ in range(3):
            begun = time.perf_counter()
            db.query(*statement)
            times.append(time.perf_counter() - begun)
        return min(times)

    # The control: the same count as the builders wrote it before.
    count, params = ALL_STATEMENTS["llm filter"](project)
    slow = best((count.replace("FROM spans WHERE", "FROM spans AS s WHERE"), params))
    taken = {name: best(build(project)) for name, build in ALL_STATEMENTS.items() if name not in {"agent graph", "traces", "trace count", "voice calls", "spans"}}
    print({name: round(seconds * 1000, 1) for name, seconds in taken.items()}, "aliased:", round(slow * 1000))
    assert taken["llm filter"] < slow / 10
    assert max(taken.values()) < slow, taken
