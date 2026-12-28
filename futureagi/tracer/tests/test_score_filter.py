"""The ANNOTATION filter type ``score``: one score, by all its parts at once.

A number on the Annotation scores page opens the list behind it with this
filter, so the list must hold exactly the rows that were counted.
"""

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest
from rest_framework import serializers

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.serializers.filters import FilterItemField, FilterListField
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    UnsupportedFilterShapeError,
)
from tracer.services.clickhouse.query_builders.span_list import SpanListQueryBuilder
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.score_details import parse_value
from tracer.tests.test_annotation_value_predicate_parity import predicate
from tracer.tests.test_relational_filter_native import (
    _drop_legacy_ch_spans_mvs,  # noqa: F401 -- disable external integration DDL
    _ensure_test_score_tenant_column,  # noqa: F401
    offline_only,  # noqa: F401
)
from tracer.tests.test_span_physical_identity_latest import PROJECT, START
from tracer.tests.test_span_physical_identity_latest import engine as engine
from tracer.tests.test_span_score_physical_identity import LABEL
from tracer.tests.test_span_score_physical_identity import (
    scored_engine as scored_engine,
)
from tracer.utils.filters import FilterEngine
from tracer.utils.score_filter import parse_score_filter_value

pytestmark = pytest.mark.unit

ASHA = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
BEN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
NOON = datetime(2026, 11, 3, 12, tzinfo=UTC)


def score_leaf(value, op="equals", col_type="ANNOTATION"):
    return {
        "column_id": LABEL,
        "display_name": "stars",
        "filter_config": {
            "col_type": col_type,
            "filter_type": "score",
            "filter_op": op,
            "filter_value": value,
        },
    }


def number(op, value):
    return {"filter_type": "number", "filter_op": op, "filter_value": value}


ONE_STAR = [number("greater_than_or_equal", 0.5), number("less_than", 1.5)]


# ── what is accepted ────────────────────────────────────────────────────────


def test_every_part_is_typed():
    parsed = parse_score_filter_value(
        {
            "answer": ONE_STAR,
            "scored_from": "2026-11-03T17:30:00+05:30",
            "scored_to": "2026-11-04T00:00:00Z",
            "source_type": "trace",
            "score_source": "human",
            "annotator_id": ASHA.upper(),
        }
    )
    assert parsed["scored_from"] == NOON
    assert parsed["annotator_id"] == ASHA
    assert parsed["answer"] == ONE_STAR
    assert parse_score_filter_value({"annotator_id": None}) == {"annotator_id": None}


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        [],
        "up",
        {"unknown": 1},
        {"answer": []},
        {"answer": [number("equals", 1)] * 3},
        {"answer": [{"filter_type": "score", "filter_op": "equals"}]},
        {"answer": [number("is_null", None)]},
        {"answer": [number("is_not_null", 1)]},
        {"answer": [number("equals", [1])]},
        {"answer": [number("between", [1])]},
        {"answer": [{**number("equals", 1), "extra": 1}]},
        {"scored_from": "yesterday"},
        {"scored_from": "2026-11-03T12:00:00"},
        {"scored_from": "2026-11-03T12:00:00Z", "scored_to": "2026-11-03T12:00:00Z"},
        {"source_type": "dataset_row"},
        {"score_source": "robot"},
        {"annotator_id": "asha"},
    ],
)
def test_anything_else_is_refused_and_matches_nothing(value):
    with pytest.raises(ValueError):
        parse_score_filter_value(value)
    with pytest.raises(serializers.ValidationError):
        FilterItemField().run_validation(score_leaf(value))
    for route in ("base", "v2"):
        assert predicate(route, "trace", score_leaf(value))[0] == "0 = 1"
    with pytest.raises(UnsupportedFilterShapeError):
        predicate("graph", "trace", score_leaf(value))


