"""Score analytics for one Observe project: distribution, trend and agreement.

Scores are Postgres rows (``model_hub.Score``) scoped to an Observe project by
the indexed ``tracer_project_id`` (see ``annotation_label_source``), so this is
one bounded Postgres read per requested score name: at most
``SCORE_ANALYTICS_MAX_ROWS`` rows in a window of at most
``SCORE_ANALYTICS_MAX_DAYS`` days. A read past the bound fails closed rather
than publishing statistics over a silently truncated sample.

The agreement statistics are the ones the eval agreement report reads
(``model_hub.services.eval_agreement_stats``). An answer is read in every shape
it is stored in (``held_answer``).
"""

import math
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import UTC, timedelta
from functools import partial
from typing import Any

from django.db.models import Exists, OuterRef, Q

import model_hub.services as _model_hub_services
from model_hub.models.choices import AnnotationTypeChoices
from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from model_hub.utils.annotation_queue_helpers import scores_in_their_own_organization
from tracer.utils.score_filter import (
    SCORE_ANSWER_KEYS_BY_TYPE,
    THUMBS_DOWN_WORDS,
    THUMBS_UP_WORDS,
)

_eval_agreement_stats: Any
try:
    from model_hub.services import (
        eval_agreement_stats as _imported_eval_agreement_stats,
    )

    _eval_agreement_stats = _imported_eval_agreement_stats
