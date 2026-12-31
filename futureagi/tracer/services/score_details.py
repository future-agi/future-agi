"""One score of an Observe project in full, for the Annotation scores page.

``score_analytics`` counts a score's answers; this says what a person needs to
act on them, from the same rows: what each bar and day opens, the period
before, who scored, where the people who scored the same thing differ, from
each other and from the end users, and the latest written answers or comments.

Reads for one request, whatever the volume: the rows of the window and of the
period before (each at most ``SCORE_ANALYTICS_MAX_ROWS``), the scores of the
same traces and spans under other names (none where the project has more than
``MAX_SCORES_TO_PAIR`` in the window), the names of the people, the latest
comments and how many there are, and two bounded TrajectDB reads by id: the
titles of the traces that are listed, and when the first scored one began.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from functools import partial
from typing import Any

import structlog
from django.db import OperationalError, connections, transaction
from django.db.models import (
    Count,
    F,
    Func,
    Q,
    TextField,
)
from django.utils import timezone

from accounts.models.user import User
from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from model_hub.models.score import Score
from tracer.services import score_analytics as base
from tracer.services.postgres_read_policy import application_postgres_reads
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.score_stats import (
    is_ahead,
    is_apart,
    mean_change,
    moments,
    repeats,
    reviewer_agreement,
    share_change,
    unusual_means,
    unusual_shares,
)
from tracer.utils.score_filter import SCORE_ANSWER_KEYS_BY_TYPE

logger = structlog.get_logger(__name__)

# People, differences and written answers listed; the counts beside them cover all.
MAX_PEOPLE = 50
MAX_DIFFERENCES = 200
MAX_WRITTEN = 20
MAX_TITLE_LENGTH = 160
# Equal written answers listed with how often each was given.
MAX_SAID_MOST = 6
# Listed sessions are named by their first trace, found among at most so many.
MAX_SESSION_TRACES = 5_000
# When the first scored trace began is looked up for at most so many of them.
MAX_ITEMS_TO_DATE = 10_000
# The page waits so long for it: only the dates of its links depend on it, and
# the read looks through the whole history of the project.
ITEMS_FROM_WITHIN_MS = 3_000
# Where that says nothing, for the hour in which the project began.
PROJECT_FROM_WITHIN_MS = 1_000
# Which other scores share traces with this one is read only where the project
# has no more scores than this in the window.
MAX_SCORES_TO_PAIR = 100_000
# An empty page offers the range of the last score where it is found so soon.
LAST_SCORED_WITHIN_MS = 2_000
# The trend goes by the week over a longer range than this, and over one of
# four weeks or more whose days would hold fewer answers than this each: a
# line through days of one or two answers shows chance, not a trend.
WEEKLY_FROM_DAYS = 93
WEEKLY_WHEN_FEW_FROM_DAYS = 28
FEW_ANSWERS_A_DAY = 5

ITEM_KINDS = {
    "trace": "traces",
    "observation_span": "spans",
    "trace_session": "sessions",
}


@dataclass(frozen=True, slots=True)
class Answer:
    """One usable score. ``value`` is a float, a tuple of chosen values or a text."""

    value: Any
    at: datetime
    source_type: str
    trace_id: str | None
    span_id: str | None
    session_id: str | None
    annotator_id: str | None
    score_source: str
    score_id: Any = None

    @property
    def item(self) -> tuple[str, str | None, str | None]:
        """What was scored. A span id is unique only inside its trace."""
        if self.source_type == "observation_span":
            return (self.source_type, self.trace_id, self.span_id)
        if self.source_type == "trace_session":
            return (self.source_type, None, self.session_id)
        return (self.source_type, self.trace_id, None)

    @property
    def whole(self) -> str | None:
        """The trace it is about, also where one of its spans was scored, or
        the session: what answers that are alike have in common."""
        if self.source_type == "trace_session":
            return self.session_id
        return self.trace_id or self.span_id


def by_trace(answers: Iterable[Answer]) -> dict[str | None, list[Any]]:
    """The values given to each trace or session."""
    grouped: dict[str | None, list[Any]] = defaultdict(list)
    for answer in answers:
        grouped[answer.whole].append(answer.value)
    return grouped


def trace_counts(answers: Iterable[Answer]) -> Counter[tuple[Any, ...]]:
    """How many traces and sessions were given just these answers."""
    return Counter(tuple(values) for values in by_trace(answers).values())


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def parse_value(label: Any, value: Any) -> Any:
    """The answer in one stored value, or None when it holds none."""
    return base.answer_in(value, label.type)


def _answer(label: Any, row: Sequence[Any]) -> Answer:
    """One read row; its ``value`` is None when it holds no usable answer."""
    value, at, trace_id, span_id, source_type, session_id, annotator, source, pk = row
    return Answer(
        value=parse_value(label, value),
        at=at,
        source_type=source_type,
        trace_id=_text(trace_id),
        span_id=_text(span_id),
        session_id=_text(session_id),
        annotator_id=_text(annotator),
        score_source=source,
        score_id=pk,
    )


def answers_of(label: Any, rows: Iterable[Sequence[Any]]) -> list[Answer]:
    answers = (_answer(label, row) for row in rows)
    return [answer for answer in answers if answer.value is not None]


def count_items(answers: Iterable[Answer]) -> dict[str, int]:
    """How many traces, spans and sessions these answers are about: what the
    lists show, where one trace scored by three people is one row."""
    counts = dict.fromkeys(ITEM_KINDS.values(), 0)
    for source_type, *_ in {answer.item for answer in answers}:
        counts[ITEM_KINDS[source_type]] += 1
    return counts


def _item_ref(answer: Answer) -> dict[str, Any]:
    return {
        "source_type": answer.source_type,
        "trace_id": answer.trace_id,
        "span_id": answer.span_id,
        "session_id": answer.session_id,
        "title": None,
    }


# ── what a bar and a day open ───────────────────────────────────────────────


def bucket_items(
    label: Any, buckets: Sequence[dict[str, Any]], answers: Iterable[Answer]
) -> list[dict[str, int]]:
    grouped: dict[int, list[Answer]] = defaultdict(list)
    if label.type == AnnotationTypeChoices.STAR.value:
        for answer in answers:
            grouped[base.star_of(answer.value) - 1].append(answer)
    else:
        edges = [bucket["lower"] for bucket in buckets]
        for answer in answers:
            grouped[max(bisect_right(edges, answer.value) - 1, 0)].append(answer)
    return [count_items(grouped.get(index, ())) for index in range(len(buckets))]


def category_items(
    categories: Sequence[dict[str, Any]], answers: Iterable[Answer]
) -> list[dict[str, int]]:
    grouped: dict[str, list[Answer]] = defaultdict(list)
    for answer in answers:
        for value in answer.value:
            grouped[value].append(answer)
    return [count_items(grouped.get(entry["value"], ())) for entry in categories]


def trend_step(start: datetime, end: datetime, n: int) -> str:
    """Whether ``n`` answers are drawn by the day or by the week."""
    days = (end - start) / timedelta(days=1)
    few = days >= WEEKLY_WHEN_FEW_FROM_DAYS and n < days * FEW_ANSWERS_A_DAY
    return "week" if few or days > WEEKLY_FROM_DAYS else "day"


def day_grouper(tz: tzinfo, step: str) -> Callable[[datetime], date]:
    """The reader's own day an instant falls on, or the Monday of its week."""

    def day_of(at: datetime) -> date:
        day = at.astimezone(tz).date()
        return day - timedelta(days=day.weekday()) if step == "week" else day

    return day_of


