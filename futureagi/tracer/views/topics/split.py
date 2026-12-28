"""
Split by.

POST   /tracer/topics/split/            each topic split by one property (E14)
POST   /tracer/topics/split/suggest/    the properties that explain most (E15)

Both are reads that carry their scope in a POST body, so Viewers may call
them. They need the topics entitlement, answer 404 while Topics is off for
the caller's organization, and read only projects in the caller's
organization and workspace. Both work on live Topics and on a finished report
run (``source=insights_report``), whose own window decides time. Hub filters
narrow the units through the Observe filter compiler first.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.insights import InsightRun
from tracer.models.project import Project
from tracer.models.topics import TopicConfig
from tracer.serializers.topics_split import (
    TopicSplitRequestSerializer,
    TopicSplitResponseSerializer,
    TopicSplitSuggestRequestSerializer,
    TopicSplitSuggestResponseSerializer,
)
from tracer.services import instant_eval_rows
from tracer.services.topics import analytics, freshness
from tracer.services.topics import split as split_service
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project

logger = structlog.get_logger(__name__)

DEFAULT_DAYS = 7
SUGGEST_CACHE_S = 600
SUGGEST_CACHE_PREFIX = "topics-split-suggest:"
FILTERS_UNAVAILABLE = "filters_unavailable"
FILTERS_UNAVAILABLE_MESSAGE = "These filters can't be read right now. Try again."
RESPONSES_503 = {503: ApiErrorResponseSerializer}


@dataclass
class _Scope:
    project: Project
    run: InsightRun | None
    lens: str
    measure: str
    window: tuple
    unit: str
    source: str
    filters: list
    unit_ids: set | None = None


def _instant(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _run_window(run) -> tuple | None:
    """The window a report run read, or None when it kept none."""
    window = (run.scope or {}).get("window") or []
    if len(window) != 2:
        return None
    start, end = (_instant(value) for value in window)
    if start is None or end is None or start >= end:
        return None
    return start, end


def _default_measure(lens: str) -> str:
    return "ended_badly" if lens == "short" else "resolution_rate"


def _scope(gm, request, data):
    """The project, report run, window and unit a split reads, or the error
    response that refuses it. Filters are not read yet."""
    project = scoped_project(request, data["project_id"])
    if project is None:
        return gm.not_found("Project not found")
    lens = data.get("lens") or "want"
    measure = data.get("measure") or _default_measure(lens)
    end = data.get("end") or timezone.now()
    start = data.get("start") or end - timedelta(days=DEFAULT_DAYS)
    source = data.get("source") or split_service.LIVE
    run = None
    if source == split_service.BRIDGE:
        run = InsightRun.objects.filter(
            id=data["run_id"], project=project, deleted=False, status="completed"
        ).first()
        if run is None:
            return gm.not_found("Report run not found")
        window = _run_window(run) or (start, end)
        unit = "sessions"
    else:
        config = TopicConfig.objects.filter(project=project).first()
        unit = getattr(config, "unit", None) or "sessions"
        window = (start, end)
    return _Scope(
        project=project,
        run=run,
        lens=lens,
        measure=measure,
        window=window,
        unit=unit,
        source=source,
        filters=list(data.get("filters") or []),
    )


class _NoScopeError(Exception):
    """Stands in for scope.ScopeUnavailable where scope has none."""


def _unavailable(gm):
    return gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        FILTERS_UNAVAILABLE_MESSAGE,
        code=FILTERS_UNAVAILABLE,
    )


def _bind(gm, request, scope: _Scope):
    """Binds a "My annotations" filter to whoever asks, or returns the error
    response that refuses it. Before any copy is looked for: its key holds
    the filters, and what they keep for one person is not another's."""
    if not scope.filters:
        return None
    try:
        from tracer.services.topics import scope as topic_scope
    except ImportError:
        return _unavailable(gm)
    bind = getattr(topic_scope, "bound_filters", None)
    try:
        scope.filters = bind(request, scope.filters) if bind else scope.filters
    except ValueError as exc:
        return gm.bad_request(str(exc))
    return None


