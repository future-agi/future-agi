"""Sessions, Users, dashboards, charts, monitors, run summary and Error Feed:
what a review of the TrajectDB port found wrong, on a real TrajectDB.

Every fix is asked for where it failed: the graph dispatch the views call, the
run-summary service, the user detail view, the feed and monitor views. Every
number is worked out from the seed below. PostgreSQL is stood in for (which eval
config, which label, which topic), so the scoping reads there are not proven here.

    pytest --noconftest -p no:django tracer/services/trajectdb/tests/test_w5_sessions_dashboards_fixes_live.py

The server is started here on 127.0.0.1:14483 (``TRAJECTDB_W5_DASH_PORT``) with
its data in /tmp/fagi-w5-dash, and is killed with its data at the end.
"""

# ruff: noqa: E402 - Django is set up before the imports that need it
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.topics import observe_filter
from tracer.services.trajectdb import graph_dispatch, session_graph
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbQueryError,
)
from tracer.services.trajectdb.query_builders import dashboard_view_helpers as boards
from tracer.services.trajectdb.query_builders import graph_charts
from tracer.services.trajectdb.query_builders import session_user_view_helpers as h
from tracer.services.trajectdb.query_builders import trace_view_helpers as lists
from tracer.services.trajectdb.query_builders.trace_view_helpers import (
    TRACE_SIMULATION_EXCLUSION_FILTER,
    VOICE_CALL_ROOT_FILTER,
    VOICE_CALL_SIMULATOR_EXCLUSION_FILTER,
)
from tracer.services.trajectdb.query_builders.user_time_series import (
    UserDetailTimeSeriesQueryBuilder,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row
from tracer.services.trajectdb.writers.dimensions import CuratedEndUser, end_user_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W5_DASH_PORT", "14483"))
DATA = Path("/tmp/fagi-w5-dash" + ("" if PORT == 14483 else f"-{PORT}"))

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
S, H, DAY = timedelta(seconds=1), timedelta(hours=1), timedelta(days=1)
DAYS = ["2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"]


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"w5-dash/{name}"))


ORG, OTHER_ORG = uid("org"), uid("other-org")
A, VOICE, OTHER = uid("project"), uid("voice"), uid("other-project")
T1, T2, T3, T4 = (uid(f"trace-{n}") for n in range(1, 5))
# One session and one user were merged: spans hold both ids, and the smallest
# old one stands for them. Only the old id of the user has a stored name.
S1, S1_NEW, S2 = uid("s1"), uid("s1-new"), uid("s2")
U1, U1_NEW, U2 = uid("u1"), uid("u1-new"), uid("u2")
CONFIG, FOREIGN_CONFIG, LABEL = uid("config"), uid("foreign-config"), uid("label")
ANN, BEN = uid("ann"), uid("ben")


# -- the server ------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _server():
    """A TrajectDB of our own; only the process started here is killed."""
    if DATA.exists():
        pytest.fail(f"{DATA} already exists; another run may own it")
    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            pytest.fail(f"port {PORT} is in use; set TRAJECTDB_W5_DASH_PORT")
    DATA.mkdir()
    log = DATA / "server.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(DATA / "db")]
            + ["--bind", f"127.0.0.1:{PORT}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{PORT}", timeout_seconds=20)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
            try:
                client.select_one()
                break
            except TrajectDbError:
                time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        assert apply_schema(["--url", f"http://127.0.0.1:{PORT}"]) == 0
        yield client
    finally:
        client.close()
        process.kill()
        process.wait()
        shutil.rmtree(DATA, ignore_errors=True)


# -- the seed ----------------------------------------------------------------------


def span(project: str, trace: str, name: str, at: datetime, took_ms: int = 1000, **fields: Any):
    """A span as the collector stores it: without the name of its trace."""
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": project,
        "org_id": ORG,
        "trace_id": trace,
        "id": f"{trace[:8]}-{name}",
        "name": name,
        "observation_type": "chain",
        "start_time": at,
        "end_time": at + timedelta(milliseconds=took_ms),
        "latency_ms": took_ms,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        **fields,
    }


