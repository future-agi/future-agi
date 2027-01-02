"""The statements of ``dashboard_view_helpers`` against a real TrajectDB.

Every expected number is worked out from the seed below, and the seed holds rows
that must never count: another project, another organization, deleted rows, a
rerun eval, and values that differ only in case. TrajectDB answers 200 to a
wrong column name, so a statement that merely runs proves nothing.

Run: ``pytest --noconftest -p no:django`` on this file, with the settings module
``tfc.settings.test``. It needs no PostgreSQL.
"""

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
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django  # noqa: E402

django.setup()

from tracer.services.trajectdb.apply_schema import main as apply_schema  # noqa: E402
from tracer.services.trajectdb.client import TrajectDbClient  # noqa: E402
from tracer.services.trajectdb.errors import (  # noqa: E402
    TrajectDbError,
    is_read_budget_error,
)
from tracer.services.trajectdb.query_builders import (  # noqa: E402
    dashboard_view_helpers as helpers,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService  # noqa: E402
from tracer.services.trajectdb.writers.adapter import span_row  # noqa: E402

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
# Another port gives another server and data directory, so that halves of this
# file can run side by side.
PORT = int(os.environ.get("TRAJECTDB_CH09D_PORT", "14463"))
DATA = Path("/tmp/fagi-tdb-ch09d-test" + ("" if PORT == 14463 else f"-{PORT}"))

pytestmark = pytest.mark.skipif(
    not Path(BINARY).is_file(), reason="needs the TrajectDB binary"
)

D1 = datetime(2026, 12, 1, 10, tzinfo=UTC)
D2 = D1 + timedelta(days=1)
MONTH = {"custom_start": "2026-12-01T00:00:00Z", "custom_end": "2026-12-03T00:00:00Z"}
START, END = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 3, tzinfo=UTC)
DAY1, DAY2 = "2026-12-01T00:00:00+00:00", "2026-12-02T00:00:00+00:00"


def uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-ch09d/{name}"))


ORG, OTHER_ORG = uid("org"), uid("other-org")
SPACE, OTHER_SPACE = uid("space"), uid("other-space")
A, B, AGENTS = uid("project-a"), uid("project-b"), uid("project-agents")
T1, T2, T3 = uid("t1"), uid("t2"), uid("t3")
FOREIGN = uid("foreign-trace")
U1, U1_OLD, U2 = uid("u1"), uid("u1-old"), uid("u2")
S1, S2 = uid("s1"), uid("s2")
TEMPLATE, OTHER_TEMPLATE = uid("template"), uid("other-template")
LABEL, VOTE, STARS = uid("label"), uid("vote"), uid("stars")
CONFIG = uid("eval-config")
# Not with a space at the end: 1.14.2 trims a map key when it looks it up.
HOSTILE = "it's \\' OR 1=1 --"


# -- the server ----------------------------------------------------------------------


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
        # Without this a busy port would have us seed somebody else's server.
        if probe.connect_ex(("127.0.0.1", PORT)) == 0:
            pytest.fail(f"port {PORT} is in use; set TRAJECTDB_CH09D_PORT")
    DATA.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    log = DATA / "server.log"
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
    client = TrajectDbClient(f"http://127.0.0.1:{PORT}", timeout_seconds=15)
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


# -- the seed -------------------------------------------------------------------------


def _span(project, trace, span, start, ms, **fields):
    row = {
        "id": span,
        "project_id": project,
        "org_id": ORG,
        "trace_id": trace,
        "name": span,
        "observation_type": "llm",
        "start_time": start,
        "end_time": start + timedelta(milliseconds=ms),
        "latency_ms": ms,
        "status": "OK",
        "created_at": start,
        "updated_at": start,
        **fields,
    }
    return span_row(row, ingested_at_ns=1)


def _spans():
    """Project A: T1 (root 1000 ms, an LLM child in error, a tool), T2 (root 3000
    ms) on day 1, and T3 (root 5000 ms) on day 2."""
    prompt = {"prompt_version_id": uid("pv"), "prompt_label_id": uid("pl")}
    return [
        _span(
            A,
            T1,
            "a1",
            D1,
            1000,
            observation_type="agent",
            end_user_id=U1,
            trace_session_id=S1,
            tags=["Prod", "x"],
            span_attributes={
                "region": "us",
                "score": 2,
                "flag": True,
                HOSTILE: "yes",
                "list": ["Red", 3],
                "obj": {"k": 1},
                "service.name": "ignored",
                "gen_ai.server.time_to_first_token": 2,
                "traceai.timing.server_ttft.unit": "s",
            },
        ),
        _span(
            A,
            T1,
            "a2",
            D1 + timedelta(seconds=1),
            400,
            parent_span_id="a1",
            status="ERROR",
            model="gpt",
            provider="openai",
            end_user_id=U1,
            trace_session_id=S1,
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            cost=0.5,
            span_attributes={"region": "EU", "score": 4},
            **prompt,
        ),
        _span(
            A,
            T1,
            "a3",
            D1 + timedelta(seconds=2),
            100,
            parent_span_id="a1",
            observation_type="tool",
            status="ERROR",
            end_user_id=U1,
            trace_session_id=S1,
        ),
        _span(
            A,
            T2,
            "a4",
            D1 + timedelta(hours=1),
            3000,
            model="GPT",
            provider="openai",
            end_user_id=U1_OLD,
            trace_session_id=S2,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cost=0.25,
            tags=["prod"],
            span_attributes={"region": "US", "score": 6, "flag": False},
        ),
        _span(
            A,
            T3,
            "a5",
            D2,
            5000,
            model="claude",
            provider="anthropic",
            end_user_id=U2,
            trace_session_id=S2,
            prompt_tokens=20,
            completion_tokens=10,
            total_tokens=30,
            cost=1.0,
            span_attributes={"region": "us"},
        ),
        # Deleted, outside the window, and another customer's: none may count.
        _span(A, uid("gone"), "a6", D1, 9000, status="ERROR", cost=9),
        _span(
            A, uid("early"), "a7", D1 - timedelta(days=9), 9000, status="ERROR", cost=9
        ),
        _span(
            B,
            FOREIGN,
            "b1",
            D1,
            9000,
            status="ERROR",
            model="gpt",
            cost=9,
            total_tokens=900,
            prompt_tokens=900,
            end_user_id=U1,
            trace_session_id=S1,
            tags=["Prod"],
            span_attributes={"region": "us", "score": 900},
        ),
        # An agent call that repeats the usage of the model call under it, a
        # wrapper that says it repeats, and a call without a known price.
        _span(
            AGENTS,
            uid("w"),
            "w1",
            D1,
            100,
            observation_type="agent",
            cost=0.5,
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
            span_attributes={"gen_ai.operation.name": "invoke_agent"},
        ),
        _span(
            AGENTS,
            uid("w"),
            "w2",
            D1,
            100,
            parent_span_id="w1",
            cost=0.5,
            prompt_tokens=10,
            completion_tokens=5,
            total_tokens=15,
        ),
        _span(
            AGENTS,
            uid("w"),
            "w3",
            D1,
            100,
            parent_span_id="w1",
            observation_type="agent",
            cost=3,
            total_tokens=90,
            span_attributes={"fi.usage.contribution": "none"},
        ),
        _span(
            AGENTS,
            uid("unpriced"),
            "w4",
            D1,
            100,
            total_tokens=4,
            prompt_tokens=4,
            span_attributes={"fi.cost.kind": "unknown"},
        ),
        # A price of zero that the provider reported is a known cost; a tool that
        # used nothing has no cost to know.
        _span(
            AGENTS,
            uid("unpriced"),
            "w5",
            D1,
            100,
            parent_span_id="w4",
            observation_type="tool",
            span_attributes={"fi.cost.kind": "provider_reported"},
        ),
        _span(
            AGENTS,
            uid("unpriced"),
            "w6",
            D1,
            100,
            parent_span_id="w4",
            observation_type="tool",
            span_attributes={"fi.cost.kind": "unknown"},
        ),
    ]


def _mirrored(rows, **shared):
    return [{"_peerdb_version": 1, "deleted": False, **shared, **row} for row in rows]


def _usage(number, trace, output, *, project=A, at=D1, space=SPACE, **fields):
    config = {
        "trace_id": trace,
        "project_id": project,
        "dataset_id": "",
        "output": {"output": output},
    }
    config.update(fields.pop("config", {}))
    # Half of the stored configs are JSON text inside JSON.
    text = json.dumps(config)
    return {
        "id": str(number),
        "organization_id": ORG,
        "workspace_id": space,
        "status": "success",
        "source": "tracer",
        "source_id": TEMPLATE,
        "created_at": at.isoformat(),
        "config": json.dumps(text) if number % 2 else text,
        **fields,
    }


