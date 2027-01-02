"""The trace tools as an agent calls them, on stored spans.

Every call goes through the MCP executor to the real view, so these tests see
what a coding agent sees. The web answers of the same views are pinned beside
them: an agent's short answer must not change what the web app gets.
"""

import json
import random
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

import mcp_server
from accounts.models.workspace import Workspace
from mcp_server.api_executor import APIExecutionError, MCPRequestContext, executor
from mcp_server.generated_registry import registry
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.models.project import Project
from tracer.models.trace_session import TraceSession
from tracer.tests._ch_seed import (
    _get_ch_client,
    seed_ch_spans,
    seed_ch_trace_sessions,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

PROMPT = "You are a support agent. Follow the refund policy.\n" * 118  # 6 KB
QUESTION = 'Where is my refund for order "A-77"?'
GUIDE = yaml.safe_load(
    Path(mcp_server.__file__)
    .with_name("catalog")
    .joinpath("guide/observability.yaml")
    .read_text()
)
LISTS = {"trace": "search_traces", "span": "list_spans", "session": "list_sessions"}


def _span(project_id, trace_id, start, **fields):
    span = {
        "id": uuid.uuid4().hex[:16],
        "trace_id": trace_id,
        "project_id": str(project_id),
        "parent_span_id": None,
        "name": "support-agent",
        "observation_type": "agent",
        "status": "OK",
        "start_time": start,
        "end_time": start + timedelta(milliseconds=900),
        "latency_ms": 900,
        "span_attributes": {},
        "created_at": start,
        "updated_at": start,
        **fields,
    }
    return span


def _messages(text):
    return [{"role": "system", "content": PROMPT}, {"role": "user", "content": text}]


def _failing_trace(project_id, start, session_id):
    """40 spans: an agent, 13 rounds of LLM and tool calls, a failed last tool."""
    trace_id = str(uuid.uuid4())
    root = _span(
        project_id,
        trace_id,
        start,
        status="ERROR",
        status_message="ToolError: refunds API answered 503",
        latency_ms=8200,
        input=QUESTION,
        output="Sorry, something went wrong.",
        cost=0.42,
        total_tokens=5200,
        prompt_tokens=5000,
        completion_tokens=200,
        model="gpt-4o",
        trace_session_id=session_id,
        span_attributes={
            "customer.tier": "gold",
            "input.value": QUESTION,
            "agent.config": "x" * 3000,
            **{f"noise.{index}": f"value {index}" for index in range(20)},
        },
    )
    spans = [root]
    for index in range(39):
        kind = ("llm", "tool", "chain")[index % 3]
        failed = index == 37
        messages = _messages(QUESTION)
        spans.append(
            _span(
                project_id,
                trace_id,
                start + timedelta(milliseconds=200 * (index + 1)),
                parent_span_id=root["id"],
                name="refunds.lookup" if failed else f"{kind}-{index}",
                observation_type=kind,
                status="ERROR" if failed else "OK",
                status_message="refunds API answered 503" if failed else None,
                latency_ms=180,
                input=messages if kind == "llm" else {"order": "A-77", "text": PROMPT},
                output=PROMPT,
                trace_session_id=session_id,
                model="gpt-4o" if kind == "llm" else None,
                total_tokens=1500 if kind == "llm" else None,
                span_attributes=(
                    {
                        "input.value": json.dumps(messages),
                        "llm.input_messages.0.message.content": PROMPT,
                        "output.value": PROMPT,
                        "llm.temperature": 0.2,
                    }
                    if kind == "llm"
                    else {}
                ),
            )
        )
    return trace_id, spans


@pytest.fixture
def agent(user, workspace):
    context = MCPRequestContext(user, user.organization, workspace)

    def call(tool, /, **arguments):
        for key in ("filters", "sort_params", "attribute_keys"):
            if isinstance(arguments.get(key), list):
                arguments[key] = json.dumps(arguments[key])
        found = registry.get(tool)
        # The guide says it; the generated manifest may be older than the guide.
        whole = GUIDE[tool].get("whole_text", False)
        found = replace(found, response={**found.response, "whole_text": whole})
        return executor.execute_sync(found, arguments, context)

    return call


@pytest.fixture
def stored(observe_project):
    """A project with a failed trace, a good one and one of 40 days ago."""
    now = datetime.now(UTC).replace(microsecond=0)
    session = TraceSession.objects.create(project=observe_project, name="chat-7ac31f")
    seed_ch_trace_sessions([session])
    failed_id, spans = _failing_trace(
        observe_project.id, now - timedelta(hours=2), str(session.id)
    )
    good_id, old_id = str(uuid.uuid4()), str(uuid.uuid4())
    spans.append(
        _span(
            observe_project.id,
            good_id,
            now - timedelta(hours=1),
            input="Hello",
            output="Hi, how can I help?",
            cost=0.01,
            total_tokens=20,
            span_attributes={"customer.tier": "free"},
        )
    )
    spans.append(
        _span(observe_project.id, old_id, now - timedelta(days=40), status="ERROR")
    )
    seed_ch_spans(spans)
    return {
        "project": str(observe_project.id),
        "failed": failed_id,
        "good": good_id,
        "old": old_id,
        "spans": spans,
        "session": session,
        "now": now,
    }


def _filter(column, op, value, kind="text", **config):
    return {
        "column_id": column,
        "filter_config": {
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
            **config,
        },
    }


def _size(answer):
    return len(json.dumps(answer, default=str, ensure_ascii=False).encode())


def _text(seed, length=6000):
    """Text as prompts hold it: quotes, line ends, other alphabets, no repetition."""
    pick = random.Random(seed)
    words = [
        "refund",
        "policy",
        "Überweisung",
        "返金ポリシー",
        "it's",
        "a\\b",
        "line\n",
    ]
    text = ""
    while len(text) < length:
        text += f'{pick.choice(words)} "A-{pick.randrange(10**6)}" '
    return text[:length]


def _run(project_id, start, count, seed):
    """A trace of ``count`` spans, each with its own 6 KB prompt and 6 KB answer,
    stored again in the attributes as instrumentation does."""
    trace_id, spans = str(uuid.uuid4()), []
    for index in range(count):
        prompt, answer = _text(f"{seed}-{index}-in"), _text(f"{seed}-{index}-out")
        spans.append(
            _span(
                project_id,
                trace_id,
                start + timedelta(milliseconds=10 * index),
                parent_span_id=spans[0]["id"] if spans else None,
                name=f"step-{index}",
                observation_type=("llm", "tool", "chain")[index % 3],
                input=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": QUESTION},
                ],
                output=answer,
                model="gpt-4o",
                total_tokens=1500,
                prompt_tokens=1000,
                completion_tokens=500,
                cost=0.01,
                span_attributes={
                    "input.value": prompt,
                    "output.value": answer,
                    "llm.prompt_template": prompt[:3000],
                    "customer.tier": "gold",
                },
            )
        )
    return trace_id, spans


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ids(answer, key="trace_id"):
    return {row[key] for row in answer["table"]}