def _narrow(gm, scope: _Scope):
    """Resolves the hub filters (``_bind``) to the unit ids they match (None
    for no filters), or returns the error response that refuses them: 400
    (``filters_unreadable``) for filters the server can't read, 503 while
    they can't be read right now."""
    if not scope.filters:
        return None
    try:
        from tracer.services.topics import scope as topic_scope
    except ImportError:
        return _unavailable(gm)
    refused = getattr(topic_scope, "ScopeUnavailable", _NoScopeError)
    try:
        scope.unit_ids = topic_scope.matching_unit_ids(
            str(scope.project.id), scope.unit, scope.filters, scope.window
        )
    except refused as exc:
        respond = getattr(topic_scope, "unavailable_response", None)
        return respond(gm, exc) if respond else gm.bad_request(str(exc))
    except (instant_eval_rows.PopulationUnavailable, TimeoutError):
        # PopulationUnavailable is a ValueError: it is caught before it.
        return _unavailable(gm)
    except ValueError as exc:
        return gm.bad_request(str(exc))
    return None


def _minute(value: datetime) -> str:
    return value.astimezone(UTC).replace(second=0, microsecond=0).isoformat()


def _attributes(scope: _Scope, topic_id) -> tuple[list[dict], bool]:
    """The attribute keys the scope's units hold, for the picker's
    Attributes, which lists them even where the property catalog has none,
    and whether they are every key the units hold
    (``split.attribute_keys_read``); none, not whole, for a report run or
    when they can't be read."""
    if scope.source != split_service.LIVE:
        return [], False
    try:
        return split_service.attribute_keys_read(
            scope.project,
            lens=scope.lens,
            window=scope.window,
            unit_ids=scope.unit_ids,
            topic_id=topic_id,
        )
    except Exception:  # noqa: BLE001 - the picker lists the catalog's alone
        logger.warning("topics_attribute_keys_unread", exc_info=True)
        analytics.mark_degraded("attribute_keys_unread")
        return [], False


def _groupings(scope: _Scope) -> list[dict]:
    """New grouping's picks found in live Topics' own data, with how many
    groups each makes (``setup_preview.found_groupings``); none for a report
    run, or when they can't be read."""
    from tracer.services.topics import setup_preview

    if scope.source != split_service.LIVE:
        return []
    try:
        return setup_preview.found_groupings(scope.project, scope.unit, scope.window)
    except Exception:  # noqa: BLE001 - the picks show without their counts
        logger.warning("topics_groupings_unread", exc_info=True)
        return []


