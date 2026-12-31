"""The answers of SQL Workbench over spans as the two writers store them.

Every query goes the way of a job, compiled and run under a project token, on a
real server. What must never be shown is in the data under a word of its own, so
the word anywhere in a payload is a leak, under whatever name or form.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest

from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb
from tracer.services.trajectdb.writers.adapter import ROOT_MARK, TAGS_MARK, span_row
from tracer.sql_workbench import errors, runner as runner_module
from tracer.sql_workbench.catalog import COLUMNS
from tracer.sql_workbench.compiler import UnsafeQuery, compile_query
from tracer.sql_workbench.privacy import LINK_REMOVED, text_sql
from tracer.sql_workbench.tests.test_atql_security_live import (
    KEYS,
    MINE,
    ORG,
    START,
    START_NS,
    scope,
    server_options,
    workbench,  # noqa: F401 - a fixture, over this module's server
)
from tracer.sql_workbench.tests.test_privacy import TEXTS

FAILING, RETRY, CALM = (str(uuid.uuid4()) for _ in range(3))
SECRET_WORD = "zebra"
CALL = {
    "recordingUrl": f"https://rec.example/{SECRET_WORD}-1.wav",
    "transcript": f"{SECRET_WORD} said hello",
    "id": f"{SECRET_WORD}-call",
}
LINKS = {
    "recording_url": f"https://rec.example/{SECRET_WORD}-2.wav",
    "stereo_recording": f"{SECRET_WORD}-3",
    "conversation.recording.mono": f"{SECRET_WORD}-4",
    "note": f"escaped https:\\/\\/rec.example\\/{SECRET_WORD}-5.wav",
    "encoded": f"https%3A%2F%2Frec.example%2F{SECRET_WORD}-6.wav",
    "audio": f"data:audio/wav;base64,{SECRET_WORD}",
    "copy": json.dumps({"raw_log": CALL}),
}
# What the writers mark a span with, and the same names in other letters.
MARKS = {
    ROOT_MARK: f"{SECRET_WORD}-root",
    TAGS_MARK: json.dumps([f"{SECRET_WORD}-tag"]),
    ROOT_MARK.upper(): f"{SECRET_WORD}-ROOT",
    "Fi.Tags": f"{SECRET_WORD}-Tag",
}


def _collected(trace, name, kind, number, status="OK", parent="", org=ORG) -> dict:
    """The row the collector sends: its output is in no attribute, and the
    payload of a provider's call is in ``attributes_extra``."""
    return {
        "project_id": str(MINE),
        "org_id": str(org),
        "trace_id": trace,
        "span_id": name,
        "id": name,
        "name": name,
        "parent_span_id": parent,
        "observation_type": kind,
        "service_name": "support-bot",
        "agent_name": "support-bot",
        "start_ns": START_NS + number * 10**9,
        "end_ns": START_NS + number * 10**9 + 250 * 10**6,
        "status": status,
        "input": f"question {number}",
        "output": f"answer {number} at https://rec.example/{SECRET_WORD}-7.wav.",
        "attributes": {},
        "attrs_string": {"locale": "en", "fi.tagset": "mine", **LINKS, **MARKS},
        "attrs_number": {"retry_count": number, "score": 0.5},
        "attrs_bool": {"cached": True},
        "attributes_extra": json.dumps({"raw_log": CALL, "list": [1]}),
        "resource_attrs": json.dumps({"service.name": "support-bot"}),
        "metadata": json.dumps({"tier": "gold", "url": LINKS["recording_url"]}),
        "is_deleted": 0,
        "_version": 1,
    }


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with trajectdb(
        "sql-data", *server_options(tmp_path_factory), api_key=KEYS["admin"]
    ) as admin:
        admin.insert_rows(
            "spans",
            [
                _collected(FAILING, "root", "agent", 0),
                _collected(FAILING, "think", "llm", 1, parent="root"),
                _collected(FAILING, "search", "tool", 12, "ERROR", parent="root"),
                # As the demo project has them: no organization, and another's.
                _collected(CALM, "calm", "agent", 3, org=""),
                _collected(CALM, "calm-llm", "llm", 4, parent="calm", org=uuid.uuid4()),
                span_row(
                    {
                        "id": "written",
                        "project_id": MINE,
                        "trace_id": RETRY,
                        "trace_name": "retry-run",
                        "name": "written",
                        "observation_type": "llm",
                        "start_time": START + timedelta(minutes=5),
                        "end_time": START + timedelta(minutes=5, seconds=1),
                        "latency_ms": 1000,
                        "input": "question 5",
                        "output": {"text": "answer 5", "url": LINKS["recording_url"]},
                        "span_attributes": {"locale": "fr", "retry_count": 5, "raw_log": CALL, **LINKS},
                        "org_id": ORG,
                        "end_user_id": uuid.UUID(int=7),
                        "status": "OK",
                    },
                    ingested_at_ns=START_NS,
                ),
            ],
        )
        admin.insert_rows(
            "curated_traces",
            [
                {
                    "project_id": str(MINE),
                    "trace_id": RETRY,
                    "name": name,
                    "external_id": "order-5",
                    "metadata": json.dumps({"tier": "gold", "url": LINKS["recording_url"]}),
                    "version": version,
                    "is_deleted": 0,
                }
                for version, name in ((1, "old-name"), (2, "retry-run"))
            ],
        )
        admin.insert_rows(
            "curated_end_users",
            [
                {
                    "project_id": str(MINE),
                    "org_id": str(ORG),
                    "end_user_id": str(uuid.UUID(int=7)),
                    "user_id": "someone@example.com",
                    "metadata": json.dumps({"plan": "pro", "url": LINKS["recording_url"]}),
                    "first_seen": "2026-12-01 01:00:00.250000",
                    "version": 1,
                }
            ],
        )
        yield admin


