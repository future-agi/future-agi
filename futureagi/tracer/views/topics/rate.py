"""
Topics' own rate of a measure, which Ask sets beside a Yes/No answer.

GET /tracer/topics/rate/?project_id=…[&lens=want][&topic_id=…]
    [&measure=resolution_rate][&start=…&end=…]

The share of a project's sessions (or of one topic's) that meet a measure,
with a 95% margin:
- live Topics reads its stored readings of the sessions that started in the
  window (the past week when it is left out);
- otherwise a built-in lens reads its newest finished Insights report, a
  sample with its own window, so the window asked for is not applied;
- otherwise every number is null.

A live rate is kept for 10 minutes, until Topics reads or sorts again
(``analytics.shared_read`` under the lens's data stamp).

It needs the topics entitlement (TopicsLicenseRequired), answers 404 while
Topics is off for the caller's organization, and reads only projects in the
caller's organization and workspace. It writes nothing and calls no model,
so Viewers can read it.
"""

import math
import uuid
from datetime import UTC
from typing import cast

from django.db.models import Count, F, Q, QuerySet
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.general_methods import GeneralMethods
from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.topics import (
    Topic,
    TopicConfig,
    TopicConfigStatus,
    TopicSessionFact,
)
from tracer.serializers.topics_rate import (
    DEFAULT_LENS,
    DEFAULT_MEASURE,
    MAX_SPAN,
    SPAN_TOO_LONG,
    START_AFTER_END,
    TopicsRateQuerySerializer,
    TopicsRateResponseSerializer,
    rate_window,
)
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project

# Topics reads sessions in these states; paused for credits keeps what it read.
LIVE_STATES = (TopicConfigStatus.LIVE, TopicConfigStatus.PAUSED_CREDITS)
# The Insights report lens each built-in Topics lens reads on the bridge.
REPORT_LENS = {"want": "usage", "short": "failures", "feel": "experience"}
# Ask's "did it resolve?": resolved, or handed to a person the user asked
# for, as Ask's own Yes counts it. Read here only, for the rate Ask sets
# beside that answer; a report's sessions record no signals, so there it is
# the resolution rate.
ASK_RESOLUTION = "ask_resolution"
# The outcomes that count towards each share measure.
RATE_OUTCOMES = {
    "resolution_rate": frozenset({"resolved"}),
    "ended_badly": frozenset({"escalated", "unresolved", "abandoned"}),
    "escalation_rate": frozenset({"escalated"}),
    ASK_RESOLUTION: frozenset({"resolved"}),
}


def _asked_human() -> Q:
    """The reading saw the user ask for a person (signals stored as 1)."""
    path = "signals__asked_human"
    return Q(**{path: 1}) | Q(**{path: True}) | Q(**{path: "1"})


def _served() -> Q:
    """Ask's Yes to "did it resolve?": resolved, or handed to a person the
    user asked for."""
    return Q(outcome="resolved") | (Q(outcome="escalated") & _asked_human())


def _ask_resolution(facts: QuerySet[TopicSessionFact], n: int) -> float:
    return facts.filter(_served()).count() / n


PCT = "pct"
Z95 = 1.96
NO_RATE = {"value": None, "n": 0, "margin95": None, "source": None}


class TopicNotFound(LookupError):
    """A topic id that names no topic of the project's lens."""


def _store():
    """Topics' store of readings, or None where it is not installed."""
    try:
        from tracer.services.topics import store
    except ImportError:
        return None
    return store


def _measures():
    try:
        from tracer.services.topics import measures
    except ImportError:
        return None
    return measures


def _wilson(k: int, n: int) -> tuple[float, float]:
    """The 95% Wilson interval of k in n: Topics' own when it has one, else
    the same formula here, so the margin reads the same either way."""
    try:
        from tracer.services.topics import stats
    except ImportError:
        pass
    else:
        return stats.wilson(k, n)
    p = k / n
    z2 = Z95 * Z95
    denominator = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denominator
    half = Z95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def _measure_unit(measure: str) -> str | None:
    if measure == ASK_RESOLUTION:
        return PCT
    measures = _measures()
    if measures is None:
        return PCT if measure in RATE_OUTCOMES else None
    try:
        # _measures() is an optional import, so its calls read as Any.
        return cast(str, measures.unit_of(measure))
    except (KeyError, ValueError):
        return None


def _measure_value(
    measure: str, facts: QuerySet[TopicSessionFact], n: int
) -> float | None:
    if n == 0:
        return None
    if measure == ASK_RESOLUTION:
        return _ask_resolution(facts, n)
    measures = _measures()
    if measures is not None:
        try:
            measures.parse_id(measure)
        except ValueError:
            # No measure of any project: null however often it is asked.
            return None
        try:
            return cast(float | None, measures.value(measure, facts))
        except (KeyError, ValueError):
            # A shared copy of this null (``_shared_live_rate``) is kept
            # only briefly.
            from tracer.services.topics import analytics

            analytics.mark_degraded("measure_unavailable")
            return None
    outcomes = RATE_OUTCOMES.get(measure)
    if outcomes is None:
        return None
    return facts.filter(outcome__in=outcomes).count() / n


def _rate(value, n: int, unit: str | None, source: str) -> dict:
    """The answer, with a margin for a share read off at least one session."""
    value = None if value is None else float(value)
    margin = None
    if unit == PCT and n > 0 and value is not None:
        low, high = _wilson(round(value * n), n)
        margin = (high - low) / 2
    return {
        "value": None if value is None else round(value, 4),
        "n": n,
        "margin95": None if margin is None else round(margin, 4),
        "source": source,
    }


