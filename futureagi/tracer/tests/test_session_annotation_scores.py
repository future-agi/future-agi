"""Session list score shape for categorical vs numeric labels."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tracer.views import trace_session as module
from tracer.views.trace_session import TraceSessionView

pytestmark = pytest.mark.unit


class _Scores(list):
    def select_related(self, *_args):
        return self

    def order_by(self, *_args):
        return self


def _score(label, value, annotator):
    return SimpleNamespace(
        trace_session_id="sess-1",
        label_id=label.id,
        label=label,
        value=value,
        annotator=SimpleNamespace(name=annotator, email=f"{annotator}@x.test"),
        annotator_id=annotator,
    )


def _fetch(scores, labels):
    with patch.object(module.Score.objects, "filter", return_value=_Scores(scores)):
        return TraceSessionView._fetch_session_scores(["sess-1"], labels)


def test_categorical_score_is_a_per_choice_count_map():
    label = SimpleNamespace(id="cat", type="categorical")
    result = _fetch(
        [
            _score(label, {"selected": ["A"]}, "ann1"),
            _score(label, {"selected": ["A", "B"]}, "ann2"),
        ],
        [label],
    )
    entry = result["sess-1"]["cat"]
    assert entry["score"] == {"A": 2, "B": 1}
    assert entry["annotators"]["ann1"]["score"] == ["A"]
    assert entry["annotators"]["ann2"]["score"] == ["A", "B"]


def test_single_categorical_selection_is_a_count_map_not_an_array():
    label = SimpleNamespace(id="cat", type="categorical")
    result = _fetch([_score(label, {"selected": ["A"]}, "ann1")], [label])
    assert result["sess-1"]["cat"]["score"] == {"A": 1}


def test_numeric_score_still_returns_the_latest_value():
    label = SimpleNamespace(id="num", type="numeric")
    result = _fetch(
        [
            _score(label, {"value": 7}, "ann1"),
            _score(label, {"value": 3}, "ann2"),
        ],
        [label],
    )
    assert result["sess-1"]["num"]["score"] == 7.0