@pytest.fixture
def rows(workbench):  # noqa: F811
    return lambda text: workbench.run(text)["rows"]


# -- P0: no recording and no provider payload ------------------------------------------

VALUES = ("attrs_string", "attrs_number", "input_text", "output_text", "tags")
SHAPES = {
    "plain": "SELECT {v} AS v FROM spans",
    "text": "SELECT toString({v}) AS v FROM spans",
    "subquery": "SELECT * FROM (SELECT {v} AS v FROM spans) AS q",
    "star": "SELECT * FROM (SELECT * FROM spans) AS q",
    "cte": "WITH a AS (SELECT {v} AS v FROM spans) SELECT v FROM a",
    "aggregate": "SELECT max(toString({v})) AS v FROM spans",
    "aggregate in a subquery": "SELECT * FROM (SELECT max(toString({v})) AS v FROM spans) AS q",
    "collected in a subquery": "SELECT * FROM (SELECT groupArray(50)({v}) AS v FROM spans) AS q",
    "group": "SELECT toString({v}) AS v, count() AS n FROM spans GROUP BY v",
    "group in a CTE": "WITH a AS (SELECT toString({v}) AS v, count() AS n FROM spans GROUP BY v) SELECT * FROM a",
    "union": "SELECT toString({v}) AS v FROM spans UNION ALL SELECT toString({v}) AS v FROM spans",
    "join": "SELECT a.{v} AS v, b.{v} AS w FROM spans AS a JOIN spans AS b ON a.id = b.id",
    "window": "SELECT first_value({v}) OVER (ORDER BY id) AS v FROM spans",
    "scalar": "SELECT id, (SELECT max(toString({v})) FROM spans) AS v FROM traces",
    "sorted": "SELECT {v} AS v FROM spans ORDER BY toString({v}) DESC LIMIT 3",
    "with a predicate": "SELECT {v} AS v FROM spans WHERE MATCHES 'question'",
}


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize("shape", SHAPES)
def test_no_query_shows_a_recording(workbench, shape, value):  # noqa: F811
    payload = workbench.run(SHAPES[shape].format(v=value))
    assert payload["rows"]
    assert SECRET_WORD not in json.dumps(payload)


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize(
    "shape",
    [
        "SELECT count() FROM spans WHERE toString({v}) LIKE '%zebra%'",
        "SELECT * FROM (SELECT count() AS n FROM spans WHERE position(toString({v}), 'zebra') > 0) AS q",
        "SELECT countIf(match(toString({v}), 'zebra')) FROM spans",
        "WITH a AS (SELECT id FROM spans WHERE toString({v}) LIKE '%zebra%') SELECT count() FROM a",
    ],
)
def test_no_filter_can_ask_for_one(rows, shape, value):
    assert rows(shape.format(v=value)) == [[0]]