def test_the_public_filter_list_takes_it_for_annotations_only():
    item = score_leaf({"answer": ONE_STAR, "source_type": "trace"})
    [validated] = FilterListField().run_validation([item])
    assert (
        validated["filter_config"]["filter_value"]
        == item["filter_config"]["filter_value"]
    )
    for col_type in ("SYSTEM_METRIC", "SPAN_ATTRIBUTE", "EVAL_METRIC"):
        with pytest.raises(serializers.ValidationError):
            FilterItemField().run_validation(
                score_leaf({"source_type": "trace"}, col_type=col_type)
            )
    with pytest.raises(serializers.ValidationError):
        FilterItemField().run_validation(
            score_leaf({"source_type": "trace"}, op="not_equals")
        )


# ── what it matches, in ClickHouse ──────────────────────────────────────────


def trace_id(name):
    return str(uuid5(NAMESPACE_URL, "score-filter-" + name))


@pytest.fixture
def scores(scored_engine):  # noqa: F811 -- pytest fixture injection
    execute, insert_span, insert_score = scored_engine
    for column in ("source_type", "score_source"):
        execute(f"ALTER TABLE model_hub_score ADD COLUMN {column} String")
    numbers = iter(range(1000))

    def trace(name, *given):
        """A trace of a root and one child, and the scores given to it."""
        insert_span(id=name, trace_id=trace_id(name), parent_span_id=None)
        insert_span(id=f"{name}-child", trace_id=trace_id(name), parent_span_id=name)
        for score in given:
            on_span = score.pop("on_span", False)
            insert_score(
                **{
                    "id": f"score-{next(numbers)}",
                    "trace_id": trace_id(name),
                    "observation_span_id": f"{name}-child" if on_span else None,
                    "source_type": "observation_span" if on_span else "trace",
                    "score_source": "human",
                    "annotator_id": ASHA,
                    "created_at": NOON,
                    **score,
                    "value": json.dumps(score["value"]),
                }
            )

    def found(value, *, route="v2", mode="trace"):
        sql, params = predicate(route, mode, score_leaf(value))
        rows = execute(
            f"SELECT id FROM spans FINAL WHERE is_deleted = 0 AND ({sql})", params
        )
        return {
            row["id"]
            for row in rows
            if mode == "span" or not row["id"].endswith("-child")
        }

    return trace, found


@pytest.mark.parametrize("route", ["base", "v2", "graph"])
@pytest.mark.parametrize("scored_engine", ["Nullable(UUID)"], indirect=True)
def test_one_score_must_meet_every_part(scores, route):
    trace, found = scores
    # Asha gave one star; Ben gave five. No one star came from Ben.
    trace(
        "split",
        {"value": {"rating": 1}},
        {"value": {"rating": 5}, "annotator_id": BEN},
    )
    trace("ben-one", {"value": {"rating": 1}, "annotator_id": BEN})
    trace("users-one", {"value": {"rating": 1}, "score_source": "end_user"})
    trace("nobody-one", {"value": {"rating": 1}, "annotator_id": None})
    trace("five", {"value": {"rating": 5}})
    trace("unscored")
    everyone = {"split", "ben-one", "users-one", "nobody-one"}
    assert found({"answer": ONE_STAR}, route=route) == everyone
    assert found({"answer": ONE_STAR, "annotator_id": BEN}, route=route) == {"ben-one"}
    assert found({"answer": ONE_STAR, "score_source": "end_user"}, route=route) == {
        "users-one"
    }
    assert found({"answer": ONE_STAR, "annotator_id": None}, route=route) == {
        "nobody-one"
    }
    assert found({"annotator_id": BEN}, route=route) == {"split", "ben-one"}