def _instant(day: date, tz: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz)


def trend_details(
    trend: Sequence[dict[str, Any]],
    answers: Iterable[Answer],
    *,
    kind: str,
    category: str | None,
    day_of: Callable[[datetime], date],
    tz: tzinfo,
    step: str,
    start: datetime,
    end: datetime,
) -> None:
    """Adds to each point the instants it covers (inside the asked range, so
    the list opened with them holds the same answers), what was scored, and
    whether its headline (``category`` is the one it names) is further from
    the other points than chance explains, each trace counted once."""
    grouped: dict[str, list[Answer]] = defaultdict(list)
    for answer in answers:
        grouped[day_of(answer.at).isoformat()].append(answer)
    given = [grouped.get(point["date"], []) for point in trend]
    traces = [list(by_trace(day).values()) for day in given]
    unusual = [False] * len(given)
    if kind == "numeric":
        means = [[base.stats.numeric_mean(values) for values in day] for day in traces]
        unusual = unusual_means(
            [[mean for mean in day if mean is not None] for day in means]
        )
    elif kind == "categorical" and category is not None:
        unusual = unusual_shares(
            [
                (
                    math.fsum(
                        sum(category in chosen for chosen in values) / len(values)
                        for values in day
                    ),
                    len(day),
                )
                for day in traces
            ]
        )
    length = timedelta(days=7 if step == "week" else 1)
    for point, day_answers, stands_out in zip(trend, given, unusual, strict=True):
        day = date.fromisoformat(point["date"])
        point["start"] = max(_instant(day, tz), start)
        point["end"] = min(_instant(day + length, tz), end)
        point["items"] = count_items(day_answers)
        point["unusual"] = stands_out


# ── the number read first, and the period before ────────────────────────────


def headline(
    label: Any,
    distribution: dict[str, Any],
    answers: Counter[Any],
    follow: str | None = None,
) -> dict[str, Any]:
    """The number people read first: the share of thumbs up, the average, or
    the share of the category ``follow``; without one, of that given most
    often, with the ``second`` where chance alone could have put it first.

    ``answers`` counts how often each answer was given."""
    n, kind = distribution["n"], distribution["kind"]
    if not n or kind == "text":
        return {"value": None, "category": None, "second": None}
    if kind == "numeric":
        return {"value": distribution["mean"], "category": None, "second": None}
    counts = {entry["value"]: entry["count"] for entry in distribution["categories"]}
    second = None
    if label.type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        top = "up"
    elif follow is not None:
        top = follow
    else:
        top, *others = sorted(counts, key=lambda value: -counts[value])
        if others and not is_ahead(
            sum(n for chosen, n in answers.items() if top in chosen),
            sum(n for chosen, n in answers.items() if others[0] in chosen),
            sum(n for chosen, n in answers.items() if {top, others[0]} <= {*chosen}),
        ):
            second = {"value": counts[others[0]] / n, "category": others[0]}
    return {"value": counts.get(top, 0) / n, "category": top, "second": second}


def categories_given(labels: Iterable[Any], queryset: Any) -> dict[str, Counter[str]]:
    """How often each category of ``labels`` was given in ``queryset``, by the
    label's id. One grouped read, and none without a categorical label."""
    categorical = {
        str(label.id): label
        for label in labels
        if label.type == AnnotationTypeChoices.CATEGORICAL.value
    }
    counts: dict[str, Counter[str]] = {key: Counter() for key in categorical}
    if not categorical:
        return counts
    for label_id, value, n in (
        queryset.filter(label__in=list(categorical))
        .order_by()
        .values_list("label_id", "value")
        .annotate(n=Count("pk"))
    ):
        for chosen in base.categorical_values(value, categorical[str(label_id)].type):
            counts[str(label_id)][chosen] += n
    return counts


def given_most(label: Any, given: Counter[str] | None) -> str | None:
    """The category everyone gives most, for the numbers of one giver: only
    about the same one can they be set against all."""
    if not given:
        return None
    most: str = max(base.label_categories(label, given), key=lambda value: given[value])
    return most


def shares_of(
    label: Any, distribution: dict[str, Any], answers: Counter[Any]
) -> list[float]:
    """The share of ``answers`` in each bar of ``distribution``, to set the
    bars of another period against; none for ranges of numbers, whose edges
    follow the answers they were made of."""
    n = answers.total()
    if not n or label.type == AnnotationTypeChoices.NUMERIC.value:
        return []
    if label.type == AnnotationTypeChoices.STAR.value:
        stars: Counter[int] = Counter()
        for value, count in answers.items():
            stars[base.star_of(value)] += count
        return [stars[bucket["lower"]] / n for bucket in distribution["buckets"]]
    return [
        sum(count for chosen, count in answers.items() if entry["value"] in chosen) / n
        for entry in distribution["categories"]
    ]