def _all_ids(agent, tool, key="trace_id", **arguments):
    """Every id of a list, read on as the guide says: a busy store answers in parts."""
    found = set()
    for _ in range(20):
        answer = agent(tool, **arguments)
        found |= _ids(answer, key)
        if not answer["metadata"]["has_more"]:
            return found
        arguments["cursor"] = answer["metadata"]["next_cursor"]
    raise AssertionError("the list did not end")


def _examples(text):
    """The JSON arrays written in a text of the guide."""
    found, at = [], text.find("[{")
    while at >= 0:
        value, end = json.JSONDecoder().raw_decode(text, at)
        found.append(value)
        at = text.find("[{", end)
    return found


# ------------------------------------------------------------- the main path


def test_a_failed_trace_of_today_is_found_and_opened(agent, stored):
    found = _all_ids(
        agent,
        "search_traces",
        project_id=stored["project"],
        filters=[
            _filter("status", "equals", "ERROR"),
            _filter(
                "start_time",
                "greater_than",
                _iso(stored["now"] - timedelta(days=1)),
                "datetime",
            ),
        ],
    )
    assert found == {stored["failed"]}

    trace = agent("get_trace", id=stored["failed"])
    root, failed = stored["spans"][0], stored["spans"][38]
    assert trace["summary"]["failed_span_ids"] == [root["id"], failed["id"]]
    rows = {row["id"]: row for row in trace["spans"]}
    assert rows[failed["id"]]["parent_id"] == root["id"]
    assert rows[failed["id"]]["status_message"] == "refunds API answered 503"

    span = agent("get_span", id=failed["id"], trace_id=stored["failed"])
    assert span["observation_span"]["output"] == PROMPT


# ----------------------------------------------------------------- filters


@pytest.mark.parametrize(
    ("grain", "param"),
    [
        ("trace", "filters"),
        ("trace", "sort_params"),
        ("span", "filters"),
        ("session", "filters"),
        ("session", "sort_params"),
    ],
)
def test_every_example_of_the_guide_is_accepted(agent, stored, grain, param):
    examples = _examples(GUIDE[LISTS[grain]]["params"][param])
    assert examples
    for example in examples:
        answer = agent(LISTS[grain], project_id=stored["project"], **{param: example})
        assert "table" in answer, example


def test_the_trace_examples_find_what_they_say(agent, stored):
    failed, slow, _, attribute = _examples(GUIDE["search_traces"]["params"]["filters"])
    for example in (failed, slow, attribute):
        found = _all_ids(
            agent, "search_traces", project_id=stored["project"], filters=example
        )
        assert found == {stored["failed"]}, example


@pytest.mark.parametrize("grain", ["trace", "span", "session"])
def test_every_offered_column_can_be_filtered(agent, stored, grain):
    """An error offers these names, so each of them has to work."""
    from tracer.views.agent_answers import _COLUMNS

    numbers = {"latency_ms", "cost", "duration", "total_cost", "total_traces_count"}
    values = {
        "start_time": (
            "greater_than",
            _iso(stored["now"] - timedelta(days=2)),
            "datetime",
        ),
        "status": ("equals", "ERROR", "text"),
        "tags": ("contains", ["prod"], "array"),
        "session_id": ("equals", str(stored["session"].id), "text"),
        "input_output": ("contains", "refund", "text"),
        "has_eval": ("equals", True, "boolean"),
        "has_annotation": ("equals", True, "boolean"),
    }
    for column in _COLUMNS[grain]:
        if column in numbers or column.endswith("_tokens"):
            shape = ("greater_than", 1, "number")
        else:
            shape = values.get(column, ("equals", "x", "text"))
        answer = agent(
            LISTS[grain],
            project_id=stored["project"],
            page_size=1,
            filters=[_filter(column, *shape)],
        )
        assert "table" in answer, column


@pytest.mark.parametrize("grain", ["trace", "span", "session"])
def test_a_misspelled_column_is_an_error_that_names_the_right_one(agent, stored, grain):
    with pytest.raises(APIExecutionError) as error:
        agent(
            LISTS[grain],
            project_id=stored["project"],
            filters=[_filter("satus", "equals", "ERROR")],
        )
    assert error.value.status_code == 400
    assert "Did you mean 'status'?" in str(error.value)
    assert "start_time" in str(error.value)


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_filter("status", "equals", "failed"), "Use OK, ERROR, UNSET."),
        (
            _filter("latency_ms", "gt", 5000, "number"),
            "Use one of: between, equals, gre",
        ),
        (_filter("latency_ms", "equals", "5"), "requires a number filter"),
        (
            _filter("latency_ms", "equals", 5, "numerical"),
            "Use one of: annotator, array",
        ),
        (_filter("customer.tier", "equals", "gold"), '"col_type": "SPAN_ATTRIBUTE"'),
        (_filter("tags", "contains", "prod"), '"filter_type": "array"'),
        (
            _filter("Tone", "less_than", 50, "number", col_type="EVAL_METRIC"),
            "This project has no evals.",
        ),
        (
            {"field": "status", "operator": "=", "value": "ERROR"},
            '{"column_id": "status"',
        ),
        (_filter("start_time", "greater_than", "24h", "datetime"), "ISO-8601"),
    ],
)
def test_a_filter_that_cannot_match_says_what_is_valid(agent, stored, item, expected):
    with pytest.raises(APIExecutionError) as error:
        agent("search_traces", project_id=stored["project"], filters=[item])
    assert error.value.status_code == 400
    assert expected in str(error.value)


@pytest.mark.parametrize(
    ("tool", "item", "expected"),
    [
        ("list_spans", _filter("trace_name", "equals", "a"), '"span_name"'),
        ("list_sessions", _filter("user", "equals", "u-1"), '"user_id"'),
        (
            "list_sessions",
            _filter("end_time", "greater_than", "2026-12-30T00:00:00Z", "datetime"),
            '"start_time"',
        ),
    ],
)
def test_a_column_whose_read_fails_is_refused_with_the_one_to_use(
    agent, stored, tool, item, expected
):
    with pytest.raises(APIExecutionError) as error:
        agent(tool, project_id=stored["project"], filters=[item])
    assert error.value.status_code == 400
    assert expected in str(error.value)


def test_an_empty_answer_says_what_was_searched(agent, stored):
    start = stored["now"] - timedelta(minutes=5)
    answer = agent(
        "search_traces",
        project_id=stored["project"],
        filters=[
            _filter("status", "equals", "ERROR"),
            _filter("start_time", "greater_than", _iso(start), "datetime"),
        ],
    )
    assert answer["table"] == []
    assert answer["metadata"]["searched_from"] == start.isoformat()[:19] + ".000Z"
    assert "start_time" in answer["metadata"]["note"]


