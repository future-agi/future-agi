"""The charts and graphs as the API publishes them: right numbers, in the shape
its serializers describe.

    pytest --noconftest tracer/services/trajectdb/query_builders/tests/test_graph_contract_live.py
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import django
import pytest

django.setup()

from tracer.serializers.filters import ObserveGraphDataResultSerializer  # noqa: E402
from tracer.serializers.trace import TraceAgentGraphResultSerializer  # noqa: E402
from tracer.services.read_deadlines import (  # noqa: E402
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb import (  # noqa: E402
    exact_graph_reads,
    graph_dispatch,
    session_graph,
)
from tracer.services.trajectdb.query_builders import (  # noqa: E402
    AgentGraphQueryBuilder,
    TimeSeriesQueryBuilder,
    trace_view_helpers,
    voice_call_list,
)
from tracer.services.trajectdb.query_builders.tests.test_builder_regressions_live import (  # noqa: E402
    DAY,
    T0,
    H,
    M,
    S,
    only,
    read,
    span,
    uid,
)
from tracer.services.trajectdb.query_builders.tests.test_user_scope_live import (  # noqa: E402, F401
    ALICE,
    ALICE_OLD,
    BOB,
    ONE,
    TWO_DAYS,
    P,
    db,
    use,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService  # noqa: E402

NAMED_ALICE = only("user_id", "equals", str(ALICE_OLD))


def eval_config(project_id, config_id):
    template = SimpleNamespace(config={"output": "Pass/Fail"}, choices=[])
    return SimpleNamespace(id=config_id, name="Polite", eval_template=template)


def points(graph, kind=ObserveGraphDataResultSerializer):
    """The graph's ``(value, traffic)``, once the serializer takes all of it."""
    checked = kind(data=graph)
    assert checked.is_valid(), checked.errors
    assert graph_dispatch.graph_payload_is_publishable(graph, allow_sampled=False)
    assert [point["timestamp"] for point in graph["data"]] == ["2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"]
    return [(point["value"], point["primary_traffic"]) for point in graph["data"]]


def common(db, *filters):
    return {"analytics": TrajectDbQueryService(db), "project_id": uid(P), "filters": [TWO_DAYS, *filters], "interval": "day"}


# -- system metrics ----------------------------------------------------------------------


def test_a_system_metric_is_drawn_beside_the_trace_and_the_span_list(db):
    def graph(metric, *filters, observed="trace"):
        found = graph_dispatch.fetch_system_metric_graph_ch(**common(db, *filters), metric_id=metric, observe_type=observed)
        assert found["metric_name"] == metric
        return points(found)

    # Five traces of nine spans on the first day and one of one on the second. The
    # bars count what the list beside the chart lists, the rate is of the spans.
    assert graph("traffic") == [(5, 5), (1, 1)]
    assert graph("traffic", observed="span") == [(9, 9), (1, 1)]
    assert graph("tokens")[1] == (4, 1)
    assert graph("error_rate")[0] == (pytest.approx(200 / 9), 5)
    assert graph("nothing") == graph("latency")
    assert graph("time_to_first_token") == [(None, 5), (None, 1)]
    # A trace list with one of her spans shows the trace, the span list the span.
    pro = only("Plan", "equals", "pro", col_type="SPAN_ATTRIBUTE", filter_type="text")
    assert graph("traffic", pro) == [(1, 1), (0, 0)]
    assert graph("traffic", pro, observed="span") == [(1, 1), (0, 0)]
    assert graph("tokens", pro) == [(2020, 1), (0, 0)]
    assert graph("tokens", pro, observed="span") == [(0, 1), (0, 0)]
    charts = graph_dispatch.fetch_all_system_metrics_ch(**common(db))
    assert [point["value"] for point in charts["tokens"]] == [4034, 4]
    assert charts["query_status"] == "complete"


