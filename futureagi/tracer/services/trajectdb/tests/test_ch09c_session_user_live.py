"""The statements of the session and user pages on a real TrajectDB.

A 200 proves little here: TrajectDB answers an unknown column with NULL. So
every statement runs over rows with known contents and is compared with a
result worked out by hand. The rows go through the application's own converter.
A second project holds copies of the first one's trace and span ids, one span
is stored twice, one is deleted, and one session and one user have two ids.

    pytest --noconftest tracer/services/trajectdb/tests/test_ch09c_session_user_live.py

The server is started here on 127.0.0.1:14462 (``TRAJECTDB_CH09C_PORT``), or on
a free port when that one is taken, and is killed with its data at the end.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import session_user_view_helpers as h
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row
from tracer.services.trajectdb.writers.dimensions import (
    CuratedEndUser,
    CuratedSession,
    end_user_row,
    session_row,
)

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_CH09C_PORT", "14462"))
DATA = Path("/tmp/fagi-tdb-ch09c-test")

T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
S = timedelta(seconds=1)
M = timedelta(minutes=1)
DAY = timedelta(days=1)


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-ch09c/{name}"))


ORG = uid("org")
A, B = uid("project-a"), uid("project-b")
T1, T2, T3, T4, T5, T6 = (uid(f"trace-{n}") for n in range(1, 7))
# One session and one user were merged: the smallest old id is theirs.
S1, S1_NEW, S2, S3 = uid("s1"), uid("s1-new"), uid("s2"), uid("s3")
U1, U1_NEW, U2 = uid("u1"), uid("u1-new"), uid("u2")
B_SESSION, B_USER = uid("b-session"), uid("b-user")
PASS_CONFIG, SCORE_CONFIG, CHOICE_CONFIG, FOREIGN_CONFIG = (
    uid(name) for name in ("pass", "score", "choice", "foreign")
)
LABEL, LABEL_2 = uid("label"), uid("label-2")
WEIRD_KEY = "we'ird\\' OR 1=1 --"


# -- the server ------------------------------------------------------------------


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _server():
    """A TrajectDB of our own; only the process started here is killed."""
    if not BINARY:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    own = _taken(PORT) or DATA.exists()
    port = _free_port() if own else PORT
    data = Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if own else DATA
    data.mkdir(exist_ok=True)
    log = data / "server.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(data / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=20)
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
        assert apply_schema(["--url", f"http://127.0.0.1:{port}"]) == 0
        yield client
    finally:
        client.close()
        process.kill()
        process.wait()
        shutil.rmtree(data, ignore_errors=True)


# -- the rows ----------------------------------------------------------------------


def span(trace: str, span_id: str, at: datetime, **fields: Any) -> dict[str, Any]:
    took = fields.pop("latency_ms", 1000)
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": A,
        "org_id": ORG,
        "trace_id": trace,
        "id": span_id,
        "name": span_id,
        "observation_type": "chain",
        "start_time": at,
        "end_time": at + timedelta(milliseconds=took),
        "latency_ms": took,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        "trace_session_id": None,
        "trace_name": "chat",
        **fields,
    }


IN_S1 = {"trace_session_id": S1, "end_user_id": U1}
SPANS = [
    # S1, first trace: a root, a model call, a failed tool.
    span(T1, "r1", T0, input="hello", output="hi", latency_ms=5000, **IN_S1,
         span_attributes={"tier": "Gold", "seats": 3, "beta": True, WEIRD_KEY: "50%_off",
                          "plan": {"name": "pro", "seats": 1}, "tags_list": ["a", 1]}),
    span(T1, "m1", T0 + S, parent_span_id="r1", observation_type="llm", model="gpt-x",
         prompt_tokens=10, completion_tokens=5, cost=0.25, input="q1", output="a1", **IN_S1),
    span(T1, "t1", T0 + 2 * S, parent_span_id="r1", observation_type="tool",
         status="ERROR", name="search", **IN_S1),
    # S1, second trace, under the session's and the user's new ids. The root says
    # nothing, so the words are those of its model call.
    span(T2, "r2", T0 + M, latency_ms=2000, trace_session_id=S1_NEW, end_user_id=U1_NEW,
         status="ERROR"),
    span(T2, "m2", T0 + M + S, parent_span_id="r2", observation_type="llm",
         model="gpt-y", prompt_tokens=2, completion_tokens=2, cost=0.5, input="q2",
         output="a2", trace_session_id=S1_NEW, end_user_id=U1_NEW,
         span_attributes={"region": "eu"}),
    # S2: an agent summary repeats the usage of its model call.
    span(T3, "r3", T0 + 5 * M, name="pydantic_ai.agent.run", observation_type="agent",
         prompt_tokens=20, completion_tokens=0, cost=1.0, input="agent?", output="done",
         trace_session_id=S2, end_user_id=U2, span_attributes={"tier": "silver"}),
    span(T3, "m3", T0 + 5 * M + S, parent_span_id="r3", observation_type="llm",
         prompt_tokens=20, completion_tokens=0, cost=1.0, trace_session_id=S2,
         end_user_id=U2),
    # S3 has no user, and a model call whose price is not known.
    span(T4, "r4", T0 + 10 * M, input="100% sure_thing", output="ok", trace_session_id=S3,
         observation_type="llm", prompt_tokens=7, completion_tokens=0,
         span_attributes={"fi.cost.kind": "unknown", "tier": "bronze"}),
    # Outside the window.
    span(T5, "r5", T0 - 90 * DAY, trace_session_id=uid("old"), end_user_id=U2),
    # Another customer, with the same trace and span ids.
    span(T1, "r1", T0, project_id=B, input="secret", trace_session_id=B_SESSION,
         end_user_id=B_USER, span_attributes={"tier": "Gold", WEIRD_KEY: "50%_off"}),
]  # fmt: skip


def score(**fields: Any) -> dict[str, Any]:
    return {"id": str(uuid.uuid4()), "deleted": False, "_peerdb_version": 1, **fields}


@pytest.fixture(scope="module")
def client():
    with _server() as client:
        now = epoch_ns(T0 + DAY)
        client.insert_rows("spans", [span_row(s, ingested_at_ns=now) for s in SPANS])
        # An older state of m1 changes nothing; a newer deletion hides ``gone``.
        stale = span(T1, "m1", T0 + S, parent_span_id="r1", observation_type="llm",
                     cost=99.0, updated_at=T0 - DAY, **IN_S1)  # fmt: skip
        gone = span(T6, "gone", T0 + 20 * M, trace_session_id=S2, end_user_id=U2)
        client.insert_rows("spans", [span_row(s, ingested_at_ns=now) for s in (stale, gone)])
        dead = span_row({**gone, "updated_at": T0 + DAY}, ingested_at_ns=now)
        client.insert_rows("spans", [{**dead, "is_deleted": 1}])
        client.insert_rows("trace_session_id_remap",
            [{"old_id": S1, "new_id": S1_NEW, "project_id": A, "version": 1}])  # fmt: skip
        client.insert_rows("end_user_id_remap",
            [{"old_id": U1, "new_id": U1_NEW, "project_id": "", "version": 1}])  # fmt: skip
        users = [(A, U1, "Alice"), (A, U2, "bob_1"), (B, B_USER, "Alice")]
        client.insert_rows("curated_end_users", [
            end_user_row(CuratedEndUser(p, u, ORG, name, "email", "h1"), version_ns=5,
                         first_seen=T0 - DAY)
            for p, u, name in users
        ])  # fmt: skip
        named = [(A, S1, "chat-1"), (A, S2, "chat-2"), (A, S3, "chat-3"), (B, B_SESSION, "chat-1")]
        client.insert_rows("curated_trace_sessions", [
            session_row(CuratedSession(p, s, name), version_ns=5, first_seen=T0)
            for p, s, name in named
        ])  # fmt: skip
        # Older versions that arrive after the newest one. Their names sort above
        # the newest name, so a max() over both would show them.
        client.insert_rows("curated_end_users", [
            end_user_row(CuratedEndUser(A, U1, ORG, "zz-old-user", "zz", "zz"), version_ns=4,
                         first_seen=T0 - 9 * DAY)
        ])  # fmt: skip
        client.insert_rows("curated_trace_sessions", [
            session_row(CuratedSession(A, S1, "zz-old-session"), version_ns=4, first_seen=T0)
        ])  # fmt: skip
        dead_session = CuratedSession(A, uid("dead"), "chat-dead")
        client.insert_rows("curated_trace_sessions",
            [session_row(dead_session, version_ns=5, first_seen=T0)])  # fmt: skip
        client.insert_rows("curated_trace_sessions",
            [session_row(dead_session, version_ns=6, deleted=True)])  # fmt: skip
        at = "2026-12-01 11:00:00+00"
        ev = {"created_at": at, "status": "completed", "error": False, "target_type": "span"}
        client.insert_rows("pg_tracer_eval_logger", [
            score(**ev, trace_id=T1, custom_eval_config_id=PASS_CONFIG, output_bool=True),
            score(**ev, trace_id=T2, custom_eval_config_id=PASS_CONFIG, output_bool=False),
            score(**ev, trace_id=T3, custom_eval_config_id=PASS_CONFIG, output_bool=False),
            score(**ev, trace_id=T1, custom_eval_config_id=SCORE_CONFIG, output_float=0.8),
            score(**ev, trace_id=T3, custom_eval_config_id=CHOICE_CONFIG,
                  output_str_list='["Good", "Fast"]'),
            score(**{**ev, "status": "running"}, trace_id=T3,
                  custom_eval_config_id=SCORE_CONFIG),
            score(**{**ev, "status": "errored", "error": True}, trace_id=T2,
                  custom_eval_config_id=SCORE_CONFIG),
            score(**{**ev, "deleted": True}, trace_id=T4, custom_eval_config_id=PASS_CONFIG,
                  output_bool=True),
            score(**{**ev, "target_type": "session"}, trace_session_id=S1,
                  custom_eval_config_id=PASS_CONFIG, output_bool=True, eval_explanation="why"),
            score(**{**ev, "target_type": "session"}, trace_session_id=S1,
                  custom_eval_config_id=FOREIGN_CONFIG, output_bool=True),
        ])  # fmt: skip
        client.insert_rows("pg_model_hub_score", [
            score(label_id=LABEL, trace_id=T1, value='{"value": 4}', annotator_id=uid("ann"),
                  tracer_project_id=A),
            score(label_id=LABEL, observation_span_id="m3", value='{"value": 2}',
                  annotator_id=uid("ben"), tracer_project_id=A),
            score(label_id=LABEL_2, trace_session_id=S1, value='{"selected": ["Good"]}',
                  annotator_id=uid("ann"), tracer_project_id=A),
            score(label_id=LABEL, trace_id=T4, value='{"value": 5}', deleted=True),
        ])  # fmt: skip
        yield client


@pytest.fixture(scope="module")
def service(client):
    return TrajectDbQueryService(client)


def f(column: str, op: str, value: Any = None, kind: str = "text", col: str = "") -> dict:
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": kind, "filter_op": op, "filter_value": value, "col_type": col,
        },
    }  # fmt: skip


def attr(key: str, op: str, value: Any = None, kind: str = "text") -> dict:
    return f(key, op, value, kind, "SPAN_ATTRIBUTE")


WINDOW = f("created_at", "between", [T0 - DAY, T0 + DAY], "datetime")
OUTPUTS = {
    PASS_CONFIG: "PASS_FAIL", SCORE_CONFIG: "SCORE", CHOICE_CONFIG: "CHOICES",
}  # fmt: skip


def configs(eval_id: str):
    if not eval_id:
        return h.EvalConfigs(dict.fromkeys(OUTPUTS, A)), ""
    known = {eval_id: A} if eval_id in OUTPUTS else {}
    return h.EvalConfigs(known), OUTPUTS.get(eval_id, "SCORE")


def sessions(*filters: dict, projects=(A,), **options: Any) -> h.SessionPage:
    options.setdefault("eval_configs", configs)
    return h.SessionPage(project_ids=projects, filters=[WINDOW, *filters], **options)


def users(*filters: dict, projects=(A,), **options: Any) -> h.UserPage:
    options.setdefault("eval_configs", configs)
    return h.UserPage(
        organization_id=ORG,
        project_ids=projects,
        filters=[WINDOW, *filters],
        eval_config_ids=h.EvalConfigs(dict.fromkeys(OUTPUTS, A)),
        **options,
    )


def session_ids(service, *filters: dict, **options: Any) -> list[str]:
    rows = h.read_rows(service, sessions(*filters, **options).page())
    assert all(row["total_count"] == len(rows) for row in rows)
    return [row["session_id"] for row in rows]


def user_ids(service, *filters: dict, **options: Any) -> list[str]:
    rows = h.read_rows(service, users(*filters, **options).page(limit=50))
    assert all(row["total_count"] == len(rows) for row in rows)
    return [row["end_user_id"] for row in rows]


# -- the session list --------------------------------------------------------------------


def test_session_rows(service):
    rows = h.read_rows(service, sessions().page())
    assert [row["session_id"] for row in rows] == [S3, S2, S1]
    s3, s2, s1 = rows
    assert s1 == {
        "session_id": S1, "project_id": A, "project_count": 1,
        "session_start": T0, "session_end": T0 + M + 2 * S, "duration": 62.0,
        "total_cost": 0.75, "total_tokens": 19, "traces_count": 2,
        "source_summary_present": 0, "observed_request_count": 2, "total_count": 3,
    }  # fmt: skip
    # The summary span repeats its call's usage; the deleted span is not there.
    assert (s2["total_cost"], s2["total_tokens"], s2["traces_count"]) == (1.0, 20, 1)
    assert s2["session_end"] == T0 + 5 * M + 2 * S
    # An unknown price is not a zero.
    assert (s3["total_cost"], s3["total_tokens"]) == (None, 7)


def test_session_cursor_and_offset_pages(service):
    page = sessions()
    first = h.read_rows(service, page.page(limit=2))
    last = first[-1]
    rest = h.read_rows(
        service, page.page(before=(last["session_start"], last["session_id"]), limit=2)
    )
    assert [r["session_id"] for r in first + rest] == [S3, S2, S1]
    assert (first[0]["total_count"], rest[0]["total_count"]) == (3, 1)
    second = sessions(page_number=1, page_size=2)
    assert [r["session_id"] for r in h.read_rows(service, second.page())] == [S1]
    assert h.read_rows(service, second.count()) == [{"total": 3, "max_project_count": 1}]


@pytest.mark.parametrize(
    ("column", "direction", "order"),
    [
        ("start_time", "asc", [S1, S2, S3]),
        ("end_time", "desc", [S3, S2, S1]),
        ("duration", "desc", [S1, S2, S3]),
        ("total_cost", "asc", [S1, S2, S3]),
        ("total_tokens", "desc", [S2, S1, S3]),
        ("total_traces_count", "asc", None),
        ("session_id", "asc", sorted([S1, S2, S3])),
        ("first_message", "asc", [S3, S2, S1]),
    ],
)
def test_session_sorts(service, column, direction, order):
    page = sessions(sort_params=[{"column_id": column, "direction": direction}])
    found = [row["session_id"] for row in h.read_rows(service, page.page())]
    assert found == order if order else found[-1] == S1


@pytest.mark.parametrize(
    ("item", "found"),
    [
        (f("duration", "greater_than", 30, "number"), [S1]),
        (f("total_cost", "between", [0.5, 1], "number"), [S2, S1]),
        (f("total_cost", "is_null", kind="number"), [S3]),
        (f("total_cost", "not_equals", 1, "number"), [S1]),
        (f("total_tokens", "in", [20, 7], "number"), [S3, S2]),
        (f("traces_count", "equals", 2, "number"), [S1]),
        (f("end_time", "less_than", T0 + 5 * M, "datetime"), [S1]),
        (f("session_id", "in", [S1, S3]), [S3, S1]),
        (f("trace_session_id", "not_in", [S1]), [S3, S2]),
        (f("session_id", "in", []), []),
        (f("end_user_id", "in", [U1]), [S1]),
        (f("end_user_id", "not_in", [U1]), [S2]),
        (f("user", "is_null"), [S3]),
        (f("end_user_id", "is_not_null"), [S2, S1]),
        (f("first_message", "contains", "HELL"), [S1]),
        (f("last_message", "equals", "q2"), [S1]),
        (f("first_message", "contains", "100% sure_"), [S3]),
        (f("first_message", "contains", "sureXthing"), []),
        (f("last_message", "not_contains", "q"), [S3, S2]),
        (attr("tier", "equals", "gold"), [S1]),
        (attr("tier", "in", ["GOLD", "bronze"]), [S3, S1]),
        (attr("tier", "not_equals", "gold"), [S3, S2]),
        (attr("tier", "starts_with", "b"), [S3]),
        (attr("tier", "ends_with", "er"), [S2]),
        (attr("region", "is_null"), [S3, S2]),
        (attr("region", "is_not_null"), [S1]),
        (attr("seats", "greater_than_or_equal", 3, "number"), [S1]),
        (attr("seats", "not_between", [1, 2], "number"), [S1]),
        (attr("beta", "equals", True, "boolean"), [S1]),
        (attr("beta", "equals", False, "boolean"), []),
        (attr("tags_list", "contains", ["a"], "array"), [S1]),
        (attr("tags_list", "contains", ["1"], "array"), []),
        (attr("tags_list", "contains", [1], "array"), [S1]),
        (attr("plan", "contains", {"name": "pro"}, "map"), [S1]),
        (attr("plan", "equals", '{"name": "pro"}', "map"), []),
        (f("status", "equals", "error"), [S1]),
        (f("model", "in", ["gpt-y"]), [S1]),
        # A span without a model is one that is not gpt-x, in every session.
        (f("model", "is_null"), [S3, S2, S1]),
        (f("model", "not_equals", "gpt-x"), [S3, S2, S1]),
        (f("observation_type", "equals", "agent"), [S2]),
        (f("trace_name", "equals", "Chat"), [S3, S2, S1]),
        (f("latency_ms", "greater_than", 4000, "number"), [S1]),
        (f("has_eval", "equals", True, "boolean"), [S2, S1]),
        (f("has_eval", "equals", False, "boolean"), [S3]),
        (f(PASS_CONFIG, "equals", "Passed", "text", "EVAL_METRIC"), [S1]),
        (f(PASS_CONFIG, "not_equals", "Passed", "text", "EVAL_METRIC"), [S2, S1]),
        (f(SCORE_CONFIG, "greater_than", 70, "number", "EVAL_METRIC"), [S1]),
        (f(SCORE_CONFIG, "is_not_null", None, "number", "EVAL_METRIC"), [S1]),
        (f(CHOICE_CONFIG, "in", ["Good"], "text", "EVAL_METRIC"), [S2]),
        (f(CHOICE_CONFIG, "in", ["good"], "text", "EVAL_METRIC"), []),
        (f(CHOICE_CONFIG, "contains", "goo", "text", "EVAL_METRIC"), [S2]),
        (f(FOREIGN_CONFIG, "equals", "Passed", "text", "EVAL_METRIC"), []),
        (f(LABEL, "greater_than", 3, "number", "ANNOTATION"), [S1]),
        (f(LABEL, "is_not_null", None, "number", "ANNOTATION"), [S2, S1]),
        (f(LABEL_2, "in", ["Good"], "categorical", "ANNOTATION"), [S1]),
        (f("annotator", "in", [uid("ben")]), [S2]),
    ],
)
def test_session_filters(service, item, found):
    assert session_ids(service, item) == found


def test_session_filters_are_a_conjunction(service):
    assert session_ids(service, attr("tier", "equals", "gold"), attr("region", "equals", "EU")) == [S1]
    assert session_ids(service, attr("tier", "equals", "gold"), attr("tier", "equals", "silver")) == []
    assert session_ids(service, f("has_annotation", "equals", True, "boolean"),
                       annotation_labels=[LABEL, LABEL_2]) == [S1]  # fmt: skip
    # Each project has labels of its own.
    done = f("has_annotation", "equals", True, "boolean")
    by_project = {A: [LABEL], B: [LABEL, LABEL_2]}
    assert session_ids(service, done, projects=[A, B], annotation_labels=by_project) == [S2, S1]
    # B holds the trace id of A's marked trace. The mark and the evals are A's.
    assert session_ids(service, done, projects=[A, B], annotation_labels={A: [], B: [LABEL]}) == []
    both = {"projects": [A, B]}
    assert session_ids(service, **both) == [S3, S2, B_SESSION, S1]
    for item in (
        f("has_eval", "equals", True, "boolean"),
        f(PASS_CONFIG, "not_equals", "Passed", "text", "EVAL_METRIC"),
        f(LABEL, "is_not_null", None, "number", "ANNOTATION"),
    ):
        assert session_ids(service, item, **both) == [S2, S1]
    unmarked = f("has_annotation", "equals", False, "boolean")
    assert B_SESSION in session_ids(service, unmarked, annotation_labels=[LABEL], **both)
    assert session_ids(service, done, annotation_labels=[]) == []
    mine = f("my_annotations", "equals", True, "boolean")
    assert session_ids(service, mine) == []
    mine["filter_config"]["user_id"] = uid("ben")
    assert session_ids(service, mine) == [S2]


def test_excluded_time_and_empty_windows(service):
    cut = f("created_at", "not_between", [T0 + 4 * M, T0 + 6 * M], "datetime")
    assert session_ids(service, cut) == [S3, S1]
    assert h.RequestWindow.of([WINDOW, f("start_time", "is_null", kind="datetime")]).empty
    assert h.RequestWindow.of([WINDOW, f("created_at", "less_than", T0 - 2 * DAY, "datetime")]).empty
    with pytest.raises(h.UnsupportedFilterShapeError):
        h.RequestWindow.of([f("created_at", "between", ["x", "y"], "datetime")])


def test_hostile_names_and_values_stay_values(service):
    assert session_ids(service, attr(WEIRD_KEY, "equals", "50%_OFF")) == [S1]
    assert user_ids(service, attr(WEIRD_KEY, "is_not_null")) == [U1]
    for text in ("') OR 1=1 --", "\\') OR 1=1 --", "\\", "%", "_", "a' UNION ALL SELECT 1 --"):
        assert session_ids(service, attr("tier", "equals", text)) == []
        assert session_ids(service, attr(text, "is_not_null")) == []
        assert session_ids(service, attr(text, "contains", ["x"], "array")) == []
        assert session_ids(service, f(text, "equals", "Passed", "text", "EVAL_METRIC")) == []
        assert session_ids(service, f(text, "is_not_null", None, "number", "ANNOTATION")) == []
        assert session_ids(service, f("first_message", "equals", text)) == []
        assert user_ids(service, attr(text, "equals", text)) == []
        assert user_ids(service, search=text) == ([U2] if text == "_" else [])
        assert h.read_rows(service, h.session_name_values(A, search=text, limit=9)) == []
        page = users()
        assert h.read_rows(service, page.page_attributes([U1], [text])) == []
        assert h.read_rows(service, sessions().member_attributes([S1], [text]))[0]["value_0"] in (None, "")


def test_projects_stay_apart(service):
    assert session_ids(service, projects=[B]) == [B_SESSION]
    assert user_ids(service, projects=[B]) == [B_USER]
    both = session_ids(service, attr("tier", "equals", "gold"), projects=[A, B])
    assert sorted(both) == sorted([S1, B_SESSION])
    # The trace id of an eval is in both projects; its config is one project's.
    own = {"eval_configs": lambda _eval: ([], "PASS_FAIL")}
    item = f(PASS_CONFIG, "equals", "Passed", "text", "EVAL_METRIC")
    assert session_ids(service, item, projects=[B], **own) == []
    marked = f(LABEL, "is_not_null", None, "number", "ANNOTATION")
    assert session_ids(service, marked, projects=[B]) == []
    with pytest.raises(ValueError):
        sessions(projects=[])


def test_unsupported_shapes_are_refused_before_a_read(service):
    for item in (
        attr("seats", "greater_than", "many", "number"),
        attr("tier", "nonsense", "x"),
        f("session_id", "equals", "not-a-uuid"),
        f("no_such_column", "equals", "x"),
        f("skill.id", "equals", "x", "text", "SKILL"),
    ):
        with pytest.raises(h.UnsupportedFilterShapeError):
            sessions(item).page()
    with pytest.raises(h.UnsupportedFilterShapeError):
        sessions(sort_params=[{"column_id": "tier", "direction": "asc"}])
    with pytest.raises(h.UnsupportedBoundedUserListQuery):
        users(sort_params=[{"column_id": "tier"}])


# -- what a session page shows beside its numbers ----------------------------------------


def test_session_page_details(service, client):
    page = sessions()
    reader = TrajectDbSpanReader(client)
    raw = page.raw_ids(reader, [S1, S2, S3])
    assert raw == sorted([S1, S1_NEW, S2, S3])
    words = {r["session_id"]: r for r in h.read_rows(service, page.messages(raw))}
    assert (words[S1]["first_message"], words[S1]["last_message"]) == ("hello", "q2")
    assert words[S3]["first_message"] == "100% sure_thing"
    owners = {r["session_id"]: r["end_user_id"] for r in h.read_rows(service, page.newest_users(raw))}
    assert owners == {S1: U1_NEW, S2: U2}

    roots = h.root_attribute_rows(h.read_rows(service, page.root_attributes(raw)))
    assert [row["session_id"] for row in roots].count(S1) == 2
    first = next(r for r in roots if r["span_attributes_raw"].get("tier") == "Gold")
    attributes = first["span_attributes_raw"]
    assert (attributes["seats"], attributes[WEIRD_KEY]) == (3, "50%_off")
    assert attributes["plan"] == {"name": "pro", "seats": 1}
    assert not {"project_id", "trace_session_id", "end_user_id"} & set(attributes)
    assert first["has_resource_mark"] is False

    keys = ["region", "plan", WEIRD_KEY, "none"]
    members = {r["session_id"]: r for r in h.read_rows(service, page.member_attributes(raw, keys))}
    s1 = members[S1]
    assert json.loads(s1["value_0"]) == "eu"
    assert json.loads(s1["value_1"]) == {"name": "pro", "seats": 1}
    assert json.loads(s1["value_2"]) == "50%_off"
    assert not s1["value_3"] and not s1["marked"]
    assert not members[S2]["value_0"]


def test_message_values(service):
    page = sessions()
    values = h.read_rows(service, page.message_values("first", limit=10))
    assert [(r["val"], r["session_id"]) for r in values] == [
        ("100% sure_thing", S3), ("agent?", S2), ("hello", S1),
    ]  # fmt: skip
    found = h.read_rows(service, page.message_values("last", search="Q2", limit=10))
    assert [r["val"] for r in found] == ["q2"]
    paged = h.read_rows(service, page.message_values("first", limit=1, offset=1))
    assert [r["val"] for r in paged] == ["agent?"]


def test_neighbours(service):
    page = sessions()
    assert h.read_rows(service, page.neighbours(S2)) == [{"previous_id": S3, "next_id": S1}]
    ends = h.read_rows(service, page.neighbours(S3))[0]
    assert (ends["previous_id"] or None, ends["next_id"]) == (None, S2)
    assert h.read_rows(service, page.neighbours(B_SESSION)) == []
    cheap = sessions(sort_params=[{"column_id": "total_tokens", "direction": "asc"}])
    assert h.read_rows(service, cheap.neighbours(S1)) == [{"previous_id": S3, "next_id": S2}]


@pytest.mark.parametrize(
    ("metric", "value"),
    [
        ("session_count", 3), ("traffic", 3), ("total_traces_count", 4),
        # The price of a call in S3 is not known, so neither is theirs together.
        ("total_tokens", 46), ("output_tokens", 7), ("total_cost", None), ("cost", None),
        ("avg_duration", 21.666666667), ("avg_traces_per_session", 1.333333333),
        ("error_rate", 33.333333333), ("latency", 1833.333333333),
    ],
)  # fmt: skip
def test_session_series(service, metric, value):
    page = sessions()
    rows = h.read_rows(service, page.series(metric, "hour"))
    points = h.session_series_points(rows, metric, "hour", page.window)
    assert len(points) == 48
    filled = [p for p in points if p["primary_traffic"]]
    assert filled == [{"timestamp": T0.isoformat(), "value": value, "primary_traffic": 3}]
    empty = None if metric in {"cost", "avg_duration", "avg_traces_per_session",
                               "error_rate", "latency"} else 0  # fmt: skip
    assert points[0]["value"] == empty


@pytest.mark.parametrize(("metric", "value"), [("total_cost", 1.75), ("cost", 0.875)])
def test_session_series_of_known_prices(service, metric, value):
    page = sessions(f("session_id", "in", [S1, S2]))
    rows = h.read_rows(service, page.series(metric, "hour"))
    points = h.session_series_points(rows, metric, "hour", page.window)
    assert [p["value"] for p in points if p["primary_traffic"]] == [value]


def test_session_series_buckets_and_filters(service):
    for interval, count in (("day", 3), ("week", 1), ("month", 2), ("year", 1)):
        page = sessions(attr("tier", "equals", "gold"))
        rows = h.read_rows(service, page.series("session_count", interval))
        points = h.session_series_points(rows, "session_count", interval, page.window)
        assert (len(points), sum(p["value"] for p in points)) == (count, 1)


def test_users_by_newest_matching_activity(service):
    page = users(attr("tier", "in", ["gold", "silver"]), f("status", "equals", "OK"))
    assert page.activity_leaves() == [1, 2]
    rows = h.read_rows(service, page.page(limit=5, activity_leaf=1))
    assert [(r["end_user_id"], r["ordered_at"]) for r in rows] == [(U2, T0 + 5 * M), (U1, T0)]
    rest = h.read_rows(
        service, page.page(limit=5, activity_leaf=1, before=(rows[0]["ordered_at"], U2))
    )
    assert [r["end_user_id"] for r in rest] == [U1]
    assert users(attr("tier", "not_equals", "gold")).activity_leaves() == []


def test_skill_filters_are_one_statement(service):
    item = {
        "column_id": "skill.name",
        "filter_config": {
            "filter_type": "text", "filter_op": "equals", "filter_value": "x", "col_type": "SKILL",
        },
    }  # fmt: skip
    window = h.RequestWindow.of([WINDOW])
    look_up = h.skill_trace_lookup([A, B], window, [WINDOW], lambda: [("s", "v", "d")])
    assert session_ids(service, item, projects=[A, B], skill_traces=look_up) == []


# -- one session -----------------------------------------------------------------------------


def test_session_detail(service):
    raw = [S1, S1_NEW]
    totals = h.read_rows(service, h.session_totals(A, raw))
    assert totals == [{
        "session_start": T0, "session_end": T0 + M + 2 * S, "total_cost": 0.75,
        "total_tokens": 19, "total_traces": 2, "source_summary_present": 0,
        "observed_request_count": 2,
    }]  # fmt: skip
    assert h.read_rows(service, h.session_newest_user(A, raw))[0]["end_user_id"] == U1_NEW
    traces = h.read_rows(service, h.session_traces(A, raw, limit=5, offset=0))
    assert [(t["trace_id"], t["trace_min_start_time"], t["total_cost"]) for t in traces] == [
        (T1, T0, 0.25), (T2, T0 + M, 0.5),
    ]  # fmt: skip
    assert (traces[0]["input_tokens"], traces[0]["output_tokens"]) == (10, 5)
    assert (traces[0]["tool_count"], traces[0]["failed_tool_count"]) == (1, 1)
    assert [t["trace_id"] for t in h.read_rows(service, h.session_traces(A, raw, limit=1, offset=1))] == [T2]
    words = {w["trace_id"]: w for w in h.read_rows(service, h.session_trace_words(A, raw, [T1, T2]))}
    assert words[T1] == {
        "trace_id": T1, "input": "hello", "output": "hi", "root_latency_ms": 5000,
        "run_failed": 0, "failed_tools": ["search"],
    }  # fmt: skip
    assert (words[T2]["input"], words[T2]["output"], words[T2]["run_failed"]) == ("q2", "a2", 1)
    # The same trace id in the other project is another trace.
    assert h.read_rows(service, h.session_trace_words(B, raw, [T1])) == []
    assert h.read_rows(service, h.session_totals(B, raw))[0]["total_traces"] == 0


def test_session_evals(service):
    own = list(OUTPUTS)
    assert h.read_rows(service, h.session_eval_count([S1, S1_NEW], own)) == [{"cnt": 1}]
    rows = h.read_rows(service, h.session_eval_rows([S1], own, limit=5, offset=0))
    assert len(rows) == 1
    assert (rows[0]["output_bool"], rows[0]["eval_explanation"]) == (True, "why")
    assert rows[0]["created_at"] == datetime(2026, 12, 1, 11, tzinfo=UTC)
    scores = {
        (r["trace_id"], r["config_id"]): r
        for r in h.read_rows(service, h.trace_eval_scores([T1, T2, T3], own))
    }
    assert scores[T1, PASS_CONFIG]["bool_score"] == 100
    assert scores[T2, PASS_CONFIG]["bool_score"] == 0
    assert (scores[T1, SCORE_CONFIG]["float_score"], scores[T1, SCORE_CONFIG]["float_count"]) == (80, 1)
    assert (scores[T3, SCORE_CONFIG]["running_count"], scores[T3, SCORE_CONFIG]["float_count"]) == (1, 0)
    assert scores[T2, SCORE_CONFIG]["error_count"] == 1
    assert scores[T3, CHOICE_CONFIG]["str_lists"] == ['["Good", "Fast"]']


def test_picker_values_and_their_traces(service):
    named = h.read_rows(service, h.session_name_values(A, limit=10))
    assert named == [
        {"val": S1, "label": "chat-1"}, {"val": S2, "label": "chat-2"}, {"val": S3, "label": "chat-3"},
    ]  # fmt: skip
    assert h.read_rows(service, h.session_name_values(A, search="AT-2", limit=10)) == [named[1]]
    assert h.read_rows(service, h.user_name_values(A, limit=10)) == [{"val": "Alice"}, {"val": "bob_1"}]
    assert h.read_rows(service, h.user_name_values(A, search="B_", limit=10)) == [{"val": "bob_1"}]
    traces = h.read_rows(service, h.traces_of_user_names([A], ["bob_1"], per_name=1))
    assert traces == [{"val": "bob_1", "project_id": A, "trace_id": T3}]
    marked = h.read_rows(service, h.traces_with_attribute(A, [T1, T2, T3, T5], "tier"))
    assert sorted(r["trace_id"] for r in marked) == sorted([T1, T3])
    assert h.read_rows(service, h.traces_with_attribute(A, [T1], "nope' OR 1=1 --")) == []
    newest = h.read_rows(service, h.traces_of_sessions([A], [S1, S2], per_session=1))
    assert sorted((r["raw"], r["trace_id"]) for r in newest) == sorted([(S1, T1), (S2, T3)])


# -- the user list ------------------------------------------------------------------------------


def test_user_rows(service):
    rows = h.read_rows(service, users().page(limit=10))
    assert [row["end_user_id"] for row in rows] == [U2, U1]
    assert rows[1] == {
        "end_user_id": U1, "project_id": A, "user_id": "Alice", "user_id_type": "email",
        "user_id_hash": "h1", "activated_at": T0 - DAY, "last_active": T0 + M + 2 * S,
        "num_traces": 2, "total_cost": 0.75, "known_cost_fact_count": 2,
        "unknown_cost_fact_count": 0, "total_tokens": 19, "input_tokens": 12,
        "output_tokens": 7, "num_llm_calls": 2, "num_guardrails_triggered": 0,
        "num_traces_with_errors": 2, "ordered_at": T0 + M + 2 * S, "total_count": 2,
    }  # fmt: skip
    assert (rows[0]["total_cost"], rows[0]["total_tokens"]) == (1.0, 20)


def test_one_user_by_any_id_with_every_column(service):
    metrics = ["num_sessions", "avg_session_duration", "avg_trace_latency", "num_active_days"]
    for asked in (U1, U1_NEW):
        rows = h.read_rows(service, users(end_user_id=asked).page(limit=9, metrics=metrics))
        assert [(r["end_user_id"], r["total_count"]) for r in rows] == [(U1, 1)]
        shown = {
            name: rows[0][name]
            for name in (
                "user_id", "user_id_type", "user_id_hash", "num_active_days", "num_sessions",
                "avg_session_duration", "avg_trace_latency", "num_llm_calls",
                "num_guardrails_triggered", "num_traces_with_errors",
            )
        }  # fmt: skip
        assert shown == {
            "user_id": "Alice", "user_id_type": "email", "user_id_hash": "h1",
            "num_active_days": 1, "num_sessions": 1, "avg_session_duration": 62.0,
            "avg_trace_latency": 3500.0, "num_llm_calls": 2, "num_guardrails_triggered": 0,
            "num_traces_with_errors": 2,
        }  # fmt: skip
    # A user of another project, an unknown one and an empty id are nobody here.
    for asked in (B_USER, uid("nobody"), ""):
        assert user_ids(service, end_user_id=asked) == []
    assert user_ids(service, f("end_user_id", "in", [U1_NEW])) == [U1]
    assert user_ids(service, f("end_user_id", "not_in", [U1_NEW])) == [U2]
    with pytest.raises(TypeError):
        users(end_user="typo")
    with pytest.raises(ValueError):
        users().page(limit=1, metrics=["nope"])


def test_user_cursor_and_ids(service):
    page = users()
    first = h.read_rows(service, page.page(limit=1))
    last = first[-1]
    rest = h.read_rows(service, page.page(limit=5, before=(last["last_active"], last["end_user_id"])))
    assert [r["end_user_id"] for r in first + rest] == [U2, U1]
    low, high = sorted([U1, U2])
    assert h.read_rows(service, page.ids(limit=1)) == [{"end_user_id": low}]
    assert h.read_rows(service, page.ids(limit=5, after=low)) == [{"end_user_id": high}]


@pytest.mark.parametrize(
    ("item", "found"),
    [
        (f("user_id", "equals", "alice"), [U1]),
        (f("user_id", "not_contains", "ali"), [U2]),
        (f("user_id_type", "is_null"), []),
        (f("total_cost", "greater_than", 0.9, "number"), [U2]),
        (f("tokens", "less_than", 20, "number"), [U1]),
        (f("num_traces", "equals", 1, "number"), [U2]),
        (f("num_sessions", "equals", 1, "number"), [U2, U1]),
        (f("avg_session_duration", "greater_than", 60, "number"), [U1]),
        (f("avg_latency", "greater_than", 3000, "number"), [U1]),
        (f("num_active_days", "equals", 1, "number"), [U2, U1]),
        (f("eval_score", "equals", 50, "number"), [U1]),
        (f("last_active", "greater_than", T0 + 3 * M, "datetime"), [U2]),
        (f("activated_at", "less_than", T0, "datetime"), [U2, U1]),
        (attr("tier", "equals", "gold"), [U1]),
        (attr("tier", "not_equals", "gold"), [U2]),
        (attr("region", "is_null"), [U2]),
        (attr("user_id", "is_null"), [U2, U1]),
        (f("tier", "equals", "silver"), [U2]),
        (f("status", "equals", "ERROR"), [U1]),
        (f("status", "not_equals", "ERROR"), [U2, U1]),
        (f(PASS_CONFIG, "not_equals", "Passed", "text", "EVAL_METRIC"), [U2]),
        (f(SCORE_CONFIG, "is_null", None, "number", "EVAL_METRIC"), [U2]),
        (f(LABEL, "greater_than", 1, "number", "ANNOTATION"), [U2, U1]),
        (f(LABEL, "not_equals", 4, "number", "ANNOTATION"), [U2]),
    ],
)
def test_user_filters(service, item, found):
    assert user_ids(service, item) == found


def test_user_search_and_sorts(service):
    assert user_ids(service, search="LIC") == [U1]
    for column, direction, order in (
        ("total_cost", "asc", [U1, U2]),
        ("user_id", "desc", [U2, U1]),
        ("num_sessions", "desc", None),
        ("avg_trace_latency", "desc", [U1, U2]),
        ("bool_eval_pass_rate", "desc", [U1, U2]),
        ("activated_at", "asc", None),
    ):
        found = user_ids(service, sort_params=[{"column_id": column, "direction": direction}])
        assert sorted(found) == sorted([U1, U2])
        if order:
            assert found == order


def test_user_page_metrics_and_attributes(service, client):
    page = users()
    raw = page.raw_ids(TrajectDbSpanReader(client), [U1, U2])
    assert raw == sorted([U1, U1_NEW, U2])
    found: dict[str, dict[str, Any]] = {}
    groups = h.metric_groups(h.USER_COLUMNS.values())
    assert groups == ["by_session", "by_latency", "by_day", "by_eval"]
    for group in groups:
        for row in h.read_rows(service, page.page_metrics(group, raw)):
            found.setdefault(row.pop("end_user_id"), {}).update(row)
    assert found[U1] == {
        "num_sessions": 1, "avg_session_duration": 62.0, "avg_trace_latency": 3500.0,
        "num_active_days": 1, "bool_eval_pass_rate": 50.0, "avg_output_float": 0.8,
    }  # fmt: skip
    assert found[U2]["avg_output_float"] is None
    values: dict[tuple[str, str], list[Any]] = {}
    keys = ["tier", "seats", "beta", "plan", WEIRD_KEY, "region"]
    for row in h.read_rows(service, page.page_attributes(raw, keys)):
        values.setdefault((row["end_user_id"], row["key"]), []).append(json.loads(row["value_json"]))
    assert values == {
        (U1, "tier"): ["Gold"], (U1, "seats"): [3.0], (U1, "beta"): [True],
        (U1, "plan"): [{"name": "pro", "seats": 1}], (U1, WEIRD_KEY): ["50%_off"],
        (U1, "region"): ["eu"], (U2, "tier"): ["silver"],
    }  # fmt: skip


def test_an_older_name_is_no_name(service):
    for found in (
        h.user_name_values(A, search="zz", limit=9),
        h.session_name_values(A, search="zz", limit=9),
        h.session_name_values(A, search="dead", limit=9),
        h.traces_of_user_names([A], ["zz-old-user"], per_name=1),
        users(search="zz").page(limit=9),
        users(f("user_id", "equals", "zz-old-user")).page(limit=9),
    ):
        assert h.read_rows(service, found) == []
    rows = h.read_rows(service, users(f("user_id", "equals", "Alice")).page(limit=9))
    assert [(r["user_id"], r["user_id_type"], r["total_count"]) for r in rows] == [("Alice", "email", 1)]


def test_user_eval_metrics_stay_in_their_project(service):
    page = users(projects=[A, B])
    rows = h.read_rows(service, page.page_metrics("by_eval", [U1, U1_NEW, U2, B_USER]))
    # B's user holds the same trace id; the results are of A's evals.
    assert {row["end_user_id"] for row in rows} == {U1, U2}


def test_a_plain_list_of_evals_is_for_one_project(service):
    evaluated = f("has_eval", "equals", True, "boolean")
    plain = {"eval_configs": lambda eval_id: (list(OUTPUTS), "")}
    assert session_ids(service, evaluated, **plain) == [S2, S1]
    with pytest.raises(ValueError, match="several projects"):
        sessions(evaluated, projects=[A, B], **plain).page()


# -- the callers of the statements -----------------------------------------------------------


def manager(service, monkeypatch, *filters: dict, **options: Any):
    from tracer.services import users_list_manager as module

    monkeypatch.setattr(module, "eval_config_lookup", lambda projects: configs)
    return module.UsersListManager(
        organization_id=ORG,
        allowed_project_ids=options.pop("allowed", [A]),
        filters=[WINDOW, *filters],
        project_names={A: "Alpha", B: "Beta"},
        service=service,
        **options,
    )


def test_users_list_by_cursor(service, monkeypatch):
    from tracer.services.read_deadlines.list_cursor import ListCursor

    def walk(*filters: dict, **options: Any) -> list[str]:
        found, cursor = [], None
        while True:
            read = manager(service, monkeypatch, *filters, **options).list_cursor_payload(
                page_size=1, cursor=cursor
            )
            found += [row["end_user_id"] for row in read.payload["table"]]
            assert read.has_more is (read.checkpoint_order is not None)
            totals.add(read.payload["total_count"])
            if not read.has_more:
                return found
            cursor = ListCursor(
                read.window_start, read.window_end, read.checkpoint_order,
                seen_rows=read.seen_rows,
            )  # fmt: skip

    totals: set[int] = set()
    assert walk() == [U2, U1]
    assert walk(allowed=[A, B], attribute_keys=["tier"]) == [U2, U1, B_USER]
    # Ordered by the newest activity that matches.
    assert walk(attr("tier", "is_not_null")) == [U2, U1]
    assert totals == {2, 3}
    totals.clear()
    assert walk(project_id=B) == []  # not one of the caller's projects
    assert totals == {0}


def test_users_list_by_number_and_export(service, monkeypatch):
    by_cost = [{"column_id": "total_cost", "direction": "asc"}]
    listed = manager(service, monkeypatch, sort_params=by_cost)
    pages = [listed.list_payload(page_size=1, current_page=number) for number in (0, 1, 2)]
    assert [[row["end_user_id"] for row in page["table"]] for page in pages] == [[U1], [U2], []]
    assert {(page["total_count"], page["total_pages"]) for page in pages} == {(2, 2)}
    row = pages[0]["table"][0]
    assert (row["user_id"], row["project_name"], row["num_sessions"]) == ("Alice", "Alpha", 1)
    assert (row["avg_trace_latency"], row["num_traces_with_errors"]) == (3500.0, 2)

    read = manager(service, monkeypatch).list_cursor_payload(page_size=1, page_wall=False)
    header, line, note = "".join(listed.iter_export_csv(cursor_read=read)).splitlines()
    assert header.startswith("User ID,") and line.startswith("bob_1,email,h1,")
    assert note.startswith("# export truncated after 1 rows")


def test_users_list_ids_and_refusals(service, monkeypatch):
    everyone = sorted([U1, U2])
    listed = manager(service, monkeypatch)
    assert listed.matching_user_ids(limit=9) == everyone
    assert listed.matching_user_ids(limit=1) == everyone[:1]
    assert listed.matching_user_ids(limit=9, after=everyone[0]) == everyone[1:]
    refused = manager(service, monkeypatch, f("num_traces", "contains", "x", "number"))
    for read in (
        lambda: refused.list_payload(page_size=5, current_page=0),
        lambda: refused.list_cursor_payload(page_size=5),
    ):
        with pytest.raises(h.UnsupportedBoundedUserListQuery):
            read()


def test_session_slice_by_cursor(service):
    from tracer.selectors.session_candidate_slice import read_candidate_slice_page

    found, before = [], {}
    for remaining in (3, 2, 1):
        read = read_candidate_slice_page(
            page=sessions(page_size=1), service=service, query_timeout_ms=5000,
            deadline=ReadDeadline.start(20_000), **before,
        )  # fmt: skip
        assert (read.remaining_count, read.has_more) == (remaining, remaining > 1)
        last = read.rows[-1]
        found.append(last["session_id"])
        before = {
            "before_start_time": last["session_start"],
            "before_session_id": last["session_id"],
        }
    assert found == [S3, S2, S1]


def test_a_spent_deadline_stops_before_the_read(service):
    deadline = ReadDeadline(total_ms=1, started=time.monotonic() - 1)
    with pytest.raises(ReadDeadlineExceeded):
        h.read_rows(service, sessions().page(), deadline=deadline)


def test_a_long_list_of_ids_fits_a_statement(service):
    many = [str(uuid.uuid4()) for _ in range(900)]
    assert session_ids(service, f("session_id", "in", [*many, S2])) == [S2]
    assert user_ids(service, f("end_user_id", "in", [*many, U2])) == [U2]
    assert user_ids(service, f("user_id", "in", [*many, "BOB_1"])) == [U2]
    assert session_ids(service, attr("tier", "in", [*many, "silver"])) == [S2]
