"""Session list score map: numeric annotation values, including 0."""

from typing import Any
from uuid import uuid4

import pytest

from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.services.clickhouse.query_builders.expressions import (
    annotation_numeric_value,
    annotation_numeric_value_expr,
)
from tracer.services.clickhouse.query_builders.filters import (
    build_annotation_value_predicate,
)
from tracer.views.trace_session import TraceSessionView

pytestmark = pytest.mark.django_db


@pytest.fixture
def numeric_label(project) -> AnnotationsLabels:
    return AnnotationsLabels.objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        name=f"quality-{uuid4()}",
        type="numeric",
        settings={"min": 0, "max": 10, "step_size": 1, "display_type": "slider"},
    )


def _session_score(project, label, user, value: Any) -> dict[str, Any]:
    session_id = uuid4()
    Score.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        label=label,
        source_type="trace_session",
        trace_session_id=session_id,
        annotator=user,
        value=value,
    )
    scores = TraceSessionView._fetch_session_scores([session_id], [label])
    return scores[str(session_id)][str(label.id)]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"value": 0}, 0.0),
        ({"value": 5}, 5.0),
        # Same precedence as the session annotation filter.
        ({"rating": None, "value": 0}, None),
        ({"rating": 2, "value": 0}, 2.0),
        ({"value": True}, None),
        ({"value": 10**400}, None),
        (0, 0.0),
        (7, 7.0),
    ],
)
def test_numeric_session_score_display(project, numeric_label, user, value, expected):
    entry = _session_score(project, numeric_label, user, value)

    assert entry["score"] == expected
    assert entry["annotators"][str(user.id)]["score"] == expected
    if isinstance(value, dict):
        assert annotation_numeric_value(value) == expected


def test_session_annotation_filter_reads_the_displayed_number():
    params: dict[str, Any] = {}

    def bind(prefix: str, value: Any) -> str:
        params[prefix] = value
        return prefix

    sql = build_annotation_value_predicate("number", "equals", 0, bind=bind)

    # Same rating-then-value read as the display helper.
    assert annotation_numeric_value_expr("s") in sql
    # Bool/null payloads are outside the filter's domain; the display shows None.
    assert "IN ('Int64', 'UInt64', 'Double')" in sql
    assert annotation_numeric_value({"value": True}) is None
    assert annotation_numeric_value({"rating": None, "value": 0}) is None
    assert params == {"ann": 0.0}