def test_the_default_charts_leave_simulations_out(db):
    """Every trace and voice chart carries one of these private filters."""
    mark = {"fi.simulator.call_execution_id": uid("call")}
    call = {"observation_type": "conversation"}
    db.insert_rows("spans", [
        span("sim", "real", "root", **call), span("sim", "real", "turn", parent="root"),
        span("sim", "robot", "root", span_attributes=mark, **call), span("sim", "robot", "turn", parent="root"),
        # Marked below its root: a simulation, but not a simulated call.
        span("sim", "below", "root", **call), span("sim", "below", "turn", parent="root", span_attributes=mark),
        span("sim-other", "real", "root", span_attributes=mark, **call),
    ])

    def drawn(*filters):
        """The spans, and the traces (calls) the chart's bars count: two spans each."""
        [row] = read(db, TimeSeriesQueryBuilder(uid("sim"), [DAY, *filters]).build()) or [{"traffic_count": 0}]
        chart = graph_dispatch.fetch_system_metric_graph_ch(analytics=TrajectDbQueryService(db), project_id=uid("sim"), filters=[DAY, *filters], interval="day", metric_id="traffic")
        return row["traffic_count"], chart["data"][0]["value"]

    helpers = trace_view_helpers
    assert drawn() == (6, 3)
    assert drawn(helpers.TRACE_SIMULATION_EXCLUSION_FILTER) == (2, 1)
    assert drawn(helpers.TRACE_SIMULATION_ONLY_FILTER) == (4, 2)
    assert drawn(helpers.VOICE_CALL_SIMULATOR_EXCLUSION_FILTER) == (4, 2)
    assert drawn(helpers.VOICE_CALL_SIMULATOR_ONLY_FILTER) == (2, 1)


def test_the_voice_filters_are_the_call_lists_own():
    for name in ("VOICE_CALL_SIMULATOR_EXCLUSION_FILTER", "VOICE_CALL_SIMULATOR_ONLY_FILTER", "VOICE_CALL_ROOT_FILTER"):
        assert getattr(voice_call_list, name) == getattr(trace_view_helpers, name), name
    from tracer.services.simulator_phones import SIMULATOR_PHONE_NUMBERS

    assert voice_call_list.VAPI_PHONE_NUMBERS == SIMULATOR_PHONE_NUMBERS
    marked = {"fi.simulator.call_execution_id": "x"}
    assert voice_call_list.VoiceCallListQueryBuilder.is_simulator_call({}, "vapi", span_attributes=marked)
    assert not voice_call_list.VoiceCallListQueryBuilder.is_simulator_call({}, "vapi", span_attributes={})


# -- evals, annotations and users ---------------------------------------------------------


@pytest.fixture
def configured(monkeypatch):
    label = SimpleNamespace(id=uuid.UUID(uid("label")), name="Stars", type="star")
    monkeypatch.setattr(graph_dispatch, "annotation_label_of_project", lambda *_: label)
    monkeypatch.setattr(graph_dispatch, "eval_config_of_project", eval_config)


@pytest.mark.parametrize("context", ["trace", "user", "session"])
def test_an_eval_or_annotation_graph_keeps_to_the_list_beside_it(db, configured, context):
    def drawn(*filters, observed="trace", **config):
        request = {**common(db, *filters), "observe_type": observed, "aggregation_context": context, "organization_id": "org"}
        evals = graph_dispatch.fetch_eval_graph_ch(**request, req_data_config={"id": uid("config"), **config})
        notes = graph_dispatch.fetch_annotation_graph_ch(**request, req_data_config={"id": uid("label")})
        assert (evals["name"], notes["name"]) == ("Polite", "Stars")
        return points(evals)[0], points(notes)[0]

    assert drawn() == ((50.0, 2), (3.0, 2))
    assert drawn(value="Failed")[0] == (50.0, 2)
    if context == "session":
        only_one = only("session_id", "equals", str(ONE))
        assert drawn(only_one) == ((100.0, 1), (5.0, 1))
        return
    field = "end_user_id" if context == "user" else "user_id"
    alice = only(field, "equals", str(ALICE), **({} if context == "user" else {"col_type": "SYSTEM_METRIC", "filter_type": "text"}))
    if context == "user":
        assert drawn(alice) == ((100.0, 1), (5.0, 1))
        assert drawn(alice, value="Failed")[0] == (0.0, 1)
        bob = only("end_user_id", "equals", str(BOB))  # his ids were never merged
        assert drawn(bob) == ((50.0, 2), (3.0, 2))
        # A total of the user's own, which no span has.
        assert drawn(only("num_traces", "greater_than", 5, filter_type="number")) == ((None, 0), (0, 0))
        return
    free = only("Plan", "equals", "free", col_type="SPAN_ATTRIBUTE", filter_type="text")
    assert drawn(free) == drawn(free, observed="span") == ((0.0, 1), (1.0, 1))


