"""The hub filters on Topics (tracer.services.topics.scope).

matching_unit_ids reads the units Observe filters keep through the Observe
list builders, inside the Topics window rounded to whole minutes, and keeps
small answers for a few minutes. describe_filters and pinned_values give the
words and the pinned values the Topics cards quote. org_filter_fields gives
the System fields an organization's projects share.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta, timezone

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


# Answers over CACHE_MAX_IDS were read again on every request (a filter
# keeping 68,000 sessions took 12 s on each warm read); now they are kept
# compressed.


# The filtered population was a fixed sample of 50,000 ids, so a filter
# keeping 68,000 sessions counted 49,994.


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


def bounded(ids, matched=None):
    """The bounded ids statement's one row (``scope._bounded_ids_sql``)."""
    return [
        {"scope_matched": len(ids) if matched is None else matched, "scope_ids": ids}
    ]


# A filter keeping more than MAX_MATCHED sessions was refused only after its
# million ids were received and read (4.5 s), and the refusal was kept 30 s,
# so each page asking again read it all again.


# The list's id statement, which reads what the count statement can't, sorts
# every match: never read after a refusal for memory, whatever ended the
# second try.


# A Prompt version filter names a column the count statement's roots don't
# carry; ClickHouse refused it and the whole read failed.


def test_filters_the_server_cannot_read_are_unavailable(monkeypatch):
    def refuse(filters, row_type):
        raise rows_service.PopulationUnavailable(
            "The Sessions view can't filter users that way."
        )

    monkeypatch.setattr(rows_service, "_frozen_filters", refuse)
    with pytest.raises(scope.ScopeUnavailable) as raised:
        scope.matching_unit_ids("p1", "sessions", [MODEL], WINDOW)
    assert str(raised.value) == "The Sessions view can't filter users that way."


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
    from tracer.services.trajectdb import query_service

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
        def execute(self, sql, params, **kwargs):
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

    monkeypatch.setattr(query_service, "TrajectDbQueryService", Service)
    return state


# Each of the read's three statements had the whole cap to itself, so a slow
# server held one read up to 24 s, twice as long as the callers waiting on it
# waited before each read the same beside it.


# Ten times the demo week (19-38M span rows) ran past the 8 s cap on every
# call: the All projects Filter panel answered 503. The largest projects are
# now read over a sample of their traces, their counts scaled up.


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


# The hours were taken in turn until one did not fit: the busy one, as a rule.
# None of the values sent only then was listed, and the others' counts were
# scaled up to stand for it (27 times too high).


# Every such hour is, however many there are and though together they are more
# than a read takes: over some of their blocks then.


# Evenly spread hours left the newest one read two hours old as a rule, up to
# seven: a model released since was missing from the panel.


# Each hour also cost a block of rows for every kind of span of every service:
# 100M rows a week over 300 of those read 83M rows for hours that held 20M.


# An hour can't be narrowed by the primary key, and one of 60M rows ran out of
# time every time.


# A trace is seen in any of the hours it runs over, so with one hour in five
# read nearly every trace of an agent working for five hours was counted, then
# multiplied by five: more traces than the project had.


# Nothing was learnt from a read that ran out of time: every one after it read
# as much, and the panel answered 503 for good.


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
    assert scope.ORG_EXACT_SPANS == 1_000_000
    assert scope._org_sample_plan({"a": 750_000, "b": 225_000}) == (
        ["a", "b"],
        [],
        1,
    )
    whole, sampled, one_in = scope._org_sample_plan(
        {"a": 7_500_000, "b": 750_000, "c": 100_000}
    )
    # The largest until those left hold at most half the budget.
    assert sampled == ["a", "b"] and whole == ["c"]
    # 8.25M over the other half (500k): 16.5, up to one trace in 17.
    assert one_in == 17
    # Nothing left to read whole: the budget's half is still the sample's.
    assert scope._org_sample_plan({"a": 225_000_000}) == ([], ["a"], 450)
    # A field read off the root span has a smaller budget of its own.
    assert scope._org_sample_plan({"a": 750_000}, scope.ORG_EXACT_ROOT_FIELD_SPANS) == (
        [],
        ["a"],
        25,
    )


@pytest.mark.parametrize(
    "n, about",
    [(0, 1), (7, 7), (99, 99), (152, 150), (1_234, 1_200), (987_654, 990_000)],
)
def test_about(n, about):
    assert scope._about(n) == about


# The driver writes an aware time in the server's own zone, with no zone in the
# text, and ClickHouse reads that text as UTC: an aware bound would move the
# window on a server that isn't in UTC.


IST = timezone(timedelta(hours=5, minutes=30))


# Read over some of its hours, a large project had no values at all there: an
# hour sent as 15:30 is no row's hour.


def test_an_org_values_read_out_of_time_is_unavailable(monkeypatch):
    from tracer.services.trajectdb import query_service

    class Service:
        def execute(self, sql, params, **kwargs):
            raise TimeoutError("statement cap")

    monkeypatch.setattr(query_service, "TrajectDbQueryService", Service)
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
