"""The cells of the Trace, Span and Session lists hold the answers that the
Annotation scores page counts, in every shape an answer is stored in, and
nothing for a stored value that holds none."""

import json
from types import SimpleNamespace

import pytest

from model_hub.models.score import Score
from tracer.services.clickhouse.query_builders.span_list import SpanListQueryBuilder
from tracer.services.clickhouse.query_builders.trace_list import TraceListQueryBuilder
from tracer.tests.test_score_filter import SHAPES
from tracer.views import trace as trace_views
from tracer.views import trace_session as session_views

pytestmark = pytest.mark.unit

ASHA = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
BEN = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
LABEL = "label"
TYPES = pytest.mark.parametrize("types", SHAPES, ids="-".join)


def stored_score(value, *, on="item-0", annotator_id=ASHA, label_type="text"):
    names = {ASHA: "Asha", BEN: "Ben"}
    return SimpleNamespace(
        tracer_project_id="project",
        trace_id=on,
        observation_span_id=None,
        trace_session_id=on,
        label_id=LABEL,
        label=SimpleNamespace(id=LABEL, type=label_type),
        annotator_id=annotator_id,
        annotator=(
            SimpleNamespace(name=names[annotator_id], email="")
            if annotator_id
            else None
        ),
        value=value,
    )


class _Scores(list):
    def filter(self, *_args, **_kwargs):
        return self

    def select_related(self, *_args):
        return self

    def order_by(self, *_args):
        return self


def trace_rows(monkeypatch, scores, label_type):
    monkeypatch.setattr(Score, "no_workspace_objects", _Scores(scores))
    return trace_views._build_annotation_map_from_scores_pg(
        [score.trace_id for score in scores], [LABEL], {LABEL: label_type}
    )


def clickhouse_trace_rows(monkeypatch, scores, label_type):
    rows = [
        {
            "trace_id": score.trace_id,
            "label_id": LABEL,
            "value": json.dumps(score.value),
            "annotator_id": score.annotator_id,
        }
        for score in scores
    ]
    monkeypatch.setattr(
        trace_views,
        "AnalyticsQueryService",
        lambda: SimpleNamespace(
            execute_ch_query=lambda *_args: SimpleNamespace(data=rows)
        ),
    )
    people = SimpleNamespace(
        filter=lambda **_kwargs: SimpleNamespace(
            values=lambda *_args: [{"id": ASHA, "name": "Asha", "email": ""}]
        )
    )
    monkeypatch.setattr("accounts.models.user.User.objects", people)
    return trace_views._build_annotation_map_from_scores_ch(
        [score.trace_id for score in scores], [LABEL], {LABEL: label_type}
    )


def session_rows(monkeypatch, scores, _label_type):
    monkeypatch.setattr(session_views.Score, "objects", _Scores(scores))
    return session_views.TraceSessionView._fetch_session_scores(
        [score.trace_session_id for score in scores], [scores[0].label]
    )


def as_the_page_says(cell, label_type):
    """One person's cell of a trace or session as ``parse_value`` answers."""
    said = cell.get("score", cell.get("value"))
    if label_type == "thumbs_up_down":
        return {100.0: ("up",), 0.0: ("down",)}.get(said, (said,))
    return tuple(said) if isinstance(said, list) else said


def in_any_order(answer):
    return sorted(answer) if isinstance(answer, tuple) else answer


@TYPES
@pytest.mark.parametrize("rows", [trace_rows, clickhouse_trace_rows, session_rows])
def test_a_persons_cell_holds_the_answer_in_every_stored_shape(
    monkeypatch, rows, types
):
    label_type, _ = types
    scores = [
        stored_score(value, on=f"item-{index}", label_type=label_type)
        for index, (value, _) in enumerate(SHAPES[types])
    ]
    found = rows(monkeypatch, scores, label_type)
    for index, (value, answer) in enumerate(SHAPES[types]):
        entry = found.get(f"item-{index}", {}).get(LABEL)
        if answer is None:
            assert entry is None, value
            continue
        said = as_the_page_says(entry["annotators"][ASHA], label_type)
        assert in_any_order(said) == in_any_order(answer), value


