"""The hub filters on Topics (tracer.services.topics.scope).

matching_unit_ids reads the units Observe filters keep through the Observe
list builders, inside the Topics window rounded to whole minutes, and keeps
small answers for a few minutes. describe_filters and pinned_values give the
words and the pinned values the Topics cards quote. org_filter_fields gives
the System fields an organization's projects share.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta, timezone
from itertools import pairwise

import pytest
from django.core.cache import cache

from tfc.utils.general_methods import GeneralMethods
from tracer.services import instant_eval_rows as rows_service
from tracer.services.clickhouse.read_budget import ReadDeadline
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


def test_every_match_is_given_or_the_filters_are_refused(reads, monkeypatch):
    monkeypatch.setattr(scope, "MAX_MATCHED", 3)
    reads["ids"] = ["t-1", "t-2", "t-3"]
    found = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert found == {"t-1", "t-2", "t-3"}
    # One more than the most is asked for, so a cut answer is known as one.
    assert reads["picks"][0]["n"] == 4

    cache.clear()
    reads["ids"] = ["t-1", "t-2", "t-3", "t-4"]
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW)
    assert str(raised.value) == scope.TOO_MANY


def test_a_caller_with_its_own_limit_is_given_that_many(reads, monkeypatch):
    monkeypatch.setattr(scope, "MAX_MATCHED", 1)
    reads["ids"] = ["t-1", "t-2"]
    found = scope.matching_unit_ids("p1", "traces", [MODEL], WINDOW, limit=2)
    assert found == {"t-1", "t-2"}
    assert reads["picks"][0]["n"] == 2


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
    statement moves it by ``takes`` seconds.

    The read over some of the hours is answered from the traces a project
    sent (``traces``, by project: ``sent``), and its estimate with the rows of
    those hours and ``blocks`` more for each run of them."""
    from tracer.services.clickhouse.v2 import query_service

    state = {"rows": {}, "values": {}, "asked": [], "clock": None, "takes": 0.0}
    state |= {"traces": {}, "blocks": 0}

    class Result:
        def __init__(self, data):
            self.data = data

    def estimate(params):
        held = [state["rows"][pid] for pid in params["project_ids"]]
        rows = sum(by_hour.get(hour, 0) for by_hour in held for hour in params["hours"])
        full = sum(
            by_hour.get(hour, 0) for by_hour in held for hour in params["in_blocks"]
        )
        rows += full // params["one_block_in"]
        hours = {*params["hours"], *params["in_blocks"]}
        runs = sum(1 for hour in hours if hour - timedelta(hours=1) not in hours)
        return {
            "database": "default",
            "table": "spans",
            "parts": 1,
            "rows": rows + runs * state["blocks"],
            "marks": 1,
        }

    def over_hours(params):
        run = scope.ORG_RUN_HOURS * 3600
        for pid in params["project_ids"]:
            counts = defaultdict(Counter)
            for traces in state["traces"].get(pid, []):
                full = traces["hours"] & set(params["in_blocks"])
                hours = traces["hours"] & {*params["hours"], *full}
                alone = bool(hours & set(params["alone"]))
                # Of a trace whose kinds of spans lie in as many blocks, one
                # block in ``one_block_in`` of each is read.
                k = params["one_block_in"]
                share = 1 - (1 - 1 / k) ** traces["kinds"] if full else 0
                spread = hours - full - set(params["alone"])
                n = traces["n"] / params["one_in"]
                known = n if alone else n * share
                found = {
                    "alone": n if alone else 0,
                    "known": known,
                    "n": n if alone or spread else known,
                    "spread": n if spread else 0,
                    "in_kinds": n * traces["kinds"] if spread else 0,
                    "in_runs": n * len({hour.timestamp() // run for hour in spread}),
                    "at_start": n * len(spread & set(params["starts"])),
                }
                if not found["n"]:
                    continue
                if not traces["given"]:
                    counts["trace", "any"].update(found)
                    if full:
                        counts["trace", "root"].update(dict.fromkeys(found, n / k))
                for field, v in traces["values"]:
                    counts[field, v].update(found)
            for (field, v), found in counts.items():
                yield {"project_id": pid, "field": field, "v": v} | {
                    name: round(seen) for name, seen in found.items()
                }

    def as_read(value):
        """A parameter as ClickHouse reads it: a time says no zone, as one
        that did would be written in the server's, and is taken as UTC."""
        if isinstance(value, tuple):
            return tuple(as_read(item) for item in value)
        if isinstance(value, datetime):
            assert value.tzinfo is None
            return value.replace(tzinfo=UTC)
        return value

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            params = {key: as_read(value) for key, value in params.items()}
            state["asked"].append((sql, params, kwargs))
            if state["clock"]:
                state["clock"]["now"] += state["takes"]
            if sql.startswith("EXPLAIN ESTIMATE"):
                return Result([estimate(params)])
            if sql == scope._ORG_HOURS_VALUES_SQL:
                return Result(list(over_hours(params)))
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


def sent(by_hour, *values, lasting=1, kinds=1, share=None):
    """The traces of a project's ``by_hour`` rows, ten rows each, and the
    ``values`` they carry; with a ``share``, that many of the traces already
    given for those hours carry these too. A trace started in an hour runs
    over ``lasting`` hours, and ``kinds`` kinds of its spans carry them."""
    return [
        {
            "hours": {hour + timedelta(hours=i) for i in range(lasting)} & set(HOURS),
            "n": n / 10 * (share or 1),
            "given": share is not None,
            "values": values,
            "kinds": kinds,
        }
        for hour, n in by_hour.items()
    ]


def read_hours(org_ch, *projects):
    """The counts of a read over some of the projects' hours, by value."""
    rows = scope._read_org_system_values(list(projects), WINDOW)
    assert all(row["about"] is True for row in rows)
    assert {row["field"] for row in rows} <= scope.ORG_VALUE_FIELDS
    return {row["v"]: row["n"] for row in rows}


# Every row of the window was read whatever the project's size, so past about
# three times the bench's no read ever fit its time, and the panel answered
# 503 for good.
def test_a_larger_project_is_read_over_some_of_the_hours(org_ch):
    # The weekend is quiet: the counts are scaled by rows, not by hours.
    big = {hour: 100_000 if hour.weekday() >= 5 else 600_000 for hour in HOURS}
    org_ch["rows"] = {"big": big, "b": 600_000}
    org_ch["traces"] = {"big": sent(big, ("model", "gpt-5.1-mini"))}
    org_ch["values"] = {"b": [value_row("b", "model", "gpt-5.1-mini", 7)]}
    rows = scope._read_org_system_values(["big", "b"], WINDOW)
    _, whole, (estimate, _, _), (sql, params, _) = org_ch["asked"]
    assert whole[1]["project_ids"] == ("b",)
    # What ClickHouse would read is asked of the very statement.
    assert estimate == "EXPLAIN ESTIMATE" + sql
    assert sql == scope._ORG_HOURS_VALUES_SQL
    # The hours are asked for on the expression the primary key holds.
    assert "      AND toStartOfHour(start_time) IN %(hours)s\n" in sql
    read = sum(big[hour] for hour in params["hours"])
    # Within the rows one read takes, and close to them.
    assert 0.9 * scope.ORG_SCAN_ROWS < read <= scope.ORG_SCAN_ROWS
    assert params["one_in"] == math.ceil(read / (scope.ORG_EXACT_ROWS / 2))
    assert rows[0] == value_row("b", "model", "gpt-5.1-mini", 7)
    [about] = [row for row in rows if row.get("about")]
    assert about["n"] == pytest.approx(sum(big.values()) / 10, rel=0.01)


# The hours were taken in turn until one did not fit: the busy one, as a rule.
# None of the values sent only then was listed, and the others' counts were
# scaled up to stand for it (27 times too high).
@pytest.mark.parametrize("busy, other", [(21_000_000, 10_000), (15_000_000, 100_000)])
def test_a_busy_hour_is_always_read_and_counted_apart(org_ch, busy, other):
    for at in range(0, len(HOURS), 5):
        by_hour = {**dict.fromkeys(HOURS, other), HOURS[at]: busy}
        # Beside a project as large with no such hour.
        for beside in ({}, {"b": dict.fromkeys(HOURS, 60_000)}):
            hours = scope._org_hours({"a": by_hour, **beside}, scope.ORG_SCAN_ROWS)
            assert HOURS[at] in hours.alone and hours.in_blocks == []
            assert HOURS[at] not in hours.spread
    quiet = {hour: n for hour, n in by_hour.items() if hour != HOURS[at]}
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {
        "a": sent({HOURS[at]: busy}, ("model", "import"))
        + sent(quiet, ("model", "gpt-5.1-mini"))
    }
    counts = read_hours(org_ch, "a")
    assert counts["import"] == pytest.approx(busy / 10, rel=0.01)
    assert counts["gpt-5.1-mini"] == pytest.approx(sum(quiet.values()) / 10, rel=0.02)


# Every such hour is, however many there are and though together they are more
# than a read takes: over some of their blocks then.
def test_several_busy_hours_are_all_read(org_ch):
    busy = dict.fromkeys(HOURS[5::20], 6_000_000)
    by_hour = {**dict.fromkeys(HOURS, 20_000), **busy}
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {
        "a": sent(by_hour, ("model", "gpt-5.1-mini"))
        + [
            sent({hour: n}, ("model", f"import {i}"), share=1)[0]
            for i, (hour, n) in enumerate(busy.items())
        ]
    }
    counts = read_hours(org_ch, "a")
    params = org_ch["asked"][-1][1]
    assert params["in_blocks"] == tuple(busy) and params["one_block_in"] == 3
    for i in range(len(busy)):
        assert counts[f"import {i}"] == pytest.approx(600_000, rel=0.01)
    assert counts["gpt-5.1-mini"] == pytest.approx(sum(by_hour.values()) / 10, rel=0.02)
    # Hours that are busy every working day stand for each other: none is.
    days = {hour: 2_500_000 if 9 <= hour.hour < 17 else 10_000 for hour in HOURS}
    hours = scope._org_hours({"a": days}, scope.ORG_SCAN_ROWS)
    assert hours.in_blocks == [] and hours.alone == HOURS[-2:]


# Evenly spread hours left the newest one read two hours old as a rule, up to
# seven: a model released since was missing from the panel.
@pytest.mark.parametrize("an_hour", [600_000, 1_200_000, 6_000_000, 30_000_000])
def test_the_newest_hours_are_always_read(org_ch, an_hour):
    by_hour = dict.fromkeys(HOURS, an_hour)
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {
        "a": sent(by_hour, ("model", "gpt-5.1-mini"))
        + sent({HOURS[-1]: an_hour}, ("model", "released"), share=1 / 5)
    }
    counts = read_hours(org_ch, "a")
    params = org_ch["asked"][-1][1]
    assert set(HOURS[-2:]) <= {*params["hours"], *params["in_blocks"]}
    # Counted for that hour alone, not for the ones left out.
    assert counts["released"] == pytest.approx(an_hour / 50, rel=0.02)
    assert counts["gpt-5.1-mini"] == pytest.approx(sum(by_hour.values()) / 10, rel=0.02)


def test_the_hours_a_larger_project_is_read_over():
    even = dict.fromkeys(HOURS, 100_000)
    # Under the budget: every hour, and no condition on them.
    assert scope._org_hours({"a": even}, 20_000_000) is None
    # Two projects count together.
    assert scope._org_hours({"a": even, "b": even}, 20_000_000) is not None
    run = timedelta(hours=scope.ORG_RUN_HOURS)
    for budget in (8_000_000, 4_000_000, 1_800_000):
        hours = scope._org_hours({"a": even}, budget)
        assert hours.alone == HOURS[-2:] and hours.in_blocks == []
        picked = hours.spread
        assert picked == sorted(picked) and set(picked) <= set(HOURS[:-2])
        assert len(picked) == budget // 100_000 - 2
        # In runs of adjacent hours, but for the window's ends and the last.
        assert len(hours.starts) <= math.ceil(len(picked) / scope.ORG_RUN_HOURS) + 1
        # Spread over the window: no gap past three times the mean one.
        edges = [HOURS[0], *hours.starts, HOURS[-1]]
        gaps = [b - a for a, b in pairwise(edges)]
        assert max(gaps) <= 3 * (HOURS[-1] - HOURS[0]) / len(hours.starts)
        # And over the day.
        assert len({start.hour // 8 for start in hours.starts}) == 3
        # An hour later, the hours both windows hold are nearly all kept.
        later = dict.fromkeys([*HOURS[1:], HOURS[-1] + timedelta(hours=1)], 100_000)
        kept = scope._org_hours({"a": later}, budget).spread
        assert len(set(picked) - set(kept)) * timedelta(hours=1) <= run


# Each hour also cost a block of rows for every kind of span of every service:
# 100M rows a week over 300 of those read 83M rows for hours that held 20M.
def test_the_blocks_read_for_the_hours_are_counted_too(org_ch):
    by_hour = dict.fromkeys(HOURS, 600_000)
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {"a": sent(by_hour, ("model", "gpt-5.1-mini"))}
    org_ch["blocks"] = 300 * scope.ORG_BLOCK_ROWS
    counts = read_hours(org_ch, "a")
    *_, (sql, params, _) = org_ch["asked"]
    assert sql == scope._ORG_HOURS_VALUES_SQL
    asked = scope._org_rows_to_read(params, ReadDeadline.start(1000))
    most = scope.ORG_SCAN_SLACK * scope.ORG_SCAN_ROWS
    assert most / 2 < asked <= most
    assert counts["gpt-5.1-mini"] == pytest.approx(sum(by_hour.values()) / 10, rel=0.02)
    # An estimate that can't be had is no reason to read nothing.
    org_ch["blocks"] = None
    assert scope._org_rows_to_read(params, ReadDeadline.start(1000)) == 0
    assert read_hours(org_ch, "a").keys() == counts.keys()


# An hour can't be narrowed by the primary key, and one of 60M rows ran out of
# time every time.
def test_an_hour_too_full_to_read_whole_is_read_over_some_of_its_blocks(org_ch):
    full = {HOURS[100]: 60_000_000}
    by_hour = {**dict.fromkeys(HOURS, 10_000), **full}
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {
        "a": [
            # Carried by four kinds of a trace's spans, each in blocks of its
            # own: seen more often than one block in ``one_block_in``.
            *sent(by_hour, ("status", "OK"), kinds=4),
            *sent(by_hour, ("status", "ERROR"), kinds=2, share=1 / 10),
            *sent(full, ("model", "import"), share=1),
            *sent(by_hour, ("model", "gpt-5.1-mini"), share=1 / 2),
        ]
    }
    counts = read_hours(org_ch, "a")
    params = org_ch["asked"][-1][1]
    assert params["in_blocks"] == (HOURS[100],) and params["one_block_in"] == 3
    assert HOURS[100] not in params["hours"]
    # Read apart from the others: ClickHouse drops the blocks left out by the
    # rows' place alone, which an OR with the hours kept it from.
    whole, blocks = org_ch["asked"][-1][0].split("UNION ALL")
    assert "toStartOfHour(start_time) IN %(hours)s" in whole
    assert "_part_offset" not in whole and " OR " not in blocks.partition("WHERE")[0]
    assert "toStartOfHour(start_time) IN %(in_blocks)s" in blocks
    assert "intDiv(_part_offset, 8192) IN (" in blocks
    assert counts["import"] == pytest.approx(6_000_000, rel=0.02)
    assert counts["gpt-5.1-mini"] == pytest.approx(sum(by_hour.values()) / 20, rel=0.02)
    # How many kinds carry a value is told from the hours read whole.
    assert counts["OK"] == pytest.approx(sum(by_hour.values()) / 10, rel=0.02)
    assert counts["ERROR"] == pytest.approx(sum(by_hour.values()) / 100, rel=0.02)
    # Several such hours: more of each one's blocks are left out.
    hours = scope._org_hours({"a": dict.fromkeys(HOURS, 30_000_000)}, 20_000_000)
    assert hours.in_blocks == HOURS and hours.spread == []
    assert hours.one_block_in == math.ceil(len(HOURS) * 30 / 25)


def test_every_project_is_read_in_an_hour_of_its_own():
    # Projects that sent in an hour or two each: every one is read, though
    # the first hour taken fills the budget.
    held = {
        "a": {HOURS[0]: 990_000},
        "b": {HOURS[2]: 900_000, HOURS[3]: 950_000},
        "c": {HOURS[9]: 980_000},
        "d": dict.fromkeys(HOURS[20:], 40_000),
    }
    hours = scope._org_hours(held, 4_000_000, 1)
    picked = {*hours.alone, *hours.in_blocks, *hours.spread}
    for by_hour in held.values():
        assert picked & by_hour.keys()


# A trace is seen in any of the hours it runs over, so with one hour in five
# read nearly every trace of an agent working for five hours was counted, then
# multiplied by five: more traces than the project had.
@pytest.mark.parametrize("an_hour", [600_000, 2_000_000])
@pytest.mark.parametrize("lasting", [1, 2, 3, 5, 12, 48, 169])
def test_traces_that_run_over_several_hours_are_counted_once(org_ch, lasting, an_hour):
    by_hour = dict.fromkeys(HOURS, an_hour)
    # As many start in each hour, those there when the window starts before it.
    starts = {
        HOURS[-1] - timedelta(hours=i): an_hour / lasting
        for i in range(len(HOURS) + lasting - 1)
    }
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {
        "a": sent(starts, ("status", "OK"), lasting=lasting)
        + sent(starts, ("model", "claude"), lasting=lasting, share=1 / 4)
        # Only the first of a trace's hours holds its root span.
        + sent(starts, ("name", "run"), share=1)
    }
    total = sum(starts.values()) / 10
    counts = read_hours(org_ch, "a")
    assert counts["OK"] == pytest.approx(total, rel=0.15)
    assert counts["claude"] == pytest.approx(total / 4, rel=0.15)
    # The window holds the roots of the traces that start in it.
    roots = len(HOURS) * an_hour / lasting / 10
    assert counts["run"] == pytest.approx(roots, rel=0.15)


# Nothing was learnt from a read that ran out of time: every one after it read
# as much, and the panel answered 503 for good.
def test_a_read_out_of_time_leaves_the_next_ones_fewer_rows(org_ch, monkeypatch):
    by_hour = dict.fromkeys(HOURS, 600_000)
    org_ch["rows"] = {"a": by_hour}
    org_ch["traces"] = {"a": sent(by_hour, ("model", "gpt-5.1-mini"))}
    real = scope._org_statement
    slowest = {"rows": 0}
    lives = {}
    call = scope._cache_call

    def statement(sql, params, deadline):
        found = real(sql, params, deadline)
        if sql == scope._ORG_HOURS_VALUES_SQL:
            read = sum(by_hour[hour] for hour in params["hours"])
            if read > slowest["rows"]:
                raise scope.ScopeUnavailable(scope.ORG_TOO_SLOW)
        return found

    def cached(method, *args):
        if method == "set":
            lives[args[0]] = args[2]
        return call(method, *args)

    monkeypatch.setattr(scope, "_org_statement", statement)
    monkeypatch.setattr(scope, "_cache_call", cached)
    # A server that reads a quarter of the rows in time.
    slowest["rows"] = scope.ORG_SCAN_ROWS / 4
    for _ in range(2):
        with pytest.raises(scope.ScopeUnavailable):
            scope._read_org_system_values(["a"], WINDOW)
    for _ in range(2):
        [row] = scope._read_org_system_values(["a"], WINDOW)
        assert row["n"] == pytest.approx(sum(by_hour.values()) / 10, rel=0.02)
    assert lives[scope._org_slow_key(["a"])] == scope.ORG_FEWER_ROWS_S
    # Other projects' reads are not held to it, and it has an end.
    assert cache.get(scope._org_slow_key(["a"])) == 4
    assert cache.get(scope._org_slow_key(["b"])) is None
    slowest["rows"] = 0
    for _ in range(5):
        with pytest.raises(scope.ScopeUnavailable):
            scope._read_org_system_values(["a"], WINDOW)
    assert cache.get(scope._org_slow_key(["a"])) == scope.ORG_LEAST_ROWS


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


# The driver writes an aware time in the server's own zone, with no zone in the
# text, and ClickHouse reads that text as UTC: an aware bound would move the
# window on a server that isn't in UTC.
@pytest.fixture
def server_in_india(monkeypatch):
    """The statements an E22 read sends, as the driver writes them for a
    ClickHouse server in Asia/Kolkata (``sent``); project a holds ``rows``,
    by hour."""
    from types import SimpleNamespace

    from clickhouse_driver import Client

    from tracer.services.clickhouse.v2 import query_service

    client = Client("localhost")
    # Never connected, so it is told the server's zone.
    client.connection.context.server_info = SimpleNamespace(
        get_timezone=lambda: "Asia/Kolkata"
    )
    state = {"rows": {}, "sent": []}

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            state["sent"].append(
                client.substitute_params(sql, params, client.connection.context)
            )
            counted = state["rows"].items() if sql == scope._ORG_ROWS_SQL else ()
            return SimpleNamespace(
                data=[{"project_id": "a", "hour": hour, "n": n} for hour, n in counted]
            )

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    return state


IST = timezone(timedelta(hours=5, minutes=30))


def test_the_org_values_window_is_the_same_whatever_the_server_s_zone(server_in_india):
    for window in (WINDOW, tuple(value.astimezone(IST) for value in WINDOW)):
        scope._read_org_system_values(["a"], window)
    rows, values = server_in_india["sent"][:2]
    assert server_in_india["sent"] == [rows, values] * 2
    assert "toStartOfHour(start_time) >= '2026-12-01 09:00:00'" in rows
    assert "toStartOfHour(start_time) < '2026-12-08 09:30:45'" in rows
    assert "start_time >= '2026-12-01 09:30:15'" in values
    assert "start_time < '2026-12-08 09:30:45'" in values


# Read over some of its hours, a large project had no values at all there: an
# hour sent as 15:30 is no row's hour.
def test_a_large_projects_hours_are_the_same_whatever_the_server_s_zone(
    server_in_india,
):
    by_hour = {**dict.fromkeys(HOURS, 600_000), HOURS[100]: 60_000_000}
    server_in_india["rows"] = by_hour
    for window in (WINDOW, tuple(value.astimezone(IST) for value in WINDOW)):
        scope._read_org_system_values(["a"], window)
    rows, estimate, read = server_in_india["sent"][:3]
    assert server_in_india["sent"] == [rows, estimate, read] * 2
    assert estimate.startswith("EXPLAIN ESTIMATE")
    hours = scope._org_hours({"a": by_hour}, scope.ORG_SCAN_ROWS)

    def listed(asked):
        return "(" + ", ".join(f"'{hour:%Y-%m-%d %H}:00:00'" for hour in asked) + ")"

    for statement in (estimate, read):
        whole = sorted((*hours.alone, *hours.spread))
        assert f"toStartOfHour(start_time) IN {listed(whole)}\n" in statement
        assert f"toStartOfHour(start_time) IN {listed(hours.alone)}, 0,\n" in statement
        assert f"toStartOfHour(start_time) IN {listed(hours.starts)}, 3" in statement
        assert listed(hours.in_blocks) == "('2026-12-05 13:00:00')"
        assert f"toStartOfHour(start_time) IN {listed(hours.in_blocks)}\n" in statement
        assert statement.count("start_time >= '2026-12-01 09:30:15'") == 2
        assert statement.count("start_time < '2026-12-08 09:30:45'") == 2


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


# They were kept for a day past the window's end, and a caller may ask for a
# window that ends weeks, or years, from now.
@pytest.mark.parametrize(
    "days, ahead, hours",
    [
        # The page's week, to its next whole hour, and the sweep's.
        (7, timedelta(minutes=30), 24),
        (7, timedelta(minutes=90), 24),
        # A day's: a quarter of it.
        (1, timedelta(0), 6),
        # A range that ended long ago; ones that end long from now.
        (7, timedelta(days=-53), 24),
        (30, timedelta(days=29), 24),
        (30, timedelta(days=3650), 24),
    ],
)
def test_the_last_fields_are_kept_a_day_from_when_they_were_read(
    org_reads, kept_for, days, ahead, hours
):
    end = datetime.now(UTC) + ahead
    window = (end - timedelta(days=days), end)
    scope.org_filter_fields_read("org", ["a"], window)
    key = scope.org_filter_fields_last_key("org", ["a"], window)
    assert kept_for[key] == hours * 3600
    # No key of the read's outlives that, whatever the window.
    assert max(kept_for.values()) == hours * 3600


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
