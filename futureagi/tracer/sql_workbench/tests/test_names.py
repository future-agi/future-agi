"""Names are resolved to columns of the catalog, or refused."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.sql_workbench.atql_compiler import compile_atql, compile_tier2
from tracer.sql_workbench.catalog import COLUMNS, Scope
from tracer.sql_workbench.compiler import UnsafeQuery, compile_query, validate
from tracer.sql_workbench.names import MAX_COLUMNS


@pytest.fixture
def scope():
    end = datetime(2026, 12, 30, tzinfo=UTC)
    return Scope(uuid4(), uuid4(), uuid4(), end - timedelta(days=1), end, (uuid4(),))


@pytest.mark.parametrize(
    "sql, name, hint",
    [
        ("SELECT modle FROM spans", "modle", "model"),
        ("SELECT count() FROM spans WHERE statuss = 'ERROR'", "statuss", "status"),
        ("SELECT sum(total_tokenz) FROM spans", "total_tokenz", "total_tokens"),
        ("SELECT attrs_strin['x'] FROM spans", "attrs_strin", "attrs_string"),
        ("SELECT s.nme FROM spans AS s", "s.nme", "name"),
        ("SELECT name FROM spans ORDER BY nmae", "nmae", "name"),
        ("SELECT count() FROM spans GROUP BY modle", "modle", "model"),
        ("SELECT count() AS n FROM spans HAVING nn > 1", "nn", None),
        ("SELECT * EXCEPT (modle) FROM spans", "modle", "model"),
        ("SELECT row_number() OVER (PARTITION BY modle) FROM spans", "modle", "model"),
        ("SELECT s.id FROM spans AS s JOIN traces AS t ON s.trace_id = t.idd", "t.idd", "id"),
        ("SELECT a.id FROM spans AS a JOIN spans AS b USING (idd)", "idd", "id"),
        # Not of this relation, though of the dataset under it.
        ("SELECT model FROM (SELECT name FROM spans) AS q", "model", None),
        ("WITH a AS (SELECT name FROM spans) SELECT model FROM a", "model", None),
        ("SELECT y FROM (SELECT id, name FROM spans) AS q(x, z)", "y", None),
        # In a query inside another.
        ("SELECT id FROM spans WHERE trace_id IN (SELECT idd FROM traces)", "idd", "id"),
        ("SELECT id FROM spans WHERE cost > (SELECT avg(csot) FROM spans)", "csot", "cost"),
        ("SELECT id FROM spans UNION ALL SELECT idd FROM spans", "idd", "id"),
        ("(SELECT id FROM spans) UNION ALL (SELECT id FROM spans) ORDER BY idd", "idd", "id"),
        ("WITH a AS (SELECT modle FROM spans) SELECT count() FROM spans", "modle", "model"),
    ],
)
def test_a_misspelt_column_is_refused_by_name(scope, sql, name, hint):
    with pytest.raises(UnsafeQuery) as refused:
        compile_query(sql, scope)
    message = str(refused.value)
    assert message.startswith(f"Unknown column: {name}.")
    assert hint is None or f"Did you mean {hint}?" in message


def test_an_unknown_alias_is_refused(scope):
    with pytest.raises(UnsafeQuery, match="Unknown table or alias: z"):
        compile_query("SELECT z.name FROM spans AS s", scope)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT NAME, Name FROM spans",  # TrajectDB reads a name in any case.
        "SELECT cost * 2 AS double FROM spans WHERE double > 1 ORDER BY double",
        "SELECT model AS m, count() AS n FROM spans GROUP BY m HAVING n > 1 ORDER BY n",
        "SELECT x FROM (SELECT id, name FROM spans) AS q(x, y) WHERE y = 'a'",
        "WITH a AS (SELECT * FROM spans), b AS (SELECT a.* FROM a) SELECT model FROM b",
        "SELECT s.id FROM spans AS s WHERE s.cost > (SELECT avg(t.cost_usd) FROM traces AS t WHERE t.id = s.trace_id)",
        "SELECT a.id FROM spans AS a JOIN spans AS b USING (id)",
        "SELECT project_id FROM spans",
        "SELECT count(*) FROM (SELECT name FROM spans UNION ALL SELECT external_id FROM users) AS q WHERE name != ''",
        "WITH spans AS (SELECT * FROM users) SELECT external_id FROM spans",
    ],
)
def test_a_name_that_stands_for_a_column_is_accepted(scope, sql):
    compile_query(sql, scope)


def test_the_names_that_the_editor_inserts_are_accepted(scope):
    """Autocomplete and the catalog put them in backticks."""
    plain = compile_query("SELECT s.model, 'a `b`' AS x FROM spans AS s WHERE s.status = 'OK'", scope)
    quoted = compile_query("SELECT `s`.`model`, 'a `b`' AS x FROM `spans` AS `s` WHERE s.`status` = 'OK'", scope)
    assert quoted == plain and "'a `b`'" in quoted
    for sql in ("SELECT `my name` FROM spans", 'SELECT "model" FROM spans', "SELECT `a``b` FROM spans"):
        with pytest.raises(UnsafeQuery, match="Quoted identifiers|simple SQL identifiers"):
            compile_query(sql, scope)


def test_every_catalog_column_is_accepted(scope):
    from dataclasses import replace

    scope = replace(scope, derived_metrics_enabled=True)
    for dataset, columns in COLUMNS.items():
        compile_query(f"SELECT {', '.join(columns)} FROM {dataset}", scope)


def test_work_does_not_double_with_every_link(scope):
    aliases = ", ".join(f"greatest(a{i}, a{i}) AS a{i + 1}" for i in range(150))
    validate(f"SELECT cost AS a0, {aliases} FROM spans")
    links = ["a0 AS (SELECT * FROM spans)"] + [
        f"a{i} AS (SELECT * FROM a{i - 1} AS x JOIN a{i - 1} AS y ON x.id = y.id)"
        for i in range(1, 30)
    ]
    with pytest.raises(UnsafeQuery, match="too many columns"):
        compile_query(f"WITH {', '.join(links)} SELECT count() FROM a29", scope)
    assert MAX_COLUMNS > sum(map(len, COLUMNS.values()))


def times(sql, scope, kind="DateTime64"):
    outputs = compile_query(sql, scope).outputs
    return {name for name, type_ in outputs if type_ and type_.startswith(kind)}


def test_the_times_of_a_result_are_known(scope):
    """TrajectDB types most of these as Int64 or String."""
    given = {
        "a": "start_time",
        "b": "min(start_time) OVER ()",
        "c": "now()",
        "d": "toDateTime(start_time)",
        "e": "toStartOfInterval(start_time, INTERVAL 5 MINUTE)",
        "f": "start_time + INTERVAL 1 DAY",
        "g": "coalesce(end_time, now())",
        "h": "lag(start_time) OVER (ORDER BY start_time)",
        "i": "greatest(start_time, end_time)",
        "j": "if(cost > 0, start_time, end_time)",
        "k": "CASE WHEN cost > 0 THEN start_time ELSE end_time END",
        "l": "toStartOfHour(start_time)",
        "m": "dateAdd(DAY, 1, start_time)",
    }
    other = {
        "n": "toInt64(start_time)",
        "o": "end_time - start_time",
        "p": "dateDiff('hour', start_time, end_time)",
        "q": "toString(start_time)",
        "r": "toDate(start_time)",
        "s": "latency_ms",
        "t": "toHour(start_time)",
        "u": "start_time > now()",
    }
    listed = ", ".join(f"{text} AS {name}" for name, text in {**given, **other}.items())
    assert times(f"SELECT {listed} FROM spans", scope) == set(given)
    nested = f"WITH x AS (SELECT {listed} FROM spans) SELECT * FROM (SELECT * FROM x) AS y"
    assert times(nested, scope) == set(given)
    grouped = "SELECT max(start_time) AS a, argMax(start_time, cost) AS b, argMax(cost, start_time) AS c, maxIf(end_time, cost > 0) AS d FROM spans"
    assert times(grouped, scope) == {"a", "b", "d"}
    assert times("SELECT (SELECT max(start_time) FROM spans) AS a, id FROM traces", scope) == {"a"}
    days = "SELECT toDate(start_time) AS a, max(toDate(start_time)) AS b, dateAdd(DAY, 1, toDate(start_time)) AS c, dateAdd(HOUR, 1, toDate(start_time)) AS d FROM spans GROUP BY a"
    assert times(days, scope, "Date") == {"a", "b", "c", "d"}
    assert times(days, scope) == {"d"}
    lists = "SELECT [start_time] AS a, groupArray(5)(end_time) AS b, groupArray(5)(name) AS c FROM spans"
    assert times(lists, scope, "Array(DateTime64") == {"a", "b"}
    matching = "SELECT start_time, id FROM spans WHERE MATCHES 'x'"
    assert [name for name, kind in compile_atql(matching, scope).statement.outputs if kind] == ["start_time"]


def test_the_text_of_a_time_is_iso_text(scope):
    compiled = compile_query("SELECT toString(toStartOfDay(start_time)) FROM spans", scope)
    assert "%Y-%m-%dT%H:%M:%S" in compiled
    # That of another value, and of a time that is text already, is left alone.
    for sql in ("SELECT toString(cost) AS a FROM spans", "SELECT toString(first_seen) AS a FROM users"):
        assert "%Y-%m-%dT" not in compile_query(sql, scope)
    with pytest.raises(UnsafeQuery, match="select the time itself"):
        compile_query("SELECT toString((SELECT max(start_time) FROM spans)) FROM traces", scope)


def test_kind_and_status_are_compared_in_upper_case(scope):
    compiled = compile_query(
        "SELECT id FROM spans WHERE kind = 'tool' AND status IN ('error', 'ok') AND 'unset' != status AND name = 'tool'",
        scope,
    )
    for text in ("kind = 'TOOL'", "status IN ('ERROR', 'OK')", "'UNSET' <> status", "name = 'tool'"):
        assert text in compiled


def test_date_formats_that_the_server_prints_as_they_are(scope):
    compiled = compile_query("SELECT formatDateTime(start_time, '%Y-%m-%d %H:%i:%s 100%%') FROM spans", scope)
    assert "'%Y-%m-%d %H:%M:%S 100%%'" in compiled
    with pytest.raises(UnsafeQuery, match="does not support %p"):
        compile_query("SELECT formatDateTime(start_time, '%H %p') FROM spans", scope)


def test_a_source_computes_only_what_the_query_names(scope):
    """TrajectDB computes every column of a source for every span."""
    compiled = compile_query("SELECT model, count() FROM spans GROUP BY model", scope)
    assert "mapFilter" not in compiled and "replaceRegexpAll" not in compiled
    compiled = compile_query("SELECT count() FROM traces", scope)
    assert "curated_traces" not in compiled and "sum(" not in compiled.lower()
    compiled = compile_query("SELECT external_id FROM traces", scope)
    assert "curated_traces" in compiled and "own_metadata" not in compiled
    assert "mapFilter" in compile_query("SELECT * FROM spans", scope)


def test_one_attribute_is_read_as_a_column(scope):
    compiled = compile_query("SELECT attrs_string['a'], attrs_number['b'] AS b, attrs_string['a'] AS c FROM spans", scope)
    assert "mapFilter" not in compiled
    assert set(compiled.labels.values()) == {"attrs_string['a']", "attrs_number['b']"}
    # One that is never shown is not even read.
    for key in ("raw_log", "attributes_extra", "recording_url", "fi.attachment.x", "org_id"):
        compiled = compile_query(f"SELECT attrs_string['{key}'] AS v FROM spans", scope)
        assert f"['{key}']" not in compiled
    # A key is a text of the user's.
    compiled = compile_query("SELECT attrs_string['a'']) FROM x --'] AS v FROM spans", scope)
    assert "attributes['a'']) FROM x --']" in compiled


# -- predicates over whole spans ------------------------------------------------------


@pytest.mark.parametrize(
    "predicate",
    ["TRAJECTORY 'LLM -> TOOL'", "MATCHES 'timeout'", "SIMILAR_TO 'loop' TOP 5", "SEARCH_TEXT('x')", "ANY_ATTR_CONTAINS('x')"],
)
def test_a_predicate_on_traces_asks_about_their_spans(scope, predicate):
    statement = compile_atql(f"SELECT t.id FROM traces AS t WHERE {predicate} AND t.span_count > 1", scope).statement
    assert "t.id IN (SELECT trace_id FROM (SELECT " in statement
    assert "span_id AS id" not in statement
    assert statement.count(f"project_id = '{scope.project_id}'") == 2


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT external_id FROM users WHERE SEARCH_TEXT('x')",
        "SELECT s.id FROM spans AS s JOIN traces AS t ON s.trace_id = t.id WHERE ANY_ATTR_CONTAINS('x')",
        "SELECT id FROM (SELECT * FROM traces) AS q WHERE MATCHES 'x'",
        "WITH spans AS (SELECT * FROM users) SELECT id FROM spans WHERE MATCHES 'x'",
        "SELECT BM25_SCORE('x') FROM traces",
        "SELECT SEARCH_TEXT('x') FROM traces",
    ],
)
def test_a_predicate_where_the_server_finds_nothing_is_refused(scope, sql):
    with pytest.raises(UnsafeQuery):
        compile_atql(sql, scope)


def test_bm25_score_takes_a_text_or_a_column_and_a_text(scope):
    compile_atql("SELECT id FROM spans WHERE MATCHES 'timeout' ORDER BY BM25_SCORE('timeout') DESC", scope)
    compile_atql("SELECT BM25_SCORE(input_text, 'timeout') FROM traces AS t JOIN spans AS s ON t.id = s.trace_id", scope)
    with pytest.raises(UnsafeQuery, match="takes 1-2 argument"):
        compile_atql("SELECT BM25_SCORE(name, 'a', 'b') FROM spans", scope)


@pytest.mark.parametrize(
    "pattern, message",
    [
        ("TOOL(ERROR", "unmatched parenthesis"),
        ("TOOL)", "unmatched parenthesis"),
        ("LLM -> ", "a step on both sides"),
        (">> TOOL", "a step on both sides"),
        ("", "a step on both sides"),
    ],
)
def test_a_broken_pattern_says_what_is_wrong(scope, pattern, message):
    with pytest.raises(UnsafeQuery, match=message):
        compile_atql(f"SELECT id FROM spans WHERE TRAJECTORY '{pattern}'", scope)


def test_a_command_with_its_placeholder_says_so(scope):
    with pytest.raises(UnsafeQuery, match="Replace <trace_id>"):
        compile_tier2("SHOW TREE '<trace_id>'", scope)
    with pytest.raises(UnsafeQuery, match="Replace <trace_a>"):
        compile_tier2("DIFF TRAJECTORIES '<trace_a>' VS '<trace_b>'", scope)


def test_a_cluster_filter_has_the_columns_of_the_catalog_only(scope):
    statement = compile_tier2("CLUSTER SPANS K = 2 WHERE latency_ms > 5 AND kind = 'tool'", scope).statement
    assert statement.endswith("AND (duration_ms > 5 AND kind = 'TOOL')")
    assert "org_id" not in statement
    for condition, made in {
        "attrs_string['locale'] = 'en'": "attributes['locale']",
        "toString(attrs_string) != ''": "mapFilter(",
    }.items():
        statement = compile_tier2(f"CLUSTER SPANS K = 2 WHERE {condition}", scope).statement
        assert made in statement and "\\" not in statement
    for name in ("attributes['attributes_extra']", "attributes_extra", "input", "org_id", "nosuch"):
        with pytest.raises(UnsafeQuery, match="Unknown column"):
            compile_tier2(f"CLUSTER SPANS K = 2 WHERE {name} LIKE '%x%'", scope)


def test_a_refused_function_has_the_name_that_was_typed(scope):
    with pytest.raises(UnsafeQuery, match="Function arrayJoin is not"):
        compile_query("SELECT arrayJoin(tags) FROM spans", scope)