def _tables():
    yield (
        "curated_end_users",
        [
            {
                "project_id": A,
                "end_user_id": U1,
                "user_id": "ann",
                "user_id_type": "email",
                "version": 1,
            },
            {
                "project_id": A,
                "end_user_id": U2,
                "user_id": "bob",
                "user_id_type": "phone",
                "version": 1,
            },
            {
                "project_id": B,
                "end_user_id": U1,
                "user_id": "mallory",
                "user_id_type": "x",
                "version": 1,
            },
        ],
    )
    yield (
        "end_user_id_remap",
        [{"old_id": U1_OLD, "new_id": U1, "project_id": A, "version": 1}],
    )
    yield "pg_model_hub_prompttemplate", _mirrored([{"id": uid("pt"), "name": "Greet"}])
    yield (
        "pg_model_hub_promptversion",
        _mirrored(
            [
                {
                    "id": uid("pv"),
                    "original_template_id": uid("pt"),
                    "template_version": "v2",
                }
            ]
        ),
    )
    yield (
        "pg_model_hub_promptlabel",
        _mirrored([{"id": uid("pl"), "name": "Production"}]),
    )
    yield (
        "pg_usage_apicalllog",
        _mirrored(
            [
                _usage(1, T1, {"score": 0.2, "choice": "Low"}),
                # A rerun the same day replaces the first.
                _usage(
                    2, T1, {"score": 0.6, "choice": "High"}, at=D1 + timedelta(hours=2)
                ),
                _usage(3, T2, 0.4),
                _usage(4, T3, "Passed", at=D2),
                _usage(5, "", 1.0, project="", source="eval_playground"),
                _usage(6, T2, None, at=D2),
                # Not this trace's project, another workspace, failed, deleted, late.
                _usage(7, FOREIGN, 0.9, project=B),
                _usage(8, FOREIGN, 0.9, project=A),
                _usage(9, T1, 0.9, space=OTHER_SPACE),
                _usage(10, T1, 0.9, status="error"),
                _usage(11, T1, 0.9, deleted=True),
                _usage(12, T1, 0.9, at=END + timedelta(days=3)),
                _usage(20, T1, "Passed", source_id=OTHER_TEMPLATE),
                _usage(21, T2, "Failed", source_id=OTHER_TEMPLATE),
            ]
        ),
    )
    scores = [
        ("k1", T1, None, LABEL, {"selected": ["Good", "Fast"]}, D1),
        ("k2", None, "a4", LABEL, {"selected": ["Bad"]}, D1),
        ("k3", T3, None, LABEL, {"selected": ["Good"]}, D2),
        ("k4", T1, None, VOTE, {"value": "up"}, D1),
        ("k5", T2, None, VOTE, {"value": False}, D1),
        ("k6", T1, None, STARS, {"rating": 4}, D1),
        ("k7", T2, None, STARS, {"rating": 2}, D1),
    ]
    rows = [
        {
            "id": uid(name),
            "trace_id": trace,
            "observation_span_id": span,
            "label_id": label,
            "value": json.dumps(value),
            "organization_id": ORG,
            "tracer_project_id": A,
            "created_at": at.isoformat(),
        }
        for name, trace, span, label, value, at in scores
    ]
    rows += [
        {**rows[0], "id": uid("k8"), "deleted": True},
        {**rows[0], "id": uid("k9"), "organization_id": OTHER_ORG},
        {**rows[0], "id": uid("k10"), "trace_id": FOREIGN},
    ]
    yield "pg_model_hub_score", _mirrored(rows)
    yield "pg_tracer_eval_logger", _mirrored(
        [
            {"id": uid("e1"), "trace_id": T1, "observation_span_id": "a2", "output_float": 0.5, "output_bool": True, "output_str_list": '["Yes"]'},
            {"id": uid("e2"), "trace_id": T2, "observation_span_id": "a4", "output_float": 0.9, "output_bool": False, "output_str_list": '["yes"]'},
            {"id": uid("e3"), "trace_session_id": S2, "target_type": "session", "output_float": 0.1, "output_bool": None},
            {"id": uid("e4"), "trace_id": T1, "observation_span_id": "a2", "output_float": 0.0, "status": "errored"},
            {"id": uid("e5"), "trace_id": T1, "observation_span_id": "a2", "output_float": 0.0, "deleted": True},
            {"id": uid("e6"), "trace_id": FOREIGN, "observation_span_id": "b1", "output_float": 0.0},
        ],
        custom_eval_config_id=CONFIG, created_at=D1.isoformat(),
    )  # fmt: skip
    yield (
        "pg_model_hub_dataset",
        _mirrored(
            [
                {
                    "id": uid("d1"),
                    "name": "Alpha",
                    "workspace_id": SPACE,
                    "organization_id": ORG,
                },
                {
                    "id": uid("d2"),
                    "name": "alpha",
                    "workspace_id": SPACE,
                    "organization_id": ORG,
                },
                {
                    "id": uid("d9"),
                    "name": "Alpha",
                    "workspace_id": OTHER_SPACE,
                    "organization_id": OTHER_ORG,
                },
            ]
        ),
    )
    yield (
        "pg_model_hub_column",
        _mirrored(
            [
                {
                    "id": uid("c1"),
                    "dataset_id": uid("d1"),
                    "name": "quality",
                    "source": "evaluation",
                    "source_id": TEMPLATE,
                },
                {
                    "id": uid("c2"),
                    "dataset_id": uid("d1"),
                    "name": "price",
                    "source": "OTHERS",
                    "source_id": None,
                },
                {
                    "id": uid("c3"),
                    "dataset_id": uid("d2"),
                    "name": "price",
                    "source": "OTHERS",
                    "source_id": None,
                },
                {
                    "id": uid("c9"),
                    "dataset_id": uid("d9"),
                    "name": "quality",
                    "source": "evaluation",
                    "source_id": TEMPLATE,
                },
            ]
        ),
    )
    cells = [
        ("x1", "d1", "c1", "Pass", "pass"),
        ("x2", "d1", "c1", "fail", "pass"),
        ("x3", "d1", "c2", "15", "error"),
        ("x4", "d2", "c3", "20", "pass"),
        ("x9", "d9", "c9", "pass", "pass"),
    ]
    yield (
        "pg_model_hub_cell",
        _mirrored(
            [
                {
                    "id": uid(name),
                    "dataset_id": uid(dataset),
                    "column_id": uid(column),
                    "value": value,
                    "status": status,
                    "created_at": D1.isoformat(),
                    "prompt_tokens": 7,
                }
                for name, dataset, column, value, status in cells
            ]
            + [
                {
                    "id": uid("x5"),
                    "dataset_id": uid("d1"),
                    "column_id": uid("c1"),
                    "value": "pass",
                    "created_at": D1.isoformat(),
                    "deleted": True,
                }
            ]
        ),
    )
    yield (
        "pg_simulate_scenarios",
        _mirrored(
            [
                {
                    "id": uid("sc1"),
                    "name": "Refund",
                    "scenario_type": "script",
                    "workspace_id": SPACE,
                },
                {
                    "id": uid("sc9"),
                    "name": "Refund",
                    "scenario_type": "script",
                    "workspace_id": OTHER_SPACE,
                },
            ]
        ),
    )
    yield (
        "pg_simulate_agent_definition",
        _mirrored([{"id": uid("ag"), "agent_name": "Bot"}]),
    )
    yield (
        "pg_simulate_agent_version",
        _mirrored(
            [{"id": uid("av"), "agent_definition_id": uid("ag"), "version_number": 3}]
        ),
    )
    yield "pg_simulate_run_test", _mirrored([{"id": uid("rt"), "name": "Nightly"}])
    yield (
        "pg_simulate_test_execution",
        _mirrored([{"id": uid("te"), "run_test_id": uid("rt")}]),
    )
    call = {
        "test_execution_id": uid("te"),
        "scenario_id": uid("sc1"),
        "agent_version_id": uid("av"),
        "simulation_call_type": "voice",
        "created_at": D1.isoformat(),
    }
    persona = {"row_data": {"persona": "{'name': 'Zoe', 'gender': 'female'}"}}
    yield "pg_simulate_call_execution", _mirrored(
        [
            {**call, "id": uid("ce1"), "status": "completed", "duration_seconds": 10, "talk_ratio": 1.0, "call_metadata": json.dumps(persona), "customer_latency_metrics": json.dumps({"systemMetrics": {"voice": 120}}), "eval_outputs": json.dumps({"quality": {"output": 0.8, "status": "completed"}, "verdict": {"output": "Passed"}, "tone": {"output": {"choices": ["Calm", "Kind"]}}})},
            {**call, "id": uid("ce2"), "status": "failed", "duration_seconds": 30, "ended_reason": "timeout", "eval_outputs": json.dumps({"quality": {"output": 40}, "verdict": {"output": "Failed"}, "tone": {"output": ["Calm"]}})},
            {**call, "id": uid("ce9"), "status": "failed", "duration_seconds": 900, "scenario_id": uid("sc9")},
            {**call, "id": uid("ce8"), "status": "failed", "duration_seconds": 900, "deleted": True},
        ]
    )  # fmt: skip


@pytest.fixture(scope="module")
def client():
    with _server() as started:
        spans = _spans()
        started.insert_rows("spans", spans)
        # A deletion is a newer row of the same span, as ``writers.deletes`` does.
        gone = next(row for row in spans if row["span_id"] == "a6")
        started.insert_rows(
            "spans", [{**gone, "is_deleted": 1, "_version": gone["_version"] + 1}]
        )
        for table, rows in _tables():
            # The mirror adds columns the schema pack does not declare.
            started.insert_rows(table, rows, check_columns=False)
        yield started