def test_a_failed_step_makes_the_trace_an_error_and_list_spans_finds_it(agent, stored):
    """Any failed step makes the trace ERROR, whatever its first span says."""
    trace_id, start = str(uuid.uuid4()), stored["now"] - timedelta(minutes=30)
    root = _span(stored["project"], trace_id, start, cost=2.0)
    step = _span(
        stored["project"],
        trace_id,
        start,
        parent_span_id=root["id"],
        name="flaky-tool",
        observation_type="tool",
        status="ERROR",
        cost=2.0,
        input="needle",
    )
    seed_ch_spans([root, step])
    project = stored["project"]

    failed = [_filter("status", "equals", "ERROR")]
    found = _all_ids(agent, "search_traces", project_id=project, filters=failed)
    assert found == {stored["failed"], trace_id}
    good = [_filter("status", "equals", "OK")]
    assert trace_id not in _all_ids(
        agent, "search_traces", project_id=project, filters=good
    )
    since = _filter(
        "start_time", "greater_than", _iso(start - timedelta(minutes=1)), "datetime"
    )
    found = _all_ids(
        agent, "list_spans", "span_id", project_id=project, filters=[*failed, since]
    )
    assert found == {step["id"]}

    # Cost is the total of the trace; text and span names match on any step.
    for item in (
        _filter("cost", "greater_than", 3, "number"),
        _filter("input_output", "contains", "needle"),
        _filter("span_name", "equals", "flaky-tool"),
        _filter("trace_id", "starts_with", trace_id[:8]),
    ):
        found = _all_ids(agent, "search_traces", project_id=project, filters=[item])
        assert found == {trace_id}, item


# --------------------------------------------------------------- list answers


def test_search_traces_answers_small_rows_and_the_web_app_the_full_ones(
    agent, stored, auth_client
):
    start = stored["now"] - timedelta(minutes=40)
    seed_ch_spans(
        [
            _span(
                stored["project"],
                str(uuid.uuid4()),
                start + timedelta(seconds=index),
                input=_messages(QUESTION),
                output=PROMPT,
                span_attributes={f"noise.{n}": "y" * 200 for n in range(20)},
            )
            for index in range(30)
        ]
    )
    answer = agent("search_traces", project_id=stored["project"])
    assert len(answer["table"]) == 30
    assert not any(key.startswith("noise.") for row in answer["table"] for key in row)
    assert QUESTION.split()[-1][:4] in json.dumps(answer["table"][0]["input"])

    more = agent(
        "search_traces",
        project_id=stored["project"],
        cursor=answer["metadata"]["next_cursor"],
    )
    assert _ids(more) == {stored["failed"], stored["good"]}

    web = auth_client.get(
        "/tracer/trace/list_traces_of_session/", {"project_id": stored["project"]}
    ).json()["result"]
    assert web["config"]
    assert "noise.1" in web["table"][0]


def test_only_the_attributes_asked_for_come_back(agent, stored):
    answer = agent(
        "search_traces", project_id=stored["project"], attribute_keys=["customer.tier"]
    )
    tiers = {row["trace_id"]: row.get("customer.tier") for row in answer["table"]}
    assert tiers == {stored["failed"]: "gold", stored["good"]: "free"}
    assert "tags" not in answer["table"][0]  # An empty list is not a fact.


def test_a_filtered_list_always_continues_with_a_cursor():
    """``cursor_mode: false``, the default of the schema, used to answer 422."""
    from tracer.views.agent_answers import TRACE, list_query

    query = {"filters": [], "cursor_mode": False, "page_number": 0, "sort_params": []}
    assert list_query(query, TRACE, [])["cursor_mode"] is True
    ranked = {**query, "sort_params": [{"column_id": "cost", "direction": "desc"}]}
    assert list_query(ranked, TRACE, [])["cursor_mode"] is False


def test_an_explicit_cursor_mode_false_still_answers(stored, user, workspace):
    """Clients send the default of a schema; a filtered read then answered 422."""
    tool = registry.get("search_traces")
    names = [
        "cursor_mode",
        *(n for n in tool.request["parameters"]["query"] if n != "cursor_mode"),
    ]
    schema = {
        **tool.input_schema,
        "properties": {
            **tool.input_schema["properties"],
            "cursor_mode": {"type": "boolean"},
        },
    }
    parameters = {**tool.request["parameters"], "query": names}
    tool = replace(
        tool, input_schema=schema, request={**tool.request, "parameters": parameters}
    )
    answer = executor.execute_sync(
        tool,
        {
            "project_id": stored["project"],
            "cursor_mode": False,
            "filters": json.dumps([_filter("status", "equals", "ERROR")]),
        },
        MCPRequestContext(user, user.organization, workspace),
    )
    assert _ids(answer) == {stored["failed"]}


def test_a_page_after_the_last_one_does_not_read_as_no_match(agent, stored):
    answer = agent("search_traces", project_id=stored["project"], page_number=9)
    assert answer["table"] == []
    assert answer["metadata"]["note"].startswith("This page is after the last one.")


def test_a_wrong_project_says_where_the_ids_are(agent, stored):
    with pytest.raises(APIExecutionError, match="list_projects gives the IDs"):
        agent("search_traces", project_id=str(uuid.uuid4()))


# --------------------------------------------------------------------- sizes


@pytest.mark.parametrize("project", ["given", "left out"])
def test_size_of_a_default_search(agent, observe_project, project):
    start = datetime.now(UTC) - timedelta(hours=1)
    seed_ch_spans(
        [
            span
            for index in range(30)
            for span in _run(
                observe_project.id, start + timedelta(seconds=index), 1, f"t{index}"
            )[1]
        ]
    )
    arguments = {"project_id": str(observe_project.id)} if project == "given" else {}
    answer = agent("search_traces", **arguments)
    assert len(answer["table"]) == 30
    assert all(row["input"] and row["output"] for row in answer["table"])
    assert _size(answer) < 25_000


def test_size_of_a_trace(agent, observe_project):
    trace_id, spans = _run(
        observe_project.id, datetime.now(UTC) - timedelta(hours=1), 45, "big"
    )
    seed_ch_spans(spans)
    answer = agent("get_trace", id=trace_id)
    assert [row["id"] for row in answer["spans"]] == [span["id"] for span in spans]
    assert all(row["input"] and row["output"] for row in answer["spans"])
    assert "note" not in answer
    assert _size(answer) < 40_000


def test_size_of_an_empty_search(agent, observe_project):
    for tool in LISTS.values():
        answer = agent(tool, project_id=str(observe_project.id))
        assert answer["table"] == []
        assert _size(answer) < 1_000


# ----------------------------------------------------------------- one trace


