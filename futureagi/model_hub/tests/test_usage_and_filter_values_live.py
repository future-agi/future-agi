"""Eval usage, the eval list charts and the simulation filter values, read from a
TrajectDB of the test's own. Rows are written as ``trajectdb pg-mirror`` writes them:
ids, JSON and timestamps are text."""

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from model_hub.selectors import eval_list_charts, eval_usage
from model_hub.views import ai_filter
from tracer.services import trajectdb
from tracer.services.trajectdb.query_builders.tests.live_server import (
    trajectdb as own_trajectdb,
)


def _id(name):
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, name))


ORG, SPACE, OTHER_SPACE = _id("org"), _id("space"), _id("other-space")
TEMPLATE, DEEP_TEMPLATE, CHART_TEMPLATE = _id("template"), _id("deep"), _id("chart")
PROJECT, OTHER_PROJECT = _id("project"), _id("other-project")
TRACE, OLD_TRACE = _id("trace"), _id("old-trace")
DAY = datetime(2026, 12, 28, tzinfo=UTC)
NOW = datetime.now(UTC)


def _run(number, at, config, *, encoded=False, version=1, gone=False, **fields):
    text = json.dumps(config)
    return {
        "id": str(number),
        "_peerdb_version": version,
        "_peerdb_is_deleted": int(gone),
        "log_id": _id(f"log-{number}"),
        "organization_id": ORG,
        "workspace_id": SPACE,
        "source_id": TEMPLATE,
        "status": "success",
        "deleted": False,
        "created_at": at.isoformat(sep=" "),
        # Older rows hold a JSON string that contains the object.
        "config": json.dumps(text) if encoded else text,
        **fields,
    }


