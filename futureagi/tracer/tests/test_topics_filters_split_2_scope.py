"""The hub filters on Topics (tracer.services.topics.scope).

matching_unit_ids reads the units Observe filters keep through the Observe
list builders, inside the Topics window rounded to whole minutes, and keeps
small answers for a few minutes. describe_filters and pinned_values give the
words and the pinned values the Topics cards quote. org_filter_fields gives
the System fields an organization's projects share.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from django.core.cache import cache

from tfc.utils.general_methods import GeneralMethods
from tracer.services import instant_eval_rows as rows_service
from tracer.services.topics import scope

START = datetime(2026, 12, 1, 9, 30, 15, tzinfo=UTC)
END = datetime(2026, 12, 8, 9, 30, 45, tzinfo=UTC)
WINDOW = (START, END)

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


def test_sessions_are_read_lean_and_every_one_kept(reads, monkeypatch):
    asked = []

    def ch(sql, params):
        asked.append((sql, params))
        if sql.startswith("SELECT count() AS n"):
            return [{"n": 5}]
        return [{"rid": f"r-{i}"} for i in range(3)]

    monkeypatch.setattr(
        rows_service, "_builder", lambda *a, **k: (CountBuilder(COUNT_SQL), "id")
    )
    monkeypatch.setattr(rows_service, "_ch", ch)
    found = scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert found == {"r-0", "r-1", "r-2"}
    assert not isinstance(found, scope.AllUnits)
    [(sql, params)] = asked
    assert sql.startswith("SELECT rid FROM (SELECT DISTINCT toString(")
    assert sql.endswith("LIMIT %(scope_cap)s")
    assert params["scope_cap"] == scope.MAX_MATCHED + 1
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
        return [{"rid": f"r-{i}"} for i in range(3)]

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
def test_the_org_values_read_is_one_capped_statement_without_a_fold(monkeypatch):
    from tracer.services.clickhouse.v2 import query_service

    asked = []

    class Result:
        data = [value_row("a", "model", "m", 2)]

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            asked.append((sql, params, kwargs))
            return Result()

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    rows = scope._read_org_system_values(["a", "b"], WINDOW)
    assert rows == [value_row("a", "model", "m", 2)]
    [(sql, params, kwargs)] = asked
    assert "argMax" not in sql and "GROUP BY project_id, trace_id" not in sql
    # The counts are a guide: uniq, a quarter of uniqExact's memory.
    assert "uniq(trace_id)" in sql and "uniqExact" not in sql
    assert "LIMIT 50 BY project_id, field" in sql
    assert params["project_ids"] == ("a", "b")
    assert kwargs["server_execution_cap_ms"] == scope.ORG_READ_CAP_MS


# The driver writes an aware time in the server's own zone, with no zone in the
# text, and ClickHouse reads that text as UTC: an aware bound would move the
# window on a server that isn't in UTC.
def test_the_org_values_window_is_the_same_whatever_the_server_s_zone(monkeypatch):
    from types import SimpleNamespace

    from clickhouse_driver import Client

    from tracer.services.clickhouse.v2 import query_service

    client = Client("localhost")
    # Never connected, so it is told the server's zone.
    client.connection.context.server_info = SimpleNamespace(
        get_timezone=lambda: "Asia/Kolkata"
    )
    sent = []

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            sent.append(
                client.substitute_params(sql, params, client.connection.context)
            )
            return SimpleNamespace(data=[])

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    ist = timezone(timedelta(hours=5, minutes=30))
    for window in (WINDOW, tuple(value.astimezone(ist) for value in WINDOW)):
        scope._read_org_system_values(["a"], window)
    assert len(sent) == 2 and sent[0] == sent[1]
    assert "start_time >= '2026-12-01 09:30:15'" in sent[0]
    assert "start_time < '2026-12-08 09:30:45'" in sent[0]


def test_an_org_values_read_out_of_time_is_unavailable(monkeypatch):
    from tracer.services.clickhouse.v2 import query_service

    class Service:
        def execute_ch_query(self, sql, params, **kwargs):
            raise TimeoutError("statement cap")

    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", Service)
    with pytest.raises(scope.ScopeUnavailable):
        scope._read_org_system_values(["a"], WINDOW)