@pytest.mark.parametrize("dataset", ["spans", "traces", "users"])
def test_no_column_of_a_dataset_shows_one(workbench, dataset):  # noqa: F811
    for column in COLUMNS[dataset]:
        for text in (
            f"SELECT {column} FROM {dataset}",
            f"SELECT * FROM (SELECT max(toString({column})) AS v FROM {dataset}) AS q",
        ):
            assert SECRET_WORD not in json.dumps(workbench.run(text)), text


@pytest.mark.parametrize(
    "text",
    [
        f"SHOW TREE '{FAILING}'",
        f"SHOW TREE '{RETRY}'",
        f"DIFF TRAJECTORIES '{FAILING}' VS '{RETRY}'",
        "CLUSTER SPANS K = 2",
        "CLUSTER FAILURES K = 2",
        "CLUSTER TRACES K = 3 WHERE attrs_string['locale'] = 'en'",
    ],
)
def test_no_diagnostic_shows_one(server, workbench, text):  # noqa: F811
    payload = workbench.run(text)
    shown = json.dumps(payload)
    assert payload["rows"] and SECRET_WORD not in shown and "raw_log" not in shown
    if text.startswith("SHOW TREE"):
        # The server's own answer has all of it, so the test sees what it checks.
        assert SECRET_WORD in json.dumps(server.atql(text).detail)
        assert "question" in shown and '"locale"' in shown


@pytest.mark.parametrize(
    "condition",
    [
        "attributes['attributes_extra'] LIKE '%zebra%'",
        "attributes_extra LIKE '%zebra%'",
        "input LIKE '%zebra%'",
        "resource_attrs != ''",
    ],
)
def test_no_cluster_filter_reaches_the_stored_payload(workbench, condition):  # noqa: F811
    with pytest.raises(UnsafeQuery, match="Unknown column"):
        workbench.run(f"CLUSTER SPANS K = 2 WHERE {condition}")
    assert workbench.run("CLUSTER SPANS K = 2 WHERE toString(attrs_string) LIKE '%zebra%'")["rows"] == []


@pytest.mark.parametrize("text", TEXTS)
def test_the_server_cuts_a_text_as_python_does(server, text):
    literal = "'" + text.replace("\\", "\\\\").replace("'", "''") + "'"
    result = server.query(f"SELECT {text_sql(literal)} AS v", dialect="standard")
    assert result.rows == [(TEXTS[text],)]


def test_the_rest_of_a_span_is_shown(rows):
    [[text, attributes, numbers]] = rows(
        "SELECT output_text, attrs_string, attrs_number FROM spans WHERE id = 'think'"
    )
    assert text == f"answer 1 at {LINK_REMOVED}"
    assert json.loads(numbers) == {"retry_count": 1, "score": 0.5}
    attributes = json.loads(attributes)
    assert attributes["locale"] == "en" and attributes["cached"] is True
    # Not the server's own copies of a span's columns.
    assert not {"org_id", "project_id", "_version", "input", "attributes_extra"} & set(attributes)


# -- columns that were empty or not what they say ------------------------------------------


def test_the_text_of_a_collected_span(rows):
    assert rows("SELECT input_text FROM spans WHERE id = 'root'") == [["question 0"]]
    assert rows("SELECT count() FROM spans WHERE output_text = ''") == [[0]]
    assert rows("SELECT count() FROM spans WHERE output_text LIKE 'answer%'") == [[5]]


def test_numeric_attributes(rows):
    """12 >= 5 as numbers, and not as text."""
    assert rows("SELECT id FROM spans WHERE attrs_number['retry_count'] >= 5 ORDER BY id") == [["search"], ["written"]]
    assert rows("SELECT sum(attrs_number['retry_count']) AS s, avg(attrs_number['score']) AS a FROM spans") == [[25, 0.5]]
    assert rows("SELECT * FROM (SELECT sum(attrs_number['retry_count']) AS s FROM spans) AS q") == [[25]]
    assert rows("SELECT count() FROM spans WHERE mapContains(attrs_number, 'cached')") == [[0]]


