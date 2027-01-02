"""What the guide of the trace tools promises, checked on the rows that come back.

test_agent_trace_answers.py looks at the shape and the size of the answers. Here
every example and column rule of the guide runs through the MCP executor to the
real view and must find exactly the right rows, and a filter that would silently
find nothing must be an error.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from accounts.models.workspace import Workspace
from mcp_server.api_executor import APIExecutionError
from mcp_server.response_limits import MAX_RESPONSE_BYTES
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.score import Score
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.models.trace_session import TraceSession
from tracer.tests._ch_seed import (
    seed_ch_score,
    seed_ch_spans,
    seed_ch_trace_sessions,
    seed_ch_traces,
)
from tracer.tests.test_agent_trace_answers import (
    GUIDE,
    LISTS,
    _examples,
    _filter,
    _iso,
    _run,
    _size,
    _span,
    agent,  # noqa: F401 - a fixture
)
from tracer.tests.test_reconciler import _seed_ch_end_users, _users

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

KEYS = {"trace": "trace_id", "span": "span_id", "session": "session_id"}


@pytest.fixture
def shop(observe_project):
    """Two conversations. In "long" the first of four runs failed in a tool; in
    "short" the one run ended OK although its LLM call failed."""
    project = observe_project
    now = datetime.now(UTC).replace(microsecond=0)
    users = _users(project, "nadia_k", "omar")
    _seed_ch_end_users(project, users, version=now)
    sessions = {
        name: TraceSession.objects.create(project=project, name=name)
        for name in ("long", "short")
    }
    seed_ch_trace_sessions(sessions.values())
    names = {str(session.id): name for name, session in sessions.items()}
    spans = []

    def add(name, session, minutes, parent=None, **fields):
        span = _span(
            project.id,
            parent["trace_id"] if parent else str(uuid.uuid4()),
            now - timedelta(minutes=minutes),
            parent_span_id=parent["id"] if parent else None,
            trace_session_id=str(sessions[session].id),
            **fields,
        )
        names[span["id"]] = name
        if not parent:
            names[span["trace_id"]] = name
        spans.append(span)
        return span

    failed = add(
        "failed",
        "long",
        100,
        status="ERROR",
        latency_ms=8000,
        cost=0.5,
        input="I want a refund",
        end_user_id=str(users["nadia_k"].id),
        span_attributes={"customer.tier": "gold"},
    )
    add(
        "failed.tool",
        "long",
        100,
        failed,
        status="ERROR",
        observation_type="tool",
        span_attributes={"tool.name": "lookup_vendor"},
    )
    add("failed.llm", "long", 100, failed, observation_type="llm", model="gpt-4o")
    for index in (1, 2, 3):
        add(f"turn{index}", "long", 100 - 10 * index, cost=0.01 * index, input="And?")
    good = add(
        "good",
        "short",
        50,
        cost=0.1,
        input="Hello",
        end_user_id=str(users["omar"].id),
    )
    add("good.tool", "short", 50, good, observation_type="tool")
    add("good.llm", "short", 50, good, observation_type="llm", status="ERROR")
    seed_ch_spans(spans)
    return {
        "project": project,
        "now": now,
        "names": names,
        "failed": failed,
        "good": good,
        "sessions": sessions,
    }


@pytest.fixture
def find(agent, shop):  # noqa: F811
    """The names of the rows a list tool answers, in their order."""

    def call(grain, *filters, **arguments):
        if filters:
            arguments["filters"] = list(filters)
        answer = agent(
            LISTS[grain], project_id=str(shop["project"].id), page_size=50, **arguments
        )
        return [shop["names"][row[KEYS[grain]]] for row in answer["table"]]

    return call


# ---------------------------------------------------------------- the examples


def test_the_time_range_example_of_search_traces(find, shop):
    [item] = _examples(GUIDE["search_traces"]["params"]["filters"])[2]
    config = item["filter_config"]
    assert item["column_id"] == "start_time" and config["filter_op"] == "between"
    assert all(value.endswith("T00:00:00Z") for value in config["filter_value"])
    config["filter_value"] = [
        _iso(shop["now"] - timedelta(minutes=minutes)) for minutes in (95, 60)
    ]
    assert find("trace", item) == ["turn3", "turn2", "turn1"]


def test_the_sort_examples(find):
    [example] = _examples(GUIDE["search_traces"]["params"]["sort_params"])
    by_cost = ["failed", "good", "turn3", "turn2", "turn1"]
    assert find("trace", sort_params=example) == by_cost
    example[0]["direction"] = "asc"
    assert find("trace", sort_params=example) == by_cost[::-1]
    dear = _filter("cost", "greater_than", 0.05, "number")
    assert find("trace", dear, sort_params=example) == ["good", "failed"]

    [example] = _examples(GUIDE["list_sessions"]["params"]["sort_params"])
    assert find("session", sort_params=example) == ["long", "short"]
    for column in ("duration", "total_cost", "total_traces_count"):
        ascending = [{"column_id": column, "direction": "asc"}]
        assert find("session", sort_params=ascending) == ["short", "long"], column
    oldest = [{"column_id": "start_time", "direction": "asc"}]
    assert find("session", sort_params=oldest) == ["long", "short"]


def test_the_filter_examples_of_list_spans(find, shop):
    tools, since, attribute = _examples(GUIDE["list_spans"]["params"]["filters"])
    assert find("span", *tools) == ["failed.tool"]
    since[0]["filter_config"]["filter_value"] = _iso(
        shop["now"] - timedelta(minutes=60)
    )
    assert set(find("span", *since)) == {"good", "good.tool", "good.llm"}
    assert find("span", *attribute) == ["failed.tool"]


def test_the_filter_examples_of_list_sessions(find):
    many, first = _examples(GUIDE["list_sessions"]["params"]["filters"])
    assert find("session", *many) == ["long"]
    assert find("session", *first) == ["long"]


def test_the_own_inputs_of_the_lists(find, shop):
    assert find("trace", session_id=str(shop["sessions"]["short"].id)) == ["good"]
    steps = {"failed", "failed.tool", "failed.llm"}
    assert set(find("span", user_id="nadia_k")) == steps
    assert find("session", user_id="nadia_k") == ["long"]
    assert find("session", user_id="nobody") == []


def test_the_tags_filter(find, shop):
    now = shop["now"]
    seed_ch_traces(
        [
            {
                "id": shop[name]["trace_id"],
                "project_id": str(shop["project"].id),
                "project_version_id": None,
                "name": name,
                "session_id": None,
                "external_id": None,
                "tags": json.dumps(tags),
                "metadata": "{}",
                "input": "",
                "output": "",
                "error": "",
                "error_analysis_status": "",
                "created_at": now,
                "updated_at": now,
                "is_deleted": 0,
            }
            for name, tags in (("failed", ["prod", "eu"]), ("good", ["dev"]))
        ]
    )
    prod = _filter("tags", "contains", ["prod"], "array")
    assert find("trace", prod) == ["failed"]
    assert set(find("span", prod)) == {"failed", "failed.tool", "failed.llm"}


# ------------------------------------------------ filters that found nothing


@pytest.mark.parametrize("grain", ["trace", "span", "session"])
def test_a_trace_id_without_dashes_finds_the_trace(find, shop, grain):
    """OpenTelemetry writes it so, and get_trace takes it."""
    wanted = {
        "trace": {"failed"},
        "span": {"failed", "failed.tool", "failed.llm"},
        "session": {"long"},
    }[grain]
    trace_id = shop["failed"]["trace_id"].replace("-", "")
    assert set(find(grain, _filter("trace_id", "equals", trace_id))) == wanted
    assert set(find(grain, _filter("trace_id", "in", [trace_id]))) == wanted


@pytest.mark.parametrize("grain", ["trace", "span", "session"])
def test_a_time_range_that_is_empty_is_an_error(find, shop, grain):
    old = _filter(
        "start_time", "less_than", _iso(shop["now"] - timedelta(days=60)), "datetime"
    )
    with pytest.raises(APIExecutionError, match="use between with two times") as error:
        find(grain, old)
    assert error.value.status_code == 400


@pytest.mark.parametrize("grain", ["trace", "span", "session"])
def test_an_attribute_that_holds_a_prompt_points_to_the_text_search(
    agent,  # noqa: F811
    find,
    shop,
    grain,
):
    """Ingestion keeps input.value out of the attributes a filter can read."""
    run = _span(
        shop["project"].id,
        str(uuid.uuid4()),
        shop["now"] - timedelta(minutes=5),
        input="needle",
        span_attributes={"input.value": "needle"},
    )
    seed_ch_spans([run])
    with pytest.raises(APIExecutionError, match='"input_output"') as error:
        find(
            grain,
            _filter("input.value", "contains", "needle", col_type="SPAN_ATTRIBUTE"),
        )
    assert error.value.status_code == 400
    if grain == "trace":
        answer = agent(
            "search_traces",
            project_id=str(shop["project"].id),
            filters=[_filter("input_output", "contains", "needle")],
        )
        assert [row["trace_id"] for row in answer["table"]] == [run["trace_id"]]


def test_tags_on_sessions_names_the_tools_that_have_them(find):
    """It answered 503 "please retry", and a retry never helps."""
    with pytest.raises(APIExecutionError, match="search_traces") as error:
        find("session", _filter("tags", "contains", ["prod"], "array"))
    assert error.value.status_code == 400


@pytest.mark.parametrize("column", ["has_annotation", "has_eval"])
def test_sessions_can_be_filtered_by_having_a_result(find, settings, column):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    assert find("session", _filter(column, "equals", True, "boolean")) == []
    without = find("session", _filter(column, "equals", False, "boolean"))
    assert set(without) == {"long", "short"}


@pytest.mark.parametrize("grain", ["trace", "span", "session"])
def test_an_unknown_annotation_label_is_an_error_that_lists_the_labels(
    find, shop, organization, workspace, grain
):
    def item(column):
        return _filter(column, "greater_than", 3, "number", col_type="ANNOTATION")

    with pytest.raises(APIExecutionError, match="This project has no labels"):
        find(grain, item(str(uuid.uuid4())))
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=shop["project"],
    )
    for wrong in ("Quality", str(uuid.uuid4())):
        with pytest.raises(APIExecutionError, match=f"Quality = {label.id}") as error:
            find(grain, item(wrong))
        assert error.value.status_code == 400


# ------------------------------------------------------------------ the answers


def test_a_page_of_a_hundred_long_rows_is_complete(
    agent,  # noqa: F811
    observe_project,
):
    start = datetime.now(UTC) - timedelta(hours=1)
    seed_ch_spans(
        [
            span
            for index in range(100)
            for span in _run(
                observe_project.id, start + timedelta(seconds=index), 1, f"p{index}"
            )[1]
        ]
    )
    for tool in ("search_traces", "list_spans"):
        answer = agent(tool, project_id=str(observe_project.id), page_size=100)
        assert "_mcp" not in answer
        assert len(answer["table"]) == 100
        assert _size(answer) < MAX_RESPONSE_BYTES


def test_a_workspace_without_projects_gets_no_column_settings(
    agent,  # noqa: F811
    auth_client,
):
    for tool in LISTS.values():
        answer = agent(tool)
        assert answer["table"] == []
        assert _size(answer) < 1_000, tool
    web = auth_client.get("/tracer/trace-session/list_sessions/").json()["result"]
    assert web["config"]


def test_a_long_trace_of_another_workspace_stays_unknown(
    agent,  # noqa: F811
    shop,
    organization,
    user,
):
    """A span of a trace over the read limit is looked up by a query of its own."""
    hidden = Project.objects.create(
        name="Hidden",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Hidden", organization=organization, created_by=user
        ),
        model_type=shop["project"].model_type,
        trace_type="observe",
    )
    trace_id, start = str(uuid.uuid4()), shop["now"] - timedelta(hours=1)
    root = _span(hidden.id, trace_id, start, input="secret")
    steps = [
        _span(
            hidden.id,
            trace_id,
            start + timedelta(seconds=index),
            parent_span_id=root["id"],
        )
        for index in range(1, 1050)
    ]
    seed_ch_spans([root, *steps])
    for arguments in ({}, {"trace_id": trace_id}, {"project_id": str(hidden.id)}):
        with pytest.raises(APIExecutionError) as error:
            agent("get_span", id=root["id"], **arguments)
        assert error.value.status_code == 404
        assert "secret" not in str(error.value)


# --------------------------------------------------------------------- labels


def _score(label, shop, root, stars, user):
    Trace.objects.create(id=root["trace_id"], project=shop["project"])
    score = Score.objects.create(
        source_type="trace",
        trace_id=root["trace_id"],
        label=label,
        value={"rating": stars},
        score_source="HUMAN",
        annotator=user,
        organization=label.organization,
        workspace=label.workspace,
        tracer_project_id=shop["project"].id,
    )
    seed_ch_score(score)


def test_an_annotation_filter_finds_the_annotated_run(
    find, shop, organization, workspace, user
):
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=shop["project"],
    )
    for name, stars in (("failed", 4.0), ("good", 1.0)):
        _score(label, shop, shop[name], stars, user)
    above = _filter(str(label.id), "greater_than", 3, "number", col_type="ANNOTATION")
    assert find("trace", above) == ["failed"]


def test_the_listed_names_of_evals_and_labels_are_the_column_ids(
    agent,  # noqa: F811
    shop,
    organization,
    workspace,
):
    template = EvalTemplate.objects.create(
        name="Tone",
        organization=organization,
        workspace=workspace,
        config={"output": "score"},
    )
    config = CustomEvalConfig.objects.create(
        name="Tone", project=shop["project"], eval_template=template
    )
    label = AnnotationsLabels.objects.create(
        name="Quality",
        type="star",
        settings={"no_of_stars": 5},
        organization=organization,
        workspace=workspace,
        project=shop["project"],
    )

    def names(category, **arguments):
        answer = agent(
            "list_trace_properties",
            cursor_mode=True,
            page_size=50,
            source="traces",
            project_ids=str(shop["project"].id),
            category=category,
            **arguments,
        )
        return {row["display_name"]: row["name"] for row in answer["metrics"]}

    assert names("eval_metric", per_eval_config=True)["Tone"] == str(config.id)
    assert names("annotation_metric")["Quality"] == str(label.id)