def test_the_user_graph_counts_the_users_the_list_shows(db):
    def graph(metric, *filters):
        found = graph_dispatch.fetch_user_system_metric_graph_ch(**common(db, *filters), metric_id=metric, organization_id="org")
        assert found["metric_name"] == metric
        return points(found)

    assert graph("active_users") == [(2, 2), (1, 1)]  # neither the deleted user nor nobody
    assert graph("total_cost") == [(201.5, 2), (0, 1)]
    assert graph("latency")[1] == (1000.0, 1)
    alice = only("end_user_id", "equals", str(ALICE))
    assert graph("total_cost", alice) == [(1.0, 1), (0, 1)]
    assert graph("tokens", alice) == [(20, 1), (4, 1)]
    assert graph("active_users", only("total_tokens", "greater_than", 1000, filter_type="number")) == [(1, 1), (0, 0)]
    assert graph("avg_traces_per_user", alice) == [(2.0, 1), (1.0, 1)]


def test_a_session_graph_draws_its_own_metric(db, configured):
    found = session_graph.fetch_session_graph_ch(**common(db), req_data_config={"type": "SYSTEM_METRIC", "id": "session_count"})
    assert points(found) == [(2, 2), (0, 0)]
    evals = session_graph.fetch_session_graph_ch(**common(db, only("session_id", "equals", str(ONE))), req_data_config={"type": "EVAL", "id": uid("config")})
    assert points(evals)[0] == (100.0, 1)


# -- the agent graph ----------------------------------------------------------------------


def test_the_agent_graph_joins_kinds_of_spans_not_spans(db):
    tool, planner = {"observation_type": "tool"}, {"observation_type": "agent"}
    rows = []
    for trace in ("g1", "g2"):
        rows += [
            span("graph", trace, "plan", T0 + M, latency_ms=20_000, **planner),
            span("graph", trace, "a", T0 + M + S, parent="plan", called="search", **tool, **use(1, 0.5)),
            span("graph", trace, "b", T0 + M + 3 * S, parent="plan", called="search", status="ERROR", **tool),
            # Starts while the one before still runs.
            span("graph", trace, "c", T0 + M + 3 * S + S / 2, parent="plan", called="", latency_ms=500),
            # Its parent was never sent.
            span("graph", trace, "lost", T0 + M + 9 * S, parent="missing", called="lost", **tool),
        ]
    db.insert_rows("spans", rows)
    request = {"analytics": TrajectDbQueryService(db), "project_id": uid("graph"), "observe_type": "trace"}
    graph = graph_dispatch.fetch_agent_graph_ch(**request, filters=[DAY])
    checked = TraceAgentGraphResultSerializer(data=graph)
    assert checked.is_valid(), checked.errors
    assert set(graph) <= set(checked.fields) | {"query_exact"}
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert {key: (node["name"], node["type"], node["span_count"], node["trace_count"]) for key, node in nodes.items()} == {
        "agent:plan": ("plan", "agent", 2, 2), "tool:search": ("search", "tool", 4, 2),
        "llm:": ("(unnamed)", "llm", 2, 2), "tool:lost": ("lost", "tool", 2, 2),
    }
    search = nodes["tool:search"]
    assert (search["error_count"], search["total_tokens"], search["total_cost"], search["avg_latency_ms"]) == (2, 4, 1.0, 1000.0)
    assert {(e["source"], e["target"], e["transition_count"], e["trace_count"]) for e in graph["edges"]} == {("agent:plan", "tool:search", 4, 2), ("agent:plan", "llm:", 2, 2)}
    [step] = graph["path_edges"]
    assert (step["source"], step["target"], step["transition_count"], step["is_self_loop"]) == ("tool:search", "tool:search", 2, True)
    assert (graph["graph_collapsed"], graph["omitted_node_count"], graph["path_ordering_basis"]) == (False, 0, "observed_start_order")
    failed = [DAY, only("status", "equals", "ERROR", filter_type="text", col_type="SYSTEM_METRIC")]
    for observed in ("trace", "span"):
        whole = graph_dispatch.fetch_agent_graph_ch(**{**request, "observe_type": observed}, filters=failed)
        assert sum(node["span_count"] for node in whole["nodes"]) in {0, 10}