def test_a_filter_on_an_attribute(rows):
    assert rows("SELECT id FROM spans WHERE attrs_string['locale'] = 'fr'") == [["written"]]


@pytest.mark.parametrize(
    "text",
    [
        "WITH q AS (SELECT * FROM spans) SELECT attrs_string['locale'] AS l, attrs_number['retry_count'] AS n FROM q WHERE id = 'written'",
        "WITH a AS (SELECT * FROM spans), b AS (SELECT * FROM a) SELECT b.attrs_string['locale'] AS l, b.attrs_number['retry_count'] AS n FROM b WHERE id = 'written'",
        "SELECT q.attrs_string['locale'] AS l, q.attrs_number['retry_count'] AS n FROM (SELECT s.* FROM spans AS s) AS q WHERE id = 'written'",
        "SELECT max(attrs_string['locale']) AS l, max(attrs_number['retry_count']) AS n FROM spans WHERE id = 'written'",
        "SELECT s.attrs_string['locale'] AS l, s.attrs_number['retry_count'] AS n FROM spans AS s JOIN traces AS t ON s.trace_id = t.id WHERE t.name = 'retry-run'",
    ],
)
def test_an_attribute_is_the_same_by_every_way(rows, text):
    assert rows(text) == [["fr", 5]]


def test_a_star_shows_no_column_of_the_compiler(workbench):  # noqa: F811
    catalog = list(COLUMNS["spans"])
    for text, names in {
        "SELECT * FROM spans WHERE attrs_string['locale'] = 'fr'": catalog,
        "SELECT a.* FROM spans AS a JOIN spans AS b ON a.id = b.id WHERE b.attrs_number['retry_count'] = 5": catalog,
        "SELECT * EXCEPT (id, tags) FROM spans WHERE attrs_string['locale'] = 'fr'": [c for c in catalog if c not in {"id", "tags"}],
        "SELECT attrs_string['locale'], max(attrs_number['retry_count']) FROM spans GROUP BY attrs_string['locale']": ["attrs_string['locale']", "MAX(attrs_number['retry_count'])"],
    }.items():
        payload = workbench.run(text)
        assert payload["rows"] and [c["name"] for c in payload["columns"]] == names, text


def _names_a_mark(payload) -> bool:
    """As a name in a structured answer, or in a map that is given as text."""
    text = json.dumps(payload).lower()
    return any(
        f"{mark}{end}" in text for mark in (ROOT_MARK, TAGS_MARK) for end in ('"', '\\"')
    )


def test_the_marks_of_the_writers_are_in_no_map(server, workbench):  # noqa: F811
    # They are stored, by both writers.
    stored = server.query(
        f"SELECT span_id, attributes['{ROOT_MARK}'], attributes['{TAGS_MARK}'] FROM spans"
    ).rows
    assert len(stored) == 6 and all(root and tags for _, root, tags in stored)
    for text in (
        "SELECT attrs_string AS v FROM spans",
        "SELECT * FROM spans",
        "WITH a AS (SELECT * FROM spans) SELECT toString(attrs_string) AS v FROM a",
        "SELECT mapKeys(attrs_string) AS v FROM spans",
        f"SHOW TREE '{FAILING}'",
        f"SHOW TREE '{RETRY}'",
    ):
        payload = workbench.run(text)
        assert payload["rows"] and not _names_a_mark(payload), text
        assert "locale" in json.dumps(payload), text
    assert _names_a_mark({"rows": server.atql(f"SHOW TREE '{FAILING}'").detail})
    # The map itself is not a column that a query can name.
    for text in ("SELECT attributes FROM spans", f"SELECT attributes['{ROOT_MARK}'] FROM spans"):
        with pytest.raises(UnsafeQuery, match="Unknown column"):
            workbench.run(text)