def _spans() -> list[dict[str, Any]]:
    one = {"trace_session_id": S1, "end_user_id": U1}
    new = {"trace_session_id": S1_NEW, "end_user_id": U1_NEW}
    two = {"trace_session_id": S2, "end_user_id": U2}
    root = {1: f"{T1[:8]}-checkout", 2: f"{T2[:8]}-refund", 3: f"{T3[:8]}-checkout"}
    llm = {"observation_type": "llm", "prompt_tokens": 10, "completion_tokens": 5}
    calls = []
    for n in range(3):
        # Three calls of a minute, one of them failed; each has three short turns.
        call = uid(f"call-{n}")
        calls.append(span(
            VOICE, call, "call", T0 + n * H, 60_000, observation_type="conversation",
            status="ERROR" if n == 0 else "OK", cost=0.5,
            span_attributes={"call.talk_ratio": 3} if n else {},
        ))  # fmt: skip
        calls += [
            span(VOICE, call, f"turn-{t}", T0 + n * H + t * S, 200, cost=0.1,
                 parent_span_id=f"{call[:8]}-call")
            for t in range(1, 4)
        ]  # fmt: skip
    simulated = uid("call-simulated")
    calls.append(span(VOICE, simulated, "call", T0, 5_000, observation_type="conversation",
                      span_attributes={"fi.simulator.call_execution_id": uid("run")}))  # fmt: skip
    return [
        # Day one: a trace of three spans and one of two, in the merged session.
        span(A, T1, "checkout", T0, 4000, **one,
             span_attributes={"tier": "gold", "labels": ["red", "blue"]}),
        span(A, T1, "ask", T0 + S, parent_span_id=root[1], model="gpt-x", cost=0.25,
             prompt_version_id=uid("our-version"), prompt_label_id=uid("our-label"), **llm, **one),
        span(A, T1, "search", T0 + 2 * S, parent_span_id=root[1], status="ERROR", **one),
        span(A, T2, "refund", T0 + H, 2000, **new),
        span(A, T2, "ask", T0 + H + S, parent_span_id=root[2], model="gpt-y", cost=0.5,
             prompt_version_id=uid("their-version"), prompt_label_id=uid("their-label"), **llm, **new),
        # It starts on day one and has a span on day two, where no trace starts
        # but the last one, which is in no session and of nobody.
        span(A, T3, "checkout", T0 + 13 * H, 3000, **two, span_attributes={"tier": "silver"}),
        span(A, T3, "late", T0 + DAY, parent_span_id=root[3], **two),
        span(A, T4, "alone", T0 + DAY + H, 1000),
        *calls,
        span(OTHER, uid("foreign"), "checkout", T0, 9000, trace_session_id=S1, end_user_id=U1,
             status="ERROR", cost=99.0, span_attributes={"labels": ["red"]}),
    ]  # fmt: skip


def _mirrored(**fields: Any) -> dict[str, Any]:
    return {"id": str(uuid.uuid4()), "deleted": False, "_peerdb_version": 1, **fields}


@pytest.fixture(scope="module")
def client():
    with _server() as client:
        now = epoch_ns(T0 + 2 * DAY)
        client.insert_rows("spans", [span_row(s, ingested_at_ns=now) for s in _spans()])
        client.insert_rows("trace_session_id_remap",
            [{"old_id": S1, "new_id": S1_NEW, "project_id": A, "version": 1}])  # fmt: skip
        client.insert_rows("end_user_id_remap",
            [{"old_id": U1, "new_id": U1_NEW, "project_id": A, "version": 1}])  # fmt: skip
        client.insert_rows("curated_end_users", [
            end_user_row(CuratedEndUser(p, u, ORG, name, "email", "h"), version_ns=5, first_seen=T0)
            for p, u, name in ((A, U1, "alice"), (A, U2, "bob"), (OTHER, U1, "mallory"))
        ])  # fmt: skip
        done = {"created_at": "2026-12-01 23:30:00+00", "status": "completed", "error": False,
                "target_type": "span", "custom_eval_config_id": CONFIG}  # fmt: skip
        client.insert_rows("pg_tracer_eval_logger", [
            # Both a pass and a failure in one trace of the merged session.
            _mirrored(**done, trace_id=T1, observation_span_id=f"{T1[:8]}-checkout", output_bool=True),
            _mirrored(**done, trace_id=T1, observation_span_id=f"{T1[:8]}-ask", output_bool=False),
            _mirrored(**done, trace_id=T2, output_bool=True),
            _mirrored(**done, trace_id=T3, output_bool=False),
        ])  # fmt: skip
        noted = {"created_at": "2026-12-01 23:30:00+00", "label_id": LABEL, "tracer_project_id": A}
        client.insert_rows("pg_model_hub_score", [
            _mirrored(**noted, trace_id=T1, value='{"value": 4}', annotator_id=ANN),
            _mirrored(**noted, trace_id=T3, value='{"value": 2}', annotator_id=BEN),
            # Of the whole session, under the id it has now.
            _mirrored(**{**noted, "label_id": uid("mood")}, trace_session_id=S1_NEW,
                      value='{"value": 1}', annotator_id=ANN),
        ])  # fmt: skip
        for name, owner in (("our", ORG), ("their", OTHER_ORG)):
            client.insert_rows("pg_model_hub_prompttemplate",
                [_mirrored() | {"id": uid(f"{name}-prompt"), "name": f"{name} prompt", "organization_id": owner}])  # fmt: skip
            client.insert_rows("pg_model_hub_promptversion",
                [_mirrored() | {"id": uid(f"{name}-version"), "original_template_id": uid(f"{name}-prompt"), "template_version": "v1"}])  # fmt: skip
            client.insert_rows("pg_model_hub_promptlabel",
                [_mirrored() | {"id": uid(f"{name}-label"), "name": f"{name} label", "organization_id": owner}])  # fmt: skip
        yield client


