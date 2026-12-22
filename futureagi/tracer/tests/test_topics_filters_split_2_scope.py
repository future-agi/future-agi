"""The hub filters on Topics (tracer.services.topics.scope).

matching_unit_ids reads the units Observe filters keep through the Observe
list builders, inside the Topics window rounded to whole minutes, and keeps
small answers for a few minutes. describe_filters and pinned_values give the
words and the pinned values the Topics cards quote. org_filter_fields gives
the System fields an organization's projects share.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest
from django.core.cache import cache

from tfc.utils.general_methods import GeneralMethods
from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import scope

START = datetime(2026, 12, 1, 9, 30, 15, tzinfo=UTC)
END = datetime(2026, 12, 8, 9, 30, 45, tzinfo=UTC)
WINDOW = (START, END)
# The hours the window's spans started in.
HOURS = [datetime(2026, 12, 1, 9, tzinfo=UTC) + timedelta(hours=i) for i in range(169)]

MODEL = {
    "column_id": "model",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["gpt-5.1-mini"],
    },
}
PLAN = {
    "column_id": "metadata.plan_tier",
    "filter_config": {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "business",
    },
}
DATES = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z"],
    },
}


def item(column_id, op, value, **extra):
    return {
        "column_id": column_id,
        "filter_config": {
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
        **extra,
    }


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def reads(monkeypatch):
    """The Observe builders, faked: what was asked, and the ids to answer."""
    state = {"frozen": [], "picks": [], "ids": ["row-1"]}

    def frozen(filters, row_type):
        state["frozen"].append((filters, row_type))
        return [*filters, {"pinned": True}], START, END

    def pick(project_id, unit, filters, *, n, after, **kwargs):
        state["picks"].append(
            {
                "project_id": project_id,
                "unit": unit,
                "filters": filters,
                "n": n,
                "after": after,
            }
        )
        return [(row_id, index) for index, row_id in enumerate(state["ids"])]

    class TotalsBuilder:
        """A Sessions grid builder whose filters need the sessions' totals,
        so every match is read through pick_rows."""

        def has_having_filters(self):
            return True

    monkeypatch.setattr(rows_service, "_frozen_filters", frozen)
    monkeypatch.setattr(rows_service, "pick_rows", pick)
    monkeypatch.setattr(
        rows_service, "_builder", lambda *args, **kwargs: (TotalsBuilder(), "id")
    )
    return state


# ─── matching_unit_ids ──────────────────────────────────────────────────────
def test_no_filters_narrow_nothing(reads):
    assert scope.matching_unit_ids("p1", "sessions", [], WINDOW) is None
    assert scope.matching_unit_ids("p1", "sessions", [DATES], WINDOW) is None
    assert reads["picks"] == []


def test_reads_the_filters_in_the_window_rounded_to_minutes(reads):
    reads["ids"] = ["t-1", "t-2"]
    found = scope.matching_unit_ids("p1", "traces", [MODEL, DATES], WINDOW, limit=7)

    assert found == {"t-1", "t-2"}
    [(filters, row_type)] = reads["frozen"]
    assert row_type == "traces"
    assert filters == [
        MODEL,
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [
                    "2026-12-01T09:30:00+00:00",
                    "2026-12-08T09:31:00+00:00",
                ],
            },
        },
    ]
    [pick] = reads["picks"]
    assert pick == {
        "project_id": "p1",
        "unit": "traces",
        "filters": [*filters, {"pinned": True}],
        "n": 7,
        "after": None,
    }


def test_session_ids_are_canonical(reads):
    reads["ids"] = [
        "8F14E45F CEEA 467A 9575 1C0E9A0B2B3C".replace(" ", ""),
        "not-a-uuid",
    ]
    found = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert found == {"8f14e45f-ceea-467a-9575-1c0e9a0b2b3c", "not-a-uuid"}


def test_trace_ids_are_kept_as_they_are(reads):
    reads["ids"] = ["ABC123"]
    assert scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW) == {"ABC123"}


def test_a_second_identical_read_is_served_from_the_cache(reads):
    first = scope.matching_unit_ids("p1", "sessions", [MODEL, PLAN], WINDOW)
    # Seconds inside the same minutes, filters in another order: one read.
    again = scope.matching_unit_ids(
        "p1",
        "sessions",
        [PLAN, MODEL],
        (START.replace(second=40), END.replace(second=50)),
    )
    assert first == again == {"row-1"}
    assert len(reads["picks"]) == 1


# Answers over CACHE_MAX_IDS were read again on every request (a filter
# keeping 68,000 sessions took 12 s on each warm read); now they are kept
# compressed.
def test_a_large_answer_is_kept_compressed(reads):
    reads["ids"] = [f"t-{i}" for i in range(scope.CACHE_MAX_IDS + 1)]
    first = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    again = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert first == again == set(reads["ids"])
    assert len(reads["picks"]) == 1


def test_an_answer_too_big_to_keep_is_read_again(reads, monkeypatch):
    monkeypatch.setattr(scope, "CACHE_MAX_BYTES", 16)
    reads["ids"] = [f"t-{i}" for i in range(scope.CACHE_MAX_IDS + 1)]
    scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert len(reads["picks"]) == 2


# The filtered population was a fixed sample of 50,000 ids, so a filter
# keeping 68,000 sessions counted 49,994.
def test_every_matching_unit_is_read(reads):
    reads["ids"] = [f"t-{i}" for i in range(60000)]
    found = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert len(found) == 60000
    [pick] = reads["picks"]
    assert pick["n"] == scope.MAX_MATCHED + 1


def test_more_matches_than_a_read_keeps_are_refused_not_sampled(reads, monkeypatch):
    monkeypatch.setattr(scope, "MAX_MATCHED", 3)
    reads["ids"] = ["t-1", "t-2", "t-3", "t-4"]
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert str(raised.value) == scope.TOO_MANY
    # Refused again from the copy kept, without reading.
    with pytest.raises(scope.ScopeUnavailable):
        scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert len(reads["picks"]) == 1


class CountBuilder:
    """A Sessions grid builder with the grid's count statement."""

    def __init__(self, sql, having=False):
        self.sql, self.having, self.built = sql, having, False

    def has_having_filters(self):
        return self.having

    def build(self):
        self.built = True

    def build_count_query(self):
        assert self.built, "the page binds the window the count reads"
        return self.sql, {"project_id": "p1"}