def test_get_trace_is_a_short_list_of_steps_and_the_web_app_gets_all(
    agent, stored, auth_client
):
    trace = agent("get_trace", id=stored["failed"])
    assert len(trace["spans"]) == 40
    root = trace["spans"][0]
    assert root["input"] == QUESTION
    # The values are in get_span; the names tell that there is something to read.
    assert "span_attributes" not in root
    assert {"agent.config", "customer.tier"} <= set(root["attribute_names"])
    assert "input.value" not in root["attribute_names"]
    assert not any("attribute_names" in row for row in trace["spans"][1:])
    assert "characters left out" in json.dumps(trace["spans"][1], ensure_ascii=False)

    web = auth_client.get(f"/tracer/trace/{stored['failed']}/").json()["result"]
    assert web["observation_spans"][0]["children"]
    assert web["observation_spans"][0]["observation_span"]["span_attributes"]


def test_a_trace_of_two_thousand_spans_keeps_its_failure_and_fits():
    from tracer.views.agent_answers import compact_trace

    start = datetime(2026, 12, 31, tzinfo=UTC)
    entries = [
        {
            "observation_span": {
                "id": f"{index:016x}",
                "parent_span_id": None if not index else f"{0:016x}",
                "name": f"step {index}",
                "status": "ERROR" if index == 5 else "OK",
                "start_time": start + timedelta(seconds=index),
                "input": PROMPT,
                "output": PROMPT,
            },
            "children": [],
        }
        for index in range(2000)
    ]
    answer = compact_trace({"trace": {"id": "t"}, "observation_spans": entries})
    assert _size(answer) < 64_000
    assert answer["summary"]["failed_span_ids"] == [f"{5:016x}"]
    assert answer["spans"][5]["input"]
    assert "input" not in answer["spans"][6]
    assert "of 2000 spans" in answer["note"]


@pytest.mark.parametrize("tool", ["get_trace", "get_span", "get_session"])
def test_an_unknown_id_names_the_tool_that_gives_ids(agent, stored, tool):
    source = {"get_trace": "search_traces", "get_span": "list_spans"}
    with pytest.raises(APIExecutionError) as error:
        agent(tool, id=str(uuid.uuid4()))
    assert error.value.status_code in (400, 404)
    assert source.get(tool, "list_sessions") in str(error.value)


# ------------------------------------------------------------------ one span


def test_get_span_returns_plain_text_to_the_agent_and_to_the_web_app(
    agent, stored, auth_client
):
    root = stored["spans"][0]
    span = agent("get_span", id=root["id"])["observation_span"]
    assert span["input"] == QUESTION
    assert span["output"] == "Sorry, something went wrong."
    assert span["span_attributes"]["noise.3"] == "value 3"

    web = auth_client.get(f"/tracer/observation-span/{root['id']}/").json()["result"]
    assert web["observation_span"]["input"] == QUESTION


def test_get_span_takes_the_trace_beside_the_id(agent, stored, auth_client):
    span = stored["spans"][1]
    for trace_id in (span["trace_id"], span["trace_id"].replace("-", "")):
        answer = agent("get_span", id=span["id"], trace_id=trace_id)
        assert answer["observation_span"]["id"] == span["id"]
    with pytest.raises(APIExecutionError) as error:
        agent("get_span", id=span["id"], trace_id=stored["good"])
    assert error.value.status_code == 404

    web = auth_client.get(
        f"/tracer/observation-span/{span['id']}/", {"trace_id": span["trace_id"]}
    )
    assert web.status_code == 400


def test_get_span_names_the_attributes_that_repeat_the_prompt(agent, stored):
    span = agent("get_span", id=stored["spans"][1]["id"])["observation_span"]
    assert set(span["attributes_same_as_input_or_output"]) == {
        "input.value",
        "llm.input_messages.0.message.content",
        "output.value",
    }
    assert span["span_attributes"] == {"llm.temperature": 0.2}


def test_a_span_of_a_trace_over_the_read_limit_opens(agent, stored, auth_client):
    """get_trace opens a trace of 1,050 spans; the web span detail refuses its spans."""
    start, trace_id = stored["now"] - timedelta(hours=3), str(uuid.uuid4())
    root = _span(stored["project"], trace_id, start)
    steps = [
        _span(
            stored["project"],
            trace_id,
            start + timedelta(seconds=index),
            parent_span_id=root["id"],
            name=f"step-{index}",
            observation_type="tool",
            status="ERROR" if index == 7 else "OK",
        )
        for index in range(1, 1050)
    ]
    failed = steps[6]
    failed.update(input="Look up A-77", output=_text("late"))
    # The cost of a call without a known price is stored as 0.
    failed["cost"] = 0
    failed["span_attributes"] = {
        "output.value": failed["output"],
        "fi.cost.kind": "unknown",
    }
    seed_ch_spans([root, *steps])

    trace = agent("get_trace", id=trace_id)
    assert trace["summary"]["failed_span_ids"] == [failed["id"]]
    assert "of 1050 spans" in trace["note"]
    # The totals are those of the spans that were read, and the answer says so.
    assert trace["summary"]["spans_truncated"] is True
    assert "summary and failed_span_ids cover only the first 1000" in trace["note"]
    for arguments in ({}, {"trace_id": trace_id.replace("-", "")}):
        answer = agent("get_span", id=failed["id"], **arguments)
        span = answer["observation_span"]
        assert (span["id"], span["trace"]) == (failed["id"], trace_id)
        assert span["input"] == "Look up A-77"
        assert span["output"] == failed["output"]
        assert span["span_attributes"] == {"fi.cost.kind": "unknown"}
        assert "cost" not in span
        assert "list_spans" in answer["note"]
    with pytest.raises(APIExecutionError) as error:
        agent("get_span", id="0" * 16, trace_id=trace_id)
    assert error.value.status_code == 404

    web = auth_client.get(f"/tracer/observation-span/{failed['id']}/")
    assert web.status_code == 503


def test_a_prompt_over_the_answer_limit_is_cut_only_as_far_as_needed(agent, stored):
    prompt = _text("long", 100_000)
    span = _span(
        stored["project"],
        str(uuid.uuid4()),
        stored["now"] - timedelta(hours=1),
        input=[{"role": "system", "content": prompt}, *_messages(QUESTION)],
        output="Done.",
    )
    seed_ch_spans([span])
    answer = agent("get_span", id=span["id"])
    assert "_mcp" not in answer
    messages = answer["observation_span"]["input"]
    assert 40_000 < _size(messages) < 61_000
    assert messages[0]["content"].startswith(prompt[:10_000])
    assert messages[-1]["content"] == QUESTION


# ------------------------------------------------------------------- sessions


def test_a_session_opens_by_the_name_of_the_customers_own_app(
    agent, stored, organization, user
):
    answer = agent("get_session", id="chat-7ac31f")
    assert answer["session_metadata"]["session_id"] == str(stored["session"].id)
    assert answer["response"][0]["input"] == QUESTION
    assert answer["response"][0]["failed_tools"] == ["refunds.lookup"]

    # The same name in a workspace the caller did not open stays unknown.
    elsewhere = Project.objects.create(
        name="Elsewhere",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Elsewhere", organization=organization, created_by=user
        ),
        model_type=stored["session"].project.model_type,
        trace_type="observe",
    )
    hidden = TraceSession.objects.create(project=elsewhere, name="chat-hidden")
    seed_ch_trace_sessions([hidden])
    seed_ch_spans(
        [
            _span(
                elsewhere.id,
                str(uuid.uuid4()),
                stored["now"] - timedelta(hours=1),
                trace_session_id=str(hidden.id),
            )
        ]
    )
    with pytest.raises(APIExecutionError, match="No session has .* 'chat-hidden'"):
        agent("get_session", id="chat-hidden")


