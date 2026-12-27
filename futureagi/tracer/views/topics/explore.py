"""
Explore: one picture of a lens's topics.

GET /tracer/topics/explore/<view>/?project_id=…     one Explore view (E19)

<view> is one of moved, fixfirst, hurt, trends, silent, evals and spend. The
answer is the common envelope of ``tracer.services.topics.explore``; a view
that can't be drawn answers 200 with ``state: "cannot_draw"``.

The read needs the topics entitlement (TopicsLicenseRequired), answers 404
while Topics or its Explore views are off for the caller's organization, and
reads only projects in the caller's organization and workspace. Viewers may
read it. Live Topics answers from the project's sorted sessions; a report
sample (``source=insights_report&run_id=…``) answers what the sample can draw.
With hub filters, every view counts only the units that match them.
"""

from collections.abc import Callable
from datetime import UTC, datetime

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.insights import InsightRun
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics import BUILTIN_LENSES
from tracer.serializers.topics_explore import (
    TopicExploreQuerySerializer,
    TopicExploreResponseSerializer,
)
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.topics import explore, faults
from tracer.services.topics.gate import topics_gated
from tracer.services.topics_bridge.gate import topics_explore_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    lens_ids,
    scoped_project,
    topics_off,
)

FILTERS_UNAVAILABLE = "filters_unavailable"
FILTERS_UNREADABLE = "filters_unreadable"
TOO_SLOW = "explore_too_slow"
LENS_REFUSED = "Choose a grouping of this project."


def _instant(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _run_window(run) -> tuple[datetime, datetime] | None:
    """The window the report run read, or None when it recorded none."""
    window = (run.scope or {}).get("window") or []
    if len(window) != 2:
        return None
    start, end = (_instant(value) for value in window)
    if start is None or end is None or start >= end:
        return None
    return start.astimezone(UTC), end.astimezone(UTC)


def _live_topic(topic: Topic) -> Topic:
    """A merged topic answers as the topic it was merged into."""
    resolve_topic: Callable[[Topic], Topic] | None
    try:
        from tracer.services.topics.store import resolve_topic
    except ImportError:
        resolve_topic = None
    if resolve_topic is None:
        return topic
    return resolve_topic(topic)


class _FiltersUnavailable(Exception):
    """The filters' reader is not installed, so nothing can narrow Explore."""


class _FiltersRefused(Exception):
    """The server can't read these filters; the message says why."""


def _matching_unit_ids(project, unit: str, filters: list[dict], window):
    """The units matching the hub filters, from the filters' single reader."""
    try:
        from tracer.services.topics.scope import (
            ScopeUnavailable,
            matching_unit_ids,
        )
    except ImportError as exc:
        raise _FiltersUnavailable from exc
    try:
        found = matching_unit_ids(str(project.id), unit, filters, window)
    except ScopeUnavailable as exc:
        raise _FiltersRefused(str(exc)) from exc
    # A set as it came, which says when it was read (``scope.UnitIds``).
    return found if found is None or isinstance(found, set) else set(found)


class TopicExploreView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @topics_explore_gated
    @validated_request(
        query_serializer=TopicExploreQuerySerializer,
        responses={
            200: TopicExploreResponseSerializer,
            409: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, view):
        """One Explore view of a lens's topics over the window, in the envelope
        every view has (title, scope tag, a numbers-first answer, the state,
        a note, the per-view items and extras)."""
        data = request.validated_query_data
        if view not in explore.VIEWS:
            return self._gm.not_found("Unknown Explore view")
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()

        lens = data["lens"]
        if lens == explore.MAP_ONLY_LENS or (
            lens not in lens_ids(config) and lens not in BUILTIN_LENSES
        ):
            return self._gm.bad_request(LENS_REFUSED)
        unit = getattr(config, "unit", None) or "sessions"
        window = (data["start"], data["end"])
        eval_id = data.get("eval_id")
        # A "My annotations" filter is the caller's own: bound before the
        # answer's key is built, so a kept answer is never another person's.
        try:
            filters = bind_request_my_annotations_principal(
                request, list(data.get("filters") or [])
            )
        except FilterPrincipalContextError as exc:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST, str(exc), code=FILTERS_UNREADABLE
            )
        params = {
            "run_id": None,
            "run": None,
            "signal": data.get("signal"),
            "eval_id": str(eval_id) if eval_id else None,
            "attributes": data.get("attributes") or None,
            "split": data.get("split") or None,
            "grid": bool(data.get("grid")),
            "filters": filters,
            "rows_lens": explore.rows_lens(lens),
            "unit": unit,
        }

        source = data["source"]
        if source == explore.SOURCE_LIVE:
            refused = topics_off(self._gm, config, read_only=True)
            if refused is not None:
                return refused
        else:
            run = InsightRun.objects.filter(
                id=data["run_id"], project=project, deleted=False
            ).first()
            if run is None:
                return self._gm.not_found("Report run not found")
            params["run"] = run
            params["run_id"] = str(run.id)
            window = _run_window(run) or window

        topic_id = None
        if data.get("topic_id"):
            topic = Topic.objects.filter(id=data["topic_id"], project=project).first()
            if topic is None:
                return self._gm.not_found("Topic not found")
            topic_id = str(_live_topic(topic).id)

        measure = data.get("measure") or (
            "ended_badly" if lens == "short" else "resolution_rate"
        )
        # A live answer kept for this request and data stamp (a reopen, or
        # one the sweep worked out ahead) is served before the hub filters
        # are resolved.
        keep_as = None
        if source == explore.SOURCE_LIVE:
            keep_as = explore.result_key(
                view,
                project,
                lens=lens,
                window=window,
                compare=data["compare"],
                measure_id=measure,
                topic_id=topic_id,
                params=params,
            )
            found = explore.kept(keep_as, project)
            # The E2E fault switch fails the calculation itself: an armed
            # view is read, never served from a kept answer.
            if found is not None and not faults.armed("explore", project.id, view=view):
                return self._gm.success_response(found)

        unit_ids = None
        if params["filters"]:
            try:
                unit_ids = _matching_unit_ids(project, unit, params["filters"], window)
            except _FiltersUnavailable:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Filters can't narrow Explore right now.",
                    code=FILTERS_UNAVAILABLE,
                )
            except _FiltersRefused as exc:
                return self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST, str(exc), code=FILTERS_UNREADABLE
                )
            except TimeoutError:
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "These filters took too long to read. Narrow them and try again.",
                    code=TOO_SLOW,
                )

        result = explore.run(
            view,
            project,
            lens=lens,
            window=window,
            compare=data["compare"],
            measure_id=measure,
            unit_ids=unit_ids,
            topic_id=topic_id,
            params=params,
            source=source,
            keep_as=keep_as,
        )
        return self._gm.success_response(result)