@pytest.fixture
def service(client):
    return TrajectDbQueryService(client)


def _configs(eval_id: str):
    known = {CONFIG: A} if eval_id in {"", CONFIG} else {}
    return h.EvalConfigs(known), "PASS_FAIL"


@pytest.fixture(autouse=True)
def postgres(monkeypatch):
    """What the reads ask PostgreSQL, answered here."""
    from tracer.utils import helper

    label = SimpleNamespace(id=uuid.UUID(LABEL), name="Stars", type="star")
    labels = SimpleNamespace(values_list=lambda *_a, **_k: [LABEL])
    template = SimpleNamespace(config={"output": "Pass/Fail"}, choices=[])
    config = SimpleNamespace(id=CONFIG, name="Polite", eval_template=template)
    known = lists.EvalFilterMetadata((CONFIG,), "PASS_FAIL")
    monkeypatch.setattr(lists, "resolve_eval_filter_metadata", lambda *_: known)
    monkeypatch.setattr(h, "eval_config_lookup", lambda _projects: _configs)
    monkeypatch.setattr(helper, "get_annotation_labels_for_project", lambda _project: labels)
    monkeypatch.setattr(graph_dispatch, "annotation_label_of_project", lambda *_: label)
    monkeypatch.setattr(graph_dispatch, "eval_config_of_project", lambda *_: config)


# -- filters and charts ----------------------------------------------------------------


def f(column: str, op: str, value: Any = None, kind: str = "text", col: str = "") -> dict:
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": kind, "filter_op": op, "filter_value": value, "col_type": col,
        },
    }  # fmt: skip


WINDOW = f("created_at", "between", [T0.replace(hour=0), T0.replace(hour=0) + 2 * DAY], "datetime")
PASSED = f(CONFIG, "equals", "Passed", "text", "EVAL_METRIC")


def points(graph: dict[str, Any]) -> list[tuple[Any, int]]:
    assert graph_dispatch.graph_payload_is_publishable(graph, allow_sampled=False)
    assert [point["timestamp"] for point in graph["data"]] == DAYS
    return [(point["value"], point["primary_traffic"]) for point in graph["data"]]


def common(service, *filters: dict, project: str = A) -> dict[str, Any]:
    return {"analytics": service, "project_id": project, "filters": [WINDOW, *filters], "interval": "day"}


def system(service, metric: str, *filters: dict, **options: Any):
    observed = options.pop("observed", "trace")
    asked = common(service, *filters, **options)
    return points(graph_dispatch.fetch_system_metric_graph_ch(**asked, metric_id=metric, observe_type=observed))


def beside_sessions(service, *filters: dict):
    """The eval and the annotation chart as the Sessions page asks for them."""
    asked = {**common(service, *filters), "observe_type": "session", "aggregation_context": "session",
             "organization_id": ORG}  # fmt: skip
    evals = graph_dispatch.fetch_eval_graph_ch(**asked, req_data_config={"id": CONFIG})
    notes = graph_dispatch.fetch_annotation_graph_ch(**asked, req_data_config={"id": LABEL})
    return points(evals)[0], points(notes)[0]


# B1
def test_the_sessions_page_draws_evals_and_annotations(service):
    assert beside_sessions(service) == ((50.0, 4), (3.0, 2))
    merged = pytest.approx(200 / 3), 3
    for either in (S1, S1_NEW):
        assert beside_sessions(service, f("session_id", "in", [either])) == (merged, (4.0, 1))
    assert beside_sessions(service, f("duration", "greater_than", 3700, "number")) == ((0.0, 1), (2.0, 1))
    # A filter on an eval or on completeness needs what only PostgreSQL knows.
    assert beside_sessions(service, PASSED) == (merged, (4.0, 1))
    complete = f("has_annotation", "equals", True, "boolean")
    assert beside_sessions(service, complete) == ((50.0, 4), (3.0, 2))
    with pytest.raises(ValueError, match="grain"):
        graph_charts.GridChartReader(A, [WINDOW], "day", grain="nothing")


