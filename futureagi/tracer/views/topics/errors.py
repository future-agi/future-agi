"""
A topic's errors, for the "N with errors · Error Feed" line on its page.

GET /tracer/topics/<topic_id>/errors/?project_id=…&start=…&end=…

Counts the topic's sessions in the window, how many of them carried an error
(the fact's ``metrics.error_count`` above 0), and whether the topic fails
silently: nothing errored, yet sessions ended badly. ``error_feed_url`` is the
Error Feed issue that holds most of the erroring traces, or null.

Needs the topics entitlement, answers 404 while Topics is off for the
caller's organization, reads only projects in the caller's organization and
workspace, and answers 409 until Topics is live for the project. A read, so
Viewers may call it.
"""

import structlog
from django.conf import settings
from django.db.models import Count
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.models.trace_error_analysis import (
    ErrorClusterTraces,
    ErrorGroupTargetType,
    TraceErrorGroup,
)
from tracer.serializers.topics_errors import (
    TopicErrorsQuerySerializer,
    TopicErrorsResponseSerializer,
)
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2 import get_reader
from tracer.services.topics import store
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off

logger = structlog.get_logger(__name__)

# Fact outcomes that ended badly (the API's partial, escalated, unresolved).
ENDED_BADLY = ("partially_resolved", "escalated", "unresolved", "abandoned")
# The newest erroring units looked up in Error Feed, and the traces they hold.
UNITS_LOOKED_UP = 500
TRACES_LOOKED_UP = 5000
# Error Feed merges an issue into another by pointing it there.
REDIRECT_HOPS = 5
ERROR_FEED_PATH = "/dashboard/error-feed/"


def _trace_ids(project, unit: str, unit_ids: list[str]) -> list[str] | None:
    """The traces of ``unit_ids``: the ids themselves for a traces project,
    else the traces of those sessions read from ClickHouse under the
    interactive read wall. None when that read fails."""
    if unit == "traces":
        return [str(unit_id) for unit_id in unit_ids]
    wall_ms = getattr(settings, "INTERACTIVE_READ_DEFAULT_WALL_MS", 30_000)
    try:
        with get_reader() as reader:
            roots = reader.root_ids_by_session_ids(
                [str(unit_id) for unit_id in unit_ids],
                project_id=str(project.id),
                limit=TRACES_LOOKED_UP,
                deadline=ReadDeadline.start(wall_ms),
            )
    # The link is a convenience: a slow or failed read drops it and keeps
    # the counts, whatever the reader raised.
    except Exception:  # noqa: BLE001 - any read failure only drops the link
        logger.warning(
            "topic_errors_trace_read_failed",
            project_id=str(project.id),
            sessions=len(unit_ids),
            exc_info=True,
        )
        return None
    return list(dict.fromkeys(str(root.trace_id) for root in roots))


def error_feed_url(project, unit: str, unit_ids: list[str]) -> str | None:
    """The Error Feed issue page holding most of these units' traces, after
    its merges, or None. The page is keyed by the issue's ``cluster_id``."""
    trace_ids = _trace_ids(project, unit, unit_ids)
    if not trace_ids:
        return None
    top = (
        ErrorClusterTraces.objects.filter(
            trace_id__in=trace_ids,
            cluster__project=project,
            cluster__deleted=False,
            cluster__target_type=ErrorGroupTargetType.ERROR_FEED,
        )
        .values("cluster_id")
        .annotate(n=Count("id"))
        .order_by("-n", "cluster_id")
        .first()
    )
    if top is None:
        return None
    group = TraceErrorGroup.objects.filter(id=top["cluster_id"]).first()
    for _ in range(REDIRECT_HOPS):
        if group is None or group.redirect_to_id is None:
            break
        group = TraceErrorGroup.objects.filter(
            id=group.redirect_to_id, deleted=False
        ).first()
    if group is None or not group.cluster_id:
        return None
    return f"{ERROR_FEED_PATH}{group.cluster_id}"


def topic_errors(project, topic: Topic, window, unit: str) -> dict:
    """E16's result for ``topic`` (already followed past any merge) over
    ``window``."""
    rows = store.assignments(
        project,
        topic.lens,
        window=window,
        topic_ids=[str(topic.id)],
        include_other=False,
    )
    sessions = rows.count()
    # A Postgres JSON key transform: a null or missing count is not above 0.
    erroring = rows.filter(fact__metrics__error_count__gt=0)
    with_errors = erroring.count()
    silent = with_errors == 0 and rows.filter(fact__outcome__in=ENDED_BADLY).exists()
    feed_url = None
    if with_errors:
        ordered = erroring.order_by("-started_at").values_list("unit_id", flat=True)
        feed_url = error_feed_url(project, unit, list(ordered[:UNITS_LOOKED_UP]))
    return {
        "sessions": sessions,
        "sessions_with_errors": with_errors,
        "silent": silent,
        "error_feed_url": feed_url,
    }


class TopicErrorsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicErrorsQuerySerializer,
        responses={
            200: TopicErrorsResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, topic_id):
        """How many of the topic's sessions carried an error, whether it
        fails silently, and the Error Feed issue most of them fall into."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        topic = Topic.objects.filter(id=topic_id, project=project).first()
        if topic is None:
            return self._gm.not_found("Topic not found")
        topic = store.resolve_topic(topic)
        unit = getattr(config, "unit", "sessions") or "sessions"
        window = (data["start"], data["end"])
        return self._gm.success_response(topic_errors(project, topic, window, unit))