@pytest.fixture
def run(client):
    service = TrajectDbQueryService(client)

    def _run(statement):
        sql, params = statement
        for word in (
            " FINAL",
            "ARGMAX",
            "GROUPING SETS",
            "LIMIT 1 BY",
            "SETTINGS",
            "%(",
        ):
            assert word not in sql.upper()
        assert HOSTILE not in sql
        return helpers.read_rows(sql, params, service=service)

    return _run


# -- trace dashboards ---------------------------------------------------------------------


def _config(metric=None, **extra):
    return {
        "project_ids": [A],
        "organization_id": ORG,
        "workspace_id": SPACE,
        "granularity": "day",
        "time_range": MONTH,
        "metrics": [metric or {}],
        "filters": [],
        "breakdowns": [],
        **extra,
    }


def _chart(run, metric, builder=helpers.DashboardQueryBuilder, **extra):
    """``{label: {day: value}}`` of one metric, through the response shape."""
    made = builder(_config(metric, **extra))
    rows = run(made.build_metric_query(metric))
    kwargs = (
        {"gate_breakdowns": False} if builder is helpers.DashboardQueryBuilder else {}
    )
    shaped = made.format_results([(made.metric_info(metric), rows)], **kwargs)
    published = shaped["metrics"][0]
    assert [p["timestamp"] for p in published["series"][0]["data"]] == [DAY1, DAY2]
    return {
        series["name"]: tuple(point["value"] for point in series["data"])
        for series in published["series"]
    }


def _system(name, aggregation="avg", **extra):
    return {"name": name, "type": "system_metric", "aggregation": aggregation, **extra}


def _where(name, operator, value=None, kind="system_metric", **extra):
    return {
        "metric_type": kind,
        "metric_name": name,
        "operator": operator,
        "value": value,
        "source": "traces",
        **extra,
    }


def _attribute(key, operator, value=None, kind="text"):
    config = {
        "filter_type": kind,
        "filter_op": operator,
        "filter_value": value,
        "col_type": "SPAN_ATTRIBUTE",
    }
    return _where(
        key,
        operator,
        value,
        "custom_attribute",
        canonical_filter={"column_id": key, "filter_config": config},
    )


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        (_system("latency"), (2000, 5000)),  # roots only
        (_system("latency", "p95"), (3000, 5000)),
        (_system("latency", "max"), (3000, 5000)),
        (_system("error_rate"), (50, 0)),
        (_system("error_rate", "sum"), (2, 0)),
        (_system("cost", "sum"), (0.75, 1)),
        (_system("tokens", "sum"), (17, 30)),
        (_system("input_tokens", "sum"), (11, 20)),
        (_system("output_tokens", "sum"), (6, 10)),
        (_system("span_count", "count"), (4, 1)),
        (_system("trace_count"), (2, 1)),
        (_system("session_count"), (2, 1)),
        (_system("user_count"), (1, 1)),  # a merged user is one user
        (_system("model"), (2, 1)),
        (_system("time_to_first_token"), (2000, None)),  # sent in seconds
        (_system("agent_talk_percentage"), (None, None)),
    ],
)
def test_system_metrics(run, metric, expected):
    assert _chart(run, metric) == {"total": expected}


@pytest.mark.parametrize(
    ("breakdown", "expected"),
    [
        (
            "model",
            {
                "(not set)": (2, None),
                "gpt": (1, None),
                "GPT": (1, None),
                "claude": (None, 1),
            },
        ),
        ("status", {"OK": (2, 1), "ERROR": (2, None)}),
        ("span_kind", {"agent": (1, None), "llm": (2, 1), "tool": (1, None)}),
        ("user", {"ann": (4, None), "bob": (None, 1)}),
        ("user_id_type", {"email": (4, None), "phone": (None, 1)}),
        ("tag", {"Prod": (1, None), "x": (1, None), "prod": (1, None)}),
        ("session", {S1: (3, None), S2: (1, 1)}),
        ("project", {A: (4, 1)}),
        ("prompt_name", {"(not set)": (3, 1), "Greet": (1, None)}),
        ("prompt_version", {"(not set)": (3, 1), "Greet v2": (1, None)}),
        ("prompt_label", {"(not set)": (3, 1), "Production": (1, None)}),
        ("environment", {"default": (4, 1)}),
    ],
)
def test_breakdowns(run, breakdown, expected):
    counted = _chart(run, _system("span_count"), breakdowns=[{"name": breakdown}])
    assert counted == expected


def test_a_label_shared_by_several_ids_is_aggregated_as_one(run):
    """The two ids of the merged user: the median is over all of its roots."""
    chart = _chart(run, _system("latency", "avg"), breakdowns=[{"name": "user"}])
    assert chart["ann"] == (2000, None)


def test_attribute_breakdown_and_metric(run):
    by_region = [{"name": "region", "type": "custom_attribute"}]
    metric = {
        "name": "score",
        "type": "custom_attribute",
        "attribute_key": "score",
        "aggregation": "sum",
    }
    assert _chart(run, metric) == {"total": (12, None)}
    assert _chart(run, metric, breakdowns=by_region) == {
        "US": (6, None),
        "EU": (4, None),
        "us": (2, None),
    }
    flags = [{"name": "flag", "type": "custom_attribute", "attribute_type": "boolean"}]
    assert _chart(run, _system("span_count"), breakdowns=flags) == {
        "1": (1, None),
        "0": (1, None),
    }
    both = [{"name": "status"}, *by_region]
    assert _chart(run, _system("span_count"), breakdowns=both)["OK / us"] == (1, 1)


def test_text_attributes_refuse_an_average():
    metric = {
        "type": "custom_attribute",
        "attribute_key": "region",
        "attribute_type": "string",
        "aggregation": "avg",
    }
    with pytest.raises(helpers.InvalidMetricCombinationError, match="text attribute"):
        helpers.DashboardQueryBuilder(_config()).build_metric_query(metric)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_where("model", "contains", ["gpt"]), (1, None)),  # exact case
        (_where("model", "not_contains", ["gpt"]), (3, 1)),
        (_where("model", "str_contains", "la"), (None, 1)),
        (_where("model", "str_contains", "_"), (None, None)),  # not a wildcard
        (_where("status", "equal_to", "ERROR"), (2, None)),
        (_where("latency", "greater_than", 900), (2, 1)),
        (_where("latency", "between", [300, 1000]), (2, None)),
        (_where("cost", "not_between", [0.1, 0.6]), (2, 1)),
        (_where("user", "equal_to", "ann"), (4, None)),
        (_where("user", "not_equal_to", "ann"), (None, 1)),
        (_where("session", "equal_to", S2), (1, 1)),
        (_where("prompt_name", "is_set"), (1, None)),
        (_where("environment", "is_set"), (None, None)),
        (_where("tags", "contains", ["Prod"]), (1, None)),
        (_where("tags", "not_contains", ["Prod"]), (3, 1)),
        (_where("tags", "is_not_set"), (2, 1)),
        (_attribute("region", "equals", "US"), (2, 1)),  # attributes ignore case
        (_attribute("region", "not_equals", "us"), (1, None)),  # held, but other
        (_attribute("region", "in", ["eu"]), (1, None)),
        (_attribute("region", "contains", "u"), (3, 1)),
        (_attribute("region", "is_null"), (1, None)),
        (_attribute("score", "greater_than", 3, "number"), (2, None)),
        (_attribute("score", "between", [2, 4], "number"), (2, None)),
        (_attribute("flag", "equals", True, "boolean"), (1, None)),
        (_attribute("flag", "not_equals", True, "boolean"), (1, None)),
        (_attribute("list", "contains", ["Red"], "array"), (1, None)),
        (_attribute("list", "contains", ["red"], "array"), (None, None)),
        (_attribute("list", "contains", [3], "array"), (1, None)),
        (_attribute("list", "not_contains", ["red"], "array"), (1, None)),
        (_attribute("list", "is_null", None, "array"), (3, 1)),
        (_attribute("obj", "equals", {"k": 1}, "map"), (1, None)),
        (_attribute("obj", "contains", {"k": 2}, "map"), (None, None)),
        (_attribute(HOSTILE, "equals", "yes"), (1, None)),
        (_attribute("region", "equals", HOSTILE), (None, None)),
        (_where("model", "equal_to", HOSTILE), (None, None)),
        # A filter of another source is not this chart's.
        ({**_where("scenario", "equal_to", "x"), "source": "simulation"}, (4, 1)),
    ],
)
def test_filters(run, item, expected):
    assert _chart(run, _system("span_count"), filters=[item]) == {"total": expected}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_where("has_eval", "equal_to", True), (4, None)),
        (_where("has_eval", "not_equal_to", True), (None, 1)),
        (_where("has_eval", "is_set"), (4, 1)),
        (_where("has_eval", "is_not_set"), (None, None)),
        # T1 and T2 hold both labels, T2 one of them on its span; T3 only one.
        (_where("has_annotation", "equal_to", True), (4, None)),
        (_where("has_annotation", "equal_to", False), (None, 1)),
        (
            _where(
                LABEL,
                "contains",
                ["Good"],
                "annotation_metric",
                output_type="categorical",
            ),
            (3, 1),
        ),
        (
            _where(
                LABEL,
                "contains",
                ["good"],
                "annotation_metric",
                output_type="categorical",
            ),
            (None, None),
        ),
        (
            _where(
                LABEL,
                "is_not_set",
                None,
                "annotation_metric",
                output_type="categorical",
            ),
            (None, None),
        ),
        (
            _where(
                VOTE,
                "equal_to",
                "Thumbs Down",
                "annotation_metric",
                output_type="thumbs_up_down",
            ),
            (1, None),
        ),
        (
            _where(STARS, "greater_than", 3, "annotation_metric", output_type="star"),
            (3, None),
        ),
    ],
)
def test_membership_filters(run, item, expected):
    labels = {A: [LABEL, VOTE]}
    chart = _chart(
        run,
        _system("span_count"),
        filters=[item],
        annotation_label_ids_by_project=labels,
    )
    assert chart == {"total": expected}


