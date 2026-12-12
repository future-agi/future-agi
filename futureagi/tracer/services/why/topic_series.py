"""Metrics of one topic, never a surrogate whole-project measurement.

Live assignment counts stay in PostgreSQL. Saved reports have a bounded
population of at most 1,000 items. Both paths read only derived fields.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from uuid import UUID

from django.db.models import Count, Q
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import TruncDay, TruncHour

from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.topics import Topic, TopicConfigStatus, TopicStatus
from tracer.services.topics import measures, store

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


def resolve(project, metric):
    """Validate the subject and take its label and direction from owned data."""
    code = metric["id"]
    if code not in measures.BUILTIN or code == "thumbs_down_rate":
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
    else:
        try:
            topic_id = UUID(str(metric["topic_id"]))
        except (ValueError, TypeError):
            return None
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


def _facts(project, metric, start, end):
    # Use the same topic expansion (including merged topics and subtopics)
    # as the topic page. Restrict facts separately, even for imported data.
    window = (start, end)
    assigned = store.assignments(
        project,
        metric["lens"],
        window=window,
        topic_ids=[metric["topic_id"]],
        include_other=False,
    )
    return (
        store.facts(project, unit=metric["unit"], window=window)
        .filter(pk__in=assigned.order_by().values("fact_id"))
        .order_by()
    )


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
        facets, numbers = facets or {}, numbers or {}
        yield {
            "time": time.astimezone(UTC),
            "outcome": facets.get("outcome"),
            "sentiment": facets.get("sentiment"),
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
            .annotate(rows=Count("pk"), **measures.aggregates(code))
            .order_by("period")
        )
        for row in rows:
            value = measures.from_aggregates(code, row)
            if value is not None:
                points.append(
                    _point(metric, row["period"], row.get("m_n", row["rows"]), value)
                )
    return {"points": points, "unit": unit_of(metric)}


def _groups(project, metric, start, end, key):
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
    rows = (
        _facts(project, metric, start, end)
        .filter(attrs__has_key=key)
        .values(dimension=KeyTextTransform(key, "attrs"))
        .annotate(rows=Count("pk"), **measures.aggregates(code))
        .order_by("-rows", "dimension")[:MAX_GROUPS]
    )
    for row in rows:
        yield (
            row["dimension"],
            row.get("m_n", row["rows"]),
            measures.from_aggregates(code, row),
        )


def evidence(project, metric, start: datetime, end: datetime):
    """Descriptive cohorts in this topic, not evidence of causal attribution."""
    result = []
    for key in DIMENSIONS:
        values = [
            {"label": str(label)[:100], "n": count, "value": _reading(metric, value)}
            for label, count, value in _groups(project, metric, start, end, key)
            if label and count >= MIN_GROUP and value is not None
        ]
        if len(values) > 1:
            result.append({"key": key, "groups": values})
    return result