@pytest.mark.parametrize("name", ["chat.7", "ana@example.com"])
def test_a_session_name_can_hold_a_dot(agent, stored, name):
    start = stored["now"] - timedelta(hours=1)
    session = _session(stored["session"].project, name, start)
    answer = agent("get_session", id=name)
    assert answer["session_metadata"]["session_id"] == str(session.id)


def _session(project, name, start, session_id=None):
    session = TraceSession.objects.create(
        id=session_id or uuid.uuid4(), project=project, name=name
    )
    seed_ch_trace_sessions([session])
    span = _span(
        project.id,
        str(uuid.uuid4()),
        start,
        trace_session_id=str(session.id),
        input=f"asked in {project.name}",
    )
    seed_ch_spans([span])
    return session


def test_two_sessions_of_one_name_are_both_named(agent, stored, organization):
    project = stored["session"].project
    other = Project.objects.create(
        name="Second",
        organization=organization,
        workspace=project.workspace,
        model_type=project.model_type,
        trace_type="observe",
    )
    twin = _session(other, "chat-7ac31f", stored["now"] - timedelta(hours=1))
    with pytest.raises(APIExecutionError, match="2 sessions are called") as error:
        agent("get_session", id="chat-7ac31f")
    assert error.value.status_code == 400
    for session in (twin, stored["session"]):
        assert str(session.id) in str(error.value)
        assert agent("get_session", id=str(session.id))["response"]


def test_a_session_name_that_is_a_uuid_opens(agent, stored):
    name = str(uuid.uuid4())
    session = _session(
        stored["session"].project, name, stored["now"] - timedelta(hours=1)
    )
    answer = agent("get_session", id=name)
    assert answer["session_metadata"]["session_id"] == str(session.id)


def test_a_session_name_is_found_in_a_workspace_of_many_projects(
    agent, stored, organization
):
    """The name lookup also returns one invented ID for each project."""
    project = stored["session"].project
    Project.objects.bulk_create(
        Project(
            name=f"P{index}",
            organization=organization,
            workspace=project.workspace,
            model_type=project.model_type,
            trace_type="observe",
        )
        for index in range(30)
    )
    # Sorts after the invented ones.
    last = "ffffffff-ffff-4fff-bfff-ffffffffffff"
    _session(project, "many", stored["now"] - timedelta(hours=1), last)
    answer = agent("get_session", id="many")
    assert answer["session_metadata"]["session_id"] == last


def test_list_sessions_has_no_column_settings(agent, stored, auth_client):
    answer = agent("list_sessions", project_id=stored["project"])
    [row] = answer["table"]
    assert row["session_id"] == str(stored["session"].id)
    assert row["first_message"] == QUESTION
    assert "config" not in answer

    web = auth_client.get(
        "/tracer/trace-session/list_sessions/", {"project_id": stored["project"]}
    ).json()["result"]
    assert web["config"]


# ---------------------------------------------------------------------- evals


@pytest.fixture
def evals(settings, stored, observe_project, organization, workspace):
    """A failed verdict and a score of 40 on the first span of the failed trace."""
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger_v2"
    root, at = stored["spans"][0], stored["now"] - timedelta(hours=2)
    configs, rows = {}, []
    for name, output, passed, score in (
        ("Resolved", "Pass/Fail", 0, None),
        ("Tone", "score", None, 0.4),
    ):
        template = EvalTemplate.objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            config={"output": output},
        )
        config = CustomEvalConfig.objects.create(
            name=name, project=observe_project, eval_template=template
        )
        configs[name] = str(config.id)
        rows.append(
            [str(uuid.uuid4()), root["trace_id"], root["id"], "span"]
            + [str(config.id), passed, score, "Because.", at, at]
        )
    client = _get_ch_client()
    try:
        client.insert(
            "tracer_eval_logger_v2",
            rows,
            column_names=[
                "id",
                "trace_id",
                "observation_span_id",
                "target_type",
                "custom_eval_config_id",
                "output_bool",
                "output_float",
                "eval_explanation",
                "created_at",
                "updated_at",
            ],
        )
    finally:
        client.close()
    return configs


def test_eval_results_come_with_their_names_and_filter_as_the_guide_says(
    agent, stored, evals
):
    project = stored["project"]
    answer = agent("search_traces", project_id=project)
    assert answer["names"] == {config_id: name for name, config_id in evals.items()}
    row = next(row for row in answer["table"] if row["trace_id"] == stored["failed"])
    assert row[evals["Tone"]] == 40.0
    assert row[evals["Resolved"]] == "Failed"

    def found(name, op, value, kind):
        item = _filter(evals[name], op, value, kind, col_type="EVAL_METRIC")
        return _all_ids(agent, "search_traces", project_id=project, filters=[item])

    assert found("Tone", "less_than", 50, "number") == {stored["failed"]}
    assert found("Tone", "greater_than", 50, "number") == set()
    assert found("Resolved", "equals", "Failed", "text") == {stored["failed"]}
    assert found("Resolved", "equals", "Passed", "text") == set()
    with pytest.raises(APIExecutionError, match='"Passed" or "Failed"'):
        found("Resolved", "equals", "bad", "text")
    with pytest.raises(APIExecutionError, match=f"Tone = {evals['Tone']}"):
        item = _filter("Tone", "less_than", 50, "number", col_type="EVAL_METRIC")
        agent("search_traces", project_id=project, filters=[item])

    results = agent("get_trace", id=stored["failed"])["spans"][0]["evals"]
    assert {row["name"]: row.get("result", row["score"]) for row in results} == {
        "Resolved": "Failed",
        "Tone": 40.0,
    }


def test_a_verdict_is_a_word_in_every_tool(agent, stored, evals, auth_client):
    """0, 0.0 and {"pass": 0, "fail": 1} were the answers for one failed eval."""
    root = stored["spans"][0]
    rows = agent(
        "list_spans",
        project_id=stored["project"],
        filters=[_filter("span_id", "equals", root["id"])],
    )["table"]
    assert rows[0][evals["Resolved"]] == "Failed"

    session = str(stored["session"].id)
    turn = agent("get_session", id=session)["response"][0]
    span = agent("get_span", id=root["id"])
    for results in (turn["evals"], span["evals"]):
        assert {row["name"]: row.get("result", row["score"]) for row in results} == {
            "Resolved": "Failed",
            "Tone": 40.0,
        }

    web = auth_client.get(f"/tracer/trace-session/{session}/").json()["result"]
    assert web["response"][0]["evals_metrics"][evals["Resolved"]] == {
        "name": "Resolved",
        "score": 0.0,
        "explanation": None,
    }