@pytest.mark.parametrize("key", MARKS)
def test_a_mark_asked_for_by_name_is_not_there(rows, key):
    for text in (
        f"SELECT attrs_string['{key}'] AS v FROM spans GROUP BY v",
        f"SELECT * FROM (SELECT max(attrs_string['{key}']) AS v FROM spans) AS q",
        f"WITH a AS (SELECT * FROM spans) SELECT a.attrs_string['{key}'] AS v FROM a GROUP BY v",
        f"SELECT attrs_number['{key}'] AS v FROM spans GROUP BY v",
    ):
        assert rows(text) == [[None]], text
    assert rows(f"SELECT count() FROM spans WHERE attrs_string['{key}'] != ''") == [[0]]
    assert rows(f"SELECT count() FROM spans WHERE mapContains(attrs_string, '{key}')") == [[0]]
    # A name that only starts like one is the sender's.
    assert rows("SELECT count() FROM spans WHERE attrs_string['fi.tagset'] = 'mine'") == [[5]]
    assert rows("SELECT count() FROM spans WHERE mapContains(attrs_string, 'fi.tagset')") == [[5]]


@pytest.mark.parametrize("key", [*LINKS, "raw_log", "attributes_extra", "metadata", "input"])
def test_a_sensitive_attribute_asked_for_by_name(workbench, key):  # noqa: F811
    for text in (
        f"SELECT attrs_string['{key}'] AS v, count() AS n FROM spans GROUP BY v",
        f"SELECT * FROM (SELECT max(attrs_string['{key}']) AS v FROM spans) AS q",
        f"WITH a AS (SELECT * FROM spans) SELECT a.attrs_string['{key}'] AS v FROM a",
    ):
        assert SECRET_WORD not in json.dumps(workbench.run(text)), text
    assert workbench.run(f"SELECT count() FROM spans WHERE attrs_string['{key}'] LIKE '%zebra%'")["rows"] == [[0]]
    assert workbench.run(f"CLUSTER SPANS K = 2 WHERE attrs_string['{key}'] LIKE '%zebra%'")["rows"] == []


def test_the_fields_of_a_trace(rows):
    assert rows("SELECT name, external_id, metadata FROM traces WHERE name = 'retry-run'") == [
        ["retry-run", "order-5", json.dumps({"tier": "gold", "url": LINK_REMOVED})]
    ]
    # Without a name of its own a trace has that of its root span, never the
    # name of the service.
    assert rows("SELECT name, external_id FROM traces ORDER BY name") == [["calm", None], ["retry-run", "order-5"], ["root", None]]
    assert rows("SELECT count() FROM traces") == [[3]]


def test_a_span_without_a_user_has_none(rows):
    assert rows("SELECT count(DISTINCT user_id) AS u, countIf(user_id IS NOT NULL) AS n, countIf(session_id IS NOT NULL) AS s FROM spans") == [[1, 1, 0]]
    assert rows("SELECT * FROM (SELECT count(user_id) AS n FROM spans) AS q") == [[1]]


def test_the_spans_of_the_demo_project(rows):
    """Those with no organization or another's are the project's own."""
    assert rows("SELECT count() FROM spans") == [[6]]
    assert rows("SELECT sum(span_count) AS n FROM traces") == [[6]]
    assert sum(row[1] for row in rows("CLUSTER SPANS K = 2")) == 6


def test_kinds_are_found_in_any_case(rows):
    assert rows("SELECT id FROM spans WHERE kind = 'tool' AND status = 'error'") == [["search"]]


# -- names, times and predicates -------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["SELECT modle FROM spans", "SELECT count() FROM spans WHERE modle = 'x'", "SELECT sum(total_tokenz) FROM spans"]
)
def test_a_misspelt_column_does_not_succeed(workbench, text):  # noqa: F811
    with pytest.raises(UnsafeQuery, match="Unknown column"):
        workbench.run(text)


HOUR, AT = "2026-12-01T01:00:00Z", "2026-12-01T01:00:01Z"


