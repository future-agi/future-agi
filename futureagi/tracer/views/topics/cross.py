"""
Which requests hit which failures.

POST   /tracer/topics/cross/        one lens's topics crossed with another's (E17)
POST   /tracer/topics/cross/cell/   one pair: how it ended, and 3 examples (E18)

Both are reads that carry their scope in a POST body, so Viewers may call
them. They need the topics entitlement, answer 404 while Topics is off for
the caller's organization, read only projects in the caller's organization
and workspace, and answer 409 until Topics is live for the project. Hub
filters narrow the units through the Observe filter compiler first. No model
calls and no billing.
"""

from collections.abc import Callable
from types import ModuleType

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics import BUILTIN_LENSES
from tracer.serializers.topics_cross import (
    TopicCrossCellRequestSerializer,
    TopicCrossCellResponseSerializer,
    TopicCrossRequestSerializer,
    TopicCrossResponseSerializer,
)
from tracer.services.topics import cross as cross_service
from tracer.services.topics import store
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off

matching_unit_ids: Callable[..., set[str] | None] | None
try:
    from tracer.services.topics.scope import matching_unit_ids
except ImportError:
    matching_unit_ids = None

LENS_UNAVAILABLE = "lens_unavailable"
LENS_UNAVAILABLE_MESSAGE = "Turn on both groupings in Settings to cross them."
SAME_LENS_MESSAGE = "Pick topics from two different groupings."
RESPONSES = {409: ApiErrorResponseSerializer, **ERROR_RESPONSES}


class _NoScopeError(Exception):
    """Stands in for scope.ScopeUnavailable where scope has none."""


def enabled_lenses(config: TopicConfig | None) -> set[str]:
    """The lenses a project sorts by now: a bare id is on, an entry is off
    only when ``enabled`` is False, and no saved lenses means the built-in
    three."""
    entries = (config.lenses if config else None) or []
    if not entries:
        return set(BUILTIN_LENSES)
    lenses = set()
    for entry in entries:
        if isinstance(entry, str):
            lenses.add(entry)
        elif isinstance(entry, dict) and entry.get("id"):
            if entry.get("enabled") is False:
                continue
            lenses.add(str(entry["id"]))
    return lenses


def _unit_of(config: TopicConfig | None) -> str:
    return getattr(config, "unit", None) or "sessions"


def _narrowed(gm, request, project, unit: str, filters: list, window):
    """``(unit_ids, None)``: the units the hub filters keep (None for no
    filter), or ``(None, response)`` refusing filters that can't be read."""
    if not filters or matching_unit_ids is None:
        return None, None
    topic_scope: ModuleType | None
    try:
        from tracer.services.topics import scope as scope_module
    except ImportError:
        topic_scope = None
    else:
        topic_scope = scope_module
    refused = getattr(topic_scope, "ScopeUnavailable", _NoScopeError)
    bind = getattr(topic_scope, "bound_filters", None)
    try:
        bound = bind(request, filters) if bind else filters
        return matching_unit_ids(str(project.id), unit, bound, window), None
    except refused as exc:
        respond = getattr(topic_scope, "unavailable_response", None)
        return None, (respond(gm, exc) if respond else gm.bad_request(str(exc)))


def _live_project(gm, request, data):
    """``(project, config, None)`` for a live project the caller reads, or
    ``(None, None, response)``."""
    project = scoped_project(request, data["project_id"])
    if project is None:
        return None, None, gm.not_found("Project not found")
    config = TopicConfig.objects.filter(project=project).first()
    refused = topics_off(gm, config, read_only=True)
    if refused is not None:
        return None, None, refused
    return project, config, None


# A read: it counts what Topics already stored and writes nothing, so it is
# open to Viewers.
@workspace_read_only
class TopicCrossView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicCrossRequestSerializer,
        responses={200: TopicCrossResponseSerializer, **RESPONSES},
    )
    def post(self, request):
        """One lens's topics (rows) crossed with another's (columns): each
        cell counts the units sorted into both, as a share of the row."""
        data = request.validated_data
        project, config, refused = _live_project(self._gm, request, data)
        if refused is not None:
            return refused
        lenses = enabled_lenses(config)
        if data["rows_lens"] not in lenses or data["cols_lens"] not in lenses:
            return self._gm.custom_error_response(
                status.HTTP_400_BAD_REQUEST,
                LENS_UNAVAILABLE_MESSAGE,
                code=LENS_UNAVAILABLE,
            )
        window = (data["start"], data["end"])
        unit_ids, refused = _narrowed(
            self._gm,
            request,
            project,
            _unit_of(config),
            list(data.get("filters") or []),
            window,
        )
        if refused is not None:
            return refused
        result = cross_service.cross(
            project,
            rows_lens=data["rows_lens"],
            cols_lens=data["cols_lens"],
            window=window,
            unit_ids=unit_ids,
        )
        return self._gm.success_response(result)


# A read like the cross: open to Viewers.
@workspace_read_only
class TopicCrossCellView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicCrossCellRequestSerializer,
        responses={200: TopicCrossCellResponseSerializer, **RESPONSES},
    )
    def post(self, request):
        """One pair of topics from two lenses: how many units are in both,
        how they ended, and up to 3 example conversations."""
        data = request.validated_data
        project, config, refused = _live_project(self._gm, request, data)
        if refused is not None:
            return refused
        row = Topic.objects.filter(project=project, id=data["row_topic_id"]).first()
        col = Topic.objects.filter(project=project, id=data["col_topic_id"]).first()
        if row is None or col is None:
            return self._gm.not_found("Topic not found")
        row, col = store.resolve_topic(row), store.resolve_topic(col)
        if row.lens == col.lens:
            return self._gm.bad_request(SAME_LENS_MESSAGE)
        unit = _unit_of(config)
        window = (data["start"], data["end"])
        unit_ids, refused = _narrowed(
            self._gm,
            request,
            project,
            unit,
            list(data.get("filters") or []),
            window,
        )
        if refused is not None:
            return refused
        result = cross_service.cell(
            project, row, col, window=window, unit_ids=unit_ids, unit=unit
        )
        return self._gm.success_response(result)