# BUG-6: the trace chart
def test_the_bars_of_a_trace_chart_count_traces(service):
    # Three traces with six spans start on the first day. On the second one trace
    # starts, and a span of an older trace does.
    assert system(service, "traffic") == [(3, 3), (1, 1)]
    assert system(service, "traffic", TRACE_SIMULATION_EXCLUSION_FILTER) == [(3, 3), (1, 1)]
    assert system(service, "traffic", observed="span") == [(6, 6), (2, 2)]
    # The line beside the bars is still of the spans.
    assert system(service, "error_rate") == [(pytest.approx(100 / 6), 3), (0, 1)]
    assert system(service, "tokens") == [(30, 3), (0, 1)]
    assert system(service, "cost") == [(pytest.approx(0.125), 3), (0, 1)]
    assert system(service, "traffic", f("model", "equals", "gpt-x")) == [(1, 1), (0, 0)]
    nothing = f("model", "equals", "none")
    assert system(service, "traffic", nothing) == [(0, 0), (0, 0)]
    # Which evals the project has was never asked: "yes" drew an empty chart.
    judged, unjudged = (f("has_eval", "equals", wanted, "boolean") for wanted in (True, False))
    assert system(service, "traffic", judged) == [(3, 3), (0, 0)]
    assert system(service, "traffic", unjudged) == [(0, 0), (1, 1)]


# BUG-6: the voice chart, and REV P1-9
def test_a_voice_chart_is_of_the_calls_alone(service):
    """The view sends ``trace`` with the call list's private filters."""
    listed = (VOICE_CALL_ROOT_FILTER, VOICE_CALL_SIMULATOR_EXCLUSION_FILTER)

    def voice(metric, *filters):
        return system(service, metric, *filters, project=VOICE)[0]

    assert voice("traffic", *listed) == (3, 3)
    assert voice("latency", *listed) == (60_000, 3)
    assert voice("error_rate", *listed) == (pytest.approx(100 / 3), 3)
    assert voice("cost", *listed) == (0.5, 3)
    # With the simulated call, and with a filter of the user's own.
    assert voice("traffic", VOICE_CALL_ROOT_FILTER) == (4, 4)
    assert voice("latency", VOICE_CALL_ROOT_FILTER) == (185_000 / 4, 4)
    assert voice("traffic", *listed, f("status", "equals", "ERROR", col="SYSTEM_METRIC")) == (1, 1)
    # Two calls say how much the agent talked: three quarters.
    assert voice("agent_talk_percentage", *listed) == (75.0, 3)
    widget = {"name": "agent_talk_percentage", "type": "system_metric", "aggregation": "avg"}
    assert board(service, widget, project_ids=[VOICE]) == {"total": (75.0, None)}


# BUG-1
@pytest.mark.parametrize("unit", ["session", "trace"])
def test_a_chart_over_a_topic_is_of_its_sessions(service, monkeypatch, unit):
    """The topic comes as one private filter; its units are read from PostgreSQL."""
    asked = []
    ids = f("session_id", "in", [S1]) if unit == "session" else f("trace_id", "in", [T1, T2])

    def units(project, filters):
        asked.append(project)
        return [ids if item is topic else item for item in filters]

    topic = f(observe_filter.TOPIC_FILTER_COL, "equals", f"want:{uid('topic')}")
    monkeypatch.setattr(observe_filter, "refuse_too_large", lambda *_: asked.append("counted"))
    monkeypatch.setattr(observe_filter, "with_topic_units", units)

    assert system(service, "traffic", topic) == [(2, 2), (0, 0)]
    assert asked == ["counted", A]
    notes = graph_dispatch.fetch_annotation_graph_ch(
        **common(service, topic), observe_type="trace", req_data_config={"id": LABEL})  # fmt: skip
    assert points(notes)[0] == (4.0, 1)
    graph = graph_dispatch.fetch_agent_graph_ch(
        analytics=service, project_id=A, filters=[WINDOW, topic], organization_id=ORG)  # fmt: skip
    assert sum(node["span_count"] for node in graph["nodes"]) == 5
    if unit == "session":
        from tracer.views.trace_session import _session_system_graph

        assert beside_sessions(service, topic)[1] == (4.0, 1)
        shown = {"interval": "day", "metric_id": "total_traces_count", "timeout_ms": 5000}
        assert points(_session_system_graph(service, A, [WINDOW, topic], **shown))[0] == (2, 1)
        metric = {"type": "SYSTEM_METRIC", "id": "total_traces_count"}
        drawn = session_graph.fetch_session_graph_ch(**common(service, topic), req_data_config=metric)
        assert points(drawn)[0] == (2, 1)


