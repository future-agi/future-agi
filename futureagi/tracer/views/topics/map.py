"""
The conversation map of a project's topics.

GET /tracer/topics/map/?project_id=…&lens=want&start&end&filters&topic_id&max_points&compare

One lens drawn as dots: each dot stands for about ``sessions_per_point``
units of the 14 days ending at ``end``, placed by the nightly layout so
similar conversations sit together. Filters fade dots rather than remove
them (``matches``).

Needs the topics entitlement, answers 404 while Topics or the map is off for
the caller's organization, and 409 while Topics is not live for the project.
A read, so Viewers may call it. It may ask for a first layout when none
exists yet (at most once an hour per project and lens).
"""

from datetime import timedelta

import structlog
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import TopicConfig
from tracer.serializers.topics_map import (
    TopicMapQuerySerializer,
    TopicMapResponseSerializer,
)
from tracer.services.filter_principal_context import (
    FilterPrincipalContextError,
    bind_request_my_annotations_principal,
)
from tracer.services.topics.gate import topics_gated
from tracer.services.topics.map_gate import map_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    lens_ids,
    scoped_project,
    topics_off,
)

logger = structlog.get_logger(__name__)

MAPPED_BUILTIN = ("want", "short", "feel")
MAP_ONLY = "did"
WINDOW_DAYS = 7
FILTER_DAYS = 14
FILTER_LIMIT = 50000
UNMAPPED_LENS = "This grouping isn't on the map yet."


def _first_label(filters: list[dict]) -> str:
    """The name a person gave the first filter, for the note."""
    first = filters[0] if filters else {}
    for key in ("display_name", "label", "column_id", "attribute_key"):
        value = first.get(key) if isinstance(first, dict) else None
        if value:
            return str(value).split(".")[-1].replace("_", " ").capitalize()
    return "this field"


def _matching(request, project, config, filters: list[dict], end):
    """(unit ids that match the filters, or None; a note when they could not
    be resolved). No filters narrow nothing. A "My annotations" filter is the
    caller's own: left unbound it matches nothing, on a map drawn beside a
    list it narrows to the caller's sessions."""
    if not filters:
        return None, None
    from tracer.services.instant_eval_rows import PopulationUnavailable

    note = f"Filter on {_first_label(filters)} isn't drawn on the map yet"
    try:
        filters = bind_request_my_annotations_principal(request, filters)
    except FilterPrincipalContextError:
        return None, note
    try:
        from tracer.services.topics import scope
    except ImportError:
        return None, note
    unavailable = tuple(
        error
        for error in (PopulationUnavailable, getattr(scope, "ScopeUnavailable", None))
        if isinstance(error, type) and issubclass(error, BaseException)
    )
    unit = getattr(config, "unit", "") or "sessions"
    try:
        unit_ids = scope.matching_unit_ids(
            str(project.id),
            unit,
            filters,
            (end - timedelta(days=FILTER_DAYS), end),
            limit=FILTER_LIMIT,
        )
    except unavailable:
        logger.info("topics_map_filters_unavailable", project_id=str(project.id))
        return None, note
    return unit_ids, None


class TopicMapView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @map_gated
    @validated_request(
        query_serializer=TopicMapQuerySerializer,
        responses={
            200: TopicMapResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """One lens of a project's topics as a map of dots."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused

        lens = data.get("lens") or "want"
        mapped = [lid for lid in lens_ids(config) if lid in MAPPED_BUILTIN]
        if lens not in mapped and lens != MAP_ONLY:
            return self._gm.bad_request(UNMAPPED_LENS)

        end = data.get("end") or timezone.now()
        start = data.get("start") or end - timedelta(days=WINDOW_DAYS)
        unit_ids, filter_note = _matching(
            request, project, config, data.get("filters") or [], end
        )

        from tracer.services.topics import map_read

        result = map_read.map_model(
            project,
            lens,
            window=(start, end),
            unit_ids=unit_ids,
            topic_id=str(data["topic_id"]) if data.get("topic_id") else None,
            max_points=data.get("max_points") or 6000,
            compare=bool(data.get("compare")),
        )
        if filter_note:
            result["meta"]["filter_note"] = filter_note
        return self._gm.success_response(result)
