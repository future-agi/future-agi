"""
What a group on the conversation map means.

POST   /tracer/topics/map/explain/

One group, failing part or lasso selection of a lens's map, explained: the
words that set it apart, what stands out in it, typical members and edge
cases, the nearest groups, links to the paired grouping and the actions its
panel offers. Computed from the stored map with no model call, so it spends
no credits; each answer is kept for 10 minutes.

A read that carries its target in a POST body, so Viewers may call it. It
needs the topics entitlement, answers 404 while Topics or the map is off for
the caller's organization (or for a project the caller can't read), 409
while Topics is neither live nor paused for credits for the project, and 429
past 120 fresh look-ups an hour per organization.
"""

import hashlib
import json
from functools import wraps

import structlog
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import TopicConfig
from tracer.serializers.topics_map_explain import (
    TopicMapExplainRequestSerializer,
    TopicMapExplainResponseSerializer,
)
from tracer.services.topics import map_explain
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    lens_ids,
    rate_limited,
    request_organization,
    scoped_project,
    topics_off,
    within_hourly_bound,
)

logger = structlog.get_logger(__name__)

BOUND_KIND = "explain_map"
BOUND_PER_HOUR = 120
CACHE_SECONDS = 600
CACHE_BUCKET_SECONDS = 600
CACHE_PREFIX = "topics-map-explain"
MAP_ONLY_LENS = "did"
UNKNOWN_LENS = "Unknown grouping."
TOO_MANY = "Too many group look-ups this hour. Try again later."
TARGET_GONE = "This group is no longer on the map."
NOT_READY = "The map isn't ready yet."
UNAVAILABLE = "This group couldn't be explained right now."


def _map_on(organization, user) -> bool:
    """Whether the map is on for the organization (map-1's gate); off when
    the gate is not installed."""
    try:
        from tracer.services.topics.map_gate import map_enabled
    except ImportError:
        return False
    return bool(map_enabled(organization, user))


def _map_gated(handler):
    """Answers 404 while the map is off, before the body is read."""

    @wraps(handler)
    def gated(self, request, *args, **kwargs):
        if not _map_on(request_organization(request), getattr(request, "user", None)):
            return GeneralMethods(request).not_found("Not found")
        return handler(self, request, *args, **kwargs)

    return gated


def cache_key(
    project_id,
    lens: str,
    layout_version: str,
    window: str,
    target: dict,
    now=None,
    *,
    edits: str = "",
) -> str:
    """One entry per project, grouping, layout, window, target and state of
    the grouping's edits (``edits``), renewed every 10 minutes."""
    now = now or timezone.now()
    bucket = int(now.timestamp() // CACHE_BUCKET_SECONDS)
    digest = hashlib.sha1(
        json.dumps(target, sort_keys=True, default=str).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()
    return f"{CACHE_PREFIX}:{project_id}:{lens}:{layout_version or ''}:{window}:{bucket}:{edits}:{digest}"


# A read: it describes what the map already holds and writes nothing, so it
# is open to Viewers.
@workspace_read_only
class TopicMapExplainView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @_map_gated
    @validated_request(
        request_serializer=TopicMapExplainRequestSerializer,
        responses={
            200: TopicMapExplainResponseSerializer,
            409: ApiErrorResponseSerializer,
            429: ApiErrorResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """What one group, failing part or selection on the map means."""
        data = request.validated_data
        organization = request_organization(request)
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused

        lens = data.get("lens") or "want"
        if lens not in lens_ids(config) and lens != MAP_ONLY_LENS:
            return self._gm.bad_request(UNKNOWN_LENS)

        target = dict(data["target"])
        if "unit_ids" in target:
            target["unit_ids"] = [str(unit_id) for unit_id in target["unit_ids"]]
        window = data.get("window") or "this"
        from tracer.services.topics import map_read

        key = cache_key(
            project.id,
            lens,
            data.get("layout_version") or "",
            window,
            target,
            edits=map_read._edits(project, lens),
        )
        cached = cache.get(key)
        if cached is not None:
            return self._gm.success_response(cached)

        if not within_hourly_bound(BOUND_KIND, organization.id, BOUND_PER_HOUR):
            return rate_limited(self._gm, TOO_MANY)

        try:
            result = map_explain.explain(project, lens, target, window=window)
        except map_explain.TargetGone:
            return self._gm.custom_error_response(
                status.HTTP_404_NOT_FOUND, TARGET_GONE, code="map_target_gone"
            )
        except map_explain.MapUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT, NOT_READY, code="map_not_ready"
            )
        except Exception:  # noqa: BLE001 - any failure is a 503 the panel can retry
            logger.exception("topics_map_explain_failed", project_id=str(project.id))
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                UNAVAILABLE,
                code="map_explain_unavailable",
            )

        cache.set(key, result, timeout=CACHE_SECONDS)
        return self._gm.success_response(result)


__all__ = ["TopicMapExplainView"]
