"""Metrics of one topic, never a surrogate whole-project measurement.

Live assignment counts stay in PostgreSQL. Saved reports have a bounded
population of at most 1,000 items. Both paths read only derived fields.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from django.db.models import Avg, Case, Count, FloatField, Q, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Lower, TruncDay, TruncHour
from django.db.models.lookups import Exact, Range

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.topics import Topic, TopicConfigStatus, TopicStatus
from tracer.models.why import RESCORE_CONFIG_KEY
from tracer.services.clickhouse.query_builders.eval_metrics import (
    PASS_FAIL,
    SCORE,
    normalize_eval_output_type,
)
from tracer.services.topics import measures, scope, store
from tracer.services.why import pairs

TYPE = "topic_measure"
LENS = {"usage": "want", "failures": "short", "experience": "feel"}
UNITS = {"pct": "%", "usd": "USD", "score": "score", "ms": "ms", "count": "count"}
# Report facets store a subset of the readings available on live Topics.
REPORT_METRICS = {
    "resolution_rate",
    "ended_badly",
    "escalation_rate",
    "unresolved_rate",
    "cost_per_session",
    "sentiment_avg",
    "latency_p50",
    "latency_p95",
    "error_share",
}
DIMENSIONS = ("prompt_version", "model", "service_version")
MAX_GROUPS = 4
MIN_GROUP = 5
MAX_REPORT = 1000
MAX_FILTERED = 50_000
# The name of a measure over every topic of a lens.
ALL_TOPICS = "All topics"
# From what share of itself money, time or a score over every topic is
# explained; a topic's own from ``analytics.REL_CHANGE``.
ALL_TOPICS_MOVED = 0.08


def _resolve_eval(project, metric):
    """Freeze the output semantics. A recheck cannot switch columns or direction."""
    try:
        code = measures.parse_id(metric["id"])
    except ValueError:
        return None
    config = (
        CustomEvalConfig.no_workspace_objects.filter(
            pk=code.removeprefix(measures.EVAL_PREFIX),
            project_id=project.pk,
            deleted=False,
            eval_template__deleted=False,
        )
        .exclude(config__has_key=RESCORE_CONFIG_KEY)
        .select_related("eval_template")
        .first()
    )
    if not config:
        return None
    template = config.eval_template
    if template.organization_id not in (None, project.organization_id):
        return None
    if (
        template.workspace_id is not None
        and template.workspace_id != project.workspace_id
    ):
        return None
    settings = template.config or {}
    if not isinstance(settings, dict):
        return None
    # normalize_eval_output_type defaults unknown values to SCORE. Refuse
    # untyped outputs rather than quietly plotting them as percentages.
    raw = (
        settings.get("output")
        or template.output_type_normalized
        or settings.get("type")
    )
    if not isinstance(raw, str):
        return None
    token = raw.strip().upper().replace("/", "_").replace("-", "_").replace(" ", "_")
    if token not in {
        "SCORE",
        "FLOAT",
        "PERCENTAGE",
        "PASS_FAIL",
        "PASSFAIL",
        "BOOL",
        "BOOLEAN",
    }:
        return None
    output = normalize_eval_output_type(raw)
    reversed_output = bool(settings.get("reverse_output"))
    if metric.get("output") is not None and (
        metric["output"] != output
        or bool(metric.get("reverse_output")) != reversed_output
    ):
        return None
    resolved = {
        "id": code,
        "output": output,
        **({"reverse_output": True} if reversed_output else {}),
        "measure_label": f"Eval · {config.name}" if config.name else "Eval",
    }
    # A numeric score can be a loss. Match Why's conservative treatment
    # of scores and reversed pass/fail checks.
    resolved["higher_is_better"] = True if pairs.flips_on_pass(resolved) else None
    return resolved


def eval_reading(metric, evals):
    """A single topic unit's normalized value, without a cross-type fallback."""
    if not isinstance(evals, dict):
        return None
    entry = evals.get(metric["id"].removeprefix(measures.EVAL_PREFIX))
    if not isinstance(entry, dict):
        return None
    if metric.get("output") == PASS_FAIL:
        passed = entry.get("passed")
        return float(passed) if isinstance(passed, bool) else None
    score = entry.get("score")
    if (
        metric.get("output") == SCORE
        and isinstance(score, (float, int))
        and not isinstance(score, bool)
        and 0 <= score <= 1
    ):
        return float(score)
    return None


def _aggregates(metric):
    """The SQL counterpart of eval_reading, counting only scored observations."""
    code = metric["id"]
    if not code.startswith(measures.EVAL_PREFIX):
        return measures.aggregates(code)
    key = code.removeprefix(measures.EVAL_PREFIX)
    if metric.get("output") == PASS_FAIL:
        reading = measures._eval_passed(key, "")
    elif metric.get("output") == SCORE:
        score = measures._eval_score(key, "")
        reading = Case(
            When(Range(score, (0.0, 1.0)), then=score),
            output_field=FloatField(),
        )
    else:
        raise ValueError("Unsupported topic eval output")
    return {"m_n": Count(reading), "eval_mean": Avg(reading)}