def test_a_topic_past_what_a_chart_reads_says_so(service, monkeypatch):
    def too_large(*_):
        raise observe_filter.TopicTooLarge

    monkeypatch.setattr(observe_filter, "refuse_too_large", too_large)
    topic = f(observe_filter.TOPIC_FILTER_COL, "equals", f"want:{uid('topic')}")
    with pytest.raises(observe_filter.TopicTooLarge):
        system(service, "traffic", topic)
    with pytest.raises(observe_filter.TopicTooLarge):
        beside_sessions(service, topic)


# BUG-5
def test_a_total_without_its_two_parts_is_counted(service):
    """The server stores input plus output, here 0. The sender said 7."""
    project, session, user = uid("totals"), uid("totals-session"), uid("totals-user")
    ours = {"trace_session_id": session, "end_user_id": user, "observation_type": "llm"}
    said = {"gen_ai.usage.total_tokens": 7}
    service.client.insert_rows("spans", [
        span_row(one, ingested_at_ns=epoch_ns(T0 + DAY)) for one in (
            span(project, T1, "said", T0, **ours, span_attributes=said),
            span(project, T1, "split", T0, **ours, prompt_tokens=2, completion_tokens=1,
                 span_attributes={"gen_ai.usage.total_tokens": 3}),
            span(project, T1, "again", T0, **ours, span_attributes={**said, "fi.usage.contribution": "none"}),
        )
    ])  # fmt: skip
    service.client.insert_rows("curated_end_users", [
        end_user_row(CuratedEndUser(project, user, ORG, "carl", "email", "h"), version_ns=5, first_seen=T0)
    ])  # fmt: skip
    assert system(service, "tokens", project=project)[0] == (10, 1)
    [row] = h.read_rows(service, h.session_page(project, [WINDOW]).page())
    assert row["total_tokens"] == 10
    [row] = h.read_rows(service, h.user_page(project, [WINDOW], ORG).page(limit=9))
    assert row["total_tokens"] == 10


# -- run summary (B2) --------------------------------------------------------------------


def test_the_run_summary_service_answers(client, monkeypatch):
    from tracer.services import run_summary
    from tracer.services.trajectdb import query_service

    monkeypatch.setattr(query_service, "get_trajectdb_client", lambda *_a, **_k: client)
    window = run_summary.RunSummaryWindow("7d", T0 - DAY, T0 + 2 * DAY)
    ours, theirs, empty = run_summary.project_run_summaries([A, OTHER, uid("empty")], window)
    assert (ours["runs"], ours["errors"], ours["error_rate"]) == (4, 0, 0)
    assert ours["last_run_at"] == "2026-12-02T11:00:00Z"
    assert ours["cost"] == {"estimated_usd": 0.75, "source": "traces"}
    assert (theirs["runs"], theirs["last_run_at"]) == (1, "2026-12-01T10:00:00Z")
    assert (empty["runs"], empty["last_run_at"]) == (0, None)
    json.dumps([ours, theirs, empty])


# -- the sessions list --------------------------------------------------------------------


def listed(service, *filters: dict) -> list[str]:
    page = h.session_page(A, [WINDOW, *filters])
    rows = h.read_rows(service, page.page())
    assert all(row["total_count"] == len(rows) for row in rows)
    return [row["session_id"] for row in rows]


# B4
@pytest.mark.parametrize("session", [S1, S1_NEW])
@pytest.mark.parametrize("user", [U1, U1_NEW])
def test_a_merged_session_or_user_is_found_by_every_id(service, session, user):
    assert listed(service) == [S2, S1]
    for op, found in (("equals", [S1]), ("not_equals", [S2])):
        assert listed(service, f("session_id", op, session)) == found
        assert listed(service, f("end_user_id", op, user)) == found
    assert listed(service, f("session_id", "in", [session, S2])) == [S2, S1]
    assert listed(service, f("user", "not_in", [user, U2])) == []
    assert listed(service, f(uid("mood"), "equals", 1, "number", "ANNOTATION")) == [S1]