except ImportError:
    from types import SimpleNamespace as _SimpleNamespace

    def _nonblank(value):
        return isinstance(value, str) and bool(value.strip())

    def _finite(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            result = float(value)
            return result if math.isfinite(result) else None
        except OverflowError:
            return None

    def _scalar(value, label_type):
        if label_type == "categorical":
            selected = value.get("selected") if isinstance(value, dict) else value
            if isinstance(selected, str):
                selected = [selected]
            if not isinstance(selected, list) or len(selected) != 1:
                return None
            choice = str(selected[0])
            return choice if _nonblank(choice) else None
        if label_type == "text":
            text_val = value.get("text") if isinstance(value, dict) else value
            return text_val if _nonblank(text_val) else None
        if label_type == "thumbs_up_down":
            thumb = value.get("value") if isinstance(value, dict) else value
            return thumb if thumb in ("up", "down") else None
        number = (
            value.get("rating" if label_type == "star" else "value")
            if isinstance(value, dict)
            else value
        )
        if isinstance(number, str):
            try:
                number = float(number)
            except (ValueError, OverflowError):
                return None
        return _finite(number)

    def _numeric_mean(values):
        if not values:
            return None
        try:
            return _finite(float(sum(values) / len(values)))
        except OverflowError:
            return None

    def _spearman(pairs):
        def _ranks(values):
            counts = Counter(values)
            rank, lookup = 1, {}
            for val in sorted(counts):
                count = counts[val]
                lookup[val] = rank + (count - 1) / 2
                rank += count
            return [lookup[val] for val in values]

        if len(pairs) < 2:
            return None
        xs, ys = (
            _ranks([item["judge"] for item in pairs]),
            _ranks([item["human"] for item in pairs]),
        )
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        dx, dy = [v - mx for v in xs], [v - my for v in ys]
        denom = math.sqrt(sum(v * v for v in dx) * sum(v * v for v in dy))
        return (
            sum(a * b for a, b in zip(dx, dy, strict=True)) / denom if denom else None
        )

    def _statistics(pairs, numeric):
        n = len(pairs)
        if numeric:
            return {
                "n": n,
                "numeric": True,
                "accuracy": None,
                "kappa": None,
                "labels": [],
                "matrix": [],
                "per_label": [],
                "mad": None,
                "spearman": _spearman(pairs),
            }
        labels = sorted({item[side] for item in pairs for side in ("judge", "human")})
        if len(labels) > 100:
            raise ValueError("Too many distinct verdicts for a categorical report.")
        counts = Counter((item["human"], item["judge"]) for item in pairs)
        human = Counter(item["human"] for item in pairs)
        judge = Counter(item["judge"] for item in pairs)
        accuracy = (
            sum(item["human"] == item["judge"] for item in pairs) / n if n else None
        )
        chance = (
            sum(human[label] * judge[label] for label in labels) / (n * n) if n else 1
        )
        per_label = []
        for label in labels:
            tp = counts[label, label]
            precision = tp / judge[label] if judge[label] else None
            recall = tp / human[label] if human[label] else None
            per_label.append(
                {
                    "label": label,
                    "precision": precision,
                    "recall": recall,
                    "f1": 2 * tp / (judge[label] + human[label]),
                    "support": human[label],
                }
            )
        return {
            "n": n,
            "numeric": False,
            "accuracy": accuracy,
            "kappa": (accuracy - chance) / (1 - chance)
            if (accuracy is not None and n and chance < 1)
            else None,
            "labels": labels,
            "matrix": [[counts[h, j] for j in labels] for h in labels],
            "per_label": per_label,
            "mad": None,
            "spearman": None,
        }

    _eval_agreement_stats = _SimpleNamespace(
        nonblank=_nonblank,
        finite=_finite,
        scalar=_scalar,
        numeric_mean=_numeric_mean,
        spearman=_spearman,
        statistics=_statistics,
    )

stats: Any = (
    getattr(_model_hub_services, "eval_agreement_stats", None) or _eval_agreement_stats
)

SCORE_ANALYTICS_MAX_ROWS = 50_000
# A 12-month preset spanning Feb 29 (plus the picker's hour floor) fits.
SCORE_ANALYTICS_MAX_DAYS = 370
SCORE_ANALYTICS_MAX_LABELS = 200
MIN_OVERLAP = 5
DEFAULT_BINS = 10
MAX_BINS = 50
MAX_SCATTER_POINTS = 500
MAX_CATEGORIES = 100

# The smallest step a stored time takes.
_NEXT_INSTANT = timedelta(microseconds=1)

# Scores on Observe objects; dataset rows, prompt runs and calls are not here.
OBSERVE_SOURCE_TYPES = ("trace", "observation_span", "trace_session")

NUMERIC_TYPES = {AnnotationTypeChoices.NUMERIC.value, AnnotationTypeChoices.STAR.value}
CATEGORICAL_TYPES = {
    AnnotationTypeChoices.CATEGORICAL.value,
    AnnotationTypeChoices.THUMBS_UP_DOWN.value,
}
THUMBS = ["up", "down"]


class ScoreAnalyticsReadBoundExceeded(Exception):
    """More scores in the window than one analytics read may load."""


class ScoreAnalyticsInvalidData(ValueError):
    """Stored scores the analytics cannot summarise (e.g. a value span too
    wide for a float); refused instead of answering with a 500."""


def kind_of(label_type):
    if label_type in NUMERIC_TYPES:
        return "numeric"
    if label_type in CATEGORICAL_TYPES:
        return "categorical"
    return "text"


# ── answer parsing ──────────────────────────────────────────────────────────


def held_answer(value, answer_type):
    """The answer in one stored value: under the first of its keys that is
    there, or the value itself where it is bare. The ``score`` filter reads it
    by the same keys, so the lists hold what is counted here."""
    if not isinstance(value, dict):
        return value
    keys = SCORE_ANSWER_KEYS_BY_TYPE[answer_type]
    return next((value[key] for key in keys if key in value), None)


def numeric_value(value, label_type):
    number = held_answer(value, "number")
    return None if isinstance(number, dict) else stats.scalar(number, label_type)


def text_value(value):
    text = held_answer(value, "text")
    return text if stats.nonblank(text) else None


def _thumb(answer):
    if isinstance(answer, bool):
        return "up" if answer else "down"
    if isinstance(answer, str):
        lowered = answer.strip().lower()
        if lowered in THUMBS_UP_WORDS:
            return "up"
        if lowered in THUMBS_DOWN_WORDS:
            return "down"
    return None


def categorical_values(value, label_type):
    """Every chosen value of one answer (a multi-choice answer has several)."""
    if label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        thumb = _thumb(held_answer(value, "thumbs"))
        return [thumb] if thumb else []
    selected = held_answer(value, "categorical")
    if isinstance(selected, str):
        # One choice, as the score validator and agreement report read it;
        # an option label may itself contain a comma.
        selected = [selected]
    if not isinstance(selected, list):
        return []
    return list(
        dict.fromkeys(str(item) for item in selected if stats.nonblank(str(item)))
    )


def single_category(value, label_type):
    """The one chosen value, or None for a blank or multi-choice answer."""
    values = categorical_values(value, label_type)
    return values[0] if len(values) == 1 else None


def answer_in(value, label_type):
    """The answer in one stored value, or None when it holds none: a float, a
    tuple of chosen values or a text."""
    kind = kind_of(label_type)
    if kind == "numeric":
        return numeric_value(value, label_type)
    if kind == "categorical":
        return tuple(categorical_values(value, label_type)) or None
    return text_value(value)


def list_cell(value, label_type):
    """The answer in one stored value as the lists of traces, spans and
    sessions hold it: a float, whether the thumb is up, the list of chosen
    options or a text; None when it holds none, so that a list shows what is
    counted here. The value of a label of another type stays as it is."""
    if label_type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        answer = answer_in(value, label_type)
        return None if answer is None else answer == ("up",)
    if label_type == AnnotationTypeChoices.CATEGORICAL.value:
        return categorical_values(value, label_type) or None
    if label_type in NUMERIC_TYPES or label_type == AnnotationTypeChoices.TEXT.value:
        return answer_in(value, label_type)
    return value


# ── aggregates (pure) ───────────────────────────────────────────────────────


def _clean(number):
    return int(number) if float(number).is_integer() else float(number)


def numeric_histogram(values, bins=DEFAULT_BINS, lower=None, upper=None):
    """Equal-width buckets over [lower, upper], widened to fit every value.

    Buckets are half-open except the last, which includes the maximum.
    """
    if not values:
        return []
    lo = min(values) if lower is None else min(lower, min(values))
    hi = max(values) if upper is None else max(upper, max(values))
    if lo == hi:
        return [{"lower": _clean(lo), "upper": _clean(hi), "count": len(values)}]
    if not math.isfinite((hi - lo) * bins):
        # Each value is finite but the span (or the scaled bucket index,
        # at most (hi - lo) * bins) overflows: values near ±1e308.
        raise ScoreAnalyticsInvalidData("These scores span too wide a range to chart.")
    edges = _bucket_edges(lo, hi, bins)
    counts = [0] * bins
    for value in values:
        counts[bucket_index(value, edges)] += 1
    return [
        {
            "lower": _clean(edges[i]),
            "upper": _clean(hi if i == bins - 1 else edges[i + 1]),
            "count": count,
        }
        for i, count in enumerate(counts)
    ]


def _bucket_edges(lo, hi, bins):
    """The lower edge of each of ``bins`` equal buckets over [lo, hi].

    Rounded to 12 digits: a list filtered by a bucket compares the stored
    answer with the edge itself, and 3 * 0.1 is above the 0.3 a person gave.
    """
    width = (hi - lo) / bins
    exact = [lo + i * width for i in range(bins)]
    rounded = [lo, *(float(f"{edge:.12g}") for edge in exact[1:])]
    if all(a < b for a, b in zip(rounded, [*rounded[1:], hi], strict=True)):
        return rounded
    return exact


def bucket_index(value, edges):
    """Which bucket holds ``value``: at or above its edge, below the next one."""
    return max(bisect_right(edges, value) - 1, 0)


def star_of(value):
    """The star a rating counts for; halves round up."""
    return math.floor(value + 0.5)


def star_histogram(values, stars):
    """One bucket per configured star, 1..stars. A rating outside that range
    (an import or backfill that skipped the validators) is not bucketed, so a
    stray huge rating cannot size the histogram."""
    top = int(stars)
    counts = Counter(star_of(v) for v in values)
    return [
        {"lower": star, "upper": star, "count": counts.get(star, 0)}
        for star in range(1, top + 1)
    ]


def category_order(observed, options=()):
    """Configured options first (in their order), then any other value seen."""
    ordered = [option for option in options if option in observed]
    extra = sorted(set(observed) - set(ordered), key=lambda v: (-observed[v], v))
    return ordered + extra


def window_tz(start, end):
    """The time zone a window is given in: the trend counts by its days where
    no other time zone is asked for."""
    return getattr(start, "tzinfo", None) or getattr(end, "tzinfo", None) or UTC


def daily_trend(rows, kind, categories=None, *, tz=UTC, day_of=None):
    """``rows``: (created_at, value) pairs; numeric values are floats,
    categorical values are lists of chosen values. One point per day in ``tz``
    (default UTC) with scores: the mean, or each category's share of that
    day's scores. ``day_of``, where given, says what day an instant counts for
    instead, or puts them in weeks."""
    bucket_tz = tz or UTC
    days = defaultdict(list)
    for created_at, value in rows:
        day = day_of(created_at) if day_of else created_at.astimezone(bucket_tz).date()
        days[day].append(value)
    points = []
    for day in sorted(days):
        values = days[day]
        point = {"date": day.isoformat(), "n": len(values), "mean": None, "ratios": []}
        if kind == "numeric":
            point["mean"] = stats.numeric_mean(values)
        elif kind == "categorical":
            point["ratios"] = [
                {
                    "value": category,
                    "ratio": sum(category in chosen for chosen in values) / len(values),
                }
                for category in categories or []
            ]
        points.append(point)
    return points


def pearson(x, y):
    n = len(x)
    if n < 2:
        return None
    mx, my = sum(x) / n, sum(y) / n
    dx, dy = [v - mx for v in x], [v - my for v in y]
    denom = math.sqrt(sum(v * v for v in dx) * sum(v * v for v in dy))
    if not denom:
        return None
    return stats.finite(sum(a * b for a, b in zip(dx, dy, strict=True)) / denom)


def spearman(x, y):
    return stats.spearman([{"human": a, "judge": b} for a, b in zip(x, y, strict=True)])


def cohen_kappa(a, b):
    """Agreement of two categorical scores on the same items.

    Rows of ``matrix`` are the first score's values, columns the second's.
    """
    report = stats.statistics(
        [{"human": left, "judge": right} for left, right in zip(a, b, strict=True)],
        numeric=False,
    )
    return {
        "accuracy": report["accuracy"],
        "kappa": report["kappa"],
        "labels": report["labels"],
        "matrix": report["matrix"],
    }


# ── reads ───────────────────────────────────────────────────────────────────


def project_scores(project, organization, *, start, end, filters):
    """The project's live Observe scores in [start, end) after the filters.
    With no start and no end, at any time: for a caller that reads one row."""
    return scores_in_their_own_organization(
        live_scores(project, organization, start=start, end=end, filters=filters)
    )


def live_scores(project, organization, *, start, end, filters):
    """``project_scores`` before each is checked for the organization of its
    source. Only to find where a read begins: with the check every score of the
    range is looked up, without it the index is walked from the latest on."""
    queryset = Score.no_workspace_objects.filter(
        organization=organization,
        tracer_project_id=project.id,
        source_type__in=OBSERVE_SOURCE_TYPES,
        deleted=False,
    )
    if start is not None:
        queryset = queryset.filter(created_at__gte=start)
    if end is not None:
        queryset = queryset.filter(created_at__lt=end)
    if filters.get("score_source"):
        queryset = queryset.filter(score_source=filters["score_source"])
    if filters.get("source_type"):
        queryset = queryset.filter(source_type=filters["source_type"])
    if filters.get("annotator_id"):
        queryset = queryset.filter(annotator_id=filters["annotator_id"])
    return queryset


def _project_label_scope(project, organization):
    # One correlated EXISTS probe per candidate label (served by the
    # (tracer_project_id, label) index), never a semi-join over every score
    # of the project.
    scored_here = Score.no_workspace_objects.filter(
        label=OuterRef("pk"),
        organization=organization,
        tracer_project_id=project.id,
        source_type__in=OBSERVE_SOURCE_TYPES,
        deleted=False,
    )
    return AnnotationsLabels.no_workspace_objects.filter(
        Q(project=project) | Exists(scored_here),
        organization=organization,
        deleted=False,
    )


def project_labels(project, organization):
    """Score names of the project (its own labels and any label scored on it),
    at most ``SCORE_ANALYTICS_MAX_LABELS``, and whether more were cut."""
    limit = SCORE_ANALYTICS_MAX_LABELS
    labels = list(
        _project_label_scope(project, organization).order_by("name", "id")[: limit + 1]
    )
    return labels[:limit], len(labels) > limit


def project_label(project, organization, label_id):
    """The label if it is one of the project's score names, else None."""
    return _project_label_scope(project, organization).filter(pk=label_id).first()


# The columns of one read row, in order.
ROW_FIELDS = (
    "value",
    "created_at",
    "trace_id",
    "observation_span_id",
    "source_type",
    "trace_session_id",
    "annotator_id",
    "score_source",
    "pk",
)


def _label_rows(queryset, label):
    rows = list(
        queryset.filter(label=label)
        .order_by()
        .values_list(*ROW_FIELDS)[: SCORE_ANALYTICS_MAX_ROWS + 1]
    )
    if len(rows) > SCORE_ANALYTICS_MAX_ROWS:
        raise ScoreAnalyticsReadBoundExceeded(
            f"More than {SCORE_ANALYTICS_MAX_ROWS:,} scores in this window; "
            "narrow the date range or filters."
        )
    return rows


def latest_rows_begin(live, label):
    """From when on the scores of ``label`` among ``live`` (``live_scores``)
    fit into one read; None when all of them do."""
    times = (
        live.filter(label=label)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
    )
    limit = SCORE_ANALYTICS_MAX_ROWS
    first_left_out = next(iter(times[limit : limit + 1]), None)
    return None if first_left_out is None else first_left_out + _NEXT_INSTANT


def label_summary(label):
    return {"id": str(label.id), "name": label.name, "type": label.type}


def label_settings(label):
    return label.settings if isinstance(label.settings, dict) else {}


def number_of_stars(label):
    stars = label_settings(label).get("no_of_stars")
    return stars if isinstance(stars, int) and 0 < stars <= 100 else 5


def label_buckets(label, values, bins=DEFAULT_BINS):
    """The histogram of a star or numeric label over its configured range."""
    if label.type == AnnotationTypeChoices.STAR.value:
        return star_histogram(values, number_of_stars(label))
    settings = label_settings(label)
    return numeric_histogram(
        values,
        bins,
        stats.finite(settings.get("min")),
        stats.finite(settings.get("max")),
    )


def label_categories(label, observed):
    """The values of a thumbs or categorical label, in the order to show them."""
    if label.type == AnnotationTypeChoices.THUMBS_UP_DOWN.value:
        return THUMBS
    return category_order(
        observed,
        [
            str(option.get("label"))
            for option in label_settings(label).get("options") or []
            if isinstance(option, dict) and option.get("label") is not None
        ],
    )


def distribution(label, rows, bins, *, tz=UTC, day_of=None):
    trend = partial(daily_trend, tz=tz, day_of=day_of)
    kind = kind_of(label.type)
    result = {
        "label": label_summary(label),
        "kind": kind,
        "n": 0,
        "mean": None,
        "min": None,
        "max": None,
        "buckets": [],
        "categories": [],
        "categories_truncated": False,
    }
    if kind == "numeric":
        values = [
            v
            for v in (numeric_value(value, label.type) for value, *_ in rows)
            if v is not None
        ]
        result["n"] = len(values)
        if values:
            result.update(
                mean=stats.numeric_mean(values), min=min(values), max=max(values)
            )
        result["buckets"] = label_buckets(label, values, bins)
        trend_rows = [
            (created_at, v)
            for value, created_at, *_ in rows
            if (v := numeric_value(value, label.type)) is not None
        ]
        return result, trend(trend_rows, "numeric")
    if kind == "categorical":
        answers = [
            (created_at, chosen)
            for value, created_at, *_ in rows
            if (chosen := categorical_values(value, label.type))
        ]
        observed = Counter(v for _, chosen in answers for v in chosen)
        order = label_categories(label, observed)
        result["categories_truncated"] = len(order) > MAX_CATEGORIES
        order = order[:MAX_CATEGORIES]
        result["n"] = len(answers)
        result["categories"] = [
            {"value": value, "count": observed.get(value, 0)} for value in order
        ]
        return result, trend(answers, "categorical", order)
    answered = [
        (created_at, None)
        for value, created_at, *_ in rows
        if text_value(value) is not None
    ]
    result["n"] = len(answered)
    return result, trend(answered, "text")


def per_item(label, rows):
    """One value per scored item: the mean of numeric answers, or the majority
    single-choice answer (a tie, or no single-choice answer, leaves it out).

    Items are keyed ``("trace", trace_id)`` or ``("span", span_id)``. Span
    scores also carry their trace id as a lookup field, so the key comes from
    ``source_type``. Span scores pair with span scores and trace scores with
    trace scores, never with each other. Session scores are not compared."""
    kind = kind_of(label.type)
    grouped = defaultdict(list)
    for value, _, trace_id, span_id, source_type, *_ in rows:
        if source_type == "observation_span" and span_id is not None:
            key = ("span", str(span_id))
        elif source_type == "trace" and trace_id is not None:
            key = ("trace", str(trace_id))
        else:
            continue
        if kind == "numeric":
            parsed = numeric_value(value, label.type)
        else:
            parsed = single_category(value, label.type)
        if parsed is not None:
            grouped[key].append(parsed)
    result = {}
    for key, values in grouped.items():
        if kind == "numeric":
            mean = stats.numeric_mean(values)
            # None when the answers' sum overflows; such an item has no
            # usable value to compare.
            if mean is not None:
                result[key] = mean
            continue
        (top, count), *rest = Counter(values).most_common(2) + [(None, 0)]
        if count > rest[0][1]:
            result[key] = top
    return result


def _comparable(label, other):
    kind = kind_of(label.type)
    if kind != kind_of(other.type) or kind == "text":
        return False
    # Thumbs and categorical answers share no vocabulary ("up" vs "pass"), so
    # kappa between them is meaningless. Numeric and star stay comparable:
    # correlation does not depend on scale.
    return kind == "numeric" or label.type == other.type


def agreement(label, label_rows, other, other_rows):
    kind_a, kind_b = kind_of(label.type), kind_of(other.type)
    result = {
        "label": label_summary(other),
        "kind": kind_a if kind_a == kind_b else "incompatible",
        "status": "ok",
        "n": 0,
        "min_overlap": MIN_OVERLAP,
        "pearson": None,
        "spearman": None,
        "kappa": None,
        "accuracy": None,
        "labels": [],
        "matrix": [],
        "points": [],
        "points_truncated": False,
        "pairs": [],
    }
    a, b = per_item(label, label_rows), per_item(other, other_rows)
    shared = sorted(set(a) & set(b))
    result["n"] = len(shared)
    if not _comparable(label, other):
        result["kind"] = "incompatible"
        result["status"] = "incompatible"
        return result
    if len(shared) < MIN_OVERLAP:
        result["status"] = "insufficient_overlap"
        return result
    x, y = [a[t] for t in shared], [b[t] for t in shared]
    trace_of_span = {
        str(span_id): str(trace_id)
        for _, _, trace_id, span_id, source_type, *_ in (*other_rows, *label_rows)
        if source_type == "observation_span" and span_id and trace_id
    }

    def item(source, item_id):
        # A span is opened in its trace.
        if source == "span":
            return {"trace_id": trace_of_span.get(item_id), "span_id": item_id}
        return {"trace_id": item_id, "span_id": None}

    if kind_a == "numeric":
        result["pearson"] = pearson(x, y)
        result["spearman"] = spearman(x, y)
        result["points"] = [
            {"x": x[i], "y": y[i], **item(*key)}
            for i, key in enumerate(shared[:MAX_SCATTER_POINTS])
        ]
        result["points_truncated"] = len(shared) > MAX_SCATTER_POINTS
        return result
    if len(set(x) | set(y)) > MAX_CATEGORIES:
        result["status"] = "incompatible"
        return result
    result.update(cohen_kappa(x, y))
    # The items behind the cells, those on which the two differ first, so a
    # cut list still holds them.
    order = sorted(range(len(shared)), key=lambda i: x[i] == y[i])
    result["pairs"] = [
        {"a": x[i], "b": y[i], **item(*shared[i])} for i in order[:MAX_SCATTER_POINTS]
    ]
    result["points_truncated"] = len(shared) > MAX_SCATTER_POINTS
    return result


def score_analytics(
    project,
    organization,
    *,
    start,
    end,
    label=None,
    compare_label=None,
    filters=None,
    bins=DEFAULT_BINS,
    days_of=None,
    rows_out=None,
    labels=None,
):
    """For a caller that says more about the scores (``score_details``):
    ``days_of``, given how many rows there are, returns what day an instant
    counts for (without it, its day in ``window_tz``), ``rows_out``, a list, is
    filled with the rows read for ``label``, and ``labels`` is what
    ``project_labels`` returned when the caller has read it."""
    filters = filters or {}
    labels, labels_truncated = labels or project_labels(project, organization)
    report = {
        "labels": [label_summary(item) for item in labels],
        "labels_truncated": labels_truncated,
        "window": {"start": start, "end": end},
        "distribution": None,
        "trend": [],
        "agreement": None,
    }
    if label is None:
        return report
    queryset = project_scores(
        project, organization, start=start, end=end, filters=filters
    )
    rows = _label_rows(queryset, label)
    if rows_out is not None:
        rows_out.extend(rows)
    report["distribution"], report["trend"] = distribution(
        label,
        rows,
        bins,
        tz=window_tz(start, end),
        day_of=days_of(len(rows)) if days_of else None,
    )
    if compare_label is not None:
        report["agreement"] = agreement(
            label, rows, compare_label, _label_rows(queryset, compare_label)
        )
    return report