def test_annotation_presence_needs_the_label_sets():
    item = _where("has_annotation", "equal_to", True)
    with pytest.raises(helpers.InvalidMetricCombinationError, match="unavailable"):
        helpers.DashboardQueryBuilder(_config(filters=[item])).build_metric_query(
            _system("cost")
        )


def test_the_whole_window_value_is_not_made_of_buckets(run):
    metric = _system("latency", "p50")
    builder = helpers.DashboardQueryBuilder(
        _config(metric, breakdowns=[{"name": "status"}])
    )
    builder.include_period_aggregate = True
    rows = run(builder.build_metric_query(metric))
    shaped = builder.format_results(
        [(builder.metric_info(metric), rows)], gate_breakdowns=False
    )
    series = shaped["metrics"][0]["series"]
    assert [s["name"] for s in series] == ["OK"]
    assert series[0]["aggregate_value"] == 3000
    assert [p["value"] for p in series[0]["data"]][1] == 5000


@pytest.mark.parametrize(
    ("granularity", "first"),
    [
        ("minute", "2026-12-01T10:00:00+00:00"),
        ("hour", "2026-12-01T10:00:00+00:00"),
        ("day", DAY1),
        ("week", "2026-11-30T00:00:00+00:00"),
        ("month", "2026-12-01T00:00:00+00:00"),
        ("year", "2026-01-01T00:00:00+00:00"),
    ],
)
def test_every_bucket_is_one_the_response_has(run, granularity, first):
    metric = _system("span_count")
    config = _config(metric, granularity=granularity)
    builder = helpers.DashboardQueryBuilder(config)
    rows = run(builder.build_metric_query(metric))
    buckets = helpers.generate_time_buckets(START, END, granularity)
    assert rows[0]["time_bucket"].isoformat() == first
    assert {row["time_bucket"].isoformat() for row in rows} <= set(buckets)
    assert sum(row["value"] for row in rows) == 5


def test_months_across_a_year(run):
    config = _config(
        granularity="month",
        time_range={
            "custom_start": "2026-11-01T00:00:00Z",
            "custom_end": "2027-02-01T00:00:00Z",
        },
    )
    builder = helpers.DashboardQueryBuilder(config)
    rows = run(builder.build_metric_query(_system("span_count")))
    assert {r["time_bucket"].isoformat(): r["value"] for r in rows} == {
        "2026-11-01T00:00:00+00:00": 1,
        "2026-12-01T00:00:00+00:00": 5,
    }


def test_group_by_keeps_the_top_values_and_the_rest(run):
    group = {"type": "attribute", "key": "region", "limit": 1}
    metric = _system("span_count")
    chart = _chart(
        run,
        metric,
        group_by=group,
        breakdowns=[{"name": "region", "type": "custom_attribute"}],
    )
    assert chart == {"us": (1, 1), "other": (2, None)}
    by_tag = {"type": "tag", "limit": 2}
    chart = _chart(run, metric, group_by=by_tag, breakdowns=[{"name": "tag"}])
    assert chart == {"Prod": (1, None), "prod": (1, None), "other": (1, None)}


def test_group_by_has_a_whole_window_value(run):
    metric = _system("latency", "p50")
    config = _config(
        metric,
        group_by={"type": "attribute", "key": "region", "limit": 1},
        breakdowns=[{"name": "region", "type": "custom_attribute"}],
    )
    builder = helpers.DashboardQueryBuilder(config)
    builder.include_period_aggregate = True
    rows = run(builder.build_metric_query(metric))
    shaped = builder.format_results(
        [(builder.metric_info(metric), rows)], gate_breakdowns=False
    )
    whole = {s["name"]: s["aggregate_value"] for s in shaped["metrics"][0]["series"]}
    # Roots only: 1000 and 5000 ms are "us", 3000 ms is "US".
    assert whole["other"] == 3000
    assert whole["us"] in (1000, 5000)


def test_group_by_key_must_be_a_known_scalar(client):
    from tracer.services.dashboard_group_by import bind_dashboard_group_by

    def seen(key, kind, workspace=SPACE):
        return {
            "organization_id": ORG,
            "workspace_id": workspace,
            "project_id": A,
            "attribute_key": key,
            "attribute_type": kind,
        }

    client.insert_rows(
        "fi_observed_attribute_keys",
        [
            seen("region", "string"),
            seen("mixed", "string"),
            seen("mixed", "number"),
            seen("list", "array"),
            seen("secret", "string", OTHER_SPACE),
        ],
    )
    service = TrajectDbQueryService(client)

    def bind(key):
        config = _config(group_by={"type": "attribute", "key": key, "limit": 3})
        return bind_dashboard_group_by(config, executor=service)["breakdowns"]

    assert bind("region") == [
        {
            "type": "custom_attribute",
            "name": "region",
            "source": "traces",
            "attribute_type": "string",
        }
    ]
    for key in ("mixed", "list", "secret", "unknown", HOSTILE):
        with pytest.raises(ValueError, match="scalar attribute"):
            bind(key)


def test_a_project_scope_is_required():
    with pytest.raises(ValueError, match="needs its projects"):
        helpers.DashboardQueryBuilder(_config(project_ids=[])).build_metric_query(
            _system("cost")
        )


@pytest.mark.parametrize("name", ["skill", "skill_version"])
def test_skills_are_refused_and_never_ignored(name):
    builder = helpers.DashboardQueryBuilder(_config(breakdowns=[{"name": name}]))
    with pytest.raises(helpers.InvalidMetricCombinationError, match="Skill"):
        builder.build_metric_query(_system("cost"))


def test_too_many_rows_are_a_read_budget_error(client):
    service = TrajectDbQueryService(client)
    with pytest.raises(Exception) as caught:  # noqa: PT011 - the kind is the point
        helpers.read_rows(
            "SELECT span_id FROM spans WHERE project_id = {p:String}",
            {"p": A},
            service=service,
            max_rows=2,
        )
    assert is_read_budget_error(caught.value)


# -- evals and annotations as metrics ----------------------------------------------------------


@pytest.fixture
def templates(monkeypatch):
    """Names the template ids; finding them is PostgreSQL's part."""
    monkeypatch.setattr(
        helpers.DashboardQueryBuilder,
        "_eval_template",
        lambda self, item, fallback: str(fallback),
    )


def _eval(aggregation="avg", output_type="SCORE", **extra):
    return {
        "name": TEMPLATE,
        "type": "eval_metric",
        "aggregation": aggregation,
        "output_type": output_type,
        **extra,
    }


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        # Day 1: T1's rerun 0.6, T2 0.4, the playground 1.0. Day 2: T3 passed;
        # T2's run has no output, so it has no number but is still a run.
        (_eval(), (0.666667, 1)),
        (_eval("count"), (3, 2)),
        (_eval("max"), (1, 1)),
        (_eval("pass_count", "PASS_FAIL"), (1, 1)),
        (_eval("pass_rate", "PASS_FAIL"), (0.333333, 0.5)),
        (_eval("fail_count", "PASS_FAIL"), (2, 1)),
    ],
)
def test_eval_metrics(run, templates, metric, expected):
    assert _chart(run, metric) == {"total": expected}


@pytest.mark.parametrize(
    ("breakdown", "expected"),
    [
        ({"name": "source"}, {"tracer": (2, 2), "eval_playground": (1, None)}),
        ({"name": "project"}, {A: (2, 2), "(playground)": (1, None)}),
        ({"name": "span_kind"}, {"agent": (1, None), "llm": (1, 2), "(not set)": (1, None)}),
        ({"name": "user"}, {"ann": (2, 1), "bob": (None, 1)}),
        ({"name": "region", "type": "custom_attribute"}, {"us": (1, 1), "US": (1, 1), "(not set)": (1, None)}),
        ({"name": OTHER_TEMPLATE, "type": "eval_metric", "output_type": "PASS_FAIL"}, {"Passed": (1, None), "Failed": (1, None), "(not set)": (1, 2)}),
    ],
)  # fmt: skip
def test_eval_breakdowns(run, templates, breakdown, expected):
    assert _chart(run, _eval("count"), breakdowns=[breakdown]) == expected


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_where("source", "equal_to", "tracer"), (2, 2)),
        (_where("model", "equal_to", "GPT"), (1, 1)),
        (_attribute("region", "equals", "us"), (2, 2)),
        (
            _where(
                OTHER_TEMPLATE,
                "equal_to",
                "Passed",
                "eval_metric",
                output_type="PASS_FAIL",
            ),
            (1, None),
        ),
        (
            _where(TEMPLATE, "greater_than", 0.5, "eval_metric", output_type="SCORE"),
            (2, None),
        ),
        (
            _where(TEMPLATE, "is_not_set", None, "eval_metric", output_type="SCORE"),
            (None, 2),
        ),
        (
            _where(STARS, "equal_to", 4, "annotation_metric", output_type="star"),
            (1, None),
        ),
    ],
)
def test_eval_filters(run, templates, item, expected):
    assert _chart(run, _eval("count"), filters=[item]) == {"total": expected}