COUNT_SQL = (
    "\n  SELECT count(DISTINCT trace_session_id) AS total\n"
    "  FROM roots WHERE x = 1\n  SETTINGS max_threads = 4"
)


def test_session_ids_are_read_with_the_grids_count_statement():
    sql, params = scope._session_ids_sql(CountBuilder(COUNT_SQL))
    assert sql == (
        "SELECT DISTINCT toString(trace_session_id) AS rid\n"
        "  FROM roots WHERE x = 1\n  SETTINGS max_threads = 4"
    )
    assert params == {"project_id": "p1"}
    # Filters on the sessions' totals, or a count of another shape: the
    # list's own id statement is read instead.
    assert scope._session_ids_sql(CountBuilder(COUNT_SQL, having=True)) is None
    assert scope._session_ids_sql(CountBuilder("SELECT count() AS n FROM x")) is None


def bounded(ids, matched=None):
    """The bounded ids statement's one row (``scope._bounded_ids_sql``)."""
    return [
        {"scope_matched": len(ids) if matched is None else matched, "scope_ids": ids}
    ]


def test_sessions_are_read_lean_and_every_one_kept(reads, monkeypatch):
    asked = []

    def ch(sql, params):
        asked.append((sql, params))
        if sql.startswith("SELECT count() AS n"):
            return [{"n": 5}]
        return bounded([f"r-{i}" for i in range(3)])

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    found = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert found == {"r-0", "r-1", "r-2"}
    assert not isinstance(found, scope.AllUnits)
    [(sql, params)] = asked
    # The grid's count statement as the ids, read to one past the most kept,
    # inside one statement that counts them.
    lean, _ = scope._session_ids_sql(CountBuilder(COUNT_SQL))
    assert f"SELECT rid FROM ({lean}) LIMIT %(scope_cap)s" in sql
    assert sql.startswith("SELECT length(scope_all) AS scope_matched")
    assert params["scope_cap"] == scope.MAX_MATCHED + 1
    assert params["scope_max"] == scope.MAX_MATCHED
    assert reads["picks"] == []


# A filter keeping more than MAX_MATCHED sessions was refused only after its
# million ids were received and read (4.5 s), and the refusal was kept 30 s,
# so each page asking again read it all again.
def test_too_many_sessions_are_refused_from_the_count_and_kept(reads, monkeypatch):
    asked = []

    def ch(sql, params):
        asked.append(sql)
        return bounded([], matched=scope.MAX_MATCHED + 1)

    kept = []
    real = scope._cache_call

    def cache_call(method, *args):
        if method == "set" and str(args[0]).endswith(":refused"):
            kept.append(args[1:])
        return real(method, *args)

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    monkeypatch.setattr(scope, "_cache_call", cache_call)
    for _ in range(3):
        with pytest.raises(scope.ScopeUnavailable) as raised:
            scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
        assert str(raised.value) == scope.TOO_MANY
    # One read; the refusal is kept as long as an answer is.
    assert len(asked) == 1
    assert kept == [(scope.TOO_MANY, scope.CACHE_SECONDS)]
    assert reads["picks"] == []


def test_a_refusal_for_time_is_kept_only_briefly(reads, monkeypatch):
    calls = []

    def ch(sql, params):
        calls.append(sql)
        raise TimeoutError("statement cap")

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    for _ in range(2):
        with pytest.raises(scope.ScopeUnavailable) as raised:
            scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
        assert str(raised.value) == scope.TOO_SLOW
    # Read again: a slow read may be quicker the next time.
    assert len(calls) == 2


def test_a_read_refused_for_memory_is_read_again_on_fewer_threads(reads, monkeypatch):
    from clickhouse_driver.errors import ErrorCodes, ServerException

    from tracer.services.clickhouse.v2 import query_service

    def ch(sql, params):
        raise ServerException(
            "Memory limit (total) exceeded", code=ErrorCodes.MEMORY_LIMIT_EXCEEDED
        )

    again = []

    class Result:
        data = bounded(["r-1", "r-2"])

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            again.append((sql, kwargs))
            return Result()

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    found = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert found == {"r-1", "r-2"}
    [(sql, kwargs)] = again
    assert sql.startswith("SELECT length(scope_all) AS scope_matched")
    assert kwargs["settings"] == {"max_threads": scope.LEAN_RETRY_THREADS}
    assert reads["picks"] == []