@pytest.mark.parametrize(
    "expression, value",
    [
        ("start_time", AT),
        ("end_time", "2026-12-01T01:00:01.250Z"),
        ("toStartOfHour(start_time)", HOUR),
        ("toStartOfDay(start_time)", "2026-12-01T00:00:00Z"),
        ("toStartOfInterval(start_time, INTERVAL 5 MINUTE)", HOUR),
        ("toDateTime(start_time)", AT),
        ("toDateTime64(end_time, 3)", "2026-12-01T01:00:01.250Z"),
        ("start_time + INTERVAL 1 DAY", "2026-12-02T01:00:01Z"),
        ("dateAdd(DAY, 1, start_time)", "2026-12-02T01:00:01Z"),
        ("greatest(start_time, end_time)", "2026-12-01T01:00:01.250Z"),
        ("coalesce(end_time, now())", "2026-12-01T01:00:01.250Z"),
        ("min(start_time) OVER ()", AT),
        ("max(end_time) OVER (ORDER BY id)", "2026-12-01T01:00:01.250Z"),
        ("[start_time]", f'["{AT}"]'),
        ("toString(start_time)", "2026-12-01T01:00:01.000000Z"),
        ("toString(end_time)", "2026-12-01T01:00:01.250000Z"),
        ("CAST(end_time AS String)", "2026-12-01T01:00:01.250000Z"),
        ("formatDateTime(start_time, '%Y-%m-%d %H:%i:%s')", "2026-12-01 01:00:01"),
        ("toDate(start_time)", "2026-12-01"),
        ("max(toDate(start_time)) OVER ()", "2026-12-01"),
        ("dateAdd(DAY, 1, toDate(start_time))", "2026-12-02"),
        ("toString(toDate(start_time))", "2026-12-01"),
        # Numbers, which only look like a time.
        ("toInt64(start_time)", str(START_NS + 10**9)),
        ("dateDiff('millisecond', start_time, end_time)", 250),
    ],
)
def test_a_time_is_iso_text(rows, expression, value):
    assert rows(f"SELECT {expression} AS v FROM spans WHERE id = 'think'") == [[value]]
    if "OVER" not in expression:
        nested = f"SELECT * FROM (SELECT {expression} AS v FROM spans WHERE id = 'think') AS q"
        assert rows(nested) == [[value]]


def test_the_times_of_every_dataset(workbench):  # noqa: F811
    for text, first in {
        "SELECT min(created_at) AS v FROM traces": HOUR,
        "SELECT first_seen AS v FROM users": "2026-12-01T01:00:00.250Z",
        "SELECT toStartOfHour(start_time) AS v, count() AS n FROM spans GROUP BY v": HOUR,
        "SELECT * FROM (SELECT max(start_time) AS v FROM spans) AS q": "2026-12-01T01:05:00Z",
    }.items():
        payload = workbench.run(text)
        assert payload["rows"][0][0] == first
        assert payload["columns"][0]["type"].startswith("DateTime64")
    [[now]] = workbench.run("SELECT now() AS v FROM spans LIMIT 1")["rows"]
    assert now.startswith("20") and now.endswith("Z")


def test_a_star_gives_its_times_too(workbench):  # noqa: F811
    payload = workbench.run("SELECT * FROM spans WHERE id = 'think'")
    shown = dict(zip([c["name"] for c in payload["columns"]], payload["rows"][0], strict=True))
    assert (shown["start_time"], shown["end_time"]) == (AT, "2026-12-01T01:00:01.250Z")


@pytest.mark.parametrize(
    "predicate, traces",
    [
        ("TRAJECTORY 'LLM -> TOOL(ERROR)'", ["root"]),
        ("TRAJECTORY 'AGENT -> LLM'", ["calm", "root"]),
        ("NOT (TRAJECTORY 'LLM -> TOOL(ERROR)')", ["calm", "retry-run"]),
        ("MATCHES 'search'", ["root"]),
        ("SEARCH_TEXT('question 5')", ["retry-run"]),
        ("ANY_ATTR_CONTAINS('fr') AND MATCHES 'written'", ["retry-run"]),
        ("SIMILAR_TO 'question 5' TOP 500", ["calm", "retry-run", "root"]),
    ],
)
def test_a_predicate_on_traces_finds_what_it_finds_on_spans(rows, predicate, traces):
    assert rows(f"SELECT name FROM traces WHERE {predicate} ORDER BY name") == [[name] for name in traces]
    assert rows(f"SELECT count() FROM traces AS t WHERE {predicate}") == [[len(traces)]]
    if " AND " not in predicate:
        assert rows(f"SELECT uniqExact(trace_id) FROM spans WHERE {predicate}") == [[len(traces)]]