@TYPES
@pytest.mark.parametrize("builder", [TraceListQueryBuilder, SpanListQueryBuilder])
def test_a_single_value_holds_the_answer_in_every_stored_shape(builder, types):
    label_type, _ = types
    rows = [
        {
            "trace_id": f"item-{index}",
            "observation_span_id": f"item-{index}",
            "label_id": LABEL,
            "value": json.dumps(value),
        }
        for index, (value, _) in enumerate(SHAPES[types])
    ]
    found = builder.pivot_annotation_results(rows, {LABEL: label_type.upper()})
    for index, (value, answer) in enumerate(SHAPES[types]):
        cell = found.get(f"item-{index}", {}).get(LABEL)
        if label_type == "thumbs_up_down" and answer:
            answer = answer == ("up",)
        assert cell == (list(answer) if isinstance(answer, tuple) else answer), value


@pytest.mark.parametrize("builder", [TraceListQueryBuilder, SpanListQueryBuilder])
def test_a_value_without_an_answer_leaves_the_answer_beside_it(builder):
    rows = [
        {
            "trace_id": "item",
            "observation_span_id": "item",
            "label_id": LABEL,
            "value": json.dumps(value),
        }
        for value in ({"value": "Too long"}, {"text": " "})
    ]
    found = builder.pivot_annotation_results(rows, {LABEL: "text"})
    assert found == {"item": {LABEL: "Too long"}}


def test_a_session_shows_the_latest_score_that_holds_an_answer(monkeypatch):
    # They are read from the latest to the first.
    scores = [
        stored_score({"value": "good"}, label_type="star"),
        stored_score({"value": 4.0}, annotator_id=BEN, label_type="star"),
        stored_score({"rating": 2}, annotator_id=None, label_type="star"),
    ]
    entry = session_rows(monkeypatch, scores, "star")["item-0"][LABEL]
    assert entry["score"] == 4
    assert list(entry["annotators"]) == [BEN]


@pytest.mark.parametrize("rows", [trace_rows, clickhouse_trace_rows])
@pytest.mark.parametrize(
    "label_type,values,average",
    [("star", (1, 2, 2), 5 / 3), ("numeric", (0.7,), 0.7)],
)
def test_a_trace_shows_the_whole_average_and_of_how_many_answers(
    monkeypatch, rows, label_type, values, average
):
    scores = [stored_score({"value": one}, label_type=label_type) for one in values]
    entry = rows(monkeypatch, scores, label_type)["item-0"][LABEL]
    assert entry["score"] == pytest.approx(average)
    assert entry["count"] == len(values)
    assert not [key for key in entry if key.startswith("_")]


@pytest.mark.parametrize("rows", [trace_rows, clickhouse_trace_rows])
@pytest.mark.parametrize(
    "label_type,value,cell",
    [
        ("text", {"value": "Too long"}, {"value": "Too long"}),
        ("star", {"value": 1.0}, {"score": 1.0}),
        ("thumbs_up_down", {"value": "True"}, {"score": 100.0}),
        ("categorical", {"selected": "Correct"}, {"value": ["Correct"]}),
    ],
)
def test_an_answer_that_names_nobody_stands_in_the_column_for_nobody(
    monkeypatch, rows, label_type, value, cell
):
    """The columns of a label are made of all who scored it, and one of them is
    for the scores of end users, which name nobody: its key is "None"."""
    scores = [stored_score(value, annotator_id=None, label_type=label_type)]
    entry = rows(monkeypatch, scores, label_type)["item-0"][LABEL]
    assert entry["annotators"] == {
        "None": {"user_id": "None", "user_name": "Unknown", **cell}
    }
