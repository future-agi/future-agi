"""
The Topics overview.

GET /tracer/topics/overview/   a lens's topics with the measure (E07)
GET /tracer/topics/measures/   the measures a lens can show (E08)
GET /tracer/topics/changes/    the "Worth your attention" cards (E09)
GET /tracer/v1/projects/<project_id>/topics/   E07's live list for your own
    code, with a relative ``range`` (Copy API call prints it)

Each read needs the topics entitlement (TopicsLicenseRequired), answers 404
while Topics is off for the caller's organization, and reads only projects
in the caller's organization and workspace. Viewers may read all three, and
an API key pair (X-Api-Key, X-Secret-Key, optional X-Workspace-Id) works as a
signed-in session does: there is no authentication override here.

E07 and E09 need Topics live (409 ``topics_off``); E07 also answers with the
counts so far while the project's first sort runs, and from a finished
report run (``source=insights_report&run_id=…``), the Phase 1 bridge. E08
works while Topics is off. Hub filters narrow every number to the units they
keep, resolved once by ``tracer.services.topics.scope``.
"""

from datetime import UTC, datetime
from typing import Any

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.insights import InsightRun
from tracer.models.topics import TopicConfig
from tracer.serializers.topics_overview import (
    TopicChangesQuerySerializer,
    TopicChangesResponseSerializer,
    TopicMeasuresQuerySerializer,
    TopicMeasuresResponseSerializer,
    TopicOverviewQuerySerializer,
    TopicOverviewResponseSerializer,
    TopicsApiQuerySerializer,
)
from tracer.services.topics import analytics, changes, faults, freshness, measures
from tracer.services.topics.explore import hurt_snapshot
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    first_sorting,
    lens_ids,
    read_beside,
    scoped_project,
    topics_off,
)

UNKNOWN_LENS = "Unknown grouping"
FILTERS_UNAVAILABLE = "Filters are not available yet"
DATA_UNAVAILABLE = "topics_data_unavailable"
MAP_ONLY_LENS = "did"
RESPONSES = {
    409: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
    **ERROR_RESPONSES,
}


def _instant(value) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _run_window(run):
    """The window a report run read, or None when it kept none."""
    window = (run.scope or {}).get("window") or []
    if len(window) != 2:
        return None
    start, end = (_instant(value) for value in window)
    if start is None or end is None or start >= end:
        return None
    return start, end


def _lens_refused(gm, config, lens: str):
    if lens == MAP_ONLY_LENS or lens not in lens_ids(config):
        return gm.bad_request(UNKNOWN_LENS)
    return None


def _bound(gm, request, filters: list):
    """(the hub filters bound to the requester, None) or (None, the refusal).
    Bound once for the whole request: a "My annotations" filter left unbound
    keeps nothing, so every read of the page (its window, the week before,
    the 14 days, the cards) and its copies' keys take these."""
    if not filters:
        return [], None
    try:
        from tracer.services.topics import scope
    except ImportError:
        return None, gm.bad_request(FILTERS_UNAVAILABLE)
    bind = getattr(scope, "bound_filters", None)
    try:
        return (list(bind(request, filters)) if bind else filters), None
    except ValueError as exc:
        respond = getattr(scope, "unavailable_response", None)
        return None, (respond(gm, exc) if respond else gm.bad_request(str(exc)))


def _unit_ids(gm, project, unit: str, filters: list, window, *, beside=None):
    """(unit ids the hub filters, bound (``_bound``), keep, None) or (None,
    the refusal). No filters: (None, None), nothing narrows. ``beside`` (the
    ids the page reads next: its compare window's, its chart's) runs beside
    the read of the window, when that is not kept already."""
    if not filters:
        return None, None
    try:
        from tracer.services.topics import scope
    except ImportError:
        return None, gm.bad_request(FILTERS_UNAVAILABLE)
    refused: type[BaseException] | None = getattr(scope, "ScopeUnavailable", None)
    errors = (refused,) if isinstance(refused, type) else ()
    try:
        project_id = str(project.id)
        kept = getattr(scope, "is_kept", None)
        if beside is not None and kept and not kept(project_id, unit, filters, window):
            found: Any = read_beside(
                lambda: scope.matching_unit_ids(project_id, unit, filters, window),
                beside,
            )
        else:
            # Any: a stand-in scope may hand back another iterable of ids.
            found = scope.matching_unit_ids(project_id, unit, filters, window)
    except errors as exc:
        respond = getattr(scope, "unavailable_response", None)
        return None, (respond(gm, exc) if respond else gm.bad_request(str(exc)))
    except TimeoutError:
        return None, gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "These filters took too long to read. Narrow them and try again.",
            code="filters_unavailable",
        )
    # A set as it came (scope.AllUnits stays one).
    if found is None or isinstance(found, set):
        return found, None
    return set(found), None


def _data_unavailable(gm):
    return gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Topics can't read its sorted sessions right now. Try again.",
        code=DATA_UNAVAILABLE,
    )


def _compare_refused(gm, exc):
    return gm.custom_error_response(
        status.HTTP_400_BAD_REQUEST, str(exc), code=getattr(exc, "code", "bad_compare")
    )