@pytest.mark.parametrize("route", ["base", "v2", "graph"])
@pytest.mark.parametrize("scored_engine", ["Nullable(UUID)"], indirect=True)
def test_the_time_is_when_the_score_was_given(scores, route):
    trace, found = scores
    instant = timedelta(microseconds=1)
    for name, at in {
        "just-before": NOON - instant,
        "on-start": NOON,
        "just-inside": NOON + timedelta(hours=1) - instant,
        "on-end": NOON + timedelta(hours=1),
    }.items():
        trace(name, {"value": {"rating": 3}, "created_at": at})
    window = {
        "scored_from": NOON.isoformat(),
        "scored_to": (NOON + timedelta(hours=1)).isoformat(),
    }
    assert found(window, route=route) == {"on-start", "just-inside"}
    # Two scores, one inside the hour and one of five stars, are not one score
    # of five stars inside the hour.
    trace(
        "mixed",
        {"value": {"rating": 2}},
        {"value": {"rating": 5}, "created_at": NOON + timedelta(days=2)},
    )
    assert "mixed" in found(window, route=route)
    assert found({**window, "answer": [number("equals", 5)]}, route=route) == set()


@pytest.mark.parametrize("scored_engine", ["Nullable(UUID)"], indirect=True)
def test_what_was_scored_is_the_trace_or_its_span(scores):
    trace, found = scores
    trace("on-trace", {"value": {"rating": 1}})
    trace("on-span", {"value": {"rating": 1}, "on_span": True})
    # The trace list shows a trace for a score on its span; a count of scored
    # traces does not.
    assert found({"answer": ONE_STAR}) == {"on-trace", "on-span"}
    assert found({"answer": ONE_STAR, "source_type": "trace"}) == {"on-trace"}
    spans = {"answer": ONE_STAR, "source_type": "observation_span"}
    assert found(spans, mode="span", route="base") == {"on-span-child"}


@pytest.mark.parametrize("scored_engine", ["Nullable(UUID)"], indirect=True)
@pytest.mark.parametrize(
    "answer,expected",
    [
        ({"filter_type": "thumbs", "filter_op": "equals", "filter_value": "up"}, "up"),
        (
            {
                "filter_type": "categorical",
                "filter_op": "equals",
                "filter_value": "Correct, mostly",
            },
            "category",
        ),
        (
            {"filter_type": "text", "filter_op": "contains", "filter_value": "refund"},
            "text",
        ),
    ],
)
def test_the_other_kinds_of_answer(scores, answer, expected):
    trace, found = scores
    trace("up", {"value": {"value": "up"}})
    trace("down", {"value": {"value": "down"}})
    trace("category", {"value": {"selected": ["Correct, mostly", "Long"]}})
    trace("text", {"value": {"text": "No refund date"}})
    assert found({"answer": [answer]}) == {expected}


# What a stored value is an answer of, by the type of the answer: as the forms
# write it, as the API, older writers and end users leave it, and what is none.
NUMBERS = [
    ({"rating": 4}, 4),
    ({"rating": "4"}, 4),
    ({"value": 4.0}, 4),
    ({"value": " 4 "}, 4),
    ({"score": 4}, 4),
    (4, 4),
    ("4", 4),
    ({"rating": 2.5, "value": 4}, 2.5),
    *(
        (nothing, None)
        for nothing in (
            {"rating": None, "value": 4},
            {"rating": True},
            {"value": "good"},
            {"value": "nan"},
            {"value": ""},
            {"value": [4]},
            {"value": {"value": 4}},
            {"other": 4},
            {},
            None,
            False,
        )
    ),
]
SHAPES = {
    ("star", "number"): NUMBERS,
    ("numeric", "number"): NUMBERS,
    ("thumbs_up_down", "thumbs"): [
        ({"value": "up"}, ("up",)),
        ({"value": "Down"}, ("down",)),
        ({"value": "True"}, ("up",)),
        ({"value": " false "}, ("down",)),
        ({"value": True}, ("up",)),
        ({"value": False}, ("down",)),
        ({"value": "0"}, ("down",)),
        ("up", ("up",)),
        (False, ("down",)),
        *(
            (nothing, None)
            for nothing in (
                {"value": 1},
                {"value": "yes"},
                {"value": ""},
                {"value": None},
                {"selected": ["up"]},
                {},
            )
        ),
    ],
    ("categorical", "categorical"): [
        ({"selected": ["Correct", "Long"]}, ("Correct", "Long")),
        ({"selected": "Correct"}, ("Correct",)),
        (["Long"], ("Long",)),
        ("Correct", ("Correct",)),
        ({"selected": [1]}, ("1",)),
        ({"selected": ["Correct, mostly"]}, ("Correct, mostly",)),
        ({"selected": ["Thumbs up"]}, ("Thumbs up",)),
        *(
            (nothing, None)
            for nothing in (
                {"selected": []},
                {"selected": [" "]},
                {"selected": ""},
                {"selected": None},
                {"value": "Correct"},
                {"value": "up"},
                {},
                5,
            )
        ),
    ],
    ("text", "text"): [
        ({"text": "Too long"}, "Too long"),
        ({"value": "Too long"}, "Too long"),
        ("Too long", "Too long"),
        ({"text": "No date", "value": "Too long"}, "No date"),
        *(
            (nothing, None)
            for nothing in (
                {"text": None, "value": "Too long"},
                {"text": 5},
                {"text": " \n"},
                {"value": ""},
                {"other": "Too long"},
                ["Too long"],
                {},
            )
        ),
    ],
}