def _usage_rows():
    answer = {"output": {"output": 1}}
    half = DAY + timedelta(hours=10, microseconds=500_000)
    next_day = DAY + timedelta(days=1)
    yield _run(1, half, {"output": {"output": 0.5}, "duration": 2})
    yield _run(2, half, {"output": {"output": "Passed"}, "response_time": 4}, encoded=True)
    scored = {"output": {"label": "Fail", "score": 0.25}}
    yield _run(3, half + timedelta(minutes=1), {"output": scored})
    yield _run(4, next_day, answer)
    # Runs on traces: of a readable project, of another one, and an older run
    # that did not record its project.
    second = timedelta(seconds=1)
    yield _run(5, next_day + second, {**answer, "trace_id": TRACE, "project_id": PROJECT})
    yield _run(6, next_day + 2 * second, {**answer, "trace_id": TRACE, "project_id": OTHER_PROJECT})
    yield _run(7, next_day + 3 * second, {**answer, "trace_id": OLD_TRACE.upper()})
    # Not usage: a failed run, a run that failed later, two deleted ones and
    # another workspace's.
    yield _run(8, half, answer, status="error")
    yield _run(9, half, answer)
    yield _run(9, half, answer, status="error", version=2)
    yield _run(10, half, answer)
    yield _run(10, half, answer, version=2, gone=True)
    yield _run(11, half, answer, deleted=True)
    yield _run(12, half, answer, workspace_id=OTHER_SPACE)
    for number in range(100, 160):
        # Many runs of one second: the order needs the id.
        at = half + timedelta(seconds=number // 20)
        yield _run(number, at, answer, source_id=DEEP_TEMPLATE)
    recent = NOW - timedelta(hours=1)
    for number, (output, status) in enumerate(
        [(1, "success"), ("Failed", "success"), (0, "success"), (1, "error")], 200
    ):
        yield _run(
            number, recent, {"output": {"output": output}},
            status=status, source_id=CHART_TEMPLATE,
        )  # fmt: skip


def _mirrored(*rows):
    return [{"_peerdb_version": 1, **row} for row in rows]


def _simulation_tables():
    recent = (NOW - timedelta(days=1)).isoformat()
    yield "pg_simulate_agent_definition", _mirrored(
        {"id": _id("bot"), "agent_name": "Bot"}
    )
    yield "pg_simulate_agent_version", _mirrored(
        {"id": _id("v3"), "agent_definition_id": _id("bot"), "version_number": 3}
    )
    yield "pg_simulate_scenarios", _mirrored(
        {"id": _id("refund"), "name": "Refund ÄB", "scenario_type": "script"}
    )
    tenant = {"organization_id": ORG, "workspace_id": SPACE}
    yield "pg_simulate_run_test", _mirrored(
        {"id": _id("t1"), "name": "Nightly", "agent_definition_id": _id("bot"), **tenant},
        {"id": _id("t2"), "name": "Weekly", **tenant},
        {"id": _id("t9"), "name": "Secret", **tenant, "workspace_id": OTHER_SPACE},
    )
    yield "pg_simulate_test_execution", _mirrored(
        *({"id": _id(f"e{n}"), "run_test_id": _id(f"t{n}")} for n in (1, 2, 9))
    )
    call = {
        "scenario_id": _id("refund"),
        "agent_version_id": _id("v3"),
        "test_execution_id": _id("e1"),
        "created_at": recent,
    }
    # A persona is stored as the text of a Python dict.
    persona = {"row_data": {"persona": "{'name': 'Zoe', 'gender': 'female'}"}}
    outputs = {_id("eval"): {"result": "Passed", "output": "unused"}}
    fallback = {_id("eval"): {"output": "Failed"}}
    old = (NOW - timedelta(days=400)).isoformat()
    yield "pg_simulate_call_execution", _mirrored(
        {
            **call, "id": _id("c1"), "status": "completed",
            "call_metadata": json.dumps(persona), "eval_outputs": json.dumps(outputs),
        },
        {
            **call, "id": _id("c2"), "status": "failed",
            "eval_outputs": json.dumps(fallback),
        },
        {**call, "id": _id("c3"), "status": "failed-weekly", "test_execution_id": _id("e2")},
        {**call, "id": _id("c4"), "status": "failed-secret", "test_execution_id": _id("e9")},
        {**call, "id": _id("c5"), "status": "failed-deleted", "deleted": True},
        {**call, "id": _id("c6"), "status": "failed-old", "created_at": old},
    )  # fmt: skip


@pytest.fixture(scope="module")
def client():
    with own_trajectdb("ch10-usage") as started:
        started.insert_rows("pg_usage_apicalllog", _usage_rows(), check_columns=False)
        for table, rows in _simulation_tables():
            # The mirror adds columns the schema pack does not declare.
            started.insert_rows(table, rows, check_columns=False)
        start = int(DAY.timestamp()) * 10**9
        started.insert_rows(
            "spans",
            [
                {
                    "project_id": project, "trace_id": trace, "span_id": f"root-{index}",
                    "name": "root", "kind": "chain", "status": "OK",
                    "start_ns": start, "end_ns": start + 10**9,
                    "attributes": {"org_id": ORG},
                }
                for index, (project, trace) in enumerate(
                    [(PROJECT, TRACE), (PROJECT, OLD_TRACE)]
                )
            ],
        )  # fmt: skip
        yield started


@pytest.fixture(autouse=True)
def _own_server(client, monkeypatch):
    def service():
        return trajectdb.query_service.TrajectDbQueryService(client)

    monkeypatch.setattr(eval_usage, "TrajectDbQueryService", service)
    monkeypatch.setattr(eval_list_charts, "TrajectDbQueryService", service)
    # The AI filter imports it when it reads.
    monkeypatch.setattr(trajectdb, "TrajectDbQueryService", service)


# -- eval usage --------------------------------------------------------------------


def _usage(start=DAY, days=2, *, page=0, page_size=100, **overrides):
    return eval_usage.read_eval_usage(
        **{
            "organization_id": ORG,
            "workspace_id": SPACE,
            "project_ids": [PROJECT],
            "configured_project_ids": [],
            "template_id": TEMPLATE,
            "start_date": start,
            "end_date": start + timedelta(days=days),
            "bucket_minutes": 1440,
            "page": page,
            "page_size": page_size,
            **overrides,
        }
    )


def _numbers(read):
    names = {_id(f"log-{number}"): number for number in range(300)}
    return [names[log.log_id] for log in read.logs]


def test_usage_counts_the_newest_successful_rows_of_the_workspace():
    read = _usage()

    # Runs 6 and 7 count in the total, which has no project in its scope, but a
    # run on a trace is listed only when its project can be read.
    assert read.total_runs == 7
    assert read.runs_period == 5
    assert _numbers(read) == [5, 4, 3, 2, 1]
    assert [(chart.bucket, chart.calls) for chart in read.chart] == [
        (DAY, 3),
        (DAY + timedelta(days=1), 2),
    ]


def test_usage_reads_scores_durations_and_both_config_encodings():
    read = _usage(days=1)

    (chart,) = read.chart
    assert chart.avg_score == pytest.approx((0.5 + 1.0 + 0.25) / 3)
    assert chart.avg_duration == 3
    assert (chart.pass_count, chart.fail_count) == (1, 1)
    encoded = read.logs[1]
    assert encoded.config == {"output": {"output": "Passed"}, "response_time": 4}
    assert encoded.created_at == DAY + timedelta(hours=10, microseconds=500_000)


def test_usage_ends_before_the_next_midnight():
    assert 4 not in _numbers(_usage(days=1))
    assert 4 in _numbers(_usage(DAY + timedelta(days=1), days=1))


def test_usage_lists_an_older_trace_run_only_for_a_configured_project():
    assert _numbers(_usage(configured_project_ids=[PROJECT]))[0] == 7
    assert 7 not in _numbers(_usage(configured_project_ids=[OTHER_PROJECT]))
    # Without a project to read, no run on a trace is listed.
    assert _numbers(_usage(project_ids=[])) == [4, 3, 2, 1]


def test_usage_pages_follow_one_order():
    whole = _numbers(_usage(template_id=DEEP_TEMPLATE))
    paged = []
    for page in range(9):
        paged += _numbers(_usage(template_id=DEEP_TEMPLATE, page=page, page_size=7))

    assert whole == list(range(159, 99, -1))
    assert paged == whole


def test_usage_of_an_unknown_template_is_empty():
    read = _usage(template_id=_id("none"))
    assert (read.total_runs, read.runs_period, read.chart, read.logs) == (0, 0, [], [])


def test_list_charts_count_failed_answers_and_errors(monkeypatch):
    monkeypatch.setattr(eval_list_charts, "_cache_get", lambda *_: None)
    monkeypatch.setattr(eval_list_charts, "_cache_set", lambda *_, **__: None)

    result = eval_list_charts.read_eval_list_charts(
        SimpleNamespace(id=ORG),
        SimpleNamespace(id=SPACE, is_default=False),
        [CHART_TEMPLATE, _id("none")],
    )

    assert result["query_status"] == "complete"
    chart = result["charts"][CHART_TEMPLATE]
    assert chart["run_count"] == 4
    assert max(point["value"] for point in chart["error_rate"]) == 75.0
    assert result["charts"][_id("none")]["run_count"] == 0


# -- the values the AI filter offers for simulated calls -----------------------------


def _values(name, search, kind="system_metric", scope=None, **fields):
    tenant = {"organization_id": ORG, "workspace_id": SPACE}
    return ai_filter._fetch_simulation_field_values(
        {**tenant, **(scope or {})}, name, kind, search_query=search, **fields
    )


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ({}, ["failed", "failed-weekly"]),
        ({"agent_definition_id": _id("bot")}, ["failed"]),
        ({"run_test_id": _id("t2")}, ["failed-weekly"]),
        ({"test_execution_id": _id("e1")}, ["failed"]),
        ({"workspace_id": OTHER_SPACE}, ["failed-secret"]),
        ({"organization_id": _id("other-org")}, []),
    ],
)
def test_simulation_values_stay_in_the_scope(scope, expected):
    # Deleted calls and calls older than a year are left out of each.
    assert _values("status", "FAIL", scope=scope) == expected