def _live_topic(project, lens: str, topic_id: str) -> Topic:
    try:
        topic_uuid = uuid.UUID(str(topic_id))
    except ValueError:
        raise TopicNotFound(topic_id) from None
    topic = Topic.objects.filter(project=project, id=topic_uuid, lens=lens).first()
    if topic is None:
        raise TopicNotFound(topic_id)
    return topic


def _live_rate(store, project, config, lens, measure, topic_id, window) -> dict:
    """The rate over the readings of the sessions that started in the
    window; with a topic, those sorted into it (a merged topic reads as the
    topic it went into)."""
    unit = getattr(config, "unit", "") or "sessions"
    facts = store.facts(project, unit=unit, window=window)
    if topic_id is not None:
        topic = store.resolve_topic(_live_topic(project, lens, topic_id))
        assigned = store.assignments(
            project,
            lens,
            window=window,
            topic_ids=[str(topic.id)],
            include_other=False,
        ).values("fact_id")
        facts = facts.filter(id__in=assigned)
    if measure == ASK_RESOLUTION:
        # Both counts in one pass over the window's facts.
        row = facts.order_by().aggregate(
            n=Count("id"), served=Count("id", filter=_served())
        )
        n = int(row["n"] or 0)
        value = int(row["served"] or 0) / n if n else None
        return _rate(value, n, PCT, "live")
    n = facts.count()
    return _rate(_measure_value(measure, facts, n), n, _measure_unit(measure), "live")


def _shared_live_rate(store, project, config, lens, measure, topic_id, window):
    """``_live_rate`` kept as the overview keeps its reads (``shared_read``):
    OVERVIEW_CACHE_S under the request and the lens's data stamp, so a new
    batch, a finished sorting, a merge or an edit reads again at once."""
    from tracer.services.topics import analytics

    unit = getattr(config, "unit", "") or "sessions"
    return analytics.shared_read(
        "rate",
        project,
        lens,
        {
            "window": [
                window[0].astimezone(UTC).isoformat(),
                window[1].astimezone(UTC).isoformat(),
            ],
            "measure": measure,
            "topic_id": topic_id,
            "unit": unit,
        },
        lambda: _live_rate(store, project, config, lens, measure, topic_id, window),
        stamp=analytics.lens_stamp(project, lens),
    )


def _report_rows(run, lens: str) -> list[dict]:
    """The report's kept sessions as reading-like rows."""
    store = _store()
    if store is not None:
        return list(store.report_facts(run, lens))
    rows = []
    units = InsightUnit.objects.filter(run=run, status="done", included=True)
    for unit in units.values("facets", "category_id", "sub_category_id"):
        facets = unit["facets"] if isinstance(unit["facets"], dict) else {}
        rows.append(
            {
                "outcome": facets.get("outcome"),
                "topic_id": unit["category_id"] or None,
                "sub_topic_id": unit["sub_category_id"] or None,
            }
        )
    return rows


def _row_topics(row: dict) -> set[str]:
    keys = ("topic_id", "category_id", "sub_topic_id", "sub_category_id")
    return {str(row[key]) for key in keys if row.get(key)}


def _report_rate(project, lens: str, measure: str, topic_id: str | None) -> dict:
    """The rate in the lens's newest finished session report, with a topic
    (a report category or sub-category) its sessions only. Shares only."""
    report_lens = REPORT_LENS.get(lens)
    if report_lens is None:
        return dict(NO_RATE)
    # The project is already scoped to the caller; its runs are read in
    # whichever workspace they were made.
    run = (
        InsightRun.no_workspace_objects.filter(
            project=project,
            deleted=False,
            status="completed",
            config__unit="sessions",
            config__lens=report_lens,
            config__deleted=False,
        )
        .order_by(F("finished_at").desc(nulls_last=True), "-created_at")
        .first()
    )
    if run is None:
        return dict(NO_RATE)
    rows = _report_rows(run, lens)
    if topic_id is not None:
        rows = [row for row in rows if topic_id in _row_topics(row)]
    n = len(rows)
    outcomes = RATE_OUTCOMES.get(measure)
    value = None
    if outcomes is not None and n:
        value = sum(1 for row in rows if row.get("outcome") in outcomes) / n
    return _rate(value, n, PCT if outcomes else None, "insights_report")


class TopicsRateView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicsRateQuerySerializer,
        responses={200: TopicsRateResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """Topics' rate of a measure for a project or one topic, with its
        95% margin and where it was read: live Topics, the newest report
        sample, or nowhere (every number null)."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        start, end = rate_window(data.get("start"), data.get("end"))
        if start >= end:
            return self._gm.bad_request(START_AFTER_END)
        if end - start > MAX_SPAN:
            return self._gm.bad_request(SPAN_TOO_LONG)
        lens = data.get("lens") or DEFAULT_LENS
        measure = data.get("measure") or DEFAULT_MEASURE
        topic_id = (data.get("topic_id") or "").strip() or None

        config = TopicConfig.objects.filter(project=project).first()
        store = _store() if config and config.status in LIVE_STATES else None
        if store is None:
            rate = _report_rate(project, lens, measure, topic_id)
        else:
            try:
                rate = _shared_live_rate(
                    store, project, config, lens, measure, topic_id, (start, end)
                )
            except TopicNotFound:
                return self._gm.not_found("Topic not found")
        return self._gm.success_response(rate)