@pytest.mark.parametrize("scored_engine", ["Nullable(UUID)"], indirect=True)
@pytest.mark.parametrize("types", SHAPES, ids="-".join)
def test_a_list_holds_every_stored_shape_that_the_page_counts(scores, types):
    trace, found = scores
    label_type, filter_type = types
    label = SimpleNamespace(type=label_type)
    names = defaultdict(set)
    for index, (stored, answer) in enumerate(SHAPES[types]):
        assert parse_value(label, stored) == answer, stored
        trace(f"shape-{index}", {"value": stored})
        if answer is not None:
            for value in answer if isinstance(answer, tuple) else [answer]:
                names[value].add(f"shape-{index}")

    def listed(op, **value):
        asked = {"filter_type": filter_type, "filter_op": op, **value}
        return found({"answer": [asked], "source_type": "trace"})

    # The whole, and each answer.
    assert listed("is_not_null") == set().union(*names.values())
    for value, expected in names.items():
        assert listed("equals", filter_value=value) == expected, value


# ── the lists that read it ──────────────────────────────────────────────────


def test_the_trace_and_span_lists_start_from_the_scores():
    """As for the other per-label filters: the few scored traces are looked
    up, the traces of the range are not walked."""
    start = datetime(2025, 9, 5, tzinfo=UTC)
    item = score_leaf({"answer": ONE_STAR, "source_type": "trace"})
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                start.isoformat(),
                (start + timedelta(days=365)).isoformat(),
            ],
        },
    }
    traces = TraceListQueryBuilderV2(project_id=PROJECT, filters=[window, item])
    assert traces._positive_relational_seed_filter() == item
    predicate_sql, params = traces._positive_relational_seed()
    assert "model_hub_score" in predicate_sql
    assert "trace" in params.values()
    assert (
        SpanListQueryBuilder(
            project_id=PROJECT, filters=[window, item]
        )._positive_annotation_seed_filter()
        == item
    )


