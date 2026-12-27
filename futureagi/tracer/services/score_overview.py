"""Every score of an Observe project at once, for the Annotation scores page.

One Postgres statement counts, however many scores the project has: it reads
the latest ``OVERVIEW_MAX_ROWS`` scores of the range and of the equally long
period before it, and groups those. Where they begin is one probe of the
index on the project and the time, so what lies before is never read. A project
with more than that is not refused: the answer says from when on it counts.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from django.db import connections

from model_hub.models.choices import ScoreSource
from model_hub.models.score import Score
from tracer.services import score_analytics as base
from tracer.services.score_details import (
    ITEM_KINDS,
    answer_that_moved,
    categories_given,
    compare_periods,
    counts_by_giver,
    given_most,
    headline,
    label_scale,
    last_scored_at,
    majority_of,
    named_givers,
    parse_value,
    period_before,
    without_addresses,
    written_answer_sql,
)

OVERVIEW_MAX_ROWS = 100_000
# With a filter fewer of the latest scores count, so more are looked through.
OVERVIEW_MAX_FILTERED_ROWS = 1_000_000
OVERVIEW_BINS = 10
# Categories drawn in a row; the rest are one "other" bar.
OVERVIEW_CATEGORIES = 6
MAX_SAID_TEXT = 200

# ``scores`` is read once and grouped six ways. 'said' counts the traces and
# sessions by the set of answers each was given, because the answers of one are
# alike and count together in what is told from chance. A text score has no
# such sets: each answer is its own, and only how many there are is counted.
# 'differ' is one row for each thing on which the people who scored it, by their
# latest answers, did not all store the same value. 'text' is what was written
# most often, as the score's own page says it first; of texts that were each
# written once, the latest.
_SQL = """
WITH scores AS MATERIALIZED ({scores}),
marked AS (
    SELECT *, created_at >= %s AS in_range,
           CASE source_type
               WHEN 'observation_span'
                   THEN concat(trace_id::text, '/', observation_span_id)
               WHEN 'trace_session' THEN trace_session_id::text
               ELSE trace_id::text END AS item,
           CASE source_type
               WHEN 'trace_session' THEN trace_session_id::text
               ELSE coalesce(trace_id::text, observation_span_id) END AS whole
    FROM scores),
worded AS (
    SELECT * FROM (
        SELECT label_id, in_range, created_at, {written_answer} AS words
        FROM marked WHERE label_id = ANY(%s::uuid[])) AS texts
    WHERE words ~ '\\S')
SELECT 'read' AS part, NULL::uuid AS label_id, NULL::text AS a, NULL::text AS b,
       count(*) AS n, min(created_at) AS at
FROM marked
UNION ALL
SELECT 'said', label_id, CASE WHEN in_range THEN 'now' ELSE 'before' END, said,
       count(*), NULL::timestamptz
FROM (SELECT label_id, in_range, jsonb_agg(value ORDER BY value)::text AS said
      FROM marked WHERE NOT label_id = ANY(%s::uuid[])
      GROUP BY label_id, in_range, whole) AS sets
GROUP BY 2, 3, 4
UNION ALL
SELECT 'texts', label_id, CASE WHEN in_range THEN 'now' ELSE 'before' END,
       NULL::text, count(*), NULL::timestamptz
FROM worded GROUP BY 2, 3
UNION ALL
SELECT 'giver', label_id, score_source,
       CASE WHEN score_source = %s THEN annotator_id::text END,
       count(*), max(created_at)
FROM marked WHERE in_range GROUP BY 2, 3, 4
UNION ALL
SELECT 'item', NULL::uuid, source_type, NULL::text, count(DISTINCT item),
       NULL::timestamptz
FROM marked WHERE in_range GROUP BY 3
UNION ALL
SELECT 'differ', label_id, NULL::text, jsonb_agg(value)::text, 1,
       NULL::timestamptz
FROM (SELECT DISTINCT ON (label_id, source_type, item, annotator_id)
             label_id, source_type, item, value
      FROM marked
      WHERE in_range AND score_source = %s AND annotator_id IS NOT NULL
        AND NOT label_id = ANY(%s::uuid[])
      ORDER BY label_id, source_type, item, annotator_id, created_at DESC) AS said
GROUP BY label_id, source_type, item HAVING count(DISTINCT value) > 1
UNION ALL
(SELECT DISTINCT ON (label_id) 'text', label_id, NULL::text, words, n, at
 FROM (SELECT label_id, (array_agg(words ORDER BY created_at DESC))[1] AS words,
              count(*) AS n, max(created_at) AS at
       FROM worded WHERE in_range GROUP BY label_id, lower(words)) AS repeated
 ORDER BY label_id, n DESC, at DESC)