def test_get_span_has_only_its_own_evals(agent, stored, evals, auth_client):
    """The read returns those of the whole trace, each named "child span"."""
    step = stored["spans"][1]["id"]
    answer = agent("get_span", id=step)
    assert "evals" not in answer
    assert "child span" not in json.dumps(answer, default=str)
    web = auth_client.get(f"/tracer/observation-span/{step}/").json()["result"]
    assert len(web["evals_metrics"]) == 2


@pytest.mark.parametrize(
    ("cell", "shown"),
    [
        ({"pass": 2, "fail": 0}, "Passed"),
        ({"pass": 0, "fail": 3}, "Failed"),
        ({"pass": 2, "fail": 1}, {"Passed": 2, "Failed": 1}),
        ({"pass": 0, "fail": 0}, None),
        ({"error": True}, {"error": True}),
        ({"status": "pending"}, {"status": "pending"}),
        (0, 0),
        (40.0, 40.0),
    ],
)
def test_the_eval_cell_of_a_row(cell, shown):
    from tracer.views.agent_answers import _cell

    assert _cell(cell) == shown


@pytest.mark.parametrize("tool", ["search_traces", "list_spans"])
def test_an_eval_with_the_choices_pass_and_fail_keeps_its_words(
    agent, stored, evals, tool
):
    """Its filter takes "pass", so the row must not say "Passed"."""
    root, at = stored["spans"][0], stored["now"] - timedelta(hours=2)
    template = EvalTemplate.objects.create(
        name="Politeness",
        organization=stored["session"].project.organization,
        workspace=stored["session"].project.workspace,
        config={"output": "choices", "choices": ["pass", "fail"]},
        choices=["pass", "fail"],
    )
    config = CustomEvalConfig.objects.create(
        name="Politeness", project=stored["session"].project, eval_template=template
    )
    client = _get_ch_client()
    try:
        client.insert(
            "tracer_eval_logger_v2",
            [
                [str(uuid.uuid4()), root["trace_id"], root["id"], "span"]
                + [str(config.id), '["pass"]', "Because.", at, at]
            ],
            column_names=[
                "id",
                "trace_id",
                "observation_span_id",
                "target_type",
                "custom_eval_config_id",
                "output_str_list",
                "eval_explanation",
                "created_at",
                "updated_at",
            ],
        )
    finally:
        client.close()
    key = "trace_id" if tool == "search_traces" else "span_id"
    wanted = stored["failed"] if tool == "search_traces" else root["id"]
    table = agent(
        tool,
        project_id=stored["project"],
        filters=[_filter("trace_id", "equals", root["trace_id"])],
        page_size=100,
    )["table"]
    cell = next(row for row in table if row[key] == wanted)[str(config.id)]
    assert "Passed" not in json.dumps(cell)
    assert cell["pass"]


def _listed(entry, names=None):
    from tracer.views.agent_answers import TRACE, list_page

    result = {"table": [{"trace_id": "t", **entry}], "metadata": {}}
    return list_page(result, TRACE, query={}, names=names or {})["table"][0]


def test_an_issue_of_a_row_has_its_severity():
    issue = {"cluster_id": "E-1", "title": "Loop", "status": "new", "severity": "high"}
    row = _listed({"issues": [{**issue, "trace_count": 4}]})
    assert row["issues"] == [issue]


def test_an_annotation_without_a_score_shows_its_counts():
    thumbs = {"thumbs_up": 2, "thumbs_down": 1, "annotators": {"u": {"name": "Ana"}}}
    stars = {"score": 4.5, "annotators": {"u": {"name": "Ana"}}}
    row = _listed({"L": thumbs, "M": stars}, {"L": "Helpful", "M": "Stars"})
    assert row["L"] == {"thumbs_up": 2, "thumbs_down": 1}
    assert row["M"] == 4.5


def _opened(**entry):
    from tracer.views.agent_answers import compact_trace

    span = {"id": "s", "name": "step", "error_feed": {"cluster_ids": ["E-1"]}}
    return compact_trace(
        {
            "trace": {"id": "t"},
            "observation_spans": [{"observation_span": span, "children": [], **entry}],
            "issues": [{"cluster_id": "E-1"}, {"cluster_id": "E-2"}],
            "active_cluster_id": "E-1",
        }
    )


def test_get_trace_marks_the_spans_of_an_issue():
    answer = _opened()
    assert answer["active_cluster_id"] == "E-1"
    assert answer["spans"][0]["error_feed"] == {"cluster_ids": ["E-1"]}
    assert "note" not in answer


@pytest.mark.parametrize(
    ("entry", "what"),
    [
        ({"eval_rollup": {"error": True}}, "Eval results"),
        ({"annotation_unavailable": True}, "Annotations"),
    ],
)
def test_get_trace_says_what_could_not_be_read(entry, what):
    assert f"{what} could not be read now" in _opened(**entry)["note"]


def test_skill_name_and_version_can_be_filtered_together():
    from tracer.views.agent_answers import TRACE, checked_filters

    items = [
        _filter("skill.name", "equals", "refund", col_type="SKILL"),
        _filter("skill.version", "equals", 3, "number", col_type="SKILL"),
    ]
    assert len(checked_filters(items, TRACE, [])) == 2


# ------------------------------------------------------- projects and alerts


def test_list_projects_filters_by_tag_and_has_no_column_settings(
    agent, observe_project, auth_client
):
    observe_project.tags = ["prod", "eu"]
    observe_project.save(update_fields=["tags"])
    for tags, count in (("prod", 1), ("prod,eu", 1), ("prod,us", 0)):
        assert agent("list_projects", tags=tags)["total_count"] == count
    [row] = agent("list_projects")["projects"]
    assert row["id"] == str(observe_project.id)
    assert not {"config", "session_config"} & set(row)
    assert not {"config", "session_config"} & set(
        agent("get_project", id=str(observe_project.id))
    )

    web = auth_client.get("/tracer/project/", {"tags": "us"}).json()["result"]
    assert web["projects"][0]["session_config"]


def test_alerts_without_a_project_or_a_fixed_threshold(
    agent, observe_project, organization, workspace, user
):
    shared = {
        "organization": organization,
        "workspace": workspace,
        "created_by": user,
        "threshold_operator": "greater_than",
    }
    homeless = UserAlertMonitor.objects.create(
        name="No project", metric_type="token_usage", threshold_type="static", **shared
    )
    learned = UserAlertMonitor.objects.create(
        name="Learned",
        metric_type="daily_cost",
        threshold_type="anomaly_detection",
        project=observe_project,
        **shared,
    )
    for rule in (homeless, learned):
        UserAlertMonitorLog.objects.create(alert=rule, message="m", type="warning")

    alerts = {row["rule_name"]: row for row in agent("list_fired_alerts")["results"]}
    assert alerts["No project"]["project_id"] is None
    assert alerts["No project"]["resolved_by"] is None
    assert alerts["Learned"]["project_name"] == observe_project.name
    rules = {row["name"]: row for row in agent("list_alert_rules")["table"]}
    assert rules["No project"]["status"] == "needs_project"
    assert rules["Learned"]["critical_threshold_value"] is None
    assert rules["Learned"]["threshold_type"] == "anomaly_detection"
    assert "T" in rules["Learned"]["last_triggered"]  # ISO 8601, as everywhere.


