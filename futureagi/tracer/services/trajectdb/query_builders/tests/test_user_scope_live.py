"""One user's numbers never hold another's, and a filter always narrows.

Alice and Bob share a trace. Every number is worked out by hand.

    pytest --noconftest tracer/services/trajectdb/query_builders/tests/test_user_scope_live.py
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tracer.services.trajectdb import exact_graph_reads, graph_dispatch, session_graph
from tracer.services.trajectdb.query_builders import (
    AnnotationGraphQueryBuilder,
    EvalMetricsQueryBuilder,
    SessionAnalyticsQueryBuilder,
    SessionListQueryBuilder,
    SpanListQueryBuilder,
    TraceListQueryBuilder,
    UserDetailTimeSeriesQueryBuilderV2,
    UserListQueryBuilderV2,
    VoiceCallListQueryBuilder,
)
from tracer.services.trajectdb.query_builders.base import datetime_to_ns
from tracer.services.trajectdb.query_builders.filters import UnknownFilterColumnError
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb
from tracer.services.trajectdb.query_builders.tests.test_builder_regressions_live import (
    DAY,
    T0,
    H,
    M,
    S,
    known_user,
    mirrored,
    only,
    read,
    span,
    uid,
)
from tracer.services.trajectdb.query_builders.time_series import (
    graph_cost_coverage_series,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService

ALICE, ALICE_OLD, BOB, GONE, ELSEWHERE = (
    uuid.UUID(uid(name)) for name in ("alice", "alice-old", "bob", "gone", "elsewhere")
)
# The smallest old id stands for a merged user.
ONE, TWO = uuid.UUID(uid("s-one")), uuid.UUID(uid("s-two"))
P, OTHER = "scope", "scope-other"


def use(tokens, cost, **fields):
    return {"prompt_tokens": tokens, "completion_tokens": tokens, "cost": cost, **fields}


@pytest.fixture(scope="module")
def db():
    alice = {"trace_session_id": ONE, "end_user_id": ALICE}
    bob = {"trace_session_id": TWO, "end_user_id": BOB}
    agent = {"observation_type": "agent", "span_attributes": {"gen_ai.operation.name": "invoke_agent"}}
    unpriced = {"fi.cost.kind": "unknown"}
    spans = [
        # Shared: Alice's root and call, and a costly call of Bob in it.
        span(P, "both", "root", T0 + M, latency_ms=9000, observation_type="agent", span_attributes={"Plan": "Pro"}, **alice),
        span(P, "both", "call", T0 + 2 * M, parent="root", **use(10, 1.0), **alice),
        span(P, "both", "bobs", T0 + 2 * M, parent="root", status="ERROR", **use(1000, 100.0), **bob),
        # Written under Alice's old id, an hour later: an agent span repeats its
        # call, which is Bob's, and a guardrail runs.
        span(P, "agent", "run", T0 + H, latency_ms=3000, trace_session_id=ONE, end_user_id=ALICE_OLD, **use(5, 0.5), **agent),
        span(P, "agent", "call", T0 + H + S, parent="run", **use(5, 0.5), **bob),
        span(P, "agent", "guard", T0 + H + S, parent="run", observation_type="guardrail", status="ERROR", trace_session_id=ONE, end_user_id=ALICE_OLD),
        # A call without a known price, on the next day.
        span(P, "late", "root", T0 + 25 * H, end_user_id=ALICE, span_attributes=unpriced, **use(2, 0.0)),
        span(P, "bob", "root", T0 + 3 * M, span_attributes={"Plan": "free"}, **use(1000, 100.0), **bob),
        span(P, "gone", "root", T0 + 3 * M, end_user_id=GONE, **use(1, 7.0)),
        span(P, "nobody", "root", T0 + 3 * M, **use(1, 7.0)),
        span(OTHER, "summed", "run", T0 + 4 * M, called="pydantic_ai.agent.run", observation_type="agent", end_user_id=BOB, span_attributes={"fi.usage.contribution": "none"}, **use(5, 0.5)),
        span(OTHER, "summed", "call", T0 + 4 * M, parent="run", end_user_id=BOB, **use(5, 0.5)),
        span(OTHER, "theirs", "root", T0 + 3 * M, end_user_id=ALICE, **use(1, 7.0)),
    ]
    with trajectdb("scope") as client:
        client.insert_rows("spans", spans)
        client.insert_rows(
            "curated_end_users",
            [
                known_user(P, ALICE, "alice@example.com", version=2),
                known_user(P, ALICE_OLD, "alice-was"),
                known_user(P, BOB, "bob"),
                known_user(P, GONE, "gone"),
                known_user(P, ELSEWHERE, "elsewhere", organization="another"),
                known_user(OTHER, BOB, "bob"),
            ],
        )
        client.insert_rows("curated_end_users", [known_user(P, GONE, "gone", version=2, is_deleted=1)])
        client.insert_rows("end_user_id_remap", [{"old_id": str(ALICE_OLD), "new_id": str(ALICE), "project_id": uid(P), "version": 1}])
        client.insert_rows(
            "pg_tracer_eval_logger",
            [
                mirrored(T0 + 5 * M, custom_eval_config_id=uid("config"), trace_id=uid(trace), observation_span_id=f"{trace}-root", target_type="span", output_bool=passed, status="completed", error=False)
                for trace, passed in (("both", True), ("bob", False))
            ],
        )
        client.insert_rows(
            "pg_model_hub_score",
            [
                mirrored(T0 + 5 * M, label_id=uid("label"), trace_id=uid(trace), observation_span_id=f"{trace}-root", tracer_project_id=uid(P), value=json.dumps({"value": value}), annotator_id="a")
                for trace, value in (("both", 5), ("bob", 1))
            ],
        )
        yield client


TWO_DAYS = {"column_id": "start_time", "filter_config": {"filter_type": "datetime", "filter_op": "between", "filter_value": [T0.isoformat(), (T0 + timedelta(days=2)).isoformat()]}}


def detail(user, *filters, interval="day", organization="org"):
    return UserDetailTimeSeriesQueryBuilderV2(project_id=uid(P), organization_id=organization, end_user_id=str(user), filters=[TWO_DAYS, *filters], interval=interval)


def metrics(user, *filters, organization="org", **options):
    return UserListQueryBuilderV2(organization_id=organization, workspace_id="any", project_id=uid(P), filters=[TWO_DAYS, *filters], end_user_id=str(user), include_null_workspace=True, **options)


def buckets(db, builder):
    names = ("session_count", "trace_count", "cost", "input_tokens", "output_tokens", "known_cost_fact_count", "unknown_cost_fact_count")
    return [tuple(row[name] for name in names) for row in read(db, builder.build())]


@pytest.mark.parametrize("user", [ALICE, ALICE_OLD, str(ALICE).upper()])
def test_the_graph_of_a_user_is_that_users_alone(db, user):
    # Bob's calls cost 100.5 in the traces of Alice. Her agent span repeats his.
    assert buckets(db, detail(user)) == [(1, 2, 1.0, 10, 10, 1, 0), (0, 1, 0.0, 2, 2, 0, 1)]
    assert buckets(db, detail(user, interval="hour")) == [(1, 1, 1.0, 10, 10, 1, 0), (1, 1, 0.0, 0, 0, 0, 0), (0, 1, 0.0, 2, 2, 0, 1)]


def test_a_summary_that_says_so_is_left_out_once(db):
    builder = UserDetailTimeSeriesQueryBuilderV2(project_id=uid(OTHER), organization_id="org", end_user_id=str(BOB), filters=[TWO_DAYS])
    assert buckets(db, builder) == [(0, 1, 0.5, 5, 5, 1, 0)]


def test_the_two_graphs_add_up_to_what_both_used(db):
    assert buckets(db, detail(BOB)) == [(1, 3, 200.5, 2005, 2005, 3, 0)]


@pytest.mark.parametrize("user", [GONE, ELSEWHERE, uuid.uuid4(), "", "' OR 1=1 --", "\\' OR 1=1 --"])
def test_no_such_user_has_no_graph_and_no_metrics(db, user):
    assert buckets(db, detail(user)) == read(db, metrics(user).build()) == []


def test_a_user_is_not_shown_to_another_organization(db):
    assert buckets(db, detail(ALICE, organization="another")) == []
    assert read(db, metrics(ALICE, organization="another").build()) == []
    with pytest.raises(ValueError):
        UserListQueryBuilderV2(uid(P), end_user_id=str(ALICE))


def test_the_graph_fills_its_buckets_and_says_what_is_known(db):
    builder = detail(ALICE)
    rows = db.query(*builder.build()).as_dicts()
    assert (builder.start_date, builder.end_date) == (T0, T0 + timedelta(days=2))
    window = {"interval": "day", "start_date": T0, "end_date": T0 + timedelta(days=3)}
    series = builder.format_time_series(rows=[(r["time_bucket"], r["cost"]) for r in rows], columns=["time_bucket", "cost"], value_keys=["cost"], **window)
    assert series == [
        {"timestamp": "2026-12-01T00:00:00+00:00", "cost": 1.0},
        {"timestamp": "2026-12-02T00:00:00+00:00", "cost": 0.0},
        {"timestamp": "2026-12-03T00:00:00+00:00", "cost": 0},
    ]
    coverage = graph_cost_coverage_series(builder=builder, rows=rows, columns=list(rows[0]), **window)
    assert [(c["status"], c["known_subtotal"], c["known_fact_count"], c["unknown_fact_count"]) for c in coverage] == [("complete", 1.0, 1, 0), ("unknown", 0.0, 0, 1), ("complete", 0.0, 0, 0)]
    assert graph_cost_coverage_series(builder=builder, rows=[{"time_bucket": 1}], columns=["time_bucket"], **window) == []


def test_a_filter_narrows_the_graph_but_not_the_proof(db):
    # Only the agent span matches: it still repeats a call that does not.
    named = only("operation", "equals", "invoke_agent", col_type="SPAN_ATTRIBUTE", attribute_key="gen_ai.operation.name")
    assert buckets(db, detail(ALICE, named)) == [(1, 1, 0.0, 0, 0, 0, 0)]


@pytest.mark.parametrize("user", [ALICE, ALICE_OLD])
def test_the_metrics_of_a_user_are_that_users_alone(db, user):
    [row] = UserListQueryBuilderV2.format_rows(read(db, metrics(user).build()))["table"]
    assert row == {
        "user_id": "alice@example.com",
        "end_user_id": str(ALICE_OLD),
        "project_id": uid(P),
        "user_id_type": "email",
        "user_id_hash": "#alice@example.com",
        "activated_at": "2026-11-30T00:00:00+00:00",
        "last_active": (T0 + 25 * H + S).isoformat(),
        "total_cost": 1.0,
        "num_active_days": 2,
        "num_llm_calls": 2,
        "num_guardrails_triggered": 1,
        "num_traces_with_errors": 1,
        "num_sessions": 1,
        "num_traces": 3,
        "total_tokens": 24,
        "input_tokens": 12,
        "output_tokens": 12,
        # From her first span to the end of her last one in the session.
        "avg_session_duration": 3543.0,
        "avg_trace_latency": round((9000 + 3000 + 1000) / 3, 2),
        "cost_coverage": {"status": "partial", "known_subtotal": 1.0, "known_fact_count": 1, "unknown_fact_count": 1},
    }


def test_the_list_has_every_live_user_once(db):
    def names(*filters, **options):
        builder = UserListQueryBuilderV2(uid(P), organization_id="org", filters=[TWO_DAYS, *filters], **options)
        rows = read(db, builder.build())
        assert read(db, builder.build_count_query()) == [{"count": len(rows)}]
        assert all(row["total_count"] == len(rows) for row in rows)
        return [row["user_id"] for row in rows]

    assert names() == ["alice@example.com", "bob"]
    assert names(sort_params=[{"column_id": "num_traces", "direction": "asc"}, {"column_id": "tokens", "direction": "desc"}]) == ["bob", "alice@example.com"]
    assert names(search="ALICE") == ["alice@example.com"]
    assert names(only("total_tokens", "greater_than", 100)) == ["bob"]
    # A price that is not known is not a number to compare.
    assert names(only("total_cost", "less_than", 1000)) == ["bob"]
    assert names(only("user_id", "contains", "OB")) == ["bob"]
    assert names(only("guardrail", "equals", "x", col_type="SPAN_ATTRIBUTE")) == []
    with pytest.raises(UnknownFilterColumnError):
        names(sort_params=[{"column_id": "nothing"}])


def test_an_argument_a_builder_does_not_take_is_an_error(db):
    """``end_user_id`` was dropped in silence, and the read was of everybody."""
    for builder in (TraceListQueryBuilder, SessionListQueryBuilder, VoiceCallListQueryBuilder):
        with pytest.raises(TypeError, match="does not take end_user_id"):
            builder(uid(P), end_user_id=str(ALICE))


def test_session_analytics_keep_to_the_user(db):
    def analytics(**options):
        return SessionAnalyticsQueryBuilder(uid(P), filters=[TWO_DAYS], **options)

    for named in (ALICE, ALICE_OLD):
        [row] = read(db, analytics().build_user_stats_query(str(named)))
        assert (row["session_count"], row["trace_count"], row["total_cost"]) == (1, 3, 1.5)
        spans = read(db, analytics(end_user_ids=[str(named)]).build_session_navigation_query())
        assert {row["span_id"] for row in spans} == {"both-root", "both-call", "agent-run", "agent-guard"}
    assert read(db, analytics().build_user_stats_query(str(uuid.uuid4()))) == []
    assert len(read(db, analytics().build_session_navigation_query())) == 7


# -- filters on candidates ---------------------------------------------------------------


def test_a_match_query_returns_only_the_spans_that_match(db):
    def matches(ids, *filters, full=False, **options):
        builder = SpanListQueryBuilder(uid(P), filters=list(filters), **options)
        return {row["id"] for row in read(db, builder.build_filter_match_query(ids, candidate_full_state=full))}

    everyone = ["both-root", "both-call", "both-bobs", "bob-root", "late-root", "theirs-root"]
    assert matches(everyone, TWO_DAYS) == set(everyone) - {"theirs-root"}
    assert matches(everyone, DAY) == {"both-root", "both-call", "both-bobs", "bob-root"}
    assert matches(everyone, DAY, only("status", "equals", "error")) == {"both-bobs"}
    assert matches(everyone, DAY, only("Plan", "equals", "pro", col_type="SPAN_ATTRIBUTE")) == {"both-root"}
    assert matches(everyone, DAY, only("name", "equals", "nothing")) == set()
    assert matches(["both-root"], DAY, only("status", "equals", "ERROR")) == set()
    assert matches(everyone, DAY, end_user_id=str(ALICE_OLD)) == {"both-root", "both-call"}
    for named in ("alice@example.com", str(ALICE), str(ALICE_OLD)):
        assert matches([*everyone, "agent-run"], TWO_DAYS, only("user_id", "equals", named)) == {"both-root", "both-call", "late-root", "agent-run"}
    assert matches(everyone, TWO_DAYS, only("user_id", "not_equals", "bob")) == {"both-root", "both-call", "late-root"}
    judged, unjudged = only("has_eval", "equals", True), only("has_eval", "equals", False)
    ours = {"eval_config_ids": [uid("config")]}
    assert matches(everyone, TWO_DAYS, judged, **ours) == {"both-root", "both-call", "both-bobs", "bob-root"}
    assert matches(everyone, TWO_DAYS, unjudged, **ours) == {"late-root"}
    # The eval table names no project: another customer's eval is not one of ours.
    for others in ({"eval_config_ids": [uid("theirs")]}, {"eval_config_ids": []}):
        assert matches(everyone, TWO_DAYS, judged, **others) == set()
    with pytest.raises(UnknownFilterColumnError, match="eval configs"):
        matches(everyone, TWO_DAYS, judged)
    assert SpanListQueryBuilder(uid(P), filters=[DAY]).build_filter_match_query([]) == ("", {})
    # A named span is that of its trace.
    rows = [{"trace_id": uid("both"), "id": "both-root"}, {"trace_id": uid("both"), "id": "bob-root"}]
    again = SpanListQueryBuilder(uid(P), filters=[DAY]).build_filter_match_query_from_seed_rows(rows)
    assert [row["id"] for row in read(db, again)] == ["both-root"]


def test_a_match_query_returns_only_the_sessions_that_match(db):
    def matches(*filters, ids=(ONE, TWO), full=False):
        builder = SessionListQueryBuilder(uid(P), filters=list(filters))
        listed = {row["session_id"] for row in read(db, SessionListQueryBuilder(uid(P), filters=list(filters)).build())}
        rows = read(db, builder.build_filter_match_query([str(one).upper() for one in ids], candidate_full_state=full))
        found = {row["session_id"] for row in rows}
        assert found == listed & set(map(str, ids)) and all(row["id"] == row["session_id"] for row in rows)
        return found

    one, two = str(ONE), str(TWO)
    assert matches(TWO_DAYS) == {one, two}
    assert matches(TWO_DAYS, ids=[ONE]) == {one}
    assert matches(TWO_DAYS, only("Plan", "equals", "free", col_type="SPAN_ATTRIBUTE")) == {two}
    assert matches(TWO_DAYS, only("Plan", "equals", "none", col_type="SPAN_ATTRIBUTE")) == set()
    # Two filters hold for two different spans of a session.
    held = (only("Plan", "equals", "pro", col_type="SPAN_ATTRIBUTE"), only("observation_type", "equals", "guardrail"))
    assert matches(TWO_DAYS, *held) == {one}
    assert matches(TWO_DAYS, only("total_tokens", "greater_than", 100)) == {two}
    assert matches(TWO_DAYS, only("num_traces", "equals", 2)) == {one}
    assert matches(TWO_DAYS, only("user_id", "equals", "bob")) == {two}
    [whole] = read(db, SessionListQueryBuilder(uid(P), filters=[TWO_DAYS, held[0]]).build())
    assert (whole["num_spans"], whole["num_traces"]) == (4, 2)  # of all its spans, not of one
    # Without a time of its own the whole session is judged, however old.
    old = SessionListQueryBuilder(uid(P), filters=[])
    assert len(read(db, old.build_filter_match_query([one], candidate_full_state=True))) == 1


@pytest.mark.parametrize("builder", [SpanListQueryBuilder, SessionListQueryBuilder])
def test_seed_pages_go_on_from_a_cursor_within_their_slice(db, builder):
    def page(filters=(), **options):
        return read(db, builder(uid(P), filters=[TWO_DAYS, *filters]).build_filter_seed_page(**options))

    whole = page(limit=50)
    assert len(whole) == (10 if builder is SpanListQueryBuilder else 2)
    walked, cursor = [], {}
    while rows := page(limit=1, **cursor):
        walked += rows
        cursor = {"before_start_time": rows[-1]["start_ns"], "before_id": rows[-1]["id"]}
    assert walked == whole
    first = page(slice_start=T0, slice_end=T0 + 2 * M, limit=50)
    assert first and all(datetime_to_ns(T0) <= row["start_ns"] < datetime_to_ns(T0 + 2 * M) for row in first)
    assert page([only("Plan", "equals", "none", col_type="SPAN_ATTRIBUTE")], limit=50) == []
    with pytest.raises(ValueError):
        page(before_id="x")


# -- graphs ---------------------------------------------------------------------------------


@pytest.mark.parametrize("window", [DAY, TWO_DAYS])  # with and without a span that has no session
@pytest.mark.parametrize("observed", ["trace", "span"])
def test_the_eval_and_annotation_graphs_keep_to_the_chosen_user(db, observed, window):
    def evals(*filters):
        builder = EvalMetricsQueryBuilder(uid("config"), uid(P), interval="day", eval_output_type="Pass/Fail", filters=[window, *filters], observe_type=observed)
        return [(row["value"], row["sample_count"]) for row in read(db, builder.build())]

    def notes(*filters):
        builder = AnnotationGraphQueryBuilder(uid(P), uid("label"), filters=[window, *filters], observe_type=observed)
        return [(row["value"], row["count"]) for row in read(db, builder.build())]

    alice = only("user_id", "equals", "alice@example.com")
    assert (evals(), notes()) == ([(50.0, 2)], [(3.0, 2)])
    assert (evals(alice), notes(alice)) == ([(100.0, 1)], [(5.0, 1)])
    free = only("Plan", "equals", "free", col_type="SPAN_ATTRIBUTE")
    assert (evals(free), notes(free)) == ([(0.0, 1)], [(1.0, 1)])
    assert (evals(alice, free), notes(alice, free)) == ([], [])


def test_an_annotation_label_the_project_does_not_have(db, monkeypatch):
    from django.core.exceptions import ObjectDoesNotExist

    label = SimpleNamespace(id=uuid.UUID(uid("label")), name="Stars", type="star")
    asked = []

    class Labels:
        def get(self, id):
            if id != label.id:
                raise ObjectDoesNotExist
            return label

    def labels_of(project_id):
        asked.append(project_id)
        return Labels()

    monkeypatch.setattr("tracer.utils.helper.get_annotation_labels_for_project", labels_of)

    def graph(**config):
        return graph_dispatch.fetch_annotation_graph_ch(analytics=TrajectDbQueryService(db), project_id=uid(P), filters=[TWO_DAYS], interval="day", req_data_config=config, observe_type="trace")

    refused = graph_dispatch.AnnotationLabelNotAvailableError
    assert refused is exact_graph_reads.AnnotationLabelNotAvailableError
    assert issubclass(refused, ValueError)
    for config in ({}, {"id": None}, {"id": "stars"}, {"id": str(uuid.uuid4())}, {"id": "\\' OR 1=1"}):
        with pytest.raises(refused):
            graph(**config)
    found = graph(id=uid("label"), output_type="bool")
    assert (found["name"], asked) == ("Stars", [uid(P)] * 2)
    assert graph_dispatch.graph_payload_is_publishable(found, allow_sampled=False)
    assert found["data"] == [
        {"timestamp": "2026-12-01T00:00:00+00:00", "value": 3.0, "primary_traffic": 2},
        {"timestamp": "2026-12-02T00:00:00+00:00", "value": 0, "primary_traffic": 0},
    ]


def test_a_session_graph_draws_the_metric_it_is_asked_for(db):
    def graph(metric=None, *filters, **config):
        config = {"type": "SYSTEM_METRIC", **({"id": metric} if metric else {}), **config}
        found = session_graph.fetch_session_graph_ch(analytics=TrajectDbQueryService(db), project_id=uid(P), filters=[TWO_DAYS, *filters], interval="day", req_data_config=config)
        assert graph_dispatch.graph_payload_is_publishable(found, allow_sampled=False)
        assert [point["primary_traffic"] for point in found["data"]][1:] == [0]
        return found["metric_name"], found["data"][0]["value"]

    assert graph() == graph("sessions") == ("session_count", 2)
    assert graph("input_tokens", only("session_id", "equals", str(TWO))) == ("input_tokens", 2005)
    assert graph("error_rate") == ("error_rate", 100.0)
    assert graph("avg_traces_per_session") == ("avg_traces_per_session", 2.5)
    assert graph("duration", only("session_id", "equals", str(ONE))) == ("avg_duration", 3543.0)
    for wrong in ({"metric": "nothing"}, {"metric": "sessions", "type": "OTHER"}):
        with pytest.raises(ValueError):
            graph(**wrong)