def test_spans_by_and_filtered_by_an_eval(run, templates):
    by_eval = {
        "name": OTHER_TEMPLATE,
        "type": "eval_metric",
        "output_type": "PASS_FAIL",
    }
    assert _chart(run, _system("span_count"), breakdowns=[by_eval]) == {
        "Passed": (3, None),
        "Failed": (1, None),
        "(not set)": (None, 1),
    }
    passed = _where(
        OTHER_TEMPLATE, "equal_to", True, "eval_metric", output_type="PASS_FAIL"
    )
    assert _chart(run, _system("span_count"), filters=[passed]) == {"total": (3, None)}
    unset = _where(
        OTHER_TEMPLATE, "is_not_set", None, "eval_metric", output_type="PASS_FAIL"
    )
    assert _chart(run, _system("span_count"), filters=[unset]) == {"total": (None, 1)}


def test_eval_score_distribution(run, templates):
    metric = _eval("count")
    builder = helpers.DashboardQueryBuilder(_config(metric, query_mode="distribution"))
    rows = run(builder.build_metric_query(metric))
    published = builder.format_distribution_results(
        [(builder.metric_info(metric), rows)]
    )["metrics"][0]
    points = published["series"][0]["data"]
    # 0.4 and 0.6 and twice 1.0, in tenths of the range 0.4 to 1.
    assert (points[0]["bucket_start"], points[-1]["bucket_end"]) == (0.4, 1.0)
    assert sum(point["value"] for point in points) == 4
    assert (points[0]["value"], points[-1]["value"]) == (1, 2)
    assert published["unscored_count"] == 1


@pytest.mark.parametrize(
    ("label", "kind", "aggregation", "breakdown", "expected"),
    [
        (LABEL, "categorical", "count", False, {"total": (2, 1)}),
        (
            LABEL,
            "categorical",
            "count",
            True,
            {"Good": (1, 1), "Fast": (1, None), "Bad": (1, None)},
        ),
        (VOTE, "thumbs_up_down", "avg", False, {"total": (50, None)}),
        (STARS, "star", "avg", False, {"total": (3, None)}),
        (STARS, "star", "count", True, {"4": (1, None), "2": (1, None)}),
    ],
)
def test_annotation_metrics(run, label, kind, aggregation, breakdown, expected):
    metric = {
        "name": label,
        "label_id": label,
        "type": "annotation_metric",
        "aggregation": aggregation,
        "output_type": kind,
    }
    own = [
        {
            "name": label,
            "label_id": label,
            "type": "annotation_metric",
            "output_type": kind,
        }
    ]
    assert _chart(run, metric, breakdowns=own if breakdown else []) == expected


def test_annotations_filtered_by_their_trace(run):
    metric = {
        "name": LABEL,
        "label_id": LABEL,
        "type": "annotation_metric",
        "aggregation": "count",
        "output_type": "categorical",
    }
    assert _chart(run, metric, filters=[_where("model", "equal_to", "GPT")]) == {
        "total": (1, None)
    }
    assert _chart(run, metric, filters=[_where("user", "equal_to", "bob")]) == {
        "total": (None, 1)
    }


# -- labels that hold a URL --------------------------------------------------------------------


def test_url_labels_are_dropped_unless_proven(monkeypatch):
    """Which recordings are kept is PostgreSQL's part; this checks what is asked
    and what is done with the answer."""
    from types import SimpleNamespace

    from tracer.services.trajectdb import value_recording_gate as gate

    asked = []

    def decide(values, **kwargs):
        asked.append(
            (tuple(values), kwargs["project_ids"], kwargs.get("attribute_key"))
        )
        kept = frozenset(v for v in values if "kept" in v)
        return SimpleNamespace(served=kept, errored=False)

    monkeypatch.setattr(gate, "decide_url_values", decide)
    monkeypatch.setattr(gate, "value_holds_a_url", lambda value: "://" in value)
    builder = helpers.DashboardQueryBuilder(
        _config(
            breakdowns=[{"name": "clip", "type": "custom_attribute"}, {"name": "user"}]
        )
    )
    rows = [
        {"breakdown_value": label, "value": 1}
        for label in (
            "https://kept / ann",
            "https://gone / ann",
            "x / https://user",
            "plain / ann",
        )
    ]
    ((_, shown),) = builder.gate_breakdown_results([({"type": "system_metric"}, rows)])
    assert [row["breakdown_value"] for row in shown] == [
        "https://kept / ann",
        "plain / ann",
    ]
    assert asked == [(("https://kept", "https://gone"), [A], "clip")]


# -- dataset dashboards --------------------------------------------------------------------------


def _dataset(run, metric, **extra):
    extra = {
        "dataset_ids": [uid("d1"), uid("d2")],
        "workspace_id": "",
        "workflow": "dataset",
        **extra,
    }
    return _chart(run, metric, helpers.DatasetQueryBuilder, **extra)


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        (_system("row_count"), (4, None)),
        (_system("prompt_tokens", "sum"), (28, None)),
        (_system("cell_error_rate"), (25, None)),
        (_system("dataset"), (2, None)),
        (
            {"type": "eval_metric", "config_id": TEMPLATE, "output_type": "PASS_FAIL"},
            (50, None),
        ),
        (
            {"type": "custom_column", "column_id": uid("c2"), "aggregation": "avg"},
            (15, None),
        ),
    ],
)
def test_dataset_metrics(run, metric, expected):
    assert _dataset(run, metric) == {"total": expected}


def test_dataset_breakdown_filter_and_scope(run):
    count = _system("row_count")
    by_name = [{"name": "dataset", "source": "datasets"}]
    assert _dataset(run, count, breakdowns=by_name) == {
        "Alpha": (3, None),
        "alpha": (1, None),
    }
    named = [{**_where("dataset", "contains", ["Alpha"]), "source": "datasets"}]
    assert _dataset(run, count, filters=named) == {"total": (3, None)}
    whole_space = _dataset(run, count, dataset_ids=[], workspace_id=SPACE)
    assert whole_space == {"total": (4, None)}
    with pytest.raises(ValueError, match="needs its datasets"):
        _dataset(run, count, dataset_ids=[])


# -- simulation dashboards -------------------------------------------------------------------------


def _simulation(run, metric, **extra):
    return _chart(run, metric, helpers.SimulationQueryBuilder, **extra)


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        (_system("call_count"), (2, None)),
        (_system("duration"), (20, None)),
        (_system("success_rate"), (50, None)),
        (_system("failure_rate", "sum"), (1, None)),
        (_system("tts_latency"), (120, None)),
        (_system("talk_ratio"), (50, None)),
        (_system("scenario"), (1, None)),
        ({"type": "eval_metric", "name": "quality", "aggregation": "avg"}, (0.6, None)),
        (
            {"type": "eval_metric", "name": "verdict", "output_type": "PASS_FAIL"},
            (50, None),
        ),
        (
            {
                "type": "eval_metric",
                "name": "tone",
                "output_type": "CHOICE",
                "aggregation": "count_distinct",
            },
            (2, None),
        ),
        (
            {"type": "eval_metric", "name": HOSTILE, "aggregation": "count"},
            (None, None),
        ),
    ],
)
def test_simulation_metrics(run, metric, expected):
    assert _simulation(run, metric) == {"total": expected}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("agent_version", {"Bot v3": (2, None)}),
        ("run_test", {"Nightly": (2, None)}),
        ("persona", {"Zoe": (1, None), "(not set)": (1, None)}),
        ("persona_gender", {"female": (1, None), "(not set)": (1, None)}),
        ("status", {"completed": (1, None), "failed": (1, None)}),
    ],
)
def test_simulation_breakdowns(run, name, expected):
    chart = _simulation(
        run, _system("call_count"), breakdowns=[{"name": name, "source": "simulation"}]
    )
    assert chart == expected