# BUG-8
@pytest.mark.parametrize(
    ("item", "found"),
    [
        # A root has no model: it is not gpt-x, and it is empty.
        (f("model", "not_equals", "gpt-x"), [S2, S1]),
        (f("model", "not_in", ["gpt-x", "gpt-y"]), [S2, S1]),
        (f("model", "not_contains", "gpt"), [S2, S1]),
        (f("model", "is_null"), [S2, S1]),
        (f("model", "is_not_null"), [S1]),
        (f("status", "not_equals", "OK"), [S1]),
        (f("status", "is_null"), []),
        # T1 has a pass and a failure: the failure is not a pass.
        (f(CONFIG, "not_equals", "Passed", "text", "EVAL_METRIC"), [S2, S1]),
        (f(CONFIG, "not_equals", "Failed", "text", "EVAL_METRIC"), [S1]),
        (f(CONFIG, "is_null", None, "text", "EVAL_METRIC"), []),
        (f("annotator", "not_equals", [ANN], "annotator", "ANNOTATION"), [S2]),
        (f("annotator", "not_in", [ANN, BEN], "annotator", "ANNOTATION"), []),
        (f(LABEL, "not_equals", 4, "number", "ANNOTATION"), [S2]),
        # An attribute has to be there to be another.
        (f("tier", "not_equals", "gold", col="SPAN_ATTRIBUTE"), [S2]),
        (f("nowhere", "not_equals", "x", col="SPAN_ATTRIBUTE"), []),
    ],
)  # fmt: skip
def test_is_not_and_is_empty_keep_what_has_no_value(service, item, found):
    assert listed(service, item) == found


# REV P1-11
def test_a_trace_without_a_name_goes_by_its_root(service):
    assert listed(service, f("trace_name", "equals", "Checkout")) == [S2, S1]
    assert listed(service, f("trace_name", "equals", "refund")) == [S1]
    assert listed(service, f("trace_name", "not_equals", "checkout")) == [S1]
    assert listed(service, f("trace_name", "is_null")) == []
    # A span below the root does not name the trace.
    assert listed(service, f("trace_name", "equals", "search")) == []
    rows = h.read_rows(service, h.user_page(A, [WINDOW, f("trace_name", "equals", "refund")], ORG).page(limit=9))
    assert [row["user_id"] for row in rows] == ["alice"]


# BUG-11
def test_session_columns_say_what_the_list_can_sort_by():
    from tracer.utils.helper import (
        ensure_project_session_property_identities,
        get_default_project_session_config,
    )

    columns = ensure_project_session_property_identities(get_default_project_session_config())
    flags = {column["id"]: column["sortable"] for column in columns}
    for name in ("session_id", "first_message", "duration", "total_cost", "total_traces_count", "end_time"):
        assert flags[name] is True, name
    assert flags["user_id"] is False
    assert flags == {name: name in h.SESSION_SORTS for name in flags}


# -- one user (BUG-10) ---------------------------------------------------------------------


LISTED_FILTERS = {
    "a list attribute": f("labels", "contains", ["red"], "array", "SPAN_ATTRIBUTE"),
    "an eval": PASSED,
    "has eval": f("has_eval", "equals", True, "boolean"),
    "an annotation": f(LABEL, "greater_than", 3, "number", "ANNOTATION"),
    "has annotation": f("has_annotation", "equals", True, "boolean"),
}


@pytest.fixture
def detail_view(client, monkeypatch):
    """``get_user_metrics`` and ``get_user_graph_data`` behind their wrappers."""
    from tracer.services.trajectdb import query_service
    from tracer.views import project as view

    monkeypatch.setattr(query_service, "get_trajectdb_client", lambda *_a, **_k: client)
    organization = SimpleNamespace(id=ORG)
    monkeypatch.setattr(view, "get_request_organization", lambda _r: organization)
    monkeypatch.setattr(view, "bind_request_my_annotations_principal", lambda _r, filters: filters)
    monkeypatch.setattr(view, "graph_action_postgres_budget", lambda _d: contextlib.nullcontext())
    monkeypatch.setattr(view, "finish_graph_action_response", lambda _d, response: response)
    made = view.ProjectView()
    monkeypatch.setattr(made, "_get_project_in_scope", lambda _p: SimpleNamespace(organization_id=ORG), raising=False)

    def ask(name: str, *filters: dict, user: str = U1):
        body = {"end_user_id": user, "project_id": A, "filters": [WINDOW, *filters], "interval": "day"}
        request = SimpleNamespace(validated_data=body, validated_query_data=body)
        response = unwrap(getattr(view.ProjectView, name))(made, request)
        return response.status_code, response.data.get("result")

    return ask


@pytest.mark.parametrize("user", [U1, U1_NEW])
def test_the_numbers_of_a_user(detail_view, user):
    status, [row] = detail_view("get_user_metrics", user=user)
    assert (status, row) == (200, {
        "user_id": "alice", "user_id_type": "email", "user_id_hash": "h", "active_days": 1,
        "last_active": "2026-12-01T11:00:02+00:00", "total_cost": 0.75, "total_tokens": 30,
        "avg_session_duration": 3602.0, "avg_trace_latency": 3000.0, "num_llm_calls": 2,
        "num_guardrails_triggered": 0, "num_traces_with_errors": 1, "num_sessions": 1,
    })  # fmt: skip


