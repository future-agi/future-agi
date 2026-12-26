"""One score of an Observe project in full, for the Annotation scores page.

``score_analytics`` counts a score's answers; this says what a person needs to
act on them, from the same rows: what each bar and day opens, the period
before, who scored, where the people who scored the same thing differ, and the
latest written answers or comments.

Reads for one request, whatever the volume: the rows of the window and of the
period before (each at most ``SCORE_ANALYTICS_MAX_ROWS``), the names of the
people, the latest comments, and one ClickHouse point read for the titles of
the traces that are listed.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Any

import structlog
from django.utils import timezone

from accounts.models.user import User
from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from tracer.services import score_analytics as base
from tracer.services.score_stats import (
    mean_change,
    moments,
    reviewer_agreement,
    share_change,
)

logger = structlog.get_logger(__name__)

# People, differences and written answers listed; the counts beside them cover all.
MAX_PEOPLE = 50
MAX_DIFFERENCES = 50
MAX_WRITTEN = 20
MAX_TITLE_LENGTH = 160
# Listed sessions are named by their first trace, found among at most so many.
MAX_SESSION_TRACES = 5_000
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

    @property
    def item(self) -> tuple[str, str | None, str | None]:
        """What was scored. A span id is unique only inside its trace."""
        if self.source_type == "observation_span":
            return (self.source_type, self.trace_id, self.span_id)
        if self.source_type == "trace_session":
            return (self.source_type, None, self.session_id)
        return (self.source_type, self.trace_id, None)


def _text(value: Any) -> str | None:
    return None if value is None else str(value)


def parse_value(label: Any, value: Any) -> Any:
    """The answer in one stored value, or None when it holds none."""
    kind = base.kind_of(label.type)
    if kind == "numeric":
        return base.numeric_value(value, label.type)
    if kind == "categorical":
        return tuple(base.categorical_values(value, label.type)) or None
    return base.stats.scalar(value, label.type)


def answers_of(label: Any, rows: Iterable[Sequence[Any]]) -> list[Answer]:
    answers = []
    for (
        value,
        at,
        trace_id,
        span_id,
        source_type,
        session_id,
        annotator,
        source,
    ) in rows:
        parsed = parse_value(label, value)
        if parsed is None:
            continue
        answers.append(
            Answer(
                value=parsed,
                at=at,
                source_type=source_type,
                trace_id=_text(trace_id),
                span_id=_text(span_id),
                session_id=_text(session_id),
                annotator_id=_text(annotator),
                score_source=source,
            )
        )
    return answers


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
    day_of: Callable[[datetime], date],
    tz: tzinfo,
    step: str,
    start: datetime,
    end: datetime,
) -> None:
    """Adds to each point the instants it covers (inside the asked range, so
    the list opened with them holds the same answers) and what was scored."""
    grouped: dict[str, list[Answer]] = defaultdict(list)
    for answer in answers:
        grouped[day_of(answer.at).isoformat()].append(answer)
    length = timedelta(days=7 if step == "week" else 1)
    for point in trend:
        day = date.fromisoformat(point["date"])
        point["start"] = max(_instant(day, tz), start)
        point["end"] = min(_instant(day + length, tz), end)
        point["items"] = count_items(grouped.get(point["date"], ()))


# ── the number read first, and the period before ────────────────────────────


def headline(label: Any, distribution: dict[str, Any]) -> dict[str, Any]:
    """The number people read first: the share of thumbs up, the average, or
    the share of the answer given most often."""
    n, kind = distribution["n"], distribution["kind"]
    if not n or kind == "text":
        return {"value": None, "category": None}
    if kind == "numeric":
        return {"value": distribution["mean"], "category": None}
    categories = distribution["categories"]
    if label.type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        top = next(entry for entry in categories if entry["value"] == "up")
    else:
        top = max(categories, key=lambda entry: entry["count"])
    return {"value": top["count"] / n, "category": top["value"]}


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
    now: Counter[Any],
    before: Counter[Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """``now`` and ``before`` count the parsed answers of each period. Returns
    the headline of the period before and the change since."""
    kind = base.kind_of(label.type)
    before_n = sum(before.values())
    if kind == "text":
        return ({"n": before_n, "value": None} if before_n else None), None
    if not before_n:
        return None, None
    if kind == "numeric":
        now_moments, before_moments = moments(now.items()), moments(before.items())
        value, change = before_moments["mean"], mean_change(now_moments, before_moments)
    else:

        def hits(counts: Counter[Any]) -> int:
            return sum(n for chosen, n in counts.items() if category in chosen)

        value = hits(before) / before_n if category is not None else None
        change = (
            share_change(hits(now), sum(now.values()), hits(before), before_n)
            if category is not None
            else None
        )
    if change is not None:
        change["better"] = (
            change["delta"] > 0
            if change["clear"] and change["delta"] and higher_is_better(label)
            else None
        )
    return {"n": before_n, "value": value}, change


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


def givers(
    label: Any, category: str | None, answers: Iterable[Answer], names: dict[str, str]
) -> list[dict[str, Any]]:
    """Each person, then the end users, the API and the rest, by how much they
    scored: their own headline and what they scored."""
    grouped: dict[tuple[str, str | None], list[Answer]] = defaultdict(list)
    for answer in answers:
        grouped[_person_of(answer)].append(answer)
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


# ── do they agree ───────────────────────────────────────────────────────────


def reviewers(
    label: Any, answers: Iterable[Answer], names: dict[str, str]
) -> dict[str, Any] | None:
    """How the people who scored the same trace, span or session agree, and
    where they differ. Each person counts once per item, with their latest
    answer. End users and the API are not reviewers. None for text."""
    kind = base.kind_of(label.type)
    if kind == "text":
        return None
    numeric = kind == "numeric"
    by_item: dict[Any, dict[str, Answer]] = defaultdict(dict)
    for answer in answers:
        if answer.score_source != ScoreSource.HUMAN.value or not answer.annotator_id:
            continue
        by_person = by_item[answer.item]
        known = by_person.get(answer.annotator_id)
        if known is None or answer.at > known.at:
            by_person[answer.annotator_id] = answer
    shared = [
        list(by_person.values()) for by_person in by_item.values() if len(by_person) > 1
    ]

    def comparable(answer: Answer) -> Any:
        return answer.value if numeric else tuple(sorted(answer.value))

    groups = [[comparable(answer) for answer in given] for given in shared]
    result = reviewer_agreement(groups, numeric=numeric)
    result["min_overlap"] = base.MIN_OVERLAP
    result["items"] = count_items(given[0] for given in shared)
    differing = []
    for given, values in zip(shared, groups, strict=True):
        if len(set(values)) == 1:
            continue
        differing.append((max(values) - min(values) if numeric else None, given))
    differing.sort(
        key=lambda entry: (entry[0] or 0, max(answer.at for answer in entry[1])),
        reverse=True,
    )
    result["differ"] = len(differing)
    result["differences"] = [
        {
            "item": _item_ref(given[0]),
            "at": max(answer.at for answer in given),
            "gap": gap,
            "answers": [
                {
                    "annotator_id": answer.annotator_id,
                    "name": names.get(answer.annotator_id or ""),
                    "value": answer.value if numeric else None,
                    "values": [] if numeric else list(answer.value),
                }
                for answer in sorted(
                    given, key=lambda answer: names.get(answer.annotator_id or "", "")
                )
            ],
        }
        for gap, given in differing[:MAX_DIFFERENCES]
    ]
    return result


# ── what they wrote ─────────────────────────────────────────────────────────


def _written(answer: Answer, text: str, names: dict[str, str]) -> dict[str, Any]:
    value = answer.value
    return {
        "text": text,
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


def comments(label: Any, queryset: Any) -> list[tuple[Answer, str]]:
    """The latest comments left beside the answers of any other score."""
    rows = list(
        queryset.filter(label=label)
        .exclude(notes__isnull=True)
        .exclude(notes="")
        .order_by("-created_at", "-id")
        .values_list(*base.ROW_FIELDS, "notes")[:MAX_WRITTEN]
    )
    result = []
    for *row, notes in rows:
        parsed = answers_of(label, [row])
        if parsed and str(notes).strip():
            result.append((parsed[0], str(notes).strip()))
    return result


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
    from tracer.services.clickhouse.v2 import get_reader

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


# ── the last score, when the range holds none ───────────────────────────────


def last_scored_at(queryset: Any, label: Any = None) -> datetime | None:
    """When the newest score was given, at any time. One index probe for a
    project (created_at, live rows); for one score one per kind of source, on
    (source_type, label, created_at)."""
    ordered = queryset.order_by("-created_at").values_list("created_at", flat=True)
    last: datetime | None
    if label is None:
        last = ordered.first()
        return last
    probes = [
        ordered.filter(label=label, source_type=source_type)[:1]
        for source_type in base.OBSERVE_SOURCE_TYPES
    ]
    last = max(probes[0].union(*probes[1:], all=True), default=None)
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
) -> dict[str, Any]:
    """``score_analytics`` with the details above for the score in ``label``."""
    filters = filters or {}
    rows: list[Any] = []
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
    )
    step = trend_step(start, end, len(rows))
    report.update(trend_step=step, details=None)
    if label is None:
        return report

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
    trend_details(
        report["trend"],
        answers,
        day_of=day_grouper(tz, step),
        tz=tz,
        step=step,
        start=start,
        end=end,
    )

    top = headline(label, distribution)
    before_start, before_end = period_before(start, end)
    try:
        before_rows = base._label_rows(
            base.project_scores(
                project,
                organization,
                start=before_start,
                end=before_end,
                filters=filters,
            ),
            label,
        )
    except base.ScoreAnalyticsReadBoundExceeded:
        # The range itself is within the bound: it stands without a comparison.
        before_rows = None
    before, change = compare_periods(
        label,
        top["category"],
        Counter(answer.value for answer in answers),
        Counter(answer.value for answer in answers_of(label, before_rows or ())),
    )

    queryset = base.project_scores(
        project, organization, start=start, end=end, filters=filters
    )
    is_text = distribution["kind"] == "text"
    noted = [] if is_text else comments(label, queryset)
    names = user_names(
        {
            answer.annotator_id
            for answer in answers
            if answer.annotator_id and answer.score_source == ScoreSource.HUMAN.value
        }
    )
    people = givers(label, top["category"], answers, names)
    agreement = reviewers(label, answers, names)
    written = (
        written_answers(answers, names)
        if is_text
        else [_written(answer, text, names) for answer, text in noted]
    )
    add_titles(
        project,
        [
            *(entry["item"] for entry in written),
            *(entry["item"] for entry in (agreement or {}).get("differences", ())),
        ],
    )
    report["details"] = {
        "headline": top,
        "scale": label_scale(label),
        "items": count_items(answers),
        "before": before,
        "before_window": {"start": before_start, "end": before_end},
        "before_too_many": before_rows is None,
        "change": change,
        "people": people[:MAX_PEOPLE],
        "people_total": len(people),
        "reviewers": agreement,
        "written": written,
        "last_at": None
        if answers
        else last_scored_at(
            base.project_scores(
                project,
                organization,
                start=None,
                end=None,
                filters=filters,
            ),
            label,
        ),
    }
    return report