# The list's id statement, which reads what the count statement can't, sorts
# every match: never read after a refusal for memory, whatever ended the
# second try.
@pytest.mark.parametrize("again", ["memory", "connection"])
def test_a_read_refused_for_memory_twice_is_not_sorted_instead(
    reads, monkeypatch, again
):
    from clickhouse_driver.errors import ErrorCodes, ServerException

    from tracer.services.clickhouse.v2 import query_service

    refused = ServerException(
        "Memory limit (total) exceeded", code=ErrorCodes.MEMORY_LIMIT_EXCEEDED
    )
    gone = EOFError("the server closed the connection")

    def ch(sql, params):
        raise refused

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            raise refused if again == "memory" else gone

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert str(raised.value) == scope.TOO_SLOW
    assert reads["picks"] == []


# A Prompt version filter names a column the count statement's roots don't
# carry; ClickHouse refused it and the whole read failed.
def test_a_filter_the_count_statement_cannot_read_is_read_through_the_list(
    reads, monkeypatch
):
    def ch(sql, params):
        raise RuntimeError("Unknown expression identifier `prompt_version`")

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    reads["ids"] = ["row-1", "row-2"]
    found = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert found == {"row-1", "row-2"}
    [pick] = reads["picks"]
    assert pick["n"] == scope.MAX_MATCHED + 1


def test_a_lean_read_out_of_time_is_too_slow(reads, monkeypatch):
    def ch(sql, params):
        raise TimeoutError("statement cap")

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert str(raised.value) == scope.TOO_SLOW
    assert reads["picks"] == []


def test_filters_keeping_every_session_are_marked_as_all(reads, monkeypatch):
    monkeypatch.setattr(scope, "CACHE_MAX_IDS", 2)
    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )

    def ch(sql, params):
        if sql.startswith("SELECT count() AS n"):
            return [{"n": 3}]
        return bounded([f"r-{i}" for i in range(3)])

    monkeypatch.setattr(rows_service, "_ch", ch)
    found = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert isinstance(found, scope.AllUnits)
    assert found == {"r-0", "r-1", "r-2"}
    start, end = found.window
    assert start <= WINDOW[0] and WINDOW[1] <= end
    # Kept as it was read.
    again = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert isinstance(again, scope.AllUnits) and again.window == found.window


def test_filters_the_server_cannot_read_are_unavailable(monkeypatch):
    def refuse(filters, row_type):
        raise rows_service.PopulationUnavailable(
            "The Sessions view can't filter users that way."
        )

    monkeypatch.setattr(rows_service, "_frozen_filters", refuse)
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert str(raised.value) == "The Sessions view can't filter users that way."


def test_a_read_that_runs_out_of_time_is_unavailable(reads, monkeypatch):
    def slow(*args, **kwargs):
        raise TimeoutError("statement cap")

    monkeypatch.setattr(rows_service, "pick_rows", slow)
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert str(raised.value) == scope.TOO_SLOW


def test_only_sessions_and_traces_are_read(reads):
    with pytest.raises(scope.ScopeUnavailable):
        scope.matching_unit_ids("p1", "spans", [MODEL], WINDOW)
    assert reads["picks"] == []


# ─── describe_filters ───────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "filters, words",
    [
        ([MODEL], "Model is gpt-5.1-mini"),
        ([item("model", "in", ["a", "b"])], "Model is one of a, b"),
        ([item("status", "not_in", ["ERROR"])], "Status is not ERROR"),
        ([item("status", "not_equals", ["A", "B"])], "Status is not one of A, B"),
        # Latency is kept in milliseconds and read in time.
        ([item("latency", "greater_than", 1200)], "Latency over 1.2 s"),
        ([item("latency", "greater_than", 2000)], "Latency over 2 s"),
        ([item("cost", "greater_than_or_equal", 2)], "Cost at least 2"),
        ([item("tokens", "less_than", 50)], "Tokens under 50"),
        ([item("tokens", "less_than_or_equal", 50)], "Tokens at most 50"),
        (
            [item("latency", "between", [100, 900])],
            "Latency between 100 ms and 900 ms",
        ),
        (
            [item("latency", "not_between", [100, 1500])],
            "Latency not between 100 ms and 1.5 s",
        ),
        ([item("prompt_label", "is_null", None)], "Prompt label is not set"),
        ([item("prompt_label", "is_not_null", None)], "Prompt label is set"),
        ([item("model", "in", ["x"], display_name="LLM")], "LLM is x"),
        ([PLAN], "metadata.plan_tier is business"),
        ([item("name", "contains", "refund")], "Trace name contains refund"),
        (
            [MODEL, DATES, PLAN],
            "Model is gpt-5.1-mini · metadata.plan_tier is business",
        ),
        ([DATES], ""),
    ],
)
def test_describe_filters(filters, words):
    assert scope.describe_filters(filters) == words


def test_pinned_values():
    assert scope.pinned_values(
        [
            item("prompt_version", "in", ["v2.4"]),
            item("service_version", "equals", "2.4.0"),
            item("model", "not_in", ["gpt-4o"]),
            item("latency", "greater_than", 200),
            item("tokens", "equals", 12),
            DATES,
        ]
    ) == {"prompt_version": ["v2.4"], "service_version": ["2.4.0"]}


