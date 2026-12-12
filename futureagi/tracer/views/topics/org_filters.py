"""
The filter fields of the All projects page.

GET    /tracer/topics/org-filter-fields/?start=…&end=…

The System fields (Model, Status, Prompt version …) that at least two of
the caller's Observe projects send in the window, with their values merged
across those projects, so one Filter panel narrows every project the same
way. The past week by default; a longer range reads its last 30 days.

The view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only Observe projects in the caller's
organization and workspace (at most 100). It writes nothing and spends
nothing, so Viewers may read it. A read that runs out of time answers 503.
"""

import hashlib
import json

from django.core.cache import cache
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.serializers.topics_org_filters import (
    TopicsOrgFilterFieldsQuerySerializer,
    TopicsOrgFilterFieldsResponseSerializer,
)
from tracer.services.topics import scope
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.feed._permissions import get_accessible_project_ids
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    request_organization,
    scoped_projects,
)

MAX_ORG_PROJECTS = 100
CACHE_SECONDS = 600
UNAVAILABLE = "Filter fields could not load. Try again."
UNAVAILABLE_CODE = "org_filter_fields_unavailable"


def _cache_key(organization, project_ids: list[str], start, end) -> str:
    # Hour precision: a page's requests within the hour share one read.
    raw = json.dumps(
        [
            str(getattr(organization, "id", "") or ""),
            sorted(project_ids),
            start.isoformat()[:13],
            end.isoformat()[:13],
        ]
    )
    return "topics:org-filter-fields:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()


class TopicsOrgFilterFieldsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicsOrgFilterFieldsQuerySerializer,
        responses={
            200: TopicsOrgFilterFieldsResponseSerializer,
            503: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """The System fields the caller's Observe projects share in the
        window, each with its values across those projects."""
        data = request.validated_query_data
        start, end = data["start"], data["end"]
        accessible = set(get_accessible_project_ids(request))
        project_ids = [
            str(project_id)
            for project_id in scoped_projects(request)
            .filter(trace_type="observe", id__in=accessible)
            .order_by("name")
            .values_list("id", flat=True)[:MAX_ORG_PROJECTS]
        ]
        key = _cache_key(request_organization(request), project_ids, start, end)
        hit = cache.get(key)
        if hit is not None:
            return self._gm.success_response({"fields": hit})
        try:
            fields = scope.org_filter_fields(project_ids, (start, end))
        except scope.ScopeUnavailable:
            return self._gm.custom_error_response(
                status.HTTP_503_SERVICE_UNAVAILABLE, UNAVAILABLE, code=UNAVAILABLE_CODE
            )
        cache.set(key, fields, CACHE_SECONDS)
        return self._gm.success_response({"fields": fields})
