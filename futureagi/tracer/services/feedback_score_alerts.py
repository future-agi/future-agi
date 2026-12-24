"""The numbers of a "Feedback score" alert: the scores on one annotation label.

Scores are Postgres rows (``model_hub.Score``), read here for the alert worker,
the alert graphs, the label picker and the save check alike, by when each score
was given. A label measures one number:

* thumbs: the share of thumbs up, from 0 to 100;
* numeric and star: the average score;
* categorical: the share of the answers that picked the alert's option, from 0
  to 100 (an answer may pick several).

Answers are read as Score analytics reads them (``score_analytics``); one it
cannot read counts for nothing. The averages are made in Postgres, so no
window is too large to answer.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from django.db.models import (
    Avg,
    Case,
    F,
    FloatField,
    Func,
    IntegerField,
    Q,
    StdDev,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Lower, Trim

from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from tracer.models.monitor import SCORE_SOURCE_FILTER_KEY
from tracer.services import score_analytics

THUMBS = AnnotationTypeChoices.THUMBS_UP_DOWN.value
NUMERIC = AnnotationTypeChoices.NUMERIC.value
STAR = AnnotationTypeChoices.STAR.value
CATEGORICAL = AnnotationTypeChoices.CATEGORICAL.value
# A text label has no number to watch.
ALERT_LABEL_TYPES = (THUMBS, NUMERIC, STAR, CATEGORICAL)

SCORE_SOURCES = tuple(source.value for source in ScoreSource)

# What Postgres casts to a float without an error; any other text is no score.
_NUMBER = r"^-?[0-9]{1,15}(\.[0-9]{1,30})?([eE][-+]?[0-9]{1,2})?$"


def alert_labels(project, organization):
    """The project's labels an alert can watch: its own, and any scored on it."""
    return (
        score_analytics._project_label_scope(project, organization)
        .filter(type__in=ALERT_LABEL_TYPES)
        .order_by("name", "id")
    )


def alert_label(project, organization, label_id):
    """The label if an alert of this project can watch it, else None."""
    try:
        label_id = uuid.UUID(str(label_id))
    except ValueError:
        return None
    return alert_labels(project, organization).filter(pk=label_id).first()


def label_options(label) -> list[str]:
    """The options of a categorical label; no other type has any."""
    if label.type != CATEGORICAL:
        return []
    settings = label.settings if isinstance(label.settings, dict) else {}
    return [
        str(option["label"])
        for option in settings.get("options") or []
        if isinstance(option, dict) and option.get("label") not in (None, "")
    ]


def _answer_text(key: str):
    """``value[key]``, or the whole value where it was stored bare, as text."""
    bare = Func(
        F("value"), template="(%(expressions)s #>> '{}')", output_field=TextField()
    )
    return Coalesce(KeyTextTransform(key, "value"), bare, output_field=TextField())


def _with_points(scores, label, option: str | None):
    """``scores`` with ``points``: the number each one adds, NULL for none."""
    if label.type == CATEGORICAL:
        points = Case(
            When(
                Q(value__selected__contains=[option]) | Q(value__selected=option),
                then=Value(100.0),
            ),
            When(
                Q(value__has_key="selected")
                & ~Q(value__selected=[])
                & ~Q(value__selected="")
                & ~Q(value__selected=None),
                then=Value(0.0),
            ),
            default=None,
            output_field=FloatField(),
        )
        return scores.annotate(points=points)
    if label.type == THUMBS:
        scores = scores.annotate(answer=Lower(Trim(_answer_text("value"))))
        points = Case(
            When(answer__in=("up", "true", "1"), then=Value(100.0)),
            When(answer__in=("down", "false", "0"), then=Value(0.0)),
            default=None,
            output_field=FloatField(),
        )
        return scores.annotate(points=points)
    key = "rating" if label.type == STAR else "value"
    scores = scores.annotate(answer=Trim(_answer_text(key)))
    points = Case(
        When(answer__regex=_NUMBER, then=Cast("answer", FloatField())),
        default=None,
        output_field=FloatField(),
    )
    return scores.annotate(points=points)


class FeedbackScores:
    """The reads of one feedback score alert, saved or being previewed."""

    def __init__(self, monitor):
        from tracer.utils.monitor import MonitorConfigError

        self.project = monitor.project
        self.organization = monitor.organization
        self.label = (
            alert_label(self.project, self.organization, monitor.metric)
            if monitor.metric
            else None
        )
        if self.label is None:
            raise MonitorConfigError("Choose a feedback label of this project.")
        self.option = monitor.threshold_metric_value
        if self.label.type == CATEGORICAL and not self.option:
            raise MonitorConfigError("Choose an option of the feedback label.")
        filters = monitor.filters if isinstance(monitor.filters, dict) else {}
        self.source = filters.get(SCORE_SOURCE_FILTER_KEY)

    def _scores(self, start: datetime, end: datetime):
        scores = score_analytics.project_scores(
            self.project,
            self.organization,
            start=start,
            end=end,
            filters={"score_source": self.source},
        ).filter(label=self.label)
        return _with_points(scores, self.label, self.option).filter(
            points__isnull=False
        )

    def value(self, start: datetime, end: datetime) -> float | None:
        """The number for ``[start, end)``; None when nobody scored in it."""
        return self._scores(start, end).aggregate(number=Avg("points"))["number"]  # type: ignore[no-any-return]  # Avg: float or None

    def stats(self, start: datetime, end: datetime) -> tuple[Any, Any]:
        """Mean and standard deviation of the scores in the window."""
        row = self._scores(start, end).aggregate(
            mean=Avg("points"), stddev=StdDev("points")
        )
        return row["mean"], row["stddev"]

    def series(self, start: datetime, end: datetime, seconds: int) -> list[dict]:
        """``{timestamp, value}`` per bucket of ``seconds`` that holds a score.

        Buckets are aligned to the epoch, as those of the ClickHouse metrics.
        """
        epoch_bucket = Func(
            F("created_at"),
            template=f"FLOOR(EXTRACT(EPOCH FROM %(expressions)s) / {int(seconds)})",
            output_field=IntegerField(),
        )
        rows = (
            self._scores(start, end)
            .annotate(bucket=epoch_bucket)
            .order_by()
            .values("bucket")
            .annotate(number=Avg("points"))
            .order_by("bucket")
        )
        return [
            {
                "timestamp": datetime.fromtimestamp(int(row["bucket"]) * seconds, UTC),
                "value": row["number"],
            }
            for row in rows
        ]