def test_unavailable_response_is_a_400_with_its_reason():
    response = scope.unavailable_response(
        GeneralMethods(),
        scope.ScopeUnavailable("These filters can't be read on the server."),
    )
    assert response.status_code == 400
    assert response.data["code"] == "filters_unreadable"
    assert "These filters can't be read on the server." in str(response.data)


# ─── org_filter_fields ──────────────────────────────────────────────────────
def value_row(project_id, field, v, n):
    return {"project_id": project_id, "field": field, "v": v, "n": n}


@pytest.fixture
def org_rows(monkeypatch):
    state = {"rows": [], "asked": []}

    def read(project_ids, window):
        state["asked"].append((project_ids, window))
        return state["rows"]

    monkeypatch.setattr(scope, "_read_org_system_values", read)
    return state


def by_column(fields):
    return {field["column_id"]: field for field in fields}


def test_a_field_two_projects_send_is_kept_and_its_values_merged(org_rows):
    org_rows["rows"] = [
        value_row("a", "model", "gpt-5.1-mini", 30),
        value_row("b", "model", "gpt-5.1-mini", 12),
        value_row("b", "model", "claude", 50),
        value_row("c", "status", "OK", 9),
        value_row("a", "provider", "openai", 3),
        value_row("b", "provider", "openai", 4),
    ]
    fields = by_column(scope.org_filter_fields(["a", "b", "c"], WINDOW))

    assert fields["model"] == {
        "column_id": "model",
        "label": "Model",
        "type": "string",
        "projects": 2,
        "values": [{"v": "claude", "count": 50}, {"v": "gpt-5.1-mini", "count": 42}],
    }
    # One project of three sends Status: not offered.
    assert "status" not in fields
    # Number fields and unlisted fields count every project that sent anything.
    assert fields["latency"] == {
        "column_id": "latency",
        "label": "Latency",
        "type": "number",
        "projects": 3,
        "values": [],
    }
    assert fields["tag"]["values"] == []
    # Panel order.
    order = [f["column_id"] for f in scope.org_filter_fields(["a", "b", "c"], WINDOW)]
    assert order.index("model") < order.index("provider") < order.index("latency")
    assert org_rows["asked"][0] == (["a", "b", "c"], WINDOW)


def test_one_active_project_keeps_its_fields(org_rows):
    org_rows["rows"] = [value_row("a", "status", "OK", 9)]
    fields = by_column(scope.org_filter_fields(["a", "b"], WINDOW))
    assert fields["status"]["projects"] == 1
    assert "model" not in fields


def test_values_are_capped_and_ties_sorted_by_value(org_rows):
    org_rows["rows"] = [
        value_row(project, "model", f"m-{i:03d}", 1)
        for project in ("a", "b")
        for i in range(scope.ORG_VALUES_PER_FIELD + 20)
    ]
    values = by_column(scope.org_filter_fields(["a", "b"], WINDOW))["model"]["values"]
    assert len(values) == scope.ORG_VALUES_PER_FIELD
    assert values[0] == {"v": "m-000", "count": 2}
    assert values[1]["v"] == "m-001"


def test_no_rows_or_no_projects_give_no_fields(org_rows):
    assert scope.org_filter_fields(["a"], WINDOW) == []
    assert scope.org_filter_fields([], WINDOW) == []
    # No projects: nothing is read.
    assert len(org_rows["asked"]) == 1


# Folding every span of every project to its latest version first took ~8 s
# on 180,000 sessions a week, past the cap, so the panel listed no fields
# (503 every time). The statement now counts traces over the rows as stored.
@pytest.fixture
def org_ch(monkeypatch):
    """ClickHouse for E22, faked: each project's span rows in the window
    (``rows``, all in its first hour, or by hour), and the value rows each
    statement answers (``values``, by project). With a ``clock``, each
    statement moves it by ``takes`` seconds."""
    from tracer.services.clickhouse.v2 import query_service

    state = {"rows": {}, "values": {}, "asked": [], "clock": None, "takes": 0.0}

    class Result:
        def __init__(self, data):
            self.data = data

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            state["asked"].append((sql, params, kwargs))
            if state["clock"]:
                state["clock"]["now"] += state["takes"]
            if sql == scope._ORG_ROWS_SQL:
                first = params["first_hour"]
                return Result(
                    [
                        {"project_id": pid, "hour": hour, "n": n}
                        for pid, held in state["rows"].items()
                        if pid in params["project_ids"]
                        for hour, n in (
                            held if isinstance(held, dict) else {first: held}
                        ).items()
                    ]
                )
            return Result(
                [
                    row
                    for pid in params["project_ids"]
                    for row in state["values"].get(pid, [])
                ]
            )

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    return state