@pytest.mark.parametrize("name", LISTED_FILTERS)
def test_the_numbers_of_a_user_with_every_filter_of_the_list(detail_view, name):
    item = LISTED_FILTERS[name]
    status, rows = detail_view("get_user_metrics", item)
    assert (status, [row["user_id"] for row in rows]) == (200, ["alice"])
    status, graph = detail_view("get_user_graph_data", item)
    assert status == 200
    # The chart keeps to the traces that match: none is drawn that does not.
    assert graph["trace"][0]["trace"] == {"an eval": 2, "has eval": 2}.get(name, 1), name
    assert graph["trace"][1]["trace"] == 0


def test_a_user_filter_that_nothing_can_meet_is_a_400(detail_view):
    strange = f("total_cost", "sounds_like", 1, "number")
    assert detail_view("get_user_metrics", strange)[0] == 400
    assert detail_view("get_user_graph_data", f("x", "equals", 1, col="NOPE"))[0] == 400
    assert detail_view("get_user_metrics", f("total_cost", "greater_than", 100, "number")) == (200, [])


def test_the_chart_of_a_user_without_filters_is_the_plain_one(client, detail_view):
    asked = {"project_id": A, "organization_id": ORG, "end_user_id": U1}
    plain = UserDetailTimeSeriesQueryBuilder(**asked, filters=[WINDOW])
    narrowed = graph_charts.UserDetailChartBuilder(**asked, filters=[WINDOW, f("status", "in", ["OK", "ERROR"])])
    rows = [client.query(*builder.build()).as_dicts() for builder in (plain, narrowed)]
    assert rows[0] == rows[1] != []
    assert (rows[0][0]["trace_count"], rows[0][0]["session_count"], rows[0][0]["cost"]) == (2, 1, 0.75)


# -- dashboards ------------------------------------------------------------------------------


SPAN_COUNT = {"name": "span_count", "type": "system_metric", "aggregation": "count"}


def board(service, metric: dict, **extra: Any) -> dict[str, tuple[Any, ...]]:
    config = {
        "project_ids": [A], "organization_id": ORG, "workspace_id": uid("space"),
        "granularity": "day", "metrics": [metric], "filters": [], "breakdowns": [],
        "time_range": {"custom_start": "2026-12-01T00:00:00Z", "custom_end": "2026-12-03T00:00:00Z"},
        **extra,
    }  # fmt: skip
    made = boards.DashboardQueryBuilder(config)
    rows = boards.read_rows(*made.build_metric_query(metric), service=service)
    shaped = made.format_results([(made.metric_info(metric), rows)], gate_breakdowns=False)
    return {
        series["name"]: tuple(point["value"] for point in series["data"])
        for series in shaped["metrics"][0]["series"]
    }


def where(name: str, operator: str, value: Any) -> dict[str, Any]:
    return {"metric_type": "system_metric", "metric_name": name, "operator": operator,
            "value": value, "source": "traces"}  # fmt: skip


# B6
@pytest.mark.parametrize("session", [S1, S1_NEW])
@pytest.mark.parametrize("user", ["alice", U1, U1_NEW])
def test_a_dashboard_finds_a_merged_session_or_user_by_every_id(service, session, user):
    for operator, value in (("equal_to", session), ("contains", [session]), ("in", [session])):
        assert board(service, SPAN_COUNT, filters=[where("session", operator, value)]) == {"total": (5, None)}
    assert board(service, SPAN_COUNT, filters=[where("session", "not_in", [session])]) == {"total": (1, 2)}
    assert board(service, SPAN_COUNT, filters=[where("user", "equal_to", user)]) == {"total": (5, None)}
    assert board(service, SPAN_COUNT, filters=[where("user", "not_equal_to", user)]) == {"total": (1, 2)}


# B6 and B9
def test_the_legend_names_every_series(service):
    def split(*names):
        return board(service, SPAN_COUNT, breakdowns=[{"name": name} for name in names])

    # The id is the one the lists and the pickers show.
    assert split("session") == {S1: (5, None), S2: (1, 1), "(not set)": (None, 1)}
    assert split("user") == {"alice": (5, None), "bob": (1, 1)}
    assert split("model") == {"(not set)": (4, 2), "gpt-x": (1, None), "gpt-y": (1, None)}
    assert split("status", "model") == {
        "OK / (not set)": (3, 2), "ERROR / (not set)": (1, None),
        "OK / gpt-x": (1, None), "OK / gpt-y": (1, None),
    }  # fmt: skip