class TopicOverviewView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicOverviewQuerySerializer,
        responses={200: TopicOverviewResponseSerializer, **RESPONSES},
    )
    def get(self, request):
        """A lens's topics over the window: each topic's units, outcomes and
        measure with its change against the compare, plus Other, totals and
        the filters in words. ``source=insights_report`` reads a finished
        report run's kept units instead (no compare). While the project's
        first sort runs, the counts are the ones so far, with no change
        against the compare, as the days before are sorted last."""
        return self._read(request, request.validated_query_data, sorting=True)

    def _read(self, request, data, *, sorting: bool = False):
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        lens = data["lens"]
        refused = _lens_refused(self._gm, config, lens)
        if refused is not None:
            return refused
        window = (data["start"], data["end"])
        filters, refused = _bound(self._gm, request, data["filters"])
        if refused is not None:
            return refused

        if data["source"] == "insights_report":
            run = InsightRun.objects.filter(
                id=data["run_id"], project=project, deleted=False, status="completed"
            ).first()
            if run is None:
                return self._gm.not_found("Report not found")
            window = _run_window(run) or window
            unit_ids, refused = _unit_ids(
                self._gm, project, "sessions", filters, window
            )
            if refused is not None:
                return refused
            try:
                result = analytics.bridge_overview(
                    project,
                    run,
                    lens,
                    window,
                    data["measure"],
                    unit_ids,
                    data.get("sort"),
                )
            except ImportError:
                return _data_unavailable(self._gm)
            return self._gm.success_response(result)

        off = topics_off(self._gm, config, read_only=True, sorting=sorting)
        if off is not None:
            return off
        first_sort = first_sorting(config)
        compare = "none" if first_sort else data["compare"]
        unit = getattr(config, "unit", None) or "sessions"
        unit_ids, refused = _unit_ids(
            self._gm,
            project,
            unit,
            filters,
            window,
            beside=lambda: analytics.prefetch_scopes(
                project, config, window, compare, filters
            ),
        )
        if refused is not None:
            return refused
        # The E2E fault switch (locked everywhere else) fails this read on
        # purpose, so its error and stale states can be recorded.
        if faults.armed("overview", project.id):
            return _data_unavailable(self._gm)
        try:
            result = analytics.overview(
                project,
                lens,
                window=window,
                compare=compare,
                measure_id=data["measure"],
                unit_ids=unit_ids,
                sort=data.get("sort"),
                with_why=bool(data.get("with_why")) and not first_sort,
                filters=filters,
                daily_measure=bool(data.get("daily_measure")),
            )
        except analytics.CompareError as exc:
            return _compare_refused(self._gm, exc)
        except ImportError:
            return _data_unavailable(self._gm)
        if first_sort:
            # Every topic was made minutes ago: none is new to the project.
            rows = [
                {**row, "chips": [c for c in row["chips"] if c != "new"]}
                for row in result["topics"]
            ]
            return self._gm.success_response({**result, "topics": rows})
        # The landing was read: the topic sweep keeps its Who is hit hardest
        # worked out ahead for the next 7 days.
        hurt_snapshot.mark_viewed(project.id)
        return self._gm.success_response(result)


class TopicsApiView(TopicOverviewView):
    """GET /tracer/v1/projects/<project_id>/topics/?lens=&measure=&range=7d:
    the public Topics read that the page's ⋯ › Copy API call prints. It is
    the overview's live list (the same rows, totals and compare), with the
    project in the path and a window relative to when it runs. An API key
    pair signs it, as every Topics read accepts."""

    @topics_gated
    @validated_request(
        query_serializer=TopicsApiQuerySerializer,
        responses={200: TopicOverviewResponseSerializer, **RESPONSES},
    )
    def get(self, request, project_id):
        data = {
            **request.validated_query_data,
            "project_id": project_id,
            "source": "live",
        }
        # After a new batch the page is answered with its last build, and asks
        # again; a script calls once, so it gets the list as it is now.
        with freshness.fresh():
            return self._read(request, data)


class TopicMeasuresView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicMeasuresQuerySerializer,
        responses={200: TopicMeasuresResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """The measures a lens can show, grouped (This grouping, Detected
        from behaviour, How users feel, Evals, Attributes), with the lens's
        default. Works while Topics is off."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        lens = data["lens"]
        refused = _lens_refused(self._gm, config, lens)
        if refused is not None:
            return refused
        return self._gm.success_response(measures.catalog(project, lens))


class TopicChangesView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicChangesQuerySerializer,
        responses={200: TopicChangesResponseSerializer, **RESPONSES},
    )
    def get(self, request):
        """At most three cards about what changed in the lens's topics, the
        first one worth fixing marked as the hero. Live Topics only."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        lens = data["lens"]
        refused = _lens_refused(self._gm, config, lens)
        if refused is not None:
            return refused
        off = topics_off(self._gm, config, read_only=True)
        if off is not None:
            return off
        window = (data["start"], data["end"])
        filters, refused = _bound(self._gm, request, data["filters"])
        if refused is not None:
            return refused
        unit = getattr(config, "unit", None) or "sessions"
        unit_ids, refused = _unit_ids(self._gm, project, unit, filters, window)
        if refused is not None:
            return refused
        if faults.armed("changes", project.id):
            return _data_unavailable(self._gm)
        try:
            result = changes.cards(
                project,
                lens,
                window=window,
                compare=data["compare"],
                measure_id=data["measure"],
                unit_ids=unit_ids,
                filters=filters,
            )
        except analytics.CompareError as exc:
            return _compare_refused(self._gm, exc)
        except ImportError:
            return _data_unavailable(self._gm)
        return self._gm.success_response(result)
