"""Where a score differs: its result by the attributes of the scored traces.

An average over a project can stand still while one topic falls and the others
rise. This sets every value of every attribute that sorts the traces (a topic, a
model, a customer plan) against the rest of the answers, now and in the period
before, and names what chance does not explain, however many values were tried.

Reads for one request: the score's rows of the range and of the period before
(each at most ``SCORE_ANALYTICS_MAX_ROWS``), and two bounded ClickHouse reads by
trace id for at most ``MAX_TRACES`` traces: when the first one began, and their
attributes. It is a request of its own, so the page does not wait for it.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from model_hub.models.choices import AnnotationTypeChoices
from tracer.services import score_analytics as base
from tracer.services import score_details as details
from tracer.services.clickhouse.span_attribute_lookups import (
    TraceAttributesUnavailable,
    TraceProperty,
    properties_of_traces,
)
from tracer.services.score_stats import (
    MIN_ANSWERS_TO_COMPARE,
    chance_of_gap,
    chance_of_shift,
    is_unlikely,
)

# The attributes of at most so many scored traces are read. Where both periods
# hold more, the period before is left out; where the range alone does, its
# newest are sorted, and the answer says since when.
MAX_TRACES = 5_000
# Attributes and values of one that are listed, those that stand out first.
MAX_KEYS = 6
MAX_VALUES = 12


@dataclass(slots=True)
class _Group:
    """The answers of some traces in one period: per trace, as numbers."""

    traces: list[list[float]]

    @property
    def n(self) -> int:
        return sum(len(values) for values in self.traces)

    @property
    def mean(self) -> float | None:
        mean: float | None = base.stats.numeric_mean(
            [value for values in self.traces for value in values]
        )
        return mean

    @property
    def can_be_compared(self) -> bool:
        return (
            self.n >= MIN_ANSWERS_TO_COMPARE
            and len(self.traces) >= MIN_ANSWERS_TO_COMPARE
        )


def _numbers(
    label: Any, category: str | None, answers: Iterable[details.Answer]
) -> dict[str, list[float]]:
    """The answers of each trace as numbers: the value, or whether it holds
    ``category``. What was said of a session belongs to no single trace."""
    numeric = base.kind_of(label.type) == "numeric"
    grouped: dict[str, list[float]] = defaultdict(list)
    for answer in answers:
        if answer.source_type == "trace_session" or not answer.trace_id:
            continue
        value = answer.value if numeric else float(category in answer.value)
        grouped[answer.trace_id].append(value)
    return grouped


def _sorted_out(
    numbers: Mapping[str, list[float]], traces: frozenset[str]
) -> tuple[_Group, _Group]:
    """The answers about ``traces``, and all others."""
    inside: list[list[float]] = []
    outside: list[list[float]] = []
    for trace_id, values in numbers.items():
        (inside if trace_id in traces else outside).append(values)
    return _Group(inside), _Group(outside)


def _period(group: _Group) -> dict[str, Any] | None:
    return {"n": group.n, "value": group.mean} if group.n else None


def sort_by(
    properties: Sequence[TraceProperty],
    now: Mapping[str, list[float]],
    before: Mapping[str, list[float]],
) -> dict[str, Any]:
    """``now`` and ``before`` hold the answers of each trace. Each value that
    enough answers have is asked two things: whether its result differs from
    that of all other answers, and whether it moved otherwise than they did.
    What chance would give once in a hundred such pages is no finding."""
    seen: set[frozenset[str]] = set()
    asked: list[dict[str, Any]] = []
    for prop in properties:
        for value, traces in prop.values.items():
            scored = traces & (now.keys() | before.keys())
            # Two attributes that sort the same traces are one.
            if scored in seen:
                continue
            seen.add(frozenset(scored))
            inside, outside = _sorted_out(now, traces)
            if not inside.can_be_compared or not outside.can_be_compared:
                continue
            was_inside, was_outside = _sorted_out(before, traces)
            had_both = was_inside.can_be_compared and was_outside.can_be_compared
            asked.append(
                {
                    "key": prop.key,
                    "value": value,
                    "traces": traces,
                    "now": _period(inside),
                    "before": _period(was_inside),
                    "rest": _period(outside),
                    "rest_before": _period(was_outside),
                    "gap": chance_of_gap(inside.traces, outside.traces),
                    "shift": chance_of_shift(
                        inside.traces,
                        was_inside.traces,
                        outside.traces,
                        was_outside.traces,
                    )
                    if had_both
                    else None,
                }
            )
    tried = sum((one["gap"] is not None) + (one["shift"] is not None) for one in asked)
    for one in asked:
        one["differs"] = is_unlikely(one["gap"], tried)
        one["moved"] = is_unlikely(one["shift"], tried)
    _keep_what_is_its_own(asked, now, before, tried)
    return {"tried": tried, "values": asked}


def _strength(one: dict[str, Any]) -> float:
    """The smaller chance of the two, for what stands out most first."""
    return min(
        chance for chance in (one["gap"], one["shift"], 1.0) if chance is not None
    )


def _keep_what_is_its_own(
    asked: Sequence[dict[str, Any]],
    now: Mapping[str, list[float]],
    before: Mapping[str, list[float]],
    tried: int,
) -> None:
    """One low topic puts every other one above the rest. Of each attribute the
    value that stands out most is a finding; the next one is only where it is
    also apart from the others without those found before it."""
    found: dict[str, frozenset[str]] = defaultdict(frozenset)
    for one in sorted(asked, key=_strength):
        if not (one["differs"] or one["moved"]):
            continue
        named = found[one["key"]]
        if named:
            groups = []
            for numbers in (now, before):
                inside, outside = _sorted_out(
                    {
                        trace: values
                        for trace, values in numbers.items()
                        if trace in one["traces"] or trace not in named
                    },
                    one["traces"],
                )
                groups += [inside, outside]
            can_be_compared = [group.can_be_compared for group in groups]
            traces = [group.traces for group in groups]
            one["differs"] &= all(can_be_compared[:2]) and is_unlikely(
                chance_of_gap(*traces[:2]), tried
            )
            one["moved"] &= all(can_be_compared) and is_unlikely(
                chance_of_shift(traces[0], traces[2], traces[1], traces[3]), tried
            )
        if one["differs"] or one["moved"]:
            found[one["key"]] = named | one["traces"]


def _grouped(asked: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """By attribute, the one with the least likely value first; in it the
    lowest result first, as one looks for what is wrong."""
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for one in asked:
        by_key[one["key"]].append(one)
    keys = sorted(
        by_key,
        key=lambda key: (min(_strength(one) for one in by_key[key]), key),
    )
    return [
        {
            "key": key,
            "values": sorted(
                sorted(by_key[key], key=_strength)[:MAX_VALUES],
                key=lambda one: (one["now"]["value"], one["value"]),
            ),
        }
        for key in keys[:MAX_KEYS]
    ]


def _trace_counts(
    answers: Iterable[details.Answer], traces: frozenset[str]
) -> dict[str, int]:
    """How many of ``traces`` were scored themselves and by one of their
    spans: what the Trace list opened with either holds."""
    scored: dict[str, set[str]] = {"trace": set(), "observation_span": set()}
    for answer in answers:
        if answer.trace_id in traces and answer.source_type in scored:
            scored[answer.source_type].add(answer.trace_id)
    return {"traces": len(scored["trace"]), "of_spans": len(scored["observation_span"])}


def _newest_begin(answers: Iterable[details.Answer]) -> datetime | None:
    """From when on ``answers`` are about ``MAX_TRACES`` traces at most; None
    where all of them are."""
    seen: set[str] = set()
    for answer in sorted(answers, key=lambda one: one.at, reverse=True):
        if answer.source_type == "trace_session" or not answer.trace_id:
            continue
        seen.add(answer.trace_id)
        if len(seen) > MAX_TRACES:
            begin: datetime = answer.at + base._NEXT_INSTANT
            return begin
    return None


def score_where(
    project: Any,
    organization: Any,
    label: Any,
    *,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """The result of ``label`` by the attributes of the scored traces.

    ``category`` is the one the page is about; without it a categorical score
    is asked about the one given most often."""
    filters = filters or {}
    report: dict[str, Any] = {"status": "ok", "tried": 0, "keys": [], "top": None}
    if base.kind_of(label.type) == "text":
        return {**report, "status": "no_result"}

    def scores(start: datetime, end: datetime) -> Any:
        return base.project_scores(
            project, organization, start=start, end=end, filters=filters
        )

    live = base.live_scores(
        project, organization, start=start, end=end, filters=filters
    )
    start = base.latest_rows_begin(live, label) or start
    answers = details.answers_of(label, base._label_rows(scores(start, end), label))
    before_start, before_end = details.period_before(start, end)
    before_left_out = False
    try:
        before = details.answers_of(
            label, base._label_rows(scores(before_start, before_end), label)
        )
    except base.ScoreAnalyticsReadBoundExceeded:
        before, before_left_out = [], True
    if label.type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        category = "up"
    elif label.type == AnnotationTypeChoices.CATEGORICAL.value and category is None:
        category = details.given_most(
            label, Counter(value for answer in answers for value in answer.value)
        )
    now_numbers = _numbers(label, category, answers)
    before_numbers = _numbers(label, category, before)
    if len(now_numbers) < 2 * MIN_ANSWERS_TO_COMPARE:
        return {**report, "status": "too_few"}
    report["scored_traces"] = len(now_numbers)
    report["before_left_out"] = before_left_out
    if len(now_numbers.keys() | before_numbers.keys()) > MAX_TRACES:
        report["before_left_out"] = before_left_out or bool(before_numbers)
        before, before_numbers = [], {}
        counted_from = _newest_begin(answers)
        if counted_from is not None:
            answers = [one for one in answers if one.at >= counted_from]
            now_numbers = _numbers(label, category, answers)
            report["counted_from"] = counted_from
        # Scored in one go, they have no newest among them.
        if len(now_numbers) < 2 * MIN_ANSWERS_TO_COMPARE:
            return {**report, "status": "too_many"}
    report["traces"] = len(now_numbers)
    traces = now_numbers.keys() | before_numbers.keys()

    since = details.first_item_at(
        project,
        [one for one in (*answers, *before) if one.source_type != "trace_session"],
    )
    if since is None:
        return {**report, "status": "unavailable"}
    try:
        properties = properties_of_traces(
            str(project.id),
            sorted(traces),
            since=since,
            # A span can start after the trace was scored.
            until=end + timedelta(days=1),
            min_traces=MIN_ANSWERS_TO_COMPARE,
        )
    except TraceAttributesUnavailable:
        return {**report, "status": "unavailable"}
    found = sort_by(properties, now_numbers, before_numbers)
    keys = _grouped(found["values"])
    for entry in keys:
        for one in entry["values"]:
            one["items"] = _trace_counts(answers, one["traces"])
    clear = [one for one in found["values"] if one["differs"] or one["moved"]]
    if clear:
        top = min(clear, key=_strength)
        report["top"] = {"key": top["key"], "value": top["value"]}
    return {**report, "tried": found["tried"], "keys": keys}