def _value(code, row):
    if code.startswith(measures.EVAL_PREFIX):
        return row["eval_mean"]
    return measures.from_aggregates(code, row)


def is_all_topics(metric) -> bool:
    """A topic measure over every session of the project rather than one
    topic's: a lens and no topic, and no saved report. Its change can be
    split by the lens's topics (``topic_mix``)."""
    return (
        isinstance(metric, dict)
        and metric.get("type", TYPE) == TYPE
        and not metric.get("topic_id")
        and not metric.get("run_id")
        and bool(metric.get("lens"))
    )


def _live_config(project):
    """The project's Topics config while it is live (or paused for credits),
    else None."""
    config = store.config_for(project)
    if (
        not config
        or not config.enabled
        or config.status
        not in (
            TopicConfigStatus.LIVE,
            TopicConfigStatus.PAUSED_CREDITS,
        )
    ):
        return None
    return config


def resolve(project, metric):
    """Validate the subject and take its label and direction from owned data.
    With a lens and no topic, the subject is every topic of that lens: the
    whole project's sessions (``is_all_topics``)."""
    code = metric["id"]
    is_eval = isinstance(code, str) and code.startswith(measures.EVAL_PREFIX)
    if not is_eval and (code not in measures.BUILTIN or code == "thumbs_down_rate"):
        return None
    if metric.get("run_id"):
        if code not in REPORT_METRICS:
            return None
        run = (
            InsightRun.no_workspace_objects.filter(
                pk=metric["run_id"],
                project_id=project.pk,
                organization_id=project.organization_id,
                workspace_id=project.workspace_id,
                deleted=False,
                config__deleted=False,
                config__project_id=project.pk,
                unit="sessions",
                status="completed",
            )
            .select_related("config")
            .only("result", "settings", "config_id", "config__lens")
            .first()
        )
        if not run:
            return None
        lens = LENS.get((run.settings or {}).get("lens") or run.config.lens)
        category = next(
            (
                c
                for c in (run.result or {}).get("categories", [])
                if str(c.get("id")) == metric["topic_id"]
            ),
            None,
        )
        if not lens or not category:
            return None
        name = category.get("name") or "Topic"
        unit = "sessions"
    elif is_all_topics(metric):
        # Every session of the project, split by the topics of one lens.
        if metric.get("lens") not in LENS.values():
            return None
        config = _live_config(project)
        if not config:
            return None
        name, lens, unit = ALL_TOPICS, metric["lens"], config.unit
    else:
        try:
            topic_id = UUID(str(metric.get("topic_id")))
        except (ValueError, TypeError):
            return None
        config = _live_config(project)
        if not config:
            return None
        topic = Topic.no_workspace_objects.filter(
            id=topic_id,
            project_id=project.pk,
            deleted=False,
            status=TopicStatus.ACTIVE,
        ).first()
        if not topic:
            return None
        name, lens, unit = topic.name, topic.lens, config.unit
    if metric.get("lens") and metric["lens"] != lens:
        return None
    if is_eval:
        resolved = _resolve_eval(project, metric)
        if not resolved:
            return None
        return {
            **metric,
            **resolved,
            "lens": lens,
            "name": name,
            "unit": unit,
        }
    descriptor = measures.BUILTIN[code]
    label = descriptor["label"].format(one=measures.unit_words(project, unit)["one"])
    return {
        **metric,
        "lens": lens,
        "name": name,
        "unit": unit,
        "higher_is_better": descriptor["hib"],
        "measure_label": label,
    }


def unit_of(metric):
    return UNITS[measures.unit_of(metric["id"])]


def _reading(metric, value):
    if value is None:
        return None
    return value * (100 if unit_of(metric) == "%" else 1)


def in_group(key: str, value: str) -> Q:
    """Facts whose attribute ``key`` reads as ``value``: as text with case
    ignored, as a system metric's groups compare it, so a stored 2 or true
    matches "2" or "true"."""
    return Q(Exact(Lower(KeyTextTransform(key, "attrs")), Lower(Value(value))))


def _unit_ids(project, metric, side: dict) -> set[str] | None:
    """The sessions the question's Topics filters keep in ``side``'s days
    (``start`` to ``end``); None without filters."""
    if not metric.get("topic_filters"):
        return None
    unit_ids: set[str] | None = scope.matching_unit_ids(
        str(project.pk),
        metric["unit"],
        metric["topic_filters"],
        (side["start"], side["end"]),
        limit=MAX_FILTERED + 1,
    )
    if unit_ids is None or len(unit_ids) > MAX_FILTERED:
        raise ValueError("Cannot resolve the full filtered topic for this window.")
    return unit_ids