@pytest.mark.parametrize(
    ("name", "search", "expected"),
    [
        ("run_test", "night", ["Nightly"]),
        ("scenario", "äb", ["Refund ÄB"]),
        ("scenario_type", "scr", ["script"]),
        ("agent_definition", "bot", ["Bot"]),
        ("persona", "zo", ["Zoe"]),
        ("persona_gender", "male", ["female"]),
        ("test_execution", _id("e1"), [_id("e1")]),
        ("status", "x' OR 1=1 --", []),
    ],
)
def test_simulation_dimensions(name, search, expected):
    assert _values(name, search) == expected


def test_simulation_agent_version():
    scope = {"agent_definition_id": _id("bot")}
    assert _values("agent_version", "v3", scope=scope) == ["Bot v3"]


def test_simulation_eval_values_prefer_the_result():
    found = _values("eval", "a", "eval_metric", eval_key=_id("eval"))
    assert found == ["Failed", "Passed"]


@pytest.mark.parametrize("kind", ["system_metric", "eval_metric", "other"])
def test_simulation_values_refuse_an_unknown_field(kind):
    with pytest.raises(ai_filter.SmartFilterGroundingError) as refused:
        _values("no-such-field", "a", kind)
    assert refused.value.status_code == 422


def test_more_simulation_values_than_the_limit_are_refused(monkeypatch):
    monkeypatch.setattr(ai_filter, "SMART_FILTER_VALUE_LIMIT", 1)
    with pytest.raises(ai_filter.SmartFilterGroundingError) as refused:
        _values("status", "fail")
    assert refused.value.status_code == 422