def test_an_alert_names_its_rule_and_a_rule_its_threshold(
    agent, observe_project, organization, workspace, user, auth_client
):
    rule = UserAlertMonitor.objects.create(
        name="Slow answers",
        metric_type="llm_response_time",
        threshold_type="static",
        threshold_operator="greater_than",
        critical_threshold_value=2000.0,
        project=observe_project,
        organization=organization,
        workspace=workspace,
        created_by=user,
    )
    UserAlertMonitorLog.objects.create(
        alert=rule, message="3,000 ms", type="critical", resolved=True, resolved_by=user
    )

    [alert] = agent("list_fired_alerts")["results"]
    assert (alert["rule_id"], alert["rule_name"]) == (str(rule.id), "Slow answers")
    assert alert["project_id"] == str(observe_project.id)
    assert alert["resolved_by"] == user.name
    assert user.email not in json.dumps(alert, default=str)

    [row] = agent("list_alert_rules", metric_type="llm_response_time")["table"]
    assert row["critical_threshold_value"] == 2000.0
    assert row["threshold_operator"] == "greater_than"
    assert row["project_name"] == observe_project.name
    with pytest.raises(APIExecutionError, match="Use one of: count_of_errors"):
        agent("list_alert_rules", metric_type="latency")

    web = auth_client.get("/tracer/user-alert-logs/").json()
    assert web["results"][0]["resolved_by"]["email"] == user.email


def _flat_trace(count, attributes, size=20, **first):
    from tracer.views.agent_answers import compact_trace

    entries = [
        {
            "observation_span": {
                "id": f"{index:016x}",
                "name": f"step {index}",
                "input": "q" * size,
                "output": "a" * size,
                "span_attributes": attributes,
                **({} if index else first),
            },
            "children": [],
        }
        for index in range(count)
    ]
    return compact_trace({"trace": {"id": "t"}, "observation_spans": entries})


def test_attribute_names_leave_out_the_items_of_a_list():
    transcript = {
        f"call.transcript.{turn}.{field}": "x"
        for turn in range(100)
        for field in ("role", "text")
    }
    answer = _flat_trace(1, {**transcript, "tags.0": "a", "ended_reason": "hangup"})
    assert answer["spans"][0]["attribute_names"] == ["ended_reason"]
    assert "attribute_names_left_out" not in answer["spans"][0]


def test_attribute_names_say_how_many_are_missing():
    answer = _flat_trace(1, {f"customer.field_{index:02}": 1 for index in range(60)})
    assert len(answer["spans"][0]["attribute_names"]) == 40
    assert answer["spans"][0]["attribute_names_left_out"] == 20


@pytest.mark.parametrize("parent", [None, "f" * 16])
def test_only_the_first_span_names_its_attributes(parent):
    attributes = {f"customer.account.setting_{index:02}": 1 for index in range(20)}
    answer = _flat_trace(80, attributes, parent_span_id=parent)
    assert len(answer["spans"]) == 80
    assert len(answer["spans"][0]["attribute_names"]) == 20
    assert not any("attribute_names" in row for row in answer["spans"][1:])


def test_many_spans_without_a_parent_all_keep_their_texts():
    answer = _flat_trace(25, {}, size=3_000)
    assert all(row["input"] and row["output"] for row in answer["spans"])
    assert len(answer["spans"]) == 25
    assert _size(answer) < 38_000


def test_llm_spans_expose_attribute_names_and_prompt_info():
    from tracer.views.agent_answers import compact_trace

    start = datetime(2026, 12, 31, tzinfo=UTC)
    entries = [
        {
            "observation_span": {
                "id": "0" * 16,
                "parent_span_id": None,
                "name": "agent",
                "observation_type": "agent",
                "start_time": start,
                "span_attributes": {"customer.plan": "pro"},
            },
            "children": [
                {
                    "observation_span": {
                        "id": "1" * 16,
                        "parent_span_id": "0" * 16,
                        "name": "chat",
                        "observation_type": "llm",
                        "start_time": start + timedelta(milliseconds=10),
                        "span_attributes": {
                            "gen_ai.prompt.template.name": "support-reply",
                            "gen_ai.prompt.template.version": "v2",
                            "gen_ai.prompt.template.label": "production",
                            "llm.temperature": 0.2,
                            **{f"custom.flag_{index:02}": 1 for index in range(25)},
                        },
                    },
                    "children": [],
                },
                {
                    "observation_span": {
                        "id": "2" * 16,
                        "parent_span_id": "0" * 16,
                        "name": "lookup",
                        "observation_type": "tool",
                        "start_time": start + timedelta(milliseconds=20),
                        "span_attributes": {"tool.custom": "hidden"},
                    },
                    "children": [],
                },
            ],
        }
    ]
    answer = compact_trace({"trace": {"id": "t"}, "observation_spans": entries})
    root, llm, tool = answer["spans"]
    assert root["attribute_names"] == ["customer.plan"]
    assert "prompt" not in root
    assert llm["prompt"] == {
        "name": "support-reply",
        "version": "v2",
        "label": "production",
    }
    assert len(llm["attribute_names"]) == 20
    assert llm["attribute_names_left_out"] == 5
    assert "attribute_names" not in tool
    assert "prompt" not in tool


def test_compact_trace_falls_back_to_span_metadata():
    from tracer.views.agent_answers import compact_trace

    start = datetime(2026, 12, 31, tzinfo=UTC)
    meta = {
        "app_version": "v1.8",
        "region": "eu-west",
        "plan": "pro",
        "channel": "web",
    }
    # Empty JSON string on the trace row falls back to span_attributes.metadata.
    from_attrs = compact_trace(
        {
            "trace": {"id": "t1", "metadata": "{}"},
            "observation_spans": [
                {
                    "observation_span": {
                        "id": "0" * 16,
                        "parent_span_id": None,
                        "start_time": start,
                        "metadata": {},
                        "span_attributes": {"metadata": json.dumps(meta)},
                    },
                    "children": [],
                }
            ],
        }
    )
    assert from_attrs["trace"]["metadata"] == meta

    # ClickHouse span.metadata wins over span_attributes.metadata when trace is empty.
    from_span_col = compact_trace(
        {
            "trace": {"id": "t2", "metadata": None},
            "observation_spans": [
                {
                    "observation_span": {
                        "id": "0" * 16,
                        "parent_span_id": None,
                        "start_time": start,
                        "metadata": {"region": "us-east"},
                        "span_attributes": {"metadata": json.dumps(meta)},
                    },
                    "children": [],
                }
            ],
        }
    )
    assert from_span_col["trace"]["metadata"] == {"region": "us-east"}

    # Non-empty trace.metadata is preserved untouched.
    direct = compact_trace(
        {
            "trace": {"id": "t3", "metadata": {"channel": "api"}},
            "observation_spans": [
                {
                    "observation_span": {
                        "id": "0" * 16,
                        "parent_span_id": None,
                        "start_time": start,
                        "metadata": meta,
                    },
                    "children": [],
                }
            ],
        }
    )
    assert direct["trace"]["metadata"] == {"channel": "api"}