def label_scale(label: Any) -> dict[str, float | None]:
    """The lowest and highest answer the label allows, where it says so."""
    if label.type == AnnotationTypeChoices.STAR.value:
        return {"min": 1, "max": base.number_of_stars(label)}
    settings = base.label_settings(label)
    if label.type == AnnotationTypeChoices.NUMERIC.value:
        return {
            "min": base.stats.finite(settings.get("min")),
            "max": base.stats.finite(settings.get("max")),
        }
    return {"min": None, "max": None}


def higher_is_better(label: Any) -> bool:
    """Thumbs and stars say which way is good. A number or a category does
    not: more of "toxicity" is worse."""
    return label.type in (
        AnnotationTypeChoices.THUMBS_UP_DOWN.value,
        AnnotationTypeChoices.STAR.value,
    )


def compare_periods(
    label: Any,
    category: str | None,
    now: Counter[tuple[Any, ...]],
    before: Counter[tuple[Any, ...]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """``now`` and ``before`` count the traces of each period by the answers
    they were given (``trace_counts``). Returns the headline of the period
    before and the change since; the answers of one trace count as far as they
    say something of their own."""
    kind = base.kind_of(label.type)
    before_n = sum(len(values) * n for values, n in before.items())
    if kind == "text":
        return ({"n": before_n, "value": None} if before_n else None), None
    if not before_n or (kind == "categorical" and category is None):
        return ({"n": before_n, "value": None} if before_n else None), None

    if kind == "numeric":
        now_moments, before_moments = (
            moments((value, n) for values, n in period.items() for value in values)
            for period in (now, before)
        )
        value = before_moments["mean"]
        change = mean_change(
            now_moments,
            before_moments,
            now_repeats=repeats(now.items()),
            before_repeats=repeats(before.items()),
        )
    else:
        _, value, change = _share_since(lambda chosen: category in chosen, now, before)
    if change is not None:
        change["better"] = (
            change["delta"] > 0
            if change["clear"] and change["delta"] and higher_is_better(label)
            else None
        )
    return {"n": before_n, "value": value}, change


def answer_that_moved(
    label: Any,
    now: Counter[tuple[Any, ...]],
    before: Counter[tuple[Any, ...]],
    change: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """The one of the stars or categories that was given clearly more or less
    often than in the period before, where the headline (``change``) is not
    clearly another: an average can stand still while three times as many gave
    one star. All of them are asked, so one has to be unlikely among as many.

    None for thumbs, whose headline is all there is to ask, and for ranges of
    numbers, whose edges follow the answers."""
    if change is None or change["clear"]:
        return None
    if label.type == AnnotationTypeChoices.STAR.value:
        answers: list[Any] = list(range(1, base.number_of_stars(label) + 1))
    elif label.type == AnnotationTypeChoices.CATEGORICAL.value:
        answers = sorted(
            {
                one
                for period in (now, before)
                for values in period
                for chosen in values
                for one in chosen
            }
        )
    else:
        return None

    def given(answer: Any) -> Callable[[Any], bool]:
        if label.type == AnnotationTypeChoices.STAR.value:
            return lambda value: base.star_of(value) == answer
        return lambda chosen: answer in chosen

    found: list[tuple[bool, float, dict[str, Any]]] = []
    for answer in answers:
        share, share_before, moved = _share_since(
            given(answer), now, before, tried=len(answers)
        )
        if moved is None or not moved["clear"]:
            continue
        better = None
        if higher_is_better(label) and answer in (1, answers[-1]):
            # More of the lowest is worse, and more of the highest better,
            # whatever the others did.
            better = (share > share_before) == (answer != 1)
        entry = {
            "answer": str(answer),
            "now": share,
            "before": share_before,
            "better": better,
        }
        found.append((better is not False, moved["chance"], entry))
    if not found:
        return None
    # What is worse for certain comes first, then what is least likely chance.
    return min(found, key=lambda one: one[:2])[2]


def _share_since(
    holds: Callable[[Any], bool],
    now: Counter[tuple[Any, ...]],
    before: Counter[tuple[Any, ...]],
    tried: int = 1,
) -> tuple[float, float, dict[str, Any] | None]:
    """The share of the answers for which ``holds``, now and before, and the
    change since (``share_change``), of traces counted by their answers."""
    hits, totals, repeated = [], [], []
    for period in (now, before):
        numbers = [
            ([float(holds(value)) for value in values], n)
            for values, n in period.items()
        ]
        hits.append(sum(int(sum(values)) * n for values, n in numbers))
        totals.append(sum(len(values) * n for values, n in numbers))
        repeated.append(repeats(numbers))
    change = share_change(
        hits[0],
        totals[0],
        hits[1],
        totals[1],
        now_repeats=repeated[0],
        before_repeats=repeated[1],
        tried=tried,
    )
    shares = [part / (total or 1) for part, total in zip(hits, totals, strict=True)]
    return shares[0], shares[1], change


def period_before(start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """As long as the part of the range that has passed, ending where it
    starts: a range that runs to midnight tonight is not set against a longer
    one."""
    passed = min(end, timezone.now()) - start
    return start - (passed if passed > timedelta(0) else end - start), start


# ── who scored ──────────────────────────────────────────────────────────────


def user_names(ids: Iterable[str]) -> dict[str, str]:
    ids = [user_id for user_id in ids if user_id]
    if not ids:
        return {}
    return {
        str(user_id): (name or "").strip() or email
        for user_id, name, email in User.objects.filter(id__in=ids)
        .order_by()
        .values_list("id", "name", "email")
    }


def _person_of(answer: Answer) -> tuple[str, str | None]:
    """People are told apart; end users, API and imports are one giver each."""
    if answer.score_source == ScoreSource.HUMAN.value:
        return (answer.score_source, answer.annotator_id)
    return (answer.score_source, None)


def apart_from_others(
    label: Any, category: str | None, answers: Iterable[Answer]
) -> dict[str, dict[str, Any]]:
    """The people whose answers are further from those of the others on the
    same things than chance explains: on how many, and by how much. What they
    were given to score is no reason then, and an average over everyone
    depends on how much of it is theirs."""
    kind = base.kind_of(label.type)
    if kind == "text" or (kind == "categorical" and category is None):
        return {}

    def number(answer: Answer) -> float:
        value = answer.value
        return value if kind == "numeric" else float(category in value)

    gaps: dict[str, list[float]] = defaultdict(list)
    for by_person in _latest_by_person(answers).values():
        if len(by_person) < 2:
            continue
        numbers = {person: number(answer) for person, answer in by_person.items()}
        for person, own in numbers.items():
            others = [value for other, value in numbers.items() if other != person]
            mean = base.stats.numeric_mean(others)
            if mean is not None and math.isfinite(own - mean):
                gaps[person].append(own - mean)
    return {
        person: {"n": len(found), "delta": math.fsum(found) / len(found)}
        for person, found in gaps.items()
        if is_apart(found, len(gaps))
    }


def givers(
    label: Any, category: str | None, answers: Sequence[Answer], names: dict[str, str]
) -> list[dict[str, Any]]:
    """Each person, then the end users, the API and the rest, by how much they
    scored: their own headline and what they scored."""
    grouped: dict[tuple[str, str | None], list[Answer]] = defaultdict(list)
    for answer in answers:
        grouped[_person_of(answer)].append(answer)
    apart = apart_from_others(label, category, answers)
    kind = base.kind_of(label.type)
    entries: list[dict[str, Any]] = []
    for (source, annotator_id), given in grouped.items():
        value = None
        if kind == "numeric":
            value = base.stats.numeric_mean([answer.value for answer in given])
        elif kind == "categorical" and category is not None:
            value = sum(category in answer.value for answer in given) / len(given)
        entries.append(
            {
                "score_source": source,
                "annotator_id": annotator_id,
                "name": names.get(annotator_id) if annotator_id else None,
                "n": len(given),
                "value": value,
                "apart": apart.get(annotator_id or ""),
                "items": count_items(given),
                "last_at": max(answer.at for answer in given),
            }
        )
    human = ScoreSource.HUMAN.value
    entries.sort(
        key=lambda entry: (
            entry["score_source"] != human,
            -entry["n"],
            entry["name"] or "",
        )
    )
    return entries


def counts_by_giver(queryset: Any) -> Counter[tuple[str, str | None]]:
    """How many of the scores of ``queryset`` each person gave, and the end
    users, the API and the rest as one giver each. One grouped read."""
    counts: Counter[tuple[str, str | None]] = Counter()
    for source, annotator_id, n in (
        queryset.order_by()
        .values_list("score_source", "annotator_id")
        .annotate(n=Count("pk"))
    ):
        person = source == ScoreSource.HUMAN.value and annotator_id
        counts[source, str(annotator_id) if person else None] += n
    return counts


def named_givers(
    counts: Mapping[tuple[str, str | None], int],
) -> list[dict[str, Any]]:
    """``counts`` by source and person, the people first and with their names:
    the choices of whose scores to look at."""
    names = user_names(person for _, person in counts if person)
    human = ScoreSource.HUMAN.value
    entries: list[dict[str, Any]] = [
        {
            "score_source": source,
            "annotator_id": person,
            "name": names.get(person) if person else None,
            "n": n,
        }
        for (source, person), n in counts.items()
    ]
    entries.sort(
        key=lambda entry: (
            entry["score_source"] != human,
            -entry["n"],
            entry["name"] or entry["score_source"],
        )
    )
    return _listed(entries)


def _listed(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The people who gave most and every other giver, of entries that start
    with the people."""
    people = sum(entry["score_source"] == ScoreSource.HUMAN.value for entry in entries)
    return entries[: min(people, MAX_PEOPLE)] + entries[people:]


# ── do they agree ───────────────────────────────────────────────────────────


def _latest_by_person(answers: Iterable[Answer]) -> dict[Any, dict[str, Answer]]:
    """What each reviewer said of each item, their latest answer. End users
    and the API are not reviewers."""
    by_item: dict[Any, dict[str, Answer]] = defaultdict(dict)
    for answer in answers:
        if answer.score_source != ScoreSource.HUMAN.value or not answer.annotator_id:
            continue
        by_person = by_item[answer.item]
        known = by_person.get(answer.annotator_id)
        if known is None or answer.at > known.at:
            by_person[answer.annotator_id] = answer
    return by_item


def _comparable(answer: Answer) -> Any:
    """What two answers are compared by: the choices of one in any order."""
    if isinstance(answer.value, tuple):
        return tuple(sorted(answer.value))
    return answer.value


def majority_of(values: Iterable[Any]) -> tuple[Any, int] | None:
    """The answer more than half of ``values`` are, and how many. None where
    none is: two people who differ, or three who all do."""
    counts = Counter(values)
    [(value, n)] = counts.most_common(1)
    return (value, n) if 2 * n > counts.total() else None


def _majority(given: Sequence[Answer]) -> dict[str, Any] | None:
    found = majority_of(_comparable(answer) for answer in given)
    if found is None:
        return None
    value, n = found
    return {
        "value": value if isinstance(value, float) else None,
        "values": list(value) if isinstance(value, tuple) else [],
        "n": n,
    }


def _differences(
    differing: list[tuple[float, float | None, list[Answer]]], names: dict[str, str]
) -> dict[str, Any]:
    """How many items differ, on how many of them no answer has a majority, and
    the ones to look at first: those without one, then those with the highest
    first number, then the ones scored last. The second number is how far the
    answers are apart."""
    entries = [
        (
            _majority(given) is None,
            first,
            max(answer.at for answer in given),
            gap,
            given,
        )
        for first, gap, given in differing
    ]
    entries.sort(key=lambda entry: entry[:3], reverse=True)
    human = ScoreSource.HUMAN.value

    def order(answer: Answer) -> tuple[bool, str]:
        return answer.score_source != human, names.get(answer.annotator_id or "", "")

    listed = [
        {
            "item": _item_ref(given[0]),
            "at": at,
            "gap": gap,
            "majority": _majority(given),
            "answers": [
                {
                    "id": answer.score_id,
                    "score_source": answer.score_source,
                    "annotator_id": answer.annotator_id
                    if answer.score_source == human
                    else None,
                    "name": names.get(answer.annotator_id or "")
                    if answer.score_source == human
                    else None,
                    "value": answer.value if isinstance(answer.value, float) else None,
                    "values": list(answer.value)
                    if isinstance(answer.value, tuple)
                    else [],
                    "comment": None,
                }
                for answer in sorted(given, key=order)
            ],
        }
        for _, _, at, gap, given in entries[:MAX_DIFFERENCES]
    ]
    return {
        "differ": len(entries),
        "tied": sum(tied for tied, *_ in entries),
        "differences": listed,
    }


def add_comments(differences: Iterable[dict[str, Any]]) -> None:
    """The comment beside each listed answer that has one: why somebody said
    what others did not. One read by id."""
    # One answer can be listed twice: among the reviewers and beside a user's.
    answers: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for entry in differences:
        for answer in entry["answers"]:
            answers[answer["id"]].append(answer)
    if not answers:
        return
    for score_id, notes in (
        Score.no_workspace_objects.filter(pk__in=list(answers), notes__regex=r"\S")
        .order_by()
        .values_list("pk", "notes")
    ):
        for answer in answers[score_id]:
            answer["comment"] = str(notes).strip()


def answer_form(label: Any) -> dict[str, Any]:
    """What an answer to this score can be, to ask for one beside a trace."""
    settings = base.label_settings(label)
    return {
        "choices": [
            str(option["label"])
            for option in settings.get("options") or []
            if isinstance(option, dict) and option.get("label") is not None
        ]
        if label.type == AnnotationTypeChoices.CATEGORICAL.value
        else [],
        "multi_choice": bool(settings.get("multi_choice")),
        "step": base.stats.finite(settings.get("step_size"))
        if label.type == AnnotationTypeChoices.NUMERIC.value
        else None,
        "allow_notes": bool(label.allow_notes),
    }


def reviewers(
    label: Any, answers: Iterable[Answer], names: dict[str, str]
) -> dict[str, Any] | None:
    """How the people who scored the same trace, span or session agree, and
    where they differ. None for text."""
    kind = base.kind_of(label.type)
    if kind == "text":
        return None
    numeric = kind == "numeric"
    shared = [
        list(by_person.values())
        for by_person in _latest_by_person(answers).values()
        if len(by_person) > 1
    ]
    groups = [[_comparable(answer) for answer in given] for given in shared]
    result = reviewer_agreement(groups, numeric=numeric)
    result["min_overlap"] = base.MIN_OVERLAP
    result["items"] = count_items(given[0] for given in shared)
    differing = []
    for given, values in zip(shared, groups, strict=True):
        if len(set(values)) == 1:
            continue
        gap = max(values) - min(values) if numeric else None
        differing.append((gap or 0.0, gap, given))
    result.update(_differences(differing, names))
    return result


def reviewers_and_end_users(
    label: Any, answers: Sequence[Answer], names: dict[str, str]
) -> dict[str, Any] | None:
    """What reviewers said of the things an end user scored too, against what
    the end user said (their latest answer). None for text, and where no thing
    has both.

    ``opposed`` counts where every reviewer said one thing and the end user
    another; where the reviewers differ among themselves it says nothing."""
    kind = base.kind_of(label.type)
    if kind == "text":
        return None
    numeric = kind == "numeric"
    users: dict[Any, Answer] = {}
    for answer in answers:
        if answer.score_source != ScoreSource.END_USER.value:
            continue
        known = users.get(answer.item)
        if known is None or answer.at > known.at:
            users[answer.item] = answer
    shared = [
        (list(by_person.values()), users[item])
        for item, by_person in _latest_by_person(answers).items()
        if item in users
    ]
    if not shared:
        return None
    same = 0
    opposed: Counter[tuple[Any, Any]] = Counter()
    review_means: list[float] = []
    differing = []
    for given, user in shared:
        said, asked = {_comparable(answer) for answer in given}, _comparable(user)
        gap = None
        if numeric:
            mean = base.stats.numeric_mean([answer.value for answer in given])
            if mean is not None:
                review_means.append(mean)
                gap = abs(mean - user.value)
        if said == {asked}:
            same += 1
            continue
        if len(said) == 1:
            opposed[next(iter(said)), asked] += 1
        first = gap if numeric else float(len(said) == 1)
        differing.append((first or 0.0, gap, [*given, user]))
    return {
        "n": len(shared),
        "items": count_items(user for _, user in shared),
        "same": same,
        "reviewers_mean": base.stats.numeric_mean(review_means) if numeric else None,
        "end_users_mean": base.stats.numeric_mean([user.value for _, user in shared])
        if numeric
        else None,
        "opposed": []
        if numeric
        else [
            {"reviewers": list(theirs), "end_user": list(asked), "n": n}
            for (theirs, asked), n in opposed.most_common()
        ],
        **_differences(differing, names),
    }


# ── which other scores can be set against it ────────────────────────────────


def compare_with(
    label: Any,
    labels: Iterable[Any],
    rows: Sequence[Sequence[Any]],
    queryset: Any,
    live: Any,
) -> list[dict[str, Any]]:
    """The scores that can be compared with ``label``, those with the most
    traces and spans in common first and none that shares too few. ``n`` is
    None for all of them where the project has more scores than are paired.

    ``queryset`` holds the project's scores in the window, ``rows`` the ones
    of ``label``, and ``live`` (``base.live_scores``) says how many there are."""
    others = [
        other
        for other in labels
        if other.id != label.id and base._comparable(label, other)
    ]
    mine = base.per_item(label, rows) if others else {}
    if not mine:
        return []
    recent = live.order_by("-created_at").values_list("pk")
    if recent[MAX_SCORES_TO_PAIR : MAX_SCORES_TO_PAIR + 1].exists():
        return [{**base.label_summary(other), "n": None} for other in others]
    own = queryset.filter(label=label).order_by()
    found: dict[Any, list[Any]] = defaultdict(list)
    for label_id, *row in (
        queryset.filter(label__in=others)
        .filter(
            Q(
                source_type="trace",
                trace_id__in=own.filter(source_type="trace").values("trace_id"),
            )
            | Q(
                source_type="observation_span",
                observation_span_id__in=own.filter(
                    source_type="observation_span"
                ).values("observation_span_id"),
            )
        )
        .order_by()
        .values_list("label_id", *base.ROW_FIELDS)
    ):
        found[label_id].append(row)
    entries = [
        {
            **base.label_summary(other),
            "n": len(mine.keys() & base.per_item(other, found[other.id]).keys()),
        }
        for other in others
    ]
    entries = [entry for entry in entries if entry["n"] >= base.MIN_OVERLAP]
    entries.sort(key=lambda entry: (-entry["n"], entry["name"].lower()))
    return entries


# ── what they wrote ─────────────────────────────────────────────────────────


def _written(answer: Answer, text: str, names: dict[str, str]) -> dict[str, Any]:
    value = answer.value
    return {
        "text": text.strip(),
        "value": value if isinstance(value, (int, float)) else None,
        "values": list(value) if isinstance(value, tuple) else [],
        "score_source": answer.score_source,
        "name": names.get(answer.annotator_id or "")
        if answer.score_source == ScoreSource.HUMAN.value
        else None,
        "at": answer.at,
        "item": _item_ref(answer),
    }


def written_answers(
    answers: Iterable[Answer], names: dict[str, str]
) -> list[dict[str, Any]]:
    """The latest answers of a text score."""
    latest = sorted(answers, key=lambda answer: answer.at, reverse=True)[:MAX_WRITTEN]
    return [_written(answer, answer.value, names) for answer in latest]


def said_most(answers: Iterable[Answer]) -> list[dict[str, Any]]:
    """Written answers given more than once, the most frequent first, so a
    text score too says what was said most. Capitals make no difference, as
    they make none to the filter that lists the traces behind one."""
    grouped: dict[str, list[Answer]] = defaultdict(list)
    for answer in answers:
        grouped[answer.value.lower()].append(answer)
    repeated = [given for given in grouped.values() if len(given) > 1]
    repeated.sort(
        key=lambda given: (len(given), max(answer.at for answer in given)),
        reverse=True,
    )
    return [
        {
            "text": latest.value,
            "n": len(given),
            "items": count_items(given),
            "item": _item_ref(latest),
        }
        for given in repeated[:MAX_SAID_MOST]
        for latest in [max(given, key=lambda answer: answer.at)]
    ]


def written_answer_sql(value: str) -> str:
    """The SQL of ``base.text_value`` for the stored ``value``, a jsonb column:
    NULL where it holds no text. A blank one is for the caller to leave out."""
    keys = (f"{value} -> '{key}'" for key in SCORE_ANSWER_KEYS_BY_TYPE["text"])
    held = f"coalesce({', '.join([*keys, value])})"
    return f"(CASE WHEN jsonb_typeof({held}) = 'string' THEN {held} #>> '{{}}' END)"


class _WrittenAnswer(Func):
    template = written_answer_sql("%(expressions)s")
    output_field = TextField()


def _with_words(label: Any, queryset: Any) -> Any:
    """The scores of ``label`` that carry words, as ``words``: the answers of a
    text score, the comments left beside the answers of any other."""
    words = (
        _WrittenAnswer(F("value")) if base.kind_of(label.type) == "text" else F("notes")
    )
    return queryset.filter(label=label).annotate(words=words).filter(words__regex=r"\S")


def _words_page(
    label: Any, queryset: Any, offset: int, limit: int
) -> list[tuple[Answer, str]]:
    rows = queryset.order_by("-created_at", "-id").values_list(
        *base.ROW_FIELDS, "words"
    )[offset : offset + limit]
    return [(_answer(label, row), str(words).strip()) for *row, words in rows]


def written_page(
    project: Any,
    organization: Any,
    label: Any,
    *,
    start: datetime,
    end: datetime,
    filters: dict[str, Any],
    search: str = "",
    offset: int = 0,
    limit: int = MAX_WRITTEN,
) -> dict[str, Any]:
    """The written answers or comments of one score, the latest first, from
    ``offset`` on; with ``search`` only those that contain it."""
    queryset = _with_words(
        label,
        base.project_scores(
            project, organization, start=start, end=end, filters=filters
        ),
    )
    if search:
        queryset = queryset.filter(words__icontains=search)
    noted = _words_page(label, queryset, offset, limit)
    names = user_names(
        answer.annotator_id for answer, _ in noted if answer.annotator_id
    )
    written = [_written(answer, text, names) for answer, text in noted]
    add_titles(project, [entry["item"] for entry in written])
    return {"total": queryset.count(), "written": written}


# ── recordings that are not served ──────────────────────────────────────────


def without_addresses(text: str) -> str:
    """``text`` without the addresses in it, as a text about a recording that
    is not served reads."""
    from simulate.utils.recording_visibility import without_urls

    served: str = without_urls(text)
    return served


def hold_back_recordings(gate: Any, project: Any, found: dict[str, Any]) -> None:
    """Serves the words listed in ``found`` (the details of a score, or a page
    of what was written) as every other read of scores does: without the
    addresses where ``gate``, a ``ScoreRecordingGate``, keeps the recordings of
    the scored trace back. It is asked only of words that hold an address."""
    from model_hub.utils.score_recording_gate import ScoreTarget

    asked: list[tuple[ScoreTarget, dict[str, Any], str]] = []

    def ask(item: dict[str, Any], holder: dict[str, Any], key: str) -> None:
        text = holder[key]
        if text and without_addresses(text) != text:
            target = ScoreTarget(
                source_type=item["source_type"],
                observation_span_id=item["span_id"],
                trace_id=item["trace_id"],
                project_id=str(project.id),
            )
            asked.append((target, holder, key))

    for entry in found["written"]:
        ask(entry["item"], entry, "text")
        ask(entry["item"], entry["item"], "title")
    for side in ("reviewers", "end_users"):
        for entry in (found.get(side) or {}).get("differences", ()):
            ask(entry["item"], entry["item"], "title")
            for answer in entry["answers"]:
                ask(entry["item"], answer, "comment")
    for entry in found.get("said_most", ()):
        ask(entry["item"], entry, "text")
    if not asked:
        return
    gate.prime_targets([target for target, *_ in asked])
    for target, holder, key in asked:
        served = str(gate.serve_text(target, holder[key])).strip()
        if served != holder[key] and "items" in holder:
            # The list behind it is found by the text as it was written.
            holder["items"] = dict.fromkeys(ITEM_KINDS.values(), 0)
        holder[key] = served


# ── titles ──────────────────────────────────────────────────────────────────


def _title(span: Any) -> str | None:
    from tracer.services.instant_eval_rows import message_text

    try:
        text = message_text(span.input)
    except (ValueError, TypeError, RecursionError):
        text = ""
    text = " ".join(str(text or "").split()) or str(span.name or "")
    if len(text) > MAX_TITLE_LENGTH:
        text = f"{text[: MAX_TITLE_LENGTH - 1].rstrip()}…"
    return text or None


def _first_traces(
    reader: Any, project: Any, session_ids: Sequence[str]
) -> dict[str, str]:
    """The trace each session began with, by ids alone; none of them when the
    sessions hold more traces than one read covers."""
    if not session_ids:
        return {}
    roots = reader.root_ids_by_session_ids(
        session_ids, project_id=str(project.id), limit=MAX_SESSION_TRACES + 1
    )
    if len(roots) > MAX_SESSION_TRACES:
        return {}
    first: dict[str, str] = {}
    for root in roots:  # oldest first inside a session
        first.setdefault(str(root.trace_session_id), str(root.trace_id))
    return first


def add_titles(project: Any, refs: Sequence[dict[str, Any]]) -> None:
    """What each listed trace, span or session was about: the message the
    trace (a session's first one) began with, as the lists show it, else its
    name. Bounded reads by id inside the project; the page stands without them
    when they fail."""
    trace_ids = {ref["trace_id"] for ref in refs if ref["trace_id"]}
    session_ids = sorted(
        {ref["session_id"] for ref in refs if ref["session_id"] and not ref["trace_id"]}
    )
    if not trace_ids and not session_ids:
        return
    from tracer.services.trajectdb.span_reader import get_reader

    try:
        with get_reader() as reader:
            first = _first_traces(reader, project, session_ids)
            trace_ids.update(first.values())
            roots = reader.roots_by_trace_ids(
                sorted(trace_ids),
                include_heavy=False,
                project_id=str(project.id),
                dedup_via_limit_by=True,
            )
    except Exception:
        logger.warning(
            "score_titles_unavailable",
            project_id=str(project.id),
            count=len(refs),
            exc_info=True,
        )
        return
    titles: dict[str, str | None] = {}
    for span in roots:
        titles.setdefault(str(span.trace_id), _title(span))
    for ref in refs:
        trace_id = ref["trace_id"] or first.get(ref["session_id"])
        ref["title"] = titles.get(trace_id) if trace_id else None


# ── where the lists have to begin ───────────────────────────────────────────


def first_item_at(
    project: Any, answers: Iterable[Answer], within_ms: int | None = None
) -> datetime | None:
    """When the first of the scored traces, spans and sessions began. A trace
    can be scored long after it ran, so the lists behind the page's numbers
    look from here on. None when there are too many to look up, or the read
    fails or takes longer than ``within_ms``."""
    trace_ids: set[str] = set()
    session_ids: set[str] = set()
    for answer in answers:
        if answer.source_type == "trace_session":
            if answer.session_id:
                session_ids.add(answer.session_id)
        elif answer.trace_id:
            trace_ids.add(answer.trace_id)
    if not 0 < len(trace_ids) + len(session_ids) <= MAX_ITEMS_TO_DATE:
        return None
    from tracer.services.trajectdb.span_reader import get_reader

    try:
        with get_reader() as reader:
            began: datetime | None = reader.earliest_start(
                project_id=str(project.id),
                trace_ids=trace_ids,
                session_ids=session_ids,
                deadline=ReadDeadline.start(within_ms) if within_ms else None,
            )
            return began
    except Exception:
        logger.warning(
            "score_first_item_unavailable", project_id=str(project.id), exc_info=True
        )
        return None


def lists_begin_at(project: Any, answers: Sequence[Answer]) -> datetime | None:
    """From when on the lists behind the page's numbers look: when the first
    scored item began or, where that cannot be told in time, when the project's
    first span did. Without either the page lets them look a year back, which
    presses the weeks that hold something into the end of their graph."""
    if not answers:
        return None
    began = first_item_at(project, answers, ITEMS_FROM_WITHIN_MS)
    if began is not None:
        return began
    from tracer.services.trajectdb.span_reader import get_reader

    try:
        with get_reader() as reader:
            project_began: datetime | None = reader.first_hour(
                project_id=str(project.id),
                deadline=ReadDeadline.start(PROJECT_FROM_WITHIN_MS),
            )
            return project_began
    except Exception:
        logger.warning(
            "score_project_start_unavailable", project_id=str(project.id), exc_info=True
        )
        return None


# ── the last score, when the range holds none ───────────────────────────────


def last_scored_at(queryset: Any, label: Any = None) -> datetime | None:
    """When the newest score of ``queryset`` was given, or None where it holds
    none or none is found in time. One index probe for a project (created_at,
    live rows); for one score one per kind of source, on (source_type, label,
    created_at). With one giver picked the scores of the others in between are
    passed over, and there can be very many (``LAST_SCORED_WITHIN_MS``)."""
    ordered = queryset.order_by("-created_at").values_list("created_at", flat=True)
    found = ordered[:1]
    if label is not None:
        probes = [
            ordered.filter(label=label, source_type=source_type)[:1]
            for source_type in base.OBSERVE_SOURCE_TYPES
        ]
        found = probes[0].union(*probes[1:], all=True)
    last: datetime | None = None
    try:
        with application_postgres_reads(
            connection=connections[queryset.db],
            atomic=partial(transaction.atomic, using=queryset.db),
            statement_timeout_ms=lambda: LAST_SCORED_WITHIN_MS,
        ):
            last = max(found, default=None)
    except OperationalError:
        logger.info("score_last_scored_at_unavailable", exc_info=True)
    return last


# ── one score ───────────────────────────────────────────────────────────────


def score_report(
    project: Any,
    organization: Any,
    *,
    start: datetime,
    end: datetime,
    label: Any = None,
    compare_label: Any = None,
    filters: dict[str, Any] | None = None,
    bins: int = base.DEFAULT_BINS,
    tz: tzinfo,
    category: str | None = None,
) -> dict[str, Any]:
    """``score_analytics`` with the details above for the score in ``label``,
    about ``category`` where it has several.

    A score given more often in the range than one read covers is not refused:
    its latest answers are counted, and ``counted_from`` (also the start of
    ``window``) says from when on."""
    filters = filters or {}
    labels = base.project_labels(project, organization)
    rows: list[Any] = []

    def scores(start: datetime | None, end: datetime | None) -> Any:
        return base.project_scores(
            project, organization, start=start, end=end, filters=filters
        )

    def live(start: datetime, end: datetime, filters: dict[str, Any]) -> Any:
        return base.live_scores(
            project, organization, start=start, end=end, filters=filters
        )

    counted_from = (
        None
        if label is None
        else base.latest_rows_begin(live(start, end, filters), label)
    )
    asked_start, start = start, counted_from or start
    report: dict[str, Any] = base.score_analytics(
        project,
        organization,
        start=start,
        end=end,
        label=label,
        compare_label=compare_label,
        filters=filters,
        bins=bins,
        days_of=lambda n: day_grouper(tz, trend_step(start, end, n)),
        rows_out=rows,
        labels=labels,
    )
    if counted_from is not None and not rows:
        # Too many given at one instant: there is no later one to count from,
        # and this read says so.
        base._label_rows(scores(asked_start, end), label)
    step = trend_step(start, end, len(rows))
    report.update(trend_step=step, counted_from=counted_from, details=None)
    if label is None:
        return report

    if report["agreement"] is not None:
        report["agreement"]["scale"] = label_scale(compare_label)
    distribution = report["distribution"]
    answers = answers_of(label, rows)
    numeric = distribution["kind"] == "numeric"
    categorical = distribution["kind"] == "categorical"
    distribution["bucket_items"] = (
        bucket_items(label, distribution["buckets"], answers) if numeric else []
    )
    distribution["category_items"] = (
        category_items(distribution["categories"], answers) if categorical else []
    )
    narrowed = filters.get("score_source") or filters.get("annotator_id")
    everyone: Any = None
    if narrowed:
        # Beside one giver's few answers there can be very many of the others:
        # as many of them count as on the page of everybody.
        of_all = {
            key: value
            for key, value in filters.items()
            if key not in ("score_source", "annotator_id")
        }
        begin = base.latest_rows_begin(live(start, end, of_all), label)
        everyone = base.project_scores(
            project, organization, start=begin or start, end=end, filters=of_all
        ).filter(label=label)
    counts = Counter(answer.value for answer in answers)
    follow = None
    if label.type == AnnotationTypeChoices.CATEGORICAL.value:
        known = {entry["value"] for entry in distribution["categories"]}
        known.update(answer_form(label)["choices"])
        if category in known:
            follow = category
        elif narrowed:
            [given] = categories_given([label], everyone).values()
            follow = category if category in given else given_most(label, given)
    top = headline(label, distribution, counts, follow)
    trend_details(
        report["trend"],
        answers,
        kind=distribution["kind"],
        category=top["category"],
        day_of=day_grouper(tz, step),
        tz=tz,
        step=step,
        start=start,
        end=end,
    )

    before_start, before_end = period_before(start, end)
    try:
        before_rows = base._label_rows(scores(before_start, before_end), label)
    except base.ScoreAnalyticsReadBoundExceeded:
        # The range itself is within the bound: it stands without a comparison.
        before_rows = None
    before_answers = answers_of(label, before_rows or ())
    traces, traces_before = trace_counts(answers), trace_counts(before_answers)
    before, change = compare_periods(label, top["category"], traces, traces_before)

    queryset = scores(start, end)
    is_text = distribution["kind"] == "text"
    with_words = None if is_text else _with_words(label, queryset)
    noted = [] if with_words is None else _words_page(label, with_words, 0, MAX_WRITTEN)
    names = user_names(
        {
            answer.annotator_id
            for answer in answers
            if answer.annotator_id and answer.score_source == ScoreSource.HUMAN.value
        }
    )
    people = givers(label, top["category"], answers, names)
    agreement = reviewers(label, answers, names)
    against_users = reviewers_and_end_users(label, answers, names)
    if is_text:
        written, written_total = written_answers(answers, names), len(answers)
    else:
        written = [_written(answer, text, names) for answer, text in noted]
        written_total = len(noted)
        if with_words is not None and written_total == MAX_WRITTEN:
            written_total = with_words.count()
    differences = [
        entry
        for found in (agreement, against_users)
        for entry in (found or {}).get("differences", ())
    ]
    add_comments(differences)
    add_titles(project, [entry["item"] for entry in (*written, *differences)])
    report["details"] = {
        "headline": top,
        "scale": label_scale(label),
        "form": answer_form(label),
        "items": count_items(answers),
        "before": before,
        "before_window": {"start": before_start, "end": before_end},
        "before_too_many": before_rows is None,
        "before_shares": shares_of(
            label, distribution, Counter(answer.value for answer in before_answers)
        ),
        "change": change,
        "moved_answer": answer_that_moved(label, traces, traces_before, change),
        "people": _listed(people),
        "people_total": len(people),
        # The choices of whose answers to look at stay while one is chosen.
        "given_by": named_givers(
            # The picked one counts as on this page, also from before the others.
            counts_by_giver(everyone)
            | Counter(
                {
                    (entry["score_source"], entry["annotator_id"]): entry["n"]
                    for entry in people
                }
            )
        )
        if narrowed
        else [
            {key: entry[key] for key in ("score_source", "annotator_id", "name", "n")}
            for entry in _listed(people)
        ],
        "reviewers": agreement,
        "end_users": against_users,
        "said_most": said_most(answers) if is_text else [],
        "written": written,
        "written_total": written_total,
        "compare_with": compare_with(
            label, labels[0], rows, queryset, live(start, end, filters)
        ),
        "items_from": lists_begin_at(project, answers),
        "last_at": None if answers else last_scored_at(scores(None, None), label),
    }
    return report