def test_the_agent_graph_draws_the_smallest_nodes_as_one(db):
    rows = [span("wide", "w", "root", T0 + M, called="root", latency_ms=600_000)]
    rows += [span("wide", "w", f"n{i:02}", T0 + M + 2 * i * S, parent="root", observation_type="tool", **use(1, 0.1)) for i in range(70)]
    rows += [span("wide", "w", f"m{i}", T0 + H + 2 * i * S, parent="root", called="often", observation_type="tool") for i in range(3)]
    db.insert_rows("spans", rows)
    builder = AgentGraphQueryBuilder(uid("wide"), [DAY])
    graph = builder.format_result(read(db, builder.build()))
    checked = TraceAgentGraphResultSerializer(data=graph)
    assert checked.is_valid(), checked.errors
    assert (len(graph["nodes"]), graph["graph_collapsed"], graph["omitted_node_count"]) == (64, True, 9)
    [other] = [node for node in graph["nodes"] if node.get("is_aggregate")]
    assert (other["name"], other["type"], other["span_count"], other["member_count"], other["trace_count"]) == ("Other nodes", "aggregate", 9, 9, None)
    assert sum(node["span_count"] for node in graph["nodes"]) == 74
    assert sum(edge["transition_count"] for edge in graph["edges"]) == 73
    assert sum(edge["transition_count"] for edge in graph["path_edges"]) == 72
    assert sum(node["total_tokens"] for node in graph["nodes"]) == 140


# -- time limits --------------------------------------------------------------------------


class Slow(TrajectDbQueryService):
    """Records what each read is allowed, and answers nothing."""

    def __init__(self, client):
        super().__init__(client)
        self.allowed = set()

    def execute(self, sql, params=None, *, deadline=None, timeout_ms=None, **options):
        self.allowed.add(round(self.client._budget_seconds(deadline, timeout_ms and timeout_ms / 1000)))
        return super().execute(sql, params, deadline=deadline, timeout_ms=timeout_ms, **options)


@pytest.mark.parametrize("read_graph", ["system", "agent", "all", "eval", "annotation", "user", "session"])
def test_a_background_graph_has_the_time_its_worker_gives(db, monkeypatch, read_graph):
    label = SimpleNamespace(id=uuid.UUID(uid("label")), name="Stars", type="star")
    monkeypatch.setattr(graph_dispatch, "annotation_label_of_project", lambda *_: label)
    monkeypatch.setattr(graph_dispatch, "eval_config_of_project", eval_config)
    config = {"req_data_config": {"id": uid("config")}, "observe_type": "trace", "interval": "day"}
    call, options = {
        "system": (exact_graph_reads.read_exact_system_graph, {"interval": "day", "metric_id": "cost", "observe_type": "trace"}),
        "agent": (exact_graph_reads.read_exact_agent_graph, {}),
        "all": (exact_graph_reads.read_exact_all_system_metrics, {"interval": "day"}),
        "eval": (exact_graph_reads.read_exact_eval_graph, config),
        "annotation": (exact_graph_reads.read_exact_annotation_graph, config),
        "user": (exact_graph_reads.read_exact_user_system_graph, {"interval": "day", "metric_id": "active_users"}),
        "session": (exact_graph_reads.read_exact_session_system_graph, {"interval": "day", "metric_id": "error_rate"}),
    }[read_graph]
    # The client's own default is far below what a background read may take.
    monkeypatch.setattr(db, "timeout_seconds", 10.0)
    service = Slow(db)
    common = {"analytics": service, "project_id": uid(P), "filters": [TWO_DAYS], **options}
    for given, allowed in (
        ({}, {5}),
        ({"timeout_ms": 180_000}, {180}),
        ({"deadline": ReadDeadline.start(180_000)}, {180}),
        ({"deadline": ReadDeadline.start(180_000), "timeout_ms": 60_000}, {60}),
    ):
        service.allowed.clear()
        call(**common, **given)
        assert service.allowed == allowed, given
    with pytest.raises(ReadDeadlineExceeded):
        call(**common, deadline=ReadDeadline.start(1))
    if read_graph == "session":
        assert call(**common)["metric_name"] == "error_rate"