def test_compact_trace_bounds_metadata_and_keeps_prompt_scalar():
    from unittest.mock import patch

    from tracer.views.agent_answers import compact_trace

    start = datetime(2026, 12, 31, tzinfo=UTC)
    deep_nested = "[" * 1500 + "]" * 1500
    huge_json = json.dumps({"app_version": "v1.8", "pad": "x" * 20_000})
    json_prompt_name = '{"template": "support"}'
    long_prompt_version = "v" + "9" * 260
    secret_value = "secret-value-never-returned"

    with patch(
        "tracer.views.agent_answers.json.loads",
        side_effect=RecursionError("maximum recursion depth exceeded"),
    ):
        nested_answer = compact_trace(
            {
                "trace": {"id": "t1", "metadata": deep_nested},
                "observation_spans": [
                    {
                        "observation_span": {
                            "id": "0" * 16,
                            "parent_span_id": None,
                            "observation_type": "llm",
                            "start_time": start,
                            "span_attributes": {
                                "gen_ai.prompt.template.name": json_prompt_name,
                                "gen_ai.prompt.template.version": long_prompt_version,
                                "customer.api_token": secret_value,
                            },
                        },
                        "children": [],
                    }
                ],
            }
        )
    assert nested_answer["trace"]["metadata"].startswith("[[[")
    assert "characters left out" in nested_answer["trace"]["metadata"]

    prompt_answer = compact_trace(
        {
            "trace": {"id": "t1b"},
            "observation_spans": [
                {
                    "observation_span": {
                        "id": "0" * 16,
                        "parent_span_id": None,
                        "observation_type": "llm",
                        "start_time": start,
                        "span_attributes": {
                            "gen_ai.prompt.template.name": json_prompt_name,
                            "gen_ai.prompt.template.version": long_prompt_version,
                            "customer.api_token": secret_value,
                        },
                    },
                    "children": [],
                }
            ],
        }
    )
    assert prompt_answer["spans"][0]["prompt"]["name"] == json_prompt_name
    assert isinstance(prompt_answer["spans"][0]["prompt"]["version"], str)
    assert "characters left out" in prompt_answer["spans"][0]["prompt"]["version"]
    assert prompt_answer["spans"][0]["attribute_names"] == ["customer.api_token"]
    assert secret_value not in json.dumps(prompt_answer)

    with patch("tracer.views.agent_answers.json.loads") as mock_loads:
        huge_answer = compact_trace(
            {
                "trace": {"id": "t2", "metadata": "   "},
                "observation_spans": [
                    {
                        "observation_span": {
                            "id": "0" * 16,
                            "parent_span_id": None,
                            "start_time": start,
                            "span_attributes": {"metadata": huge_json},
                        },
                        "children": [],
                    }
                ],
            }
        )
        mock_loads.assert_not_called()
    assert isinstance(huge_answer["trace"]["metadata"], str)
    assert "characters left out" in huge_answer["trace"]["metadata"]


def test_compact_trace_rejects_deep_surrogate_and_nonfinite_values():
    from tracer.views.agent_answers import compact_trace

    start = datetime(2026, 12, 31, tzinfo=UTC)

    # Real json.loads: 120 nested arrays exceed MCP's depth limiter (100).
    deep_120 = "[" * 120 + "]" * 120
    deep_answer = compact_trace(
        {"trace": {"id": "t1", "metadata": deep_120}, "observation_spans": []}
    )
    assert deep_answer["trace"]["metadata"] == deep_120
    json.dumps(deep_answer, allow_nan=False).encode("utf-8")

    # Real json.loads: unpaired surrogate escape inside JSON string.
    surrogate_json = '{"note": "\\ud800"}'
    surrogate_answer = compact_trace(
        {
            "trace": {"id": "t2", "metadata": surrogate_json},
            "observation_spans": [
                {
                    "observation_span": {
                        "id": "0" * 16,
                        "parent_span_id": None,
                        "observation_type": "llm",
                        "start_time": start,
                        "span_attributes": {
                            "gen_ai.prompt.template.name": "bad\ud800name",
                            "gen_ai.prompt.template.version": float("nan"),
                            "fi.prompt.version": float("inf"),
                            "prompt.version": False,
                            "fi.prompt.label": 0,
                            "custom.bad\ud800key": "v",
                        },
                    },
                    "children": [],
                }
            ],
        }
    )
    assert surrogate_answer["trace"]["metadata"] == surrogate_json
    assert surrogate_answer["spans"][0]["prompt"] == {
        "name": "bad\ufffdname",
        "version": False,
        "label": 0,
    }
    assert surrogate_answer["spans"][0]["attribute_names"] == [
        "custom.bad\ufffdkey",
        "prompt.version",
    ]
    json.dumps(surrogate_answer, allow_nan=False).encode("utf-8")

    # Non-finite JSON constants and Python float values remain strict JSON.
    for bad_meta in ('{"x": NaN}', '{"x": Infinity}', {"x": float("-inf")}):
        answer = compact_trace(
            {"trace": {"id": "t3", "metadata": bad_meta}, "observation_spans": []}
        )
        assert isinstance(answer["trace"]["metadata"], str)
        json.dumps(answer, allow_nan=False).encode("utf-8")


def test_list_page_omits_total_rows_when_lower_bound():
    from tracer.views.agent_answers import TRACE, list_page

    query = {"filters": [], "attribute_keys": []}
    lower = list_page(
        {
            "table": [{"trace_id": "t1"}],
            "metadata": {
                "total_rows": 6,
                "total_rows_is_lower_bound": True,
                "has_more": True,
                "next_cursor": "abc",
            },
        },
        TRACE,
        query=query,
        names={},
    )
    assert "total_rows" not in lower["metadata"]
    assert lower["metadata"]["total_rows_is_lower_bound"] is True
    assert lower["metadata"]["has_more"] is True
    assert lower["metadata"]["next_cursor"] == "abc"

    exact = list_page(
        {
            "table": [{"trace_id": "t1"}],
            "metadata": {
                "total_rows": 32,
                "total_rows_is_lower_bound": False,
                "has_more": False,
            },
        },
        TRACE,
        query=query,
        names={},
    )
    assert exact["metadata"]["total_rows"] == 32
    assert exact["metadata"]["total_rows_is_lower_bound"] is False