def suggest_cache_key(scope: _Scope, topic_id) -> str:
    """One cache entry per scope: the window rounded to the minute, so a
    picker reopened within the minute reads the same entry."""
    body = {
        "project_id": str(scope.project.id),
        "lens": scope.lens,
        "measure": scope.measure,
        "start": _minute(scope.window[0]),
        "end": _minute(scope.window[1]),
        "filters": scope.filters,
        "source": scope.source,
        "run_id": str(scope.run.id) if scope.run is not None else None,
        "topic_id": str(topic_id) if topic_id else None,
    }
    digest = hashlib.sha1(
        json.dumps(body, sort_keys=True, default=str).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()
    return f"{SUGGEST_CACHE_PREFIX}{digest}"


def split_payload(scope: _Scope, data) -> dict:
    """Everything besides the lens and its data stamp that a live split's
    answer depends on, the key its copy is kept under: the property as
    asked (its label and value type reach the answer), the measure, the
    exact window, the unit, the topics asked for, the filters (read again
    for the answer's notes) and the units they keep."""
    topic_ids = data.get("topic_ids") or None
    return {
        "property": dict(data["property"]),
        "measure": scope.measure,
        "window": [_iso_utc(scope.window[0]), _iso_utc(scope.window[1])],
        "unit": scope.unit,
        "source": scope.source,
        "topic_ids": [str(t) for t in topic_ids] if topic_ids else None,
        "filters": scope.filters,
        "ids": analytics.ids_digest(scope.unit_ids),
    }


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _split(scope: _Scope, data) -> dict:
    """The split itself (``split.split``) of a scope."""
    return split_service.split(
        scope.project,
        lens=scope.lens,
        prop=dict(data["property"]),
        measure_id=scope.measure,
        window=scope.window,
        unit_ids=scope.unit_ids,
        topic_ids=data.get("topic_ids") or None,
        source=scope.source,
        run_id=str(scope.run.id) if scope.run is not None else None,
        filters=scope.filters,
        with_other=True,
    )


def shared_split(scope: _Scope, data) -> dict:
    """A live split kept as the overview keeps its reads (``shared_read``):
    OVERVIEW_CACHE_S under ``split_payload`` and the lens's data stamp, so a
    new batch, a finished sorting or an edit reads again at once, and
    concurrent asks for the same split read it once. A report run's split
    is read every time."""
    if scope.source != split_service.LIVE:
        return _split(scope, data)
    return analytics.shared_read(
        "split",
        scope.project,
        scope.lens,
        split_payload(scope, data),
        lambda: _split(scope, data),
        stamp=analytics.lens_stamp(scope.project, scope.lens),
    )


# A read: it groups what Topics already stored and writes nothing, so it is
# open to Viewers.
@workspace_read_only
class TopicSplitView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicSplitRequestSerializer,
        responses={
            200: TopicSplitResponseSerializer,
            **RESPONSES_503,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Each topic's units grouped by one property's values, every value
        set against the rest of the same topic."""
        data = request.validated_data
        scope = _scope(self._gm, request, data)
        if isinstance(scope, Response):
            return scope
        refused = _bind(self._gm, request, scope)
        if refused is None:
            refused = _narrow(self._gm, scope)
        if refused is not None:
            return refused
        return self._gm.success_response(shared_split(scope, data))


# A read like the split: open to Viewers.
@workspace_read_only
class TopicSplitSuggestView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicSplitSuggestRequestSerializer,
        responses={
            200: TopicSplitSuggestResponseSerializer,
            **RESPONSES_503,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """The properties whose values explain the biggest gaps on the
        measure, best first (at most 3). Cached for 10 minutes, or briefly
        when the attribute keys could not be read."""
        data = request.validated_data
        scope = _scope(self._gm, request, data)
        if isinstance(scope, Response):
            return scope
        refused = _bind(self._gm, request, scope)
        if refused is not None:
            return refused
        topic_id = data.get("topic_id") or None
        key = suggest_cache_key(scope, topic_id)
        cached = cache.get(key)
        if cached is not None:
            return self._gm.success_response(
                {
                    "suggested": cached,
                    "groupings": _groupings(scope),
                    "attributes": cache.get(f"{key}:attributes") or [],
                    "attributes_whole": cache.get(f"{key}:attributes_whole") is True,
                }
            )
        refused = _narrow(self._gm, scope)
        if refused is not None:
            return refused
        with freshness.building() as made_of:
            # Kept under the filters as bound, not the units they keep.
            freshness.note_units(scope.unit_ids)
            suggested = split_service.suggest(
                scope.project,
                lens=scope.lens,
                measure_id=scope.measure,
                window=scope.window,
                unit_ids=scope.unit_ids,
                source=scope.source,
                run_id=str(scope.run.id) if scope.run is not None else None,
                topic_id=topic_id,
            )
            attributes, whole = _attributes(scope, topic_id)
        kept_s = made_of.life(SUGGEST_CACHE_S)
        cache.set(key, suggested, timeout=kept_s)
        cache.set(f"{key}:attributes", attributes, timeout=kept_s)
        cache.set(f"{key}:attributes_whole", whole, timeout=kept_s)
        return self._gm.success_response(
            {
                "suggested": suggested,
                "groupings": _groupings(scope),
                "attributes": attributes,
                "attributes_whole": whole,
            }
        )