def _facts(project, metric, start, end):
    # Use the same topic expansion (including merged topics and subtopics)
    # as the topic page. Restrict facts separately, even for imported data.
    window = (start, end)
    unit_ids = _unit_ids(project, metric, {"start": start, "end": end})
    facts = store.facts(project, unit=metric["unit"], window=window, unit_ids=unit_ids)
    # One group of a group comparison (``groups.side_metric``): the sessions
    # whose attribute holds the group's value.
    group = metric.get("group")
    if group:
        facts = facts.filter(in_group(group["key"], group["value"]))
    if is_all_topics(metric):
        # Every session, as the project's own number on Topics reads it,
        # whatever topic it went to.
        return facts.order_by()
    assigned = store.assignments(
        project,
        metric["lens"],
        window=window,
        topic_ids=[metric["topic_id"]],
        include_other=False,
    )
    return facts.filter(pk__in=assigned.order_by().values("fact_id")).order_by()


def _two_sides(project, metric, before, after):
    """The sessions of two windows, ``(start, end)`` each: ``_facts`` from the
    first one's start to the second one's end, without those of the days
    between them (a day against the same day last week leaves six)."""
    facts = _facts(project, metric, before[0], after[1])
    if before[1] < after[0]:
        facts = facts.exclude(started_at__gte=before[1], started_at__lt=after[0])
    return facts


def _saved(project, metric, start, end):
    rows = (
        InsightUnit.objects.filter(
            run_id=metric["run_id"],
            run__project_id=project.pk,
            run__organization_id=project.organization_id,
            run__workspace_id=project.workspace_id,
            run__deleted=False,
            run__status="completed",
            run__config__deleted=False,
            included=True,
            status="done",
            time__gte=start,
            time__lt=end,
        )
        .filter(
            Q(category_id=metric["topic_id"]) | Q(sub_category_id=metric["topic_id"])
        )
        .order_by("time", "pk")
        .values_list("time", "facets", "metrics")[: MAX_REPORT + 1]
    )
    if len(rows) > MAX_REPORT:
        raise ValueError("The saved topic exceeds the report sample limit.")
    for time, facets, numbers in rows:
        # time__gte above leaves out units without a time.
        assert time is not None
        facets, numbers = facets or {}, numbers or {}
        yield {
            "time": time.astimezone(UTC),
            "outcome": facets.get("outcome"),
            "sentiment": facets.get("sentiment"),
            "failure_present": facets.get("failure_present"),
            "failure_mode": facets.get("failure_mode"),
            "attrs": facets.get("attributes") or {},
            "metrics": {
                "cost_usd": numbers.get("cost", numbers.get("cost_usd")),
                "latency_ms": numbers.get("latency_ms"),
                "error_count": numbers.get("errors", numbers.get("error_count")),
            },
        }


def _point(metric, when, count, value):
    return {"t": when, "n": count, "value": _reading(metric, value)}


def build(project, metric, start, end, bucket):
    """At most one aggregate per nonempty UTC bucket. Do not fill missing rates."""
    code = metric["id"]
    points = []
    if metric.get("run_id"):
        groups = defaultdict(list)
        for row in _saved(project, metric, start, end):
            instant = row["time"].replace(minute=0, second=0, microsecond=0)
            groups[instant if bucket == "hour" else instant.replace(hour=0)].append(row)
        for when, members in groups.items():
            value = measures.reduce_python(code, members)
            if value is not None:
                points.append(_point(metric, when, len(members), value))
    else:
        truncate = TruncDay if bucket == "day" else TruncHour
        rows = (
            _facts(project, metric, start, end)
            .values(period=truncate("started_at", tzinfo=UTC))
            .annotate(rows=Count("pk"), **_aggregates(metric))
            .order_by("period")
        )
        for row in rows:
            value = _value(code, row)
            if value is not None:
                points.append(
                    _point(metric, row["period"], row.get("m_n", row["rows"]), value)
                )
    return {"points": points, "unit": unit_of(metric)}


def level(project, metric, start, end) -> dict:
    """``{start, end, value, n}``: the measure over every session of a live
    topic in the window at once, as the topic's page reads it, and how many it
    counts. A None value for a window with none."""
    row = _facts(project, metric, start, end).aggregate(
        rows=Count("pk"), **_aggregates(metric)
    )
    count = int(row.get("m_n", row["rows"]) or 0)
    value = _reading(metric, _value(metric["id"], row)) if count else None
    return {"start": start, "end": end, "value": value, "n": count}