def test_the_org_values_read_is_one_capped_statement_without_a_fold(org_ch):
    org_ch["rows"] = {"a": 1_200_000, "b": 600_000}
    org_ch["values"] = {"a": [value_row("a", "model", "m", 2)]}
    rows = scope._read_org_system_values(["a", "b"], WINDOW)
    assert rows == [value_row("a", "model", "m", 2)]
    [(probe, _, _), (sql, params, _)] = org_ch["asked"]
    assert probe == scope._ORG_ROWS_SQL
    # Under ORG_EXACT_ROWS: every span is read, in one statement.
    assert sql == scope._ORG_VALUES_SQL
    assert "argMax" not in sql and "GROUP BY project_id, trace_id" not in sql
    # The counts are a guide: uniq, a quarter of uniqExact's memory.
    assert "uniq(trace_id)" in sql and "uniqExact" not in sql
    assert "LIMIT 50 BY project_id, field" in sql
    # The spans are read in a subquery, where ``project_id`` is the column
    # the primary key narrows on, not the outer toString(project_id) alias
    # (through it, every project's spans in the window were read).
    for statement in (sql, probe):
        outer, _, inner = statement.partition("FROM (")
        assert "toString(project_id) AS project_id" in outer
        assert "FROM spans" not in outer
        assert "WHERE project_id IN %(project_ids)s" in inner
        assert "AS project_id" not in inner
    # The count is what the hourly projection keeps: any other state or a
    # bound on the bare start_time reads every span of the window instead.
    assert "countState() AS n" in probe and "countMerge(n)" in probe
    assert probe.count("toStartOfHour(start_time)") == probe.count("start_time") == 4
    assert params == {
        "project_ids": ("a", "b"),
        "window_start": START,
        "window_end": END,
        "nil": scope.NIL_UUID,
    }
    for _, _, each in org_ch["asked"]:
        assert 0 < each["server_execution_cap_ms"] <= scope.ORG_READ_CAP_MS


# Each of the read's three statements had the whole cap to itself, so a slow
# server held one read up to 24 s, twice as long as the callers waiting on it
# waited before each read the same beside it.
def test_the_statements_of_one_read_share_its_time(org_ch, monkeypatch):
    from tracer.services.clickhouse import read_budget

    clock = {"now": 100.0}
    monkeypatch.setattr(read_budget.time, "monotonic", lambda: clock["now"])
    org_ch["rows"] = {"big": 19_000_000, "b": 600_000, "c": 500_000}
    org_ch["takes"] = 3.0
    org_ch["clock"] = clock
    scope._read_org_system_values(["big", "b", "c"], WINDOW)
    caps = [kwargs["server_execution_cap_ms"] for _, _, kwargs in org_ch["asked"]]
    assert caps == [8000, 5000, 2000]
    # Out of time after the second: the third is not sent.
    org_ch["asked"].clear()
    org_ch["takes"] = 4.0
    with pytest.raises(scope.ScopeUnavailable):
        scope._read_org_system_values(["big", "b", "c"], WINDOW)
    assert len(org_ch["asked"]) == 2
    # A caller waits longer than one read may take.
    assert scope.ORG_FIELDS_WAIT_S * 1000 > scope.ORG_READ_CAP_MS
    assert scope.ORG_FIELDS_LOCK_S > scope.ORG_FIELDS_WAIT_S


# Ten times the demo week (19-38M span rows) ran past the 8 s cap on every
# call: the All projects Filter panel answered 503. The largest projects are
# now read over a sample of their traces, their counts scaled up.
def test_large_projects_are_read_over_a_sample_of_their_traces(org_ch):
    org_ch["rows"] = {"big": 19_000_000, "b": 600_000, "c": 500_000}
    org_ch["values"] = {
        "big": [value_row("big", "model", "gpt-5.1-mini", 1000)],
        "b": [value_row("b", "model", "gpt-5.1-mini", 7)],
        "c": [value_row("c", "status", "OK", 3)],
    }
    rows = scope._read_org_system_values(["big", "b", "c"], WINDOW)
    probe, whole, sampled = org_ch["asked"]
    assert whole[0] == scope._ORG_VALUES_SQL
    assert whole[1]["project_ids"] == ("b", "c")
    assert sampled[0] == scope._ORG_SAMPLED_VALUES_SQL
    # The read statement with one more condition: each trace in or out by a
    # hash of its id, over the whole window.
    condition = "      AND modulo(cityHash64(trace_id), %(one_in)s) = 0\n"
    assert sampled[0].replace(condition, "", 1) == scope._ORG_VALUES_SQL
    assert sampled[0] != scope._ORG_VALUES_SQL
    assert {**sampled[1], "project_ids": (), "one_in": 0} == {
        **whole[1],
        "project_ids": (),
        "one_in": 0,
    }
    assert sampled[1]["project_ids"] == ("big",)
    # 19M rows over a budget half of 2M: one trace in ten.
    assert sampled[1]["one_in"] == 10
    assert rows == [
        value_row("b", "model", "gpt-5.1-mini", 7),
        value_row("c", "status", "OK", 3),
        {**value_row("big", "model", "gpt-5.1-mini", 10_000), "about": True},
    ]