"""


def _cut_at(
    project: Any, *, start: datetime, end: datetime, rows: int
) -> datetime | None:
    """When the ``rows``-th latest score of the range was given; None when it
    holds fewer. Read from ``score_proj_created_live_idx`` alone."""
    times = (
        Score.no_workspace_objects.filter(
            tracer_project_id=project.id,
            deleted=False,
            created_at__gte=start,
            created_at__lt=end,
        )
        .order_by("-created_at")
        .values_list("created_at", flat=True)
    )
    return next(iter(times[rows - 1 : rows]), None)


def _read(queryset: Any, text_label_ids: list[str], start: datetime) -> list[tuple]:
    limited = queryset.order_by("-created_at").values(
        "label_id",
        "value",
        "score_source",
        "annotator_id",
        "created_at",
        "source_type",
        "trace_id",
        "observation_span_id",
        "trace_session_id",
    )[:OVERVIEW_MAX_ROWS]
    sql, params = limited.query.sql_with_params()
    with connections[queryset.db].cursor() as cursor:
        cursor.execute(
            _SQL.replace("{written_answer}", written_answer_sql("value")).replace(
                "{scores}", sql
            ),
            [
                *params,
                start,
                text_label_ids,
                text_label_ids,
                ScoreSource.HUMAN.value,
                ScoreSource.HUMAN.value,
                text_label_ids,
            ],
        )
        rows: list[tuple] = cursor.fetchall()
    return rows


def _answers(traces: Counter[tuple[Any, ...]]) -> Counter[Any]:
    """How often each answer was given, of traces counted by their answers."""
    counts: Counter[Any] = Counter()
    for values, n in traces.items():
        for value in values:
            counts[value] += n
    return counts


def _spread(label: Any, now: Counter[Any]) -> list[dict[str, Any]]:
    """A small drawing of the answers: a bar per star, range or category."""
    kind = base.kind_of(label.type)
    if kind == "numeric":
        try:
            buckets = base.label_buckets(label, list(now.elements()), OVERVIEW_BINS)
        except base.ScoreAnalyticsInvalidData:
            return []
        return [
            {
                "value": None,
                "lower": bucket["lower"],
                "upper": bucket["upper"],
                "count": bucket["count"],
            }
            for bucket in buckets
        ]
    if kind == "categorical":
        observed: Counter[str] = Counter()
        for chosen, count in now.items():
            for value in chosen:
                observed[value] += count
        order = base.label_categories(label, observed)
        bars = [
            {
                "value": value,
                "lower": None,
                "upper": None,
                "count": observed.get(value, 0),
            }
            for value in order[:OVERVIEW_CATEGORIES]
        ]
        rest = sum(observed.get(value, 0) for value in order[OVERVIEW_CATEGORIES:])
        if rest:
            bars.append({"value": None, "lower": None, "upper": None, "count": rest})
        return bars
    return []


def _row(
    label: Any,
    traces: Counter[tuple[Any, ...]],
    traces_before: Counter[tuple[Any, ...]],
    givers: list[tuple[str, str | None, int, datetime]],
    said_most: dict[str, Any] | None,
    before_complete: bool,
    differing: dict[str, int],
    follow: str | None,
) -> dict[str, Any]:
    kind = base.kind_of(label.type)
    now = _answers(traces)
    n = sum(now.values())
    distribution: dict[str, Any] = {
        "kind": kind,
        "n": n,
        "mean": None,
        "categories": [],
    }
    if kind == "numeric":
        distribution["mean"] = base.stats.numeric_mean(list(now.elements()))
    elif kind == "categorical":
        observed: Counter[str] = Counter()
        for chosen, count in now.items():
            for value in chosen:
                observed[value] += count
        distribution["categories"] = [
            {"value": value, "count": observed.get(value, 0)}
            for value in base.label_categories(label, observed)
        ]
    top = headline(label, distribution, now, follow)
    earlier, change = (
        compare_periods(label, top["category"], traces, traces_before)
        if before_complete
        else (None, None)
    )
    sources: Counter[str] = Counter()
    for source, _, count, _ in givers:
        sources[source] += count
    return {
        "label": base.label_summary(label),
        "kind": kind,
        "n": n,
        "headline": top,
        "said_most": said_most,
        "scale": label_scale(label),
        "spread": _spread(label, now),
        "before": earlier,
        "change": change,
        "moved_answer": answer_that_moved(label, traces, traces_before, change),
        "people": len({person for source, person, *_ in givers if person}),
        **differing,
        "sources": [
            {"score_source": source, "n": count}
            for source, count in sources.most_common()
        ],
        "last_at": max(at for *_, at in givers),
    }


def _everyone(
    project: Any,
    organization: Any,
    label_ids: Iterable[str],
    before_start: datetime,
    start: datetime,
    end: datetime,
    filters: dict[str, Any],
) -> Any:
    """The scores the page counts when nobody is picked: the choices of whose
    scores to look at stay while one is chosen, and one giver's categories are
    set against those of all."""
    cut = _cut_at(project, start=before_start, end=end, rows=OVERVIEW_MAX_ROWS)
    return base.project_scores(
        project,
        organization,
        start=max(start, cut) if cut else start,
        end=end,
        filters={
            key: value
            for key, value in filters.items()
            if key not in ("score_source", "annotator_id")
        },
    ).filter(label_id__in=list(label_ids))


def score_overview(
    project: Any,
    organization: Any,
    *,
    start: datetime,
    end: datetime,
    filters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    filters = filters or {}
    labels, labels_truncated = base.project_labels(project, organization)
    before_start, _ = period_before(start, end)
    report: dict[str, Any] = {
        "window": {"start": start, "end": end},
        "before_window": {"start": before_start, "end": start},
        "labels_truncated": labels_truncated,
        "n": 0,
        "items": dict.fromkeys(ITEM_KINDS.values(), 0),
        "people": 0,
        "sources": [],
        "given_by": [],
        "counted_from": None,
        "before_counted": True,
        "scores": [],
        "unscored": [],
        "last_at": None,
    }
    if not labels:
        return report

    by_id = {str(label.id): label for label in labels}
    text_ids = [
        key for key, label in by_id.items() if base.kind_of(label.type) == "text"
    ]
    cut = _cut_at(
        project,
        start=before_start,
        end=end,
        rows=OVERVIEW_MAX_FILTERED_ROWS if filters else OVERVIEW_MAX_ROWS,
    )
    rows = _read(
        base.project_scores(
            project,
            organization,
            start=cut or before_start,
            end=end,
            filters=filters,
        ).filter(label_id__in=list(by_id)),
        text_ids,
        start,
    )

    counts: dict[tuple[str, str], Counter[Any]] = defaultdict(Counter)
    given: dict[str, list[tuple[str, str | None, int, datetime]]] = defaultdict(list)
    said_most: dict[str, dict[str, Any]] = {}
    differ: Counter[str] = Counter()
    tied: Counter[str] = Counter()
    before_complete = True
    for part, label_id, a, b, n, at in rows:
        key = str(label_id) if label_id else ""
        if part == "read":
            since = at if n >= OVERVIEW_MAX_ROWS else cut
            if since is not None:
                # Older ones were left out: of the period before, or of both.
                before_complete = False
                report["before_counted"] = False
                if since > start:
                    report["counted_from"] = since
        elif part == "said":
            label = by_id[key]
            parsed = (parse_value(label, value) for value in json.loads(b))
            values = tuple(value for value in parsed if value is not None)
            if values:
                counts[key, a][values] += n
        elif part == "texts":
            counts[key, a][(None,)] += n
        elif part == "giver":
            given[key].append((a, b, n, at))
        elif part == "differ":
            # One choice can be stored in two ways; the page compares answers.
            label = by_id[key]
            answers = [parse_value(label, value) for value in json.loads(b)]
            said = [
                tuple(sorted(value)) if isinstance(value, tuple) else value
                for value in answers
                if value is not None
            ]
            if len(set(said)) > 1:
                differ[key] += 1
                tied[key] += majority_of(said) is None
        elif part == "item":
            report["items"][ITEM_KINDS[a]] = n
        elif part == "text":
            # In a line of a list no address is of use, nor known whose
            # recording it leads to (``hold_back_recordings`` asks that).
            text = " ".join(without_addresses(b).split())[:MAX_SAID_TEXT]
            if text:
                said_most[key] = {"text": text, "n": n}

    everyone = (
        _everyone(project, organization, by_id, before_start, start, end, filters)
        if filters
        else None
    )
    narrowed = filters.get("score_source") or filters.get("annotator_id")
    categories = categories_given(labels, everyone) if narrowed else {}
    sources: Counter[str] = Counter()
    people: set[str] = set()
    givers: Counter[tuple[str, str | None]] = Counter()
    for key, label in by_id.items():
        now = counts[key, "now"]
        if not sum(now.values()):
            report["unscored"].append(base.label_summary(label))
            continue
        report["scores"].append(
            _row(
                label,
                now,
                counts[key, "before"],
                given[key],
                said_most.get(key),
                before_complete,
                {"differ": differ[key], "tied": tied[key]},
                given_most(label, categories.get(key)),
            )
        )
        for source, person, n, _ in given[key]:
            sources[source] += n
            givers[source, person] += n
            if person:
                people.add(person)
    report["scores"].sort(key=lambda row: (-row["n"], row["label"]["name"].lower()))
    report["n"] = sum(row["n"] for row in report["scores"])
    report["people"] = len(people)
    report["given_by"] = named_givers(
        givers if everyone is None else counts_by_giver(everyone) | givers
    )
    report["sources"] = [
        {"score_source": source, "n": n} for source, n in sources.most_common()
    ]
    if not report["scores"]:
        # A deleted label keeps its scores, and no range shows those.
        report["last_at"] = last_scored_at(
            base.project_scores(
                project, organization, start=None, end=None, filters=filters
            ).filter(label_id__in=list(by_id))
        )
    return report