def judged(project, metric, before: dict, after: dict) -> dict:
    """``{moved, p, among}``: whether the Topics list and the topic's page call
    the gap between two ``level``s a change (``analytics.topic_rows``), a
    rate's chance of it by itself (Fisher's test; any other measure has none),
    and, for a rate that would pass by itself, ``among``: ``{q, topics}``, its
    chance among the changes of all the topics the list tests at once, or of a
    sub-topic's topic's others. Of fourteen topics that all held, one or two
    show a gap that passes alone.

    A number over every topic is no one of them: it is judged by itself, by
    the topic page's floor (``topic_detail.significant``).

    Money, time and a score have no test: the list and the page give their
    changes no colour and say so. One large enough to be asked about
    (``analytics.moved_far``) is explained here all the same, with no ``p``,
    rather than called no change at all, which nothing tells either."""
    from tracer.services.topics import analytics, stats, topic_detail

    nothing: dict = {"moved": False, "p": None, "among": None}
    if before["value"] is None or after["value"] is None:
        return nothing
    unit = measures.unit_of(metric["id"])
    rate = unit_of(metric) == "%"
    scale = 100 if rate else 1
    now, was = after["value"] / scale, before["value"] / scale
    n1, n0 = after["n"], before["n"]
    if not rate:
        least = ALL_TOPICS_MOVED if is_all_topics(metric) else analytics.REL_CHANGE
        far = bool(was) and _moved_by(now, was) >= least
        return {**nothing, "moved": far and min(n1, n0) >= analytics.MIN_N}
    k1, k0 = round(now * n1), round(was * n0)
    p = stats.fisher_p(k1, n1, k0, n0)
    if is_all_topics(metric):
        return {
            **nothing,
            "moved": topic_detail.significant(unit, now, was, n1, n0),
            "p": p,
        }

    def told_at(chance: float) -> bool:
        return stats.significant_rate_change(
            k1, n1, k0, n0, min_points=analytics.RATE_POINTS, q=chance
        )

    if not told_at(p):
        return {**nothing, "p": p}
    among = _among(project, metric, before, after)
    moved = told_at(among["q"]) if among else True
    return {"moved": moved, "p": p, "among": among}


def _moved_by(now: float, was: float) -> float:
    return abs(now - was) / abs(was)


def _among(project, metric, before: dict, after: dict) -> dict | None:
    """``{q, topics}`` of the topic's change among those of all topics of its
    grouping between the same two stretches of days, or, of a sub-topic, of
    its topic's (``analytics.listed_q``); None when the topic is none of
    them."""
    from tracer.services.topics import analytics

    topic_id = str(metric["topic_id"])
    parent = (
        Topic.no_workspace_objects.filter(project_id=project.pk, id=topic_id)
        .values_list("parent_id", flat=True)
        .first()
    )
    spans = [
        ((side["start"], side["end"]), _unit_ids(project, metric, side))
        for side in (after, before)
    ]
    measure_id = analytics.resolved_measure(project, metric["id"], spans[0][0])
    listed = analytics.listed_q(
        project, metric["lens"], measure_id, *spans, parent=parent
    )
    q = listed.get(topic_id)
    return None if q is None else {"q": q, "topics": len(listed)}


def _groups(project, metric, start, end, key, between=None):
    code = metric["id"]
    if metric.get("run_id"):
        groups = defaultdict(list)
        for row in _saved(project, metric, start, end):
            value = row["attrs"].get(key)
            if isinstance(value, (int, str, float)) and str(value).strip():
                groups[str(value)].append(row)
        for label, members in sorted(
            groups.items(), key=lambda pair: (-len(pair[1]), pair[0])
        )[:MAX_GROUPS]:
            yield label, len(members), measures.reduce_python(code, members)
        return
    facts = _facts(project, metric, start, end)
    if between is not None:
        facts = facts.exclude(started_at__gte=between[0], started_at__lt=between[1])
    rows = (
        facts.filter(attrs__has_key=key)
        .values(dimension=KeyTextTransform(key, "attrs"))
        .annotate(rows=Count("pk"), **_aggregates(metric))
        .order_by("-rows", "dimension")[:MAX_GROUPS]
    )
    for row in rows:
        yield (
            row["dimension"],
            row.get("m_n", row["rows"]),
            _value(code, row),
        )


def evidence(project, metric, start: datetime, end: datetime, between=None):
    """Descriptive cohorts in this topic, not evidence of causal attribution.
    ``between`` are the days inside the window, ``(start, end)``, that a day
    set against the same day last week leaves out."""
    result = []
    for key in DIMENSIONS:
        values = [
            {"label": str(label)[:100], "n": count, "value": _reading(metric, value)}
            for label, count, value in _groups(
                project, metric, start, end, key, between
            )
            if label and count >= MIN_GROUP and value is not None
        ]
        if len(values) > 1:
            result.append({"key": key, "groups": values})
    return result