# Every row of the window was read whatever the project's size, so past about
# three times the bench's no read ever fit its time, and the panel answered
# 503 for good.
def test_a_larger_project_is_read_over_some_of_the_hours(org_ch):
    # The weekend is quiet: the counts are scaled by rows, not by hours.
    big = {hour: 100_000 if hour.weekday() >= 5 else 600_000 for hour in HOURS}
    org_ch["rows"] = {"big": big, "b": 600_000}
    org_ch["values"] = {
        "big": [value_row("big", "model", "gpt-5.1-mini", 1000)],
        "b": [value_row("b", "model", "gpt-5.1-mini", 7)],
    }
    rows = scope._read_org_system_values(["big", "b"], WINDOW)
    _, whole, sampled = org_ch["asked"]
    assert whole[1]["project_ids"] == ("b",)
    sql, params, _ = sampled
    assert sql == scope._ORG_HOURS_VALUES_SQL
    condition = "      AND toStartOfHour(start_time) IN %(hours)s\n"
    assert sql.replace(condition, "", 1) == scope._ORG_SAMPLED_VALUES_SQL
    assert sql != scope._ORG_SAMPLED_VALUES_SQL
    read = sum(big[hour] for hour in params["hours"])
    # Within the rows one read takes, and close to them.
    assert 0.9 * scope.ORG_SCAN_ROWS < read <= scope.ORG_SCAN_ROWS
    assert params["one_in"] == math.ceil(read / (scope.ORG_EXACT_ROWS / 2))
    total = sum(big.values())
    [about] = [row for row in rows if row.get("about")]
    assert about["n"] == round(1000 * params["one_in"] * total / read)
    assert rows[0] == value_row("b", "model", "gpt-5.1-mini", 7)


