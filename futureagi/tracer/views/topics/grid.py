"""
A topic's two-attribute grid.

POST /tracer/topics/grid/    E20, "One group, or two together?" (F091)

A read that carries its scope in a POST body, so Viewers may call it. It
needs the topics entitlement, answers 404 while Topics is off for the
caller's organization, reads only projects in the caller's organization and
workspace, and answers 409 until Topics is live for the project. Hub filters
narrow the topic's units through the Observe filter compiler first. Results
are cached for 5 minutes.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics_grid import (
    TopicGridRequestSerializer,
    TopicGridResponseSerializer,
)
from tracer.services import instant_eval_rows
from tracer.services.topics import grid as grid_service
from tracer.services.topics import measures as measures_service
from tracer.services.topics import scope as topic_scope
from tracer.services.topics import split as split_service
from tracer.services.topics import store
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off

DEFAULT_DAYS = 7
DEFAULT_MEASURE = "resolution_rate"
CACHE_S = 300
CACHE_PREFIX = "topics-grid:"
# A window ending "now" is floored to this many seconds, so the same request
# within it reads the same cache entry.
NOW_FLOOR_S = 300
SAME_AXIS = "Pick two different attributes."
FILTERS_UNAVAILABLE = "filters_unavailable"
FILTERS_UNAVAILABLE_MESSAGE = "These filters can't be read right now. Try again."


def _floor_now(value: datetime) -> datetime:
    value = value.astimezone(UTC)
    epoch = int(value.timestamp())
    return datetime.fromtimestamp(epoch - epoch % NOW_FLOOR_S, tz=UTC)


def _window(data) -> tuple[datetime, datetime]:
    """(start, end): the body's, else the past 7 days up to now (floored to
    5 minutes)."""
    end = data.get("end") or _floor_now(timezone.now())
    start = data.get("start") or end - timedelta(days=DEFAULT_DAYS)
    return start, end


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def grid_cache_key(project, topic, measure_id, window, filters, x, y) -> str:
    """One entry per request: project, topic (after any merge), lens,
    measure, window, filters and both axes."""
    body = {
        "project": str(project.id),
        "topic": str(topic.id),
        "lens": topic.lens,
        "measure": measure_id,
        "start": _iso(window[0]),
        "end": _iso(window[1]),
        "filters": filters,
        "x": x,
        "y": y,
    }
    digest = hashlib.sha1(
        json.dumps(body, sort_keys=True, default=str).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()
    return f"{CACHE_PREFIX}{digest}"


def _unavailable(gm):
    return gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        FILTERS_UNAVAILABLE_MESSAGE,
        code=FILTERS_UNAVAILABLE,
    )


def _bind(gm, request, filters: list):
    """(the filters bound to the requester, None) or (None, the refusal).
    A "My annotations" filter reads the caller's own annotations, so the
    cache key is built from the bound filters, never the raw ones."""
    if not filters:
        return [], None
    try:
        return list(topic_scope.bound_filters(request, filters)), None
    except topic_scope.ScopeUnavailable as exc:
        return None, topic_scope.unavailable_response(gm, exc)
    except ValueError as exc:
        return None, gm.bad_request(str(exc))


def _narrow(gm, project, unit: str, bound: list, window):
    """(unit ids the bound hub filters keep, None) or (None, the refusal).
    No filters keep every unit (None). Filters the server can't read answer
    400 (``filters_unreadable``); filters that can't be read right now 503."""
    if not bound:
        return None, None
    try:
        ids = topic_scope.matching_unit_ids(str(project.id), unit, bound, window)
    except topic_scope.ScopeUnavailable as exc:
        return None, topic_scope.unavailable_response(gm, exc)
    except (instant_eval_rows.PopulationUnavailable, TimeoutError):
        # PopulationUnavailable is a ValueError: it is caught before it.
        return None, _unavailable(gm)
    except ValueError as exc:
        return None, gm.bad_request(str(exc))
    return ids, None


def _axis(data) -> dict:
    axis = dict(data)
    return {
        "key": str(axis.get("key") or ""),
        "type": axis.get("type") or "attribute",
        "value_type": axis.get("value_type") or "string",
        "label": axis.get("label") or "",
    }


# A read: it crosses what Topics already stored and writes nothing, so it is
# open to Viewers.
@workspace_read_only
class TopicGridView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicGridRequestSerializer,
        responses={
            200: TopicGridResponseSerializer,
            409: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """One topic's units crossed by two attributes: each cell's measure
        (or, on the falls-short grouping, how often it happens), the margins
        and a one-line answer."""
        data = request.validated_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        topic = Topic.objects.filter(project=project, id=data["topic_id"]).first()
        if topic is None:
            return self._gm.not_found("Topic not found")
        topic = store.resolve_topic(topic)

        x, y = _axis(data["x"]), _axis(data["y"])
        if x["key"] == y["key"]:
            return self._gm.bad_request(SAME_AXIS)
        for axis in (x, y):
            ok, reason = split_service.eligible(axis)
            if not ok:
                return self._gm.bad_request(reason or "This attribute can't be used.")

        window = _window(data)
        unit = getattr(config, "unit", None) or "sessions"
        try:
            measure_id = measures_service.parse_id(
                data.get("measure") or DEFAULT_MEASURE
            )
        except ValueError as exc:
            return self._gm.bad_request(str(exc))
        bound, refused = _bind(self._gm, request, list(data.get("filters") or []))
        if refused is not None:
            return refused
        key = grid_cache_key(project, topic, measure_id, window, bound, x, y)
        cached = cache.get(key)
        if cached is not None:
            return self._gm.success_response(cached)

        unit_ids, refused = _narrow(self._gm, project, unit, bound, window)
        if refused is not None:
            return refused
        result = grid_service.grid(
            project,
            topic,
            config=config,
            measure_id=measure_id,
            window=window,
            unit_ids=unit_ids,
            x=x,
            y=y,
        )
        cache.set(key, result, timeout=CACHE_S)
        return self._gm.success_response(result)