def test_simulation_filters_and_scope(run):
    count = _system("call_count")
    longer = {**_where("duration", "greater_than", 20), "source": "simulation"}
    assert _simulation(run, count, filters=[longer]) == {"total": (1, None)}
    unset = {**_where("ended_reason", "is_not_set"), "source": "simulation"}
    assert _simulation(run, count, filters=[unset]) == {"total": (1, None)}
    other = _simulation(run, count, agent_definition_ids=[uid("nobody")])
    assert other == {"total": (None, None)}
    with pytest.raises(ValueError, match="needs its workspace"):
        _simulation(run, count, workspace_id="")


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (helpers.end_user_values_query([A], "user_id"), ["ann", "bob"]),
        (helpers.end_user_values_query([A], "user_id", search="AN"), ["ann"]),
        (helpers.end_user_values_query([A], "user_id_type", limit=1), ["email"]),
        (helpers.cell_status_values_query(SPACE), ["error", "pass"]),
        (helpers.simulation_values_query(SPACE, "status"), ["completed", "failed"]),
        (helpers.simulation_values_query(SPACE, "agent_version"), ["Bot v3"]),
        (helpers.simulation_values_query(SPACE, "duration"), ["10", "30"]),
        (helpers.simulation_values_query(SPACE, "persona", search=HOSTILE), []),
        (helpers.simulation_values_query(uid("nowhere"), "status"), []),
    ],
)
def test_filter_values(run, statement, expected):
    assert [str(row["val"]) for row in run(statement)] == expected


def test_which_eval_configs_have_results(run):
    other = uid("unused-config")
    for since, expected in ((None, [CONFIG]), (D1, [CONFIG]), (D2, [])):
        rows = run(helpers.used_eval_configs_query([CONFIG, other], since))
        assert [row["config_id"] for row in rows] == expected


# -- project charts ----------------------------------------------------------------------------------

CHART_WINDOW = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2026-12-01T00:00:00.000Z", "2026-12-03T00:00:00.000Z"],
    },
}


def _list_filter(column, operator, value, filter_type="text", col_type="SYSTEM_METRIC"):
    return {
        "column_id": column,
        "filter_config": {
            "col_type": col_type,
            "filter_type": filter_type,
            "filter_op": operator,
            "filter_value": value,
        },
    }


def _reader(client, *filters, project=A, interval="day"):
    return helpers.ObserveChartReader(
        project,
        [CHART_WINDOW, *filters],
        interval,
        service=TrajectDbQueryService(client),
    )


def _values(points, key="value"):
    assert [point["timestamp"] for point in points] == [DAY1, DAY2]
    return [point[key] for point in points]


def test_project_metric_bundle(client):
    bundle = _reader(client).system_metrics()
    assert (
        _values(bundle["latency"])
        == _values(bundle["latency"], "latency")
        == [1125, 5000]
    )
    assert (
        _values(bundle["tokens"])
        == _values(bundle["total_tokens"], "tokens")
        == [17, 30]
    )
    assert _values(bundle["input_tokens"]) == [11, 20]
    assert _values(bundle["output_tokens"]) == [6, 10]
    assert _values(bundle["cost"]) == _values(bundle["cost"], "cost") == [0.1875, 1.0]
    assert _values(bundle["traffic"], "traffic") == [4, 1]
    assert _values(bundle["error_rate"]) == [50, 0]
    assert _values(bundle["time_to_first_token"]) == [None, None]
    assert bundle["cost"][0]["cost_coverage"] == {
        "status": "complete",
        "known_subtotal": 0.75,
        "known_fact_count": 2,
        "unknown_fact_count": 0,
    }
    assert (bundle["query_status"], bundle["query_complete"]) == ("complete", True)
    assert (bundle["query_sampled"], bundle["query_count"]) == (False, 2)


@pytest.mark.parametrize(
    ("item", "traffic"),
    [
        (_list_filter("model", "equals", "gpt"), [2, 0]),  # any case, as in the lists
        (_list_filter("status", "equals", "ERROR"), [2, 0]),
        (_list_filter("latency_ms", "greater_than", 500, "number"), [2, 1]),
        (_list_filter("region", "equals", "us", col_type="SPAN_ATTRIBUTE"), [2, 1]),
        (_list_filter(HOSTILE, "equals", "yes", col_type="SPAN_ATTRIBUTE"), [1, 0]),
        (_list_filter("region", "equals", HOSTILE, col_type="SPAN_ATTRIBUTE"), [0, 0]),
        (_list_filter("model", "in", ["claude", HOSTILE]), [0, 1]),
        (
            _list_filter(
                "created_at",
                "not_between",
                ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"],
                "datetime",
            ),
            [0, 1],
        ),
    ],
)
def test_project_metrics_with_the_filters_of_the_span_list(client, item, traffic):
    assert (
        _values(_reader(client, item).system_metrics()["traffic"], "traffic") == traffic
    )


def test_repeated_usage_is_counted_once(client):
    bundle = _reader(client, project=AGENTS).system_metrics()
    assert bundle["query_count"] == 3
    assert _values(bundle["tokens"]) == [19, 0]
    assert _values(bundle["input_tokens"]) == [14, 0]
    assert _values(bundle["output_tokens"]) == [5, 0]
    assert _values(bundle["traffic"], "traffic") == [6, 0]
    assert _values(bundle["cost"]) == [pytest.approx(0.5 / 6), 0]
    assert bundle["cost"][0]["cost_coverage"] == {
        "status": "partial",
        "known_subtotal": 0.5,
        "known_fact_count": 2,
        "unknown_fact_count": 1,
    }
    # The proof looks at the whole trace, also when a filter leaves the wrapper alone.
    alone = _reader(client, _list_filter("span_id", "equals", "w1"), project=AGENTS)
    assert _values(alone.system_metrics()["tokens"]) == [0, 0]


def test_an_empty_chart_window_reads_nothing(client):
    past = _list_filter("created_at", "less_than", "2026-11-30T00:00:00Z", "datetime")
    bundle = _reader(client, past).system_metrics()
    assert bundle["query_count"] == 0
    assert [point["value"] for point in bundle["latency"]] == [0]


@pytest.mark.parametrize(
    ("kind", "choices", "expected"),
    [
        ("score", (), {"Tone": [30, 0]}),
        ("Pass/Fail", (), {"Tone": [50, None]}),
        (
            "choices",
            ("Yes", HOSTILE),
            {"Tone - Yes": [50, None], f"Tone - {HOSTILE}": [0, None]},
        ),
        ("choices", (), {}),
    ],
)
def test_eval_charts(client, kind, choices, expected):
    series = _reader(client).eval_series(CONFIG, "Tone", kind, choices)
    assert {one["name"]: _values(one["data"]) for one in series} == expected
    for one in series:
        assert _values(one["data"], "primary_traffic") == [5, 0]
        assert (one["id"], one["metric_name"], one["query_status"]) == (
            CONFIG,
            CONFIG,
            "complete",
        )


@pytest.mark.parametrize(
    ("item", "value", "traffic"),
    [
        (_list_filter("model", "equals", "gpt"), [pytest.approx(140 / 3), 0], [3, 0]),
        (
            _list_filter("region", "equals", "eu", col_type="SPAN_ATTRIBUTE"),
            [25, 0],
            [2, 0],
        ),
        (_list_filter("model", "equals", HOSTILE), [0, 0], [0, 0]),
        # The time of a result, not of its trace.
        (
            _list_filter(
                "created_at",
                "not_between",
                ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"],
                "datetime",
            ),
            [0, 0],
            [0, 0],
        ),
    ],
)
def test_eval_charts_with_the_filters_of_the_trace_list(client, item, value, traffic):
    (one,) = _reader(client, item).eval_series(CONFIG, "Tone", "SCORE")
    assert _values(one["data"]) == value
    assert _values(one["data"], "primary_traffic") == traffic


def test_chart_statements_bind_what_the_user_sent(client):
    hostile = _list_filter(HOSTILE, "equals", HOSTILE, col_type="SPAN_ATTRIBUTE")
    reader = _reader(client, hostile)
    for sql, params in (
        reader.system_metrics_query(),
        reader.marked_usage_query(),
        reader.repeated_usage_query(),
        reader.eval_query(CONFIG, "CHOICES", [HOSTILE]),
    ):
        assert "OR 1=1" not in sql
        assert HOSTILE in params.values()
        assert A in params.values()


# -- dataset import sources --------------------------------------------------------------------------


def _sources(run, kind, *, failing=None, limit=10, org=ORG, **window):
    selected = helpers.SourceSpanSelection(A, org, kind, **window)
    if failing is not None and not selected.only_failing(*failing):
        return [], 0
    rows = run(selected.rows_query(limit))
    ((counted),) = run(selected.count_query())
    return [row["span_id"] for row in rows], counted["matching"]


@pytest.mark.parametrize(
    ("kind", "extra", "expected"),
    [
        ("spans", {}, (["a5", "a4", "a3", "a2", "a1"], 5)),
        ("spans", {"limit": 2}, (["a5", "a4"], 5)),
        ("traces", {}, (["a5", "a4", "a1"], 3)),
        ("sessions", {}, (["a5", "a4", "a1"], 2)),
        ("spans", {"ids": {"span_id": ["a1", "a6", "b1", HOSTILE]}}, (["a1"], 1)),
        ("traces", {"ids": {"trace_id": [T1, FOREIGN]}}, (["a1"], 1)),
        ("sessions", {"ids": {"trace_session_id": [S1]}}, (["a1"], 1)),
        ("traces", {"failing": ([T2], [])}, (["a4"], 1)),
        # Every root of the session that holds the failing trace.
        ("sessions", {"failing": ([T2], [])}, (["a5", "a4"], 1)),
        ("traces", {"failing": ([], [S2])}, (["a5", "a4"], 2)),
        ("traces", {"failing": ([], [])}, ([], 0)),
        ("spans", {"org": OTHER_ORG}, ([], 0)),
    ],
)
def test_dataset_sources(run, kind, extra, expected):
    assert _sources(run, kind, since=START, until=END, **extra) == expected