def test_the_hours_a_larger_project_is_read_over(monkeypatch):
    even = dict.fromkeys(HOURS, 100_000)
    # Under the budget: every hour, and no condition on them.
    assert scope._org_hours({"a": even}) is None
    # Two projects count together.
    assert scope._org_hours({"a": even, "b": even}) is not None
    for budget in (8_000_000, 4_000_000, 1_700_000, 800_000):
        monkeypatch.setattr(scope, "ORG_SCAN_ROWS", budget)
        picked = scope._org_hours({"a": even})
        assert picked == sorted(picked) and set(picked) <= set(HOURS)
        assert len(picked) == budget // 100_000
        # Spread over the window: no gap past three times the mean one.
        edges = [HOURS[0], *picked, HOURS[-1]]
        gaps = [(b - a).total_seconds() / 3600 for a, b in pairwise(edges)]
        assert max(gaps) <= 3 * len(HOURS) / len(picked)
        # And over the day: about as many in each six hours of it.
        by_quarter = Counter(hour.hour // 6 for hour in picked)
        assert max(by_quarter.values()) - min(by_quarter.values()) <= 3
        assert len(by_quarter) == 4
        # An hour later, the hours both windows hold are nearly all kept.
        later = dict.fromkeys([*HOURS[1:], HOURS[-1] + timedelta(hours=1)], 100_000)
        assert len(set(picked) - set(scope._org_hours({"a": later}))) <= 2


def test_one_hour_fuller_than_the_budget_is_still_read(monkeypatch):
    monkeypatch.setattr(scope, "ORG_SCAN_ROWS", 1_000_000)
    assert len(scope._org_hours({"a": dict.fromkeys(HOURS, 5_000_000)})) == 1
    # Projects that sent in an hour or two each: every one is read in one of
    # its own, though the first hour taken fills the budget.
    held = {
        "a": {HOURS[0]: 990_000},
        "b": {HOURS[2]: 900_000, HOURS[3]: 950_000},
        "c": {HOURS[9]: 980_000},
    }
    picked = scope._org_hours(held)
    assert HOURS[0] in picked and HOURS[9] in picked
    assert {HOURS[2], HOURS[3]} & set(picked)


def test_values_counted_in_a_sample_say_their_counts_are_about(org_rows):
    org_rows["rows"] = [
        {**value_row("a", "model", "gpt-5.1-mini", 152_345), "about": True},
        value_row("b", "model", "gpt-5.1-mini", 12),
        value_row("b", "model", "claude", 5_432),
        value_row("a", "status", "OK", 9),
        value_row("b", "status", "OK", 4),
    ]
    fields = by_column(scope.org_filter_fields(["a", "b"], WINDOW))
    # Merged, then rounded to two figures. A value only projects read whole
    # sent keeps its count as read, whatever else the field lists.
    assert fields["model"]["values"] == [
        {"v": "gpt-5.1-mini", "count": 150_000, "approximate": True},
        {"v": "claude", "count": 5_432},
    ]
    assert fields["status"]["values"] == [{"v": "OK", "count": 13}]


def test_the_sample_plan():
    # Under the budget: everything whole, as before.
    assert scope._org_sample_plan({"a": 3_000_000, "b": 900_000}) == (
        ["a", "b"],
        [],
        1,
    )
    whole, sampled, one_in = scope._org_sample_plan(
        {"a": 30_000_000, "b": 3_000_000, "c": 400_000}
    )
    # The largest until those left hold at most half the budget.
    assert sampled == ["a", "b"] and whole == ["c"]
    # 33M over the other half (2M): 16.5, up to one trace in 17.
    assert one_in == 17
    # Nothing left to read whole: the budget's half is still the sample's.
    assert scope._org_sample_plan({"a": 900_000_000}) == ([], ["a"], 450)


@pytest.mark.parametrize(
    "n, about",
    [(0, 1), (7, 7), (99, 99), (152, 150), (1_234, 1_200), (987_654, 990_000)],
)
def test_about(n, about):
    assert scope._about(n) == about


def test_an_org_values_read_out_of_time_is_unavailable(monkeypatch):
    from tracer.services.clickhouse.v2 import query_service

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            raise TimeoutError("statement cap")

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    with pytest.raises(scope.ScopeUnavailable):
        scope._read_org_system_values(["a"], WINDOW)


# ─── org_filter_fields_read ─────────────────────────────────────────────────
FIELD = {
    "column_id": "model",
    "label": "Model",
    "type": "string",
    "projects": 2,
    "values": [{"v": "gpt-5.1-mini", "count": 42}],
}


@pytest.fixture
def org_reads(monkeypatch):
    state = {"calls": [], "fail": False}

    def fields(project_ids, window):
        state["calls"].append(window)
        if state["fail"]:
            raise scope.ScopeUnavailable(scope.ORG_TOO_SLOW)
        return [FIELD]

    monkeypatch.setattr(scope, "org_filter_fields", fields)
    return state


def test_org_fields_are_read_once_and_kept(org_reads):
    current = {"fields": [FIELD]}
    assert scope.org_filter_fields_read("org", ["a", "b"], WINDOW) == current
    assert scope.org_filter_fields_read("org", ["b", "a"], WINDOW) == current
    assert org_reads["calls"] == [WINDOW]
    key = scope.org_filter_fields_key("org", ["a", "b"], *WINDOW)
    assert cache.get(key) == [FIELD]
    assert cache.get(f"{key}:running") is None


# 76 of 76 callers at once each ran the same read of every span.
def test_a_caller_waits_for_the_read_already_running(org_reads, monkeypatch):
    import time

    key = scope.org_filter_fields_key("org", ["a"], *WINDOW)
    cache.set(f"{key}:running", 1, 60)

    def sleep(seconds):
        # The other read keeps its answer while this one waits.
        cache.set(key, [FIELD], 60)
        cache.delete(f"{key}:running")

    monkeypatch.setattr(time, "sleep", sleep)
    answer = scope.org_filter_fields_read("org", ["a"], WINDOW)
    assert answer == {"fields": [FIELD]}
    assert org_reads["calls"] == []
    # The mark it took to look again is lifted.
    assert cache.get(f"{key}:running") is None


# A caller that had waited its time out read the fields itself, beside the
# read still under way: a slow server got the same read once more a caller.
def test_a_caller_out_of_patience_never_reads_beside_the_read(org_reads, monkeypatch):
    import time

    key = scope.org_filter_fields_key("org", ["a"], *WINDOW)
    cache.set(f"{key}:running", 1, 60)
    clock = {"now": 100.0}

    def sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(scope.ScopeUnavailable):
        scope.org_filter_fields_read("org", ["a"], WINDOW)
    assert clock["now"] - 100 == pytest.approx(scope.ORG_FIELDS_WAIT_S, abs=0.5)
    assert org_reads["calls"] == []
    # The other read's mark is left as it is.
    assert cache.get(f"{key}:running") == 1


def test_one_caller_reads_next_when_the_reader_is_gone(org_reads, monkeypatch):
    import time

    key = scope.org_filter_fields_key("org", ["a"], *WINDOW)
    cache.set(f"{key}:running", 1, 60)

    def sleep(seconds):
        # The reader's process died: its mark lapses, nothing is kept.
        cache.delete(f"{key}:running")

    seen = []

    def fields(project_ids, window):
        # Marked as this caller's read, so the others keep waiting.
        seen.append(cache.get(f"{key}:running"))
        return [FIELD]

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(scope, "org_filter_fields", fields)
    answer = scope.org_filter_fields_read("org", ["a"], WINDOW)
    assert answer == {"fields": [FIELD]}
    assert len(seen) == 1 and seen[0]
    assert cache.get(f"{key}:running") is None


def test_a_read_that_outlasts_its_mark_leaves_the_next_ones(org_reads, monkeypatch):
    key = scope.org_filter_fields_key("org", ["a"], *WINDOW)

    def fields(project_ids, window):
        # Its mark lapsed while it read, and another caller reads now.
        cache.set(f"{key}:running", "another", 60)
        return [FIELD]

    monkeypatch.setattr(scope, "org_filter_fields", fields)
    answer = scope.org_filter_fields_read("org", ["a"], WINDOW)
    assert answer == {"fields": [FIELD]}
    assert cache.get(f"{key}:running") == "another"


def test_callers_waiting_on_a_read_that_fails_do_not_each_read(org_reads, monkeypatch):
    import time

    key = scope.org_filter_fields_key("org", ["a"], *WINDOW)
    cache.set(f"{key}:running", 1, 60)

    def sleep(seconds):
        # The other read fails while this one waits.
        cache.set(f"{key}:failed", 1, 60)
        cache.delete(f"{key}:running")

    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(scope.ScopeUnavailable):
        scope.org_filter_fields_read("org", ["a"], WINDOW)
    # With last fields kept, those are answered; still nothing is read.
    cache.set(
        scope.org_filter_fields_last_key("org", ["a"], WINDOW),
        {
            "fields": [FIELD],
            "end": END.isoformat(),
            "read_at": START.isoformat(),
        },
        60,
    )
    cache.delete(f"{key}:failed")
    cache.set(f"{key}:running", 1, 60)
    # A Retry that waited for that read takes its failure too.
    answer = scope.org_filter_fields_read("org", ["a"], WINDOW, again=True)
    assert answer["fields"] == [FIELD] and answer["stale"] is True
    assert org_reads["calls"] == []


@pytest.fixture
def kept_for(monkeypatch):
    """How many seconds each cache key was last kept for."""
    lives: dict = {}
    real = scope._cache_call

    def call(method, *args):
        if method == "set":
            lives[args[0]] = args[2]
        return real(method, *args)

    monkeypatch.setattr(scope, "_cache_call", call)
    return lives


# A failure was told only to the callers already waiting: each panel opened
# after it, and each sweep, ran another read of up to 8 s.
def test_a_failure_is_not_read_again_until_it_lapses_or_a_retry(org_reads, kept_for):
    org_reads["fail"] = True
    for _ in range(3):
        with pytest.raises(scope.ScopeUnavailable):
            scope.org_filter_fields_read("org", ["a"], WINDOW)
    assert len(org_reads["calls"]) == 1
    # Other projects', or another window's, are not taken for failed.
    with pytest.raises(scope.ScopeUnavailable):
        scope.org_filter_fields_read("org", ["b"], WINDOW)
    assert len(org_reads["calls"]) == 2
    # A Retry reads, and one that works clears the failure for everyone.
    org_reads["fail"] = False
    current = {"fields": [FIELD]}
    assert scope.org_filter_fields_read("org", ["a"], WINDOW, again=True) == current
    assert scope.org_filter_fields_read("org", ["a"], WINDOW) == current
    assert len(org_reads["calls"]) == 3
    key = scope.org_filter_fields_key("org", ["a"], *WINDOW)
    assert cache.get(f"{key}:failed") is None and cache.get(f"{key}:running") is None
    # The failure is kept a minute: past it, any caller reads.
    other = scope.org_filter_fields_key("org", ["b"], *WINDOW)
    assert kept_for[f"{other}:failed"] == scope.ORG_FIELDS_FAILED_S == 60
    cache.delete(f"{other}:failed")
    assert scope.org_filter_fields_read("org", ["b"], WINDOW) == current


# A failed read answered whatever fields were read last for the projects, a
# month's for a day's, with nothing to say they were not the ones asked for.
def test_a_failed_read_answers_the_last_fields_of_nearly_the_same_window(org_reads):
    def moved(by, window=WINDOW):
        return tuple(value + by for value in window)

    before = datetime.now(UTC)
    assert scope.org_filter_fields_read("org", ["a"], WINDOW) == {"fields": [FIELD]}
    after = datetime.now(UTC)
    org_reads["fail"] = True
    kept = cache.get(scope.org_filter_fields_last_key("org", ["a"], WINDOW))
    stale = {"fields": [FIELD], "stale": True, "as_of": kept["read_at"]}
    # When they were read, not the end of the window: the page's window ends
    # at its next whole hour, a time still to come.
    assert before <= datetime.fromisoformat(stale["as_of"]) <= after
    # As long, and ended within a day of it, before or after midnight: the
    # last fields, marked, with when they were read.
    for by in (timedelta(hours=1), timedelta(hours=20), timedelta(hours=-3)):
        window = moved(by)
        assert scope.org_filter_fields_read("org", ["a"], window) == stale
        # Not kept as the window's own answer.
        assert cache.get(scope.org_filter_fields_key("org", ["a"], *window)) is None
    for projects, window in (
        # Another range over the same projects, or one that ended days away.
        (["a"], (END - timedelta(days=1), END)),
        (["a"], (END - timedelta(days=30), END)),
        (["a"], moved(timedelta(days=2))),
        # Other projects.
        (["c"], moved(timedelta(hours=1))),
    ):
        with pytest.raises(scope.ScopeUnavailable):
            scope.org_filter_fields_read("org", projects, window)


# They were kept two days, though no window asked for after one could be
# answered with them.
def test_the_last_fields_are_kept_as_long_as_they_can_be_answered(org_reads, kept_for):
    hour = timedelta(hours=1)
    now = datetime(2026, 12, 8, 9, 30, tzinfo=UTC)
    # The page's week, to its next whole hour: until a week ending a day
    # after it is asked for. A sweep's, an hour further on, an hour longer.
    for ahead in (hour / 2, 3 * hour / 2):
        week = (now + ahead - timedelta(days=7), now + ahead)
        life = timedelta(seconds=scope._org_last_life(week, now))
        assert life == timedelta(hours=24) + ahead
    # A day's: a quarter of it. A range that ended long ago: from the read.
    day = (now - timedelta(days=1), now)
    assert scope._org_last_life(day, now) == 6 * 3600
    ended = (now - timedelta(days=60), now - timedelta(days=53))
    assert scope._org_last_life(ended, now) == 24 * 3600
    # That is how long the read keeps them.
    end = datetime.now(UTC) + hour
    week = (end - timedelta(days=7), end)
    scope.org_filter_fields_read("org", ["a"], week)
    key = scope.org_filter_fields_last_key("org", ["a"], week)
    assert 24.9 * 3600 < kept_for[key] <= 25 * 3600


def test_a_short_window_takes_only_a_near_ones_last_fields(org_reads):
    day = (END - timedelta(days=1), END)
    scope.org_filter_fields_read("org", ["a"], day)
    org_reads["fail"] = True
    near = (day[0] + timedelta(hours=5), day[1] + timedelta(hours=5))
    assert scope.org_filter_fields_read("org", ["a"], near)["stale"] is True
    # A day that shares less than three quarters of its hours: not its fields.
    far = (day[0] + timedelta(hours=8), day[1] + timedelta(hours=8))
    with pytest.raises(scope.ScopeUnavailable):
        scope.org_filter_fields_read("org", ["a"], far)