def topic_leaf(value, op="equals"):
    return {
        "column_id": "topic",
        "filter_config": {
            "col_type": "SPAN_ATTRIBUTE",
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def trace_seed(*items, days=1):
    """The statement that finds the traces the Trace list looks at."""
    start, end = START - timedelta(days=days), START + timedelta(days=days)
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }
    builder = TraceListQueryBuilderV2(project_id=PROJECT, filters=[window, *items])
    return builder.build_filter_candidate_seed_page(
        slice_start=start, slice_end=end, limit=50
    )


@pytest.mark.parametrize("scored_engine", ["Nullable(UUID)"], indirect=True)
def test_the_trace_list_of_a_group_looks_only_at_its_traces(scored_engine):  # noqa: F811
    """A score and one value of an attribute: of the scored traces those that
    never carried the value are not classified ten by ten."""
    execute, insert_span, insert_score = scored_engine
    for column in ("source_type", "score_source"):
        execute(f"ALTER TABLE model_hub_score ADD COLUMN {column} String")

    def trace(name, topic, *, is_scored=True, later=timedelta(0), **child):
        insert_span(id=name, trace_id=trace_id(name), parent_span_id=None)
        insert_span(
            id=f"{name}-child",
            trace_id=trace_id(name),
            parent_span_id=name,
            start_time=START + later,
            attrs_string={"topic": topic},
            **child,
        )
        if is_scored:
            insert_score(
                id=f"score-{name}",
                trace_id=trace_id(name),
                source_type="trace",
                score_source="human",
                created_at=NOON,
                value=json.dumps({"rating": 1}),
            )

    trace("delivery", "Delivery")
    trace("lower-case", "delivery")
    trace("refunds", "Refunds")
    trace("unscored", "Delivery", is_scored=False)
    # The attribute came long after the trace began.
    trace("long", "Delivery", later=timedelta(days=9))
    # Corrected since: the classifier decides by the latest version.
    trace("corrected", "Delivery")
    insert_span(
        id="corrected-child",
        trace_id=trace_id("corrected"),
        parent_span_id="corrected",
        attrs_string={"topic": "Refunds"},
        _version=9,
    )
    score = score_leaf({"answer": ONE_STAR, "source_type": "trace"})

    def names(*items):
        found = {row["trace_id"] for row in execute(*trace_seed(*items))}
        every = ("delivery", "lower-case", "refunds", "unscored", "long", "corrected")
        return {name for name in every if trace_id(name) in found}

    group = {"delivery", "lower-case", "long", "corrected"}
    assert names(score, topic_leaf("Delivery")) == group
    assert names(score) == group | {"refunds"}


def test_the_reader_of_the_trace_list_starts_from_that_statement():
    """An attribute alone has a probe of its own, after which every trace of
    the range is walked; with a score beside it the scored ones are."""
    start = datetime(2025, 9, 5, tzinfo=UTC)
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                start.isoformat(),
                (start + timedelta(days=30)).isoformat(),
            ],
        },
    }

    class Store:
        supports_per_query_read_settings = True

        def __init__(self):
            self.read = []

        def execute_ch_query(self, sql, params=None, **_):
            self.read.append((sql, params))
            return QueryResult([], 0, "clickhouse", 0.0)

    def first_read(*items):
        filters = [window, *items]
        store = Store()
        read_bounded_filter_page(
            builder=ObserveTraceListQueryBuilderV2(
                project_id=PROJECT, filters=filters, page_size=25
            ),
            analytics=store,
            filters=filters,
            key_field="trace_id",
            page_number=0,
            page_size=25,
            deadline_ms=9_000,
        )
        return store.read[0]

    score = score_leaf({"answer": ONE_STAR, "source_type": "trace"})
    sql, params = first_read(score, topic_leaf("Delivery"))
    assert "model_hub_score" in sql
    assert "scored_attribute_start_us" in params
    sql, params = first_read(topic_leaf("Delivery"))
    assert "model_hub_score" not in sql
    assert "scored_attribute_start_us" not in params


def test_only_a_score_filter_is_narrowed_by_the_attributes():
    """The other lists keep the statement they had."""

    def is_narrowed(*items):
        _, params = trace_seed(*items, days=15)
        return "scored_attribute_start_us" in params

    score = score_leaf({"answer": ONE_STAR, "source_type": "trace"})
    assert is_narrowed(score, topic_leaf("Delivery"))
    assert not is_narrowed(score)
    # A trace without the value has no span to find it by.
    assert not is_narrowed(score, topic_leaf("Delivery", op="not_equals"))
    rating = score_leaf(4)
    rating["filter_config"]["filter_type"] = "number"
    assert not is_narrowed(rating, topic_leaf("Delivery"))


def session_list(value, days=1, **changes):
    """The Sessions list's builder, over ``days`` before and after START."""
    start, end = START - timedelta(days=days), START + timedelta(days=days)
    window = {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }
    return SessionListQueryBuilderV2(
        **{
            "project_id": PROJECT,
            "filters": [window, score_leaf(value)],
            "bounded_internal_scan": True,
            **changes,
        }
    )