# REV P1-13
def test_another_customers_prompt_keeps_its_name(service):
    for name, ours in (("prompt_name", "our prompt"), ("prompt_version", "our prompt v1"), ("prompt_label", "our label")):
        shown = board(service, SPAN_COUNT, breakdowns=[{"name": name}])
        assert shown == {"(not set)": (5, 2), ours: (1, None)}


# -- while TrajectDB is down (B8) ----------------------------------------------------------------


@pytest.fixture
def down():
    """A read of a server that is not there."""
    dead = TrajectDbClient(f"http://127.0.0.1:{_free_port()}", timeout_seconds=1)

    def read(*_args, **_kwargs):
        try:
            return dead.select_one()
        except TrajectDbConnectionError as exc:
            read.error = exc
            raise

    yield read
    assert isinstance(read.error, TrajectDbConnectionError)
    dead.close()


FEED = {
    "FeedListView": ("list_view", "list_feed_issues", {}),
    "FeedStatsView": ("list_view", "get_feed_stats", {}),
    "FeedDetailView": ("detail_view", "get_feed_detail", {"cluster_id": "c"}),
    "FeedOverviewView": ("tab_views", "get_overview_tab", {"cluster_id": "c"}),
    "FeedTracesView": ("tab_views", "get_traces_tab", {"cluster_id": "c"}),
    "FeedTrendsView": ("tab_views", "get_trends_tab", {"cluster_id": "c"}),
    "FeedSidebarView": ("tab_views", "get_sidebar", {"cluster_id": "c"}),
    "FeedRootCauseView": ("tab_views", "get_deep_analysis", {"cluster_id": "c"}),
    "FeedRcaTraceView": ("tab_views", "get_rca_trace", {"cluster_id": "c"}),
}


@pytest.mark.parametrize("name", FEED)
def test_the_error_feed_says_retry_while_trajectdb_is_down(monkeypatch, down, name):
    import importlib

    module, read, where_ = FEED[name]
    views = importlib.import_module(f"tracer.views.feed.{module}")
    monkeypatch.setattr(views, "resolve_requested_project_ids", lambda *_: [A])
    for scoped in ("request_organization", "request_recording_memo"):
        monkeypatch.setattr(views, scoped, lambda _r: None, raising=False)
    view = getattr(views, name)
    asked = SimpleNamespace(validated_query_data={"trace_id": T1})

    def answer(reader):
        monkeypatch.setattr(views.feed_service, read, reader)
        return unwrap(view.get)(view(), asked, **where_)

    unavailable = answer(down)
    assert unavailable.status_code == 503
    assert unavailable.data["code"] == "service_unavailable"

    def wrapped(*_a, **_k):
        try:
            down()
        except TrajectDbConnectionError as exc:
            raise RuntimeError("the tab could not be read") from exc

    assert answer(wrapped).status_code == 503

    def broken(*_a, **_k):
        raise TrajectDbQueryError("our own mistake")

    assert answer(broken).status_code == 400


@pytest.mark.parametrize("name", ["graph_data", "preview_graph", "preview"])
def test_a_monitor_graph_says_retry_while_trajectdb_is_down(monkeypatch, down, name):
    from tracer.views import monitor as views

    serializer = SimpleNamespace(
        is_valid=lambda: True, validated_data={}, errors={}, fields={"name": SimpleNamespace(required=True)}
    )
    organization = SimpleNamespace(id=ORG)
    monkeypatch.setattr(views, "request_organization", lambda _r: organization)
    monkeypatch.setattr(views, "monitor_graph_postgres_budget", lambda *_a, **_k: contextlib.nullcontext())
    view = views.UserAlertMonitorView()
    monkeypatch.setattr(view, "get_object", lambda: SimpleNamespace(), raising=False)
    monkeypatch.setattr(view, "get_serializer", lambda *_a, **_k: serializer, raising=False)
    monkeypatch.setattr(view, "_current_organization", lambda: organization, raising=False)
    request = SimpleNamespace(data={}, query_params={}, workspace=None, user=SimpleNamespace(id=uid("me")))

    def answer(reader):
        monkeypatch.setattr(views, "get_graph_data", reader)
        monkeypatch.setattr(views, "get_threshold_preview", reader)
        return unwrap(getattr(views.UserAlertMonitorView, name))(view, request)

    unavailable = answer(down)
    assert unavailable.status_code == 503
    assert unavailable.data["code"] == ("monitor_preview_unavailable" if name == "preview" else "monitor_graph_unavailable")

    def broken(*_a, **_k):
        raise TrajectDbQueryError("our own mistake")

    assert answer(broken).status_code == 500