def test_bm25_score_orders_the_matches(rows):
    found = rows("SELECT id, BM25_SCORE('search') AS s FROM spans WHERE MATCHES 'search' ORDER BY s DESC")
    assert [row[0] for row in found] == ["search"] and found[0][1] > 0


def test_cluster_filters_mean_what_they_mean_in_sql(rows):
    def clustered(condition):
        return sum(row[1] for row in rows(f"CLUSTER SPANS K = 2 WHERE {condition}"))

    for condition in ("latency_ms >= 1000", "attrs_number['retry_count'] >= 5", "kind = 'llm'", "input_text = 'question 0'", "user_id IS NOT NULL"):
        assert clustered(condition) == rows(f"SELECT count() FROM spans WHERE {condition}")[0][0] > 0, condition


# -- limits ---------------------------------------------------------------------------


def test_a_result_over_the_limit_says_so(workbench, monkeypatch):  # noqa: F811
    monkeypatch.setattr(runner_module, "MAX_RESULT_BYTES", 300)
    with pytest.raises(runner_module.QueryUnavailable, match="exceeds 8 MB"):
        workbench.run("SELECT * FROM spans")


def test_a_run_over_its_time_says_so(workbench, monkeypatch):  # noqa: F811
    """The deadline of the client, which has no class, and that of the runner."""
    slow = "SELECT count() FROM spans AS a JOIN spans AS b ON a.project_id = b.project_id"
    monkeypatch.setattr(runner_module, "MAX_SECONDS", 0.000001)
    with pytest.raises(runner_module.QueryTimedOut, match="30-second execution limit"):
        workbench.run(slow)
    from tracer.services.trajectdb import TrajectDbTimeoutError

    class Late:
        def query(self, *args, **kwargs):
            raise TrajectDbTimeoutError("SELECT secret FROM physical")

    monkeypatch.setattr(runner_module, "MAX_SECONDS", 30)
    monkeypatch.setattr(runner_module, "get_trajectdb_client", lambda role: Late())
    with pytest.raises(runner_module.QueryTimedOut):
        workbench.run(slow)


def test_a_refused_statement_says_more_than_that(workbench):  # noqa: F811
    with pytest.raises(runner_module.QueryUnavailable) as refused:
        workbench.runner.run("SELECT nosuchfunction(1) AS v", uuid.uuid4().hex, lambda: False, project_id=MINE)
    assert str(refused.value) == errors.MESSAGES[46]
    with pytest.raises(runner_module.QueryUnavailable) as refused:
        workbench.runner.run("SELECT (1 AS v", uuid.uuid4().hex, lambda: False, project_id=MINE)
    assert str(refused.value) == errors.MESSAGES[62]


# -- derived metrics --------------------------------------------------------------------


def test_only_committed_results_are_shown(server, workbench):  # noqa: F811
    from dataclasses import replace

    from tracer.services.derived_metrics.storage import (
        SNAPSHOT_COMMITS,
        SNAPSHOT_RESULTS,
    )

    for table in (SNAPSHOT_RESULTS, SNAPSHOT_COMMITS):
        for name, kind in table.extensions:
            server.command(f"ALTER TABLE {table.name} ADD COLUMN IF NOT EXISTS {name} {kind}")
    wide = replace(scope(), derived_metrics_enabled=True)
    ids = {"org_id": str(ORG), "workspace_id": str(wide.workspace_id), "project_id": str(MINE), "metric_id": "m"}
    at = "2026-12-01 01:00:00.000000"
    server.insert_rows(
        "derived_metric_results",
        [
            {**ids, "run_id": run, "result_id": result, "window_start": at, "window_end": at, "as_of": at, "status": "ok", "value": value}
            for run, result, value in (("r1", "a", 1.0), ("r1", "b", 2.0), ("r2", "c", 3.0))
        ],
    )
    server.insert_rows("derived_metric_commits", [{**ids, "run_id": "r1", "result_id": "b", "version": 1}])
    compiled = compile_query("SELECT value, window_start FROM derived_metrics", wide)
    payload = workbench.runner.run(compiled, uuid.uuid4().hex, lambda: False, project_id=MINE)
    assert payload["rows"] == [[2.0, HOUR]]