def test_a_dataset_source_window_can_include_its_end(run):
    for included, expected in ((False, 4), (True, 5)):
        found = _sources(run, "spans", since=START, until=D2, until_included=included)
        assert found[1] == expected


@pytest.mark.parametrize("kind", ["traces", "sessions"])
def test_dataset_sources_with_as_many_failures_as_are_read(run, kind):
    # ``dataset_sources.MAX_FAILURE_SCAN`` results can name this many ids.
    traces = [uid(f"failed-{n}") for n in range(4_999)] + [T2]
    sessions = [uid(f"failed-session-{n}") for n in range(4_999)] + [S1]
    found = _sources(run, kind, failing=(traces, sessions), since=START, until=END)
    expected = {"traces": (["a4", "a1"], 2), "sessions": (["a5", "a4", "a1"], 2)}
    assert found == expected[kind]


# -- the callers, with only PostgreSQL stood in for ------------------------------------------------------


@pytest.fixture
def wired(client, monkeypatch):
    """The application's own client is this server."""
    from tracer.services.trajectdb import query_service, span_reader

    for module in (query_service, span_reader):
        monkeypatch.setattr(module, "get_trajectdb_client", lambda *_a, **_k: client)
    return client


def _eval_config(kind="SCORE", choices=()):
    template = SimpleNamespace(config={"output": kind}, choices=list(choices))
    return SimpleNamespace(id=CONFIG, name="Tone", eval_template=template)


def test_project_chart_callers(wired):
    from tracer.services.trajectdb.graph_dispatch import graph_payload_is_publishable
    from tracer.utils import graphs_optimized as charts

    asked = {
        "interval": "day",
        "filters": [CHART_WINDOW],
        "property": "average",
        "system_metric_filters": {"project_id": A},
    }
    bundle = charts.get_all_system_metrics(**asked)
    assert {key for key in bundle if not key.startswith("query_")} == {
        "latency",
        "tokens",
        "cost",
        "traffic",
    }
    assert graph_payload_is_publishable(bundle, allow_sampled=False)
    one = charts.get_system_metric_data(
        **asked, req_data_config={"id": "tokens"}, observe_type="charts"
    )
    assert one["metric_name"] == "tokens" and one["metric_statistic"] == "sum"
    assert one["data"] == [
        {"timestamp": DAY1, "value": 17, "primary_traffic": 4},
        {"timestamp": DAY2, "value": 30, "primary_traffic": 1},
    ]


def test_eval_chart_caller(wired, monkeypatch):
    from tracer.services.trajectdb.graph_dispatch import graph_payload_is_publishable
    from tracer.utils import graphs_optimized as charts

    class Configs:
        DoesNotExist = LookupError
        objects = SimpleNamespace(
            select_related=lambda *_: SimpleNamespace(
                get=lambda **_: _eval_config("Pass/Fail")
            )
        )

    monkeypatch.setattr(charts, "CustomEvalConfig", Configs)
    asked = {
        "interval": "day",
        "property": "average",
        "observe_type": "charts",
        "req_data_config": {"id": CONFIG},
        "eval_logger_filters": {"project_id": A},
    }
    series = charts.get_eval_graph_data(filters=[CHART_WINDOW], **asked)
    assert [_values(one["data"]) for one in series] == [[50, None]]
    assert graph_payload_is_publishable(series, allow_sampled=False)
    with pytest.raises(charts.EvalGraphReadError):
        charts.get_eval_graph_data(
            filters=[CHART_WINDOW, _list_filter("x", "equals", 1, col_type="NOPE")],
            **asked,
        )


def test_a_slow_eval_chart_is_finished_by_the_worker(wired, monkeypatch):
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.services import exact_aggregation_cache as snapshots
    from tracer.services.read_deadlines.read_deadline import ReadDeadlineExceeded
    from tracer.services.trajectdb.graph_dispatch import graph_payload_is_publishable
    from tracer.tasks import exact_aggregation as worker
    from tracer.utils import graphs_optimized as charts

    config = _eval_config("Pass/Fail")
    found = SimpleNamespace(
        select_related=lambda *_: SimpleNamespace(get=lambda **_: config)
    )
    monkeypatch.setattr(CustomEvalConfig, "objects", found)
    monkeypatch.setattr(
        worker, "_reauthorize_exact_observe_project", lambda _identity: None
    )
    store = {"state": None, "kept": None}
    reads, scheduled = [], []

    def read_or_schedule(namespace, identity, *, refresh, pending_payload, **_how):
        """The states of the real one, without Redis and Temporal."""
        if refresh:
            scheduled.append((namespace, identity))
            store["state"] = "running"
        return snapshots._decorate_refresh_state(
            store["kept"] or pending_payload, store["state"]
        )

    def too_slow(**_asked):
        reads.append(1)
        raise ReadDeadlineExceeded("too slow")

    monkeypatch.setattr(charts, "read_or_schedule_exact_snapshot", read_or_schedule)
    real_read = charts.read_eval_charts
    asked = {
        "interval": "day",
        "filters": [CHART_WINDOW, _list_filter("model", "equals", "gpt")],
        "property": "average",
        "observe_type": "charts",
        "req_data_config": {"id": CONFIG},
        "eval_logger_filters": {"project_id": A},
    }
    scope = {"organization_id": ORG, "workspace_id": SPACE}

    # In time: answered at once, and no work is left behind.
    (answer,) = charts.get_eval_graph_data(**asked, **scope)
    assert answer["query_status"] == "complete" and not scheduled

    # Too slow: pending, and polls wait for the worker instead of reading again.
    monkeypatch.setattr(charts, "read_eval_charts", too_slow)
    for _ in range(3):
        pending = charts.get_eval_graph_data(**asked, **scope)
        assert graph_payload_is_publishable(pending, allow_sampled=False)
        assert pending[0]["query_status"] == "pending"
    assert (len(reads), len(scheduled)) == (1, 1)

    # The worker can compute just what was scheduled, and its answer is served.
    monkeypatch.setattr(charts, "read_eval_charts", real_read)
    namespace, identity = scheduled[0]
    frozen = snapshots.normalize_exact_observe_identity(identity)
    store.update(state=None, kept=worker._load_exact_payload(namespace, frozen))
    monkeypatch.setattr(charts, "read_eval_charts", too_slow)
    (served,) = charts.get_eval_graph_data(**asked, **scope)
    assert _values(served["data"]) == _values(answer["data"]) == [50, None]
    assert len(reads) == 1

    # A failed one waits for a refresh; without a workspace nobody can finish it.
    store.update(state="failed", kept=None)
    (failed,) = charts.get_eval_graph_data(**asked, **scope)
    assert failed["query_refresh_failed"] is True and len(reads) == 1
    assert not graph_payload_is_publishable([failed], allow_sampled=False)
    with pytest.raises(charts.EvalGraphReadError):
        charts.get_eval_graph_data(**asked)


def test_the_worker_reads_the_project_charts(wired, monkeypatch):
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.tasks import exact_aggregation as worker

    monkeypatch.setattr(
        worker, "_reauthorize_exact_observe_project", lambda _identity: None
    )
    found = SimpleNamespace(get=lambda **_: _eval_config("choices", ["Yes"]))
    monkeypatch.setattr(
        CustomEvalConfig, "objects", SimpleNamespace(select_related=lambda *_: found)
    )
    identity = {
        "project_id": A,
        "filters": [CHART_WINDOW],
        "interval": "day",
        "req_data_config": {"id": CONFIG},
    }
    bundle = worker._load_exact_payload("observe-all-system-graphs", identity)
    assert _values(bundle["tokens"]) == [17, 30]
    (series,) = worker._load_exact_payload("observe-eval-chart-series", identity)
    assert _values(series["data"]) == [50, None]
    with pytest.raises(ValueError, match="unsupported"):
        worker._load_exact_payload("observe-nothing", identity)


def test_dataset_import_preview(wired):
    from tracer.services.dataset_sources import preview_sources

    project = SimpleNamespace(id=A, organization_id=ORG)
    asked = {
        "source_kind": "spans",
        "failures_only": False,
        "span_ids": ["a4", "a5", "b1"],
    }
    preview = preview_sources(project, asked)
    assert [item["span_id"] for item in preview["items"]] == ["a5", "a4"]
    assert preview["items"][1] == {
        "span_id": "a4",
        "trace_id": T2,
        "session_id": S2,
        "name": "a4",
        "start_time": "2026-12-01T11:00:00+00:00",
    }
    assert (preview["limited"], preview["matching"]) == (False, 2)
    assert preview_sources(project, {**asked, "span_ids": []})["items"] == []