def session_seed(value, **changes):
    """The statement that finds the sessions the Sessions list looks at."""
    return session_list(value, **changes).build_filter_seed_page(
        slice_start=START - timedelta(days=1),
        slice_end=START + timedelta(days=1),
        limit=50,
    )


def test_the_session_list_looks_only_at_the_scored_sessions(scored_engine):  # noqa: F811
    """A Score names its session, by its own id or by one it was merged with;
    the others of the range are not classified one by one."""
    execute, insert_span, insert_score = scored_engine
    for table in ("spans", "model_hub_score"):
        execute(f"ALTER TABLE {table} ADD COLUMN trace_session_id Nullable(UUID)")
    execute("ALTER TABLE spans ADD COLUMN _peerdb_is_deleted UInt8 ALIAS is_deleted")
    for column in ("source_type", "score_source"):
        execute(f"ALTER TABLE model_hub_score ADD COLUMN {column} String")
    execute(
        "CREATE TABLE trace_session_id_remap (old_id UUID, new_id UUID) "
        "ENGINE = MergeTree ORDER BY old_id"
    )
    names = ("one", "old", "new", "sibling", "five", "by-trace", "unscored")
    ids = {name: trace_id(f"session-{name}") for name in names}
    for old in ("old", "sibling"):
        execute(
            "INSERT INTO trace_session_id_remap VALUES (%(old)s, %(new)s)",
            {"old": ids[old], "new": ids["new"]},
        )
    for name in names:
        insert_span(
            id=name,
            trace_id=trace_id(name),
            parent_span_id=None,
            trace_session_id=ids[name],
        )

    def score(name, rating, source_type="trace_session"):
        insert_score(
            id=f"score-{name}",
            trace_id=None,
            trace_session_id=ids[name],
            source_type=source_type,
            score_source="human",
            created_at=NOON,
            value=json.dumps({"rating": rating}),
        )

    score("one", 1)
    score("old", 1)
    score("five", 5)
    score("by-trace", 1, source_type="trace")
    found = execute(*session_seed({"answer": ONE_STAR, "source_type": "trace_session"}))
    # The merged session is found by each of its ids.
    assert {row["session_id"] for row in found} == {
        ids[name] for name in ("one", "old", "new", "sibling")
    }


def test_sessions_named_by_their_scores_are_found_in_one_slice():
    """A handful of sessions over months are looked for once; every other list
    still begins with its last day."""
    scored = {"answer": ONE_STAR, "source_type": "trace_session"}
    month = session_list(scored, days=15)
    assert month.recommended_filter_initial_slice_width() == timedelta(days=30)
    for value, changes in (
        ({"answer": ONE_STAR}, {}),
        ({**scored, "annotator_id": "asha"}, {}),
        (scored, {"project_id": None, "project_ids": [PROJECT]}),
    ):
        width = session_list(
            value, days=15, **changes
        ).recommended_filter_initial_slice_width()
        assert width in (None, timedelta(days=1))


def test_other_session_reads_keep_their_seed():
    """Scores of traces and spans say nothing about the session's id, a sample
    is drawn from all sessions, and a read of several projects has no one."""
    scored = {"answer": ONE_STAR, "source_type": "trace_session"}
    assert "model_hub_score" in session_seed(scored)[0]
    assert "model_hub_score" not in session_seed({"answer": ONE_STAR})[0]
    # One that cannot be read is left to the classifier, which matches nothing.
    unread = {**scored, "annotator_id": "asha"}
    sql, params = session_seed(unread)
    assert "model_hub_score" not in sql
    assert not [name for name in params if name.startswith("seed_score")]
    assert (
        "model_hub_score"
        not in session_seed(scored, project_id=None, project_ids=[PROJECT])[0]
    )


def test_the_lists_that_cannot_read_it_match_nothing():
    """The Postgres lists hold a roll-up per label, without the time or the
    source of a score. They answer with no rows, never with every row."""
    conditions, _ = FilterEngine.get_filter_conditions_for_voice_call_annotations(
        [score_leaf({"source_type": "trace"})]
    )
    assert ("pk__in", []) in conditions.children