def test_dataset_export_reads(wired):
    from tracer.services.trajectdb.span_reader import get_reader
    from tracer.tasks import dataset as task

    fields = task._mapped_span_fields(
        [{"span_field": "span_attributes"}, {"span_field": "cost"}]
    )
    with get_reader() as reader:
        rows = task._export_span_rows(
            reader, ["a2", "a4", "b1"], fields, project_id=A, org_id=ORG
        )
        foreign = task._export_span_rows(
            reader, ["a2"], fields, project_id=A, org_id=OTHER_ORG
        )
    assert set(rows) == {"a2", "a4"} and foreign == {}
    assert rows["a2"]["cost"] == 0.5
    assert (
        task._export_span_field_value(rows["a2"], "span_attributes")["region"] == "EU"
    )
    trees = task._serialize_span_trees_batch(["a1", "a4"], project_id=A, org_id=ORG)
    assert {child["id"] for child in trees["a1"]} == {"a2", "a3"} and trees["a4"] == []


def test_monitor_check_reads(wired, monkeypatch):
    from tracer.utils import monitor as checks

    monitor = SimpleNamespace(metric_type="count_of_errors")
    builder = _monitor()
    assert checks._get_metric_value(monitor, START, END, builder) == 2


class _Rows:
    """What the view asks of a scoped PostgreSQL queryset."""

    def __init__(self, *ids):
        self.ids = ids

    def filter(self, **_kwargs):
        return self

    def values_list(self, *fields, **_kwargs):
        return (
            [(i, "Project A") for i in self.ids] if len(fields) > 1 else list(self.ids)
        )

    def count(self):
        return len(self.ids)


def test_a_widget_through_the_view(wired, monkeypatch):
    pytest.importorskip("tracer.services.property_catalog.value_reader")
    from model_hub.utils import workspace_scope
    from tracer.views import dashboard as view

    monkeypatch.setattr(
        view, "_project_queryset_for_dashboard_scope", lambda _w: _Rows(A)
    )
    monkeypatch.setattr(view, "Project", SimpleNamespace(objects=_Rows(A)))
    monkeypatch.setattr(
        workspace_scope,
        "scoped_dataset_queryset_for_stored_workspace",
        lambda _w: _Rows(uid("d1"), uid("d2")),
    )
    organization = SimpleNamespace(id=ORG)
    workspace = SimpleNamespace(
        id=SPACE, organization_id=ORG, organization=organization
    )

    def metric(name, source, aggregation="avg"):
        return {
            "id": name,
            "name": name,
            "type": "system_metric",
            "aggregation": aggregation,
            "source": source,
        }

    def ask(*metrics, **extra):
        config = {
            "project_ids": [A],
            "granularity": "day",
            "time_range": MONTH,
            "metrics": list(metrics),
            "filters": [],
            "breakdowns": [],
            **extra,
        }
        response = view.DashboardWidgetViewSet()._execute_ch_query_config(
            config, workspace, _exact_worker=True
        )
        assert response.status_code == 200, response.data
        result = response.data["result"]
        assert (result["query_complete"], result["query_status"]) == (True, "complete")
        return [
            {
                series["name"]: [point["value"] for point in series["data"]]
                for series in published["series"]
            }
            for published in result["metrics"]
        ]

    ((latency),) = ask(metric("latency", "traces"))
    assert list(latency.values()) == [[2000, 5000]]  # roots only
    split = {"name": "model", "type": "system_metric", "source": "traces"}
    ((by_model),) = ask(metric("tokens", "traces", "sum"), breakdowns=[split])
    assert (by_model["gpt"][0], by_model["GPT"][0], by_model["claude"][1]) == (
        15,
        2,
        30,
    )
    # Three stores of metrics in one widget keep the order they were asked in.
    mixed = ask(
        metric("call_count", "simulation", "count"),
        metric("tokens", "traces", "sum"),
        metric("row_count", "datasets", "count"),
    )
    assert len(mixed) == 3 and list(mixed[1].values()) == [[17, 30]]


def test_a_chart_refuses_a_filter_it_cannot_apply(client):
    from tracer.services.trajectdb.query_builders.trace_skills import (
        UnsupportedFilterShapeError,
    )

    with pytest.raises(UnsupportedFilterShapeError):
        _reader(
            client, _list_filter("x", "equals", 1, col_type="NOPE")
        ).system_metrics()


# -- monitors ----------------------------------------------------------------------------------------


def _monitor(**fields):
    return helpers.MonitorMetricsQueryBuilder(A, **fields)


@pytest.mark.parametrize(
    ("metric", "value", "mean", "stddev"),
    [
        ("error_rates_for_function_calling", 1, 1, 0),
        ("llm_api_failure_rates", 1 / 3, 1 / 3, 0.471405),
        ("span_response_time", 1900, 1900, 1850.405),
        ("llm_response_time", 2800, 2800, 1883.259),
        ("error_free_session_rates", 0.5, 0.5, 0.5),
        ("service_provider_error_rates", 0.5, 0.5, 0.5),
        # Two days: 2 and 0 errors, 17 and 30 tokens, 0.75 and 1 dollars.
        ("count_of_errors", 2, 1, 1.414214),
        ("token_usage", 47, 23.5, 9.192388),
        ("daily_cost", 1.75, 0.875, 0.176777),
    ],
)
def test_monitor_value_and_history(run, metric, value, mean, stddev):
    builder = _monitor()
    ((row),) = run(builder.build_metric_value_query(metric, START, END))
    assert row["value"] == pytest.approx(value, abs=1e-3)
    ((past),) = run(
        builder.build_historical_stats_query(
            metric, START, END, interval_kind="day", bucket_seconds=86_400
        )
    )
    assert (past["mean"], past["stddev"]) == (
        pytest.approx(mean, abs=1e-3),
        pytest.approx(stddev, abs=1e-3),
    )


def test_monitor_without_data(run):
    early = (START - timedelta(days=2), START)
    for metric, expected in (
        ("count_of_errors", 0),
        ("token_usage", None),
        ("daily_cost", None),
        ("span_response_time", None),
        ("error_free_session_rates", None),
    ):
        ((row),) = run(_monitor().build_metric_value_query(metric, *early))
        assert row["value"] == expected, metric
    ((past),) = run(_monitor().build_historical_stats_query("token_usage", *early))
    assert (past["mean"], past["stddev"]) == (0, 0)


def test_monitor_history_uses_at_least_one_whole_window(run):
    statement = _monitor().build_historical_stats_query(
        "count_of_errors", END - timedelta(hours=1), END, bucket_seconds=2 * 86_400
    )
    ((past),) = run(statement)
    assert (past["mean"], past["stddev"]) == (2, 0)


@pytest.mark.parametrize(
    ("metric", "expected"),
    [
        ("count_of_errors", [2, 0]),
        ("token_usage", [17, 30]),
        ("daily_cost", [0.75, 1]),
        ("span_response_time", [1125, 5000]),
        ("llm_api_failure_rates", [0.5, 0]),
        ("error_free_session_rates", [0.5, 1]),
        ("service_provider_error_rates", [1, 0]),
    ],
)
def test_monitor_series(run, metric, expected):
    rows = run(_monitor().build_time_series_query(metric, START, END, 86_400))
    assert [row["timestamp"].isoformat() for row in rows] == [DAY1, DAY2]
    assert [row["value"] for row in rows] == expected


@pytest.mark.parametrize(
    ("kind", "wanted", "value", "series"),
    [
        # Two span results and one on a session that is active on both days.
        ("SCORE", None, 0.5, [0.5, 0.1]),
        ("PASS_FAIL", "Passed", 0.5, [0.5, None]),
        ("CHOICES", "Yes", 1 / 3, [0.333333, 0]),  # exact case
    ],
)
def test_monitor_evals(run, kind, wanted, value, series):
    builder = _monitor(
        eval_config_id=CONFIG, eval_output_type=kind, threshold_metric_value=wanted
    )
    ((row),) = run(builder.build_metric_value_query("evaluation_metrics", START, END))
    assert row["value"] == pytest.approx(value)
    rows = run(
        builder.build_time_series_query("evaluation_metrics", START, END, 86_400)
    )
    assert [r["value"] for r in rows] == [
        None if expected is None else pytest.approx(expected, abs=1e-5)
        for expected in series
    ]
    ((past),) = run(
        builder.build_historical_stats_query("evaluation_metrics", START, END)
    )
    assert past["mean"] == pytest.approx(value)


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"observation_type": ["tool"]}, 1),
        ({"observation_type": "llm"}, 1),
        ({"observation_type": []}, 0),
        (
            {
                "span_attributes_filters": [
                    _attribute("region", "equals", "eu")["canonical_filter"]
                ]
            },
            1,
        ),
        (
            {
                "span_attributes_filters": [
                    _attribute(HOSTILE, "is_not_null")["canonical_filter"]
                ]
            },
            0,
        ),
        ({"date_range": "ignored", "project_id": B}, 2),
    ],
)
def test_monitor_filters(run, filters, expected):
    builder = _monitor(filters=filters)
    ((row),) = run(builder.build_metric_value_query("count_of_errors", START, END))
    assert row["value"] == expected


def test_monitor_refuses_a_filter_it_cannot_apply():
    item = {
        "column_id": "x",
        "filter_config": {
            "col_type": "ANNOTATION",
            "filter_op": "equals",
            "filter_value": 1,
        },
    }
    with pytest.raises(ValueError, match="Unsupported monitor filter"):
        _monitor(filters={"span_attributes_filters": [item]})
