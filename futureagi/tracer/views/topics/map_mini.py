"""
The mini-map of a possible new topic.

GET    /tracer/topics/map/mini/?project_id=…&review_id=…

Where the suggestion's units sit on the lens's conversation map and which
topic they sit next to, drawn on its card in Review new topics. Read-only,
with no model call.

It needs the topics entitlement, answers 404 while Topics or the map is off
for the caller's organization, 409 while Topics is not live for the project,
and reads only projects in the caller's organization and workspace.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import TopicConfig, TopicReviewItem
from tracer.serializers.topics_review_extra import (
    TopicMapMiniQuerySerializer,
    TopicMapMiniResponseSerializer,
)
from tracer.services.topics import map_mini
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    request_organization,
    scoped_project,
    topics_off,
)


def _map_on(request) -> bool:
    try:
        from tracer.services.topics.map_gate import map_enabled
    except ImportError:
        return False
    return bool(
        map_enabled(request_organization(request), getattr(request, "user", None))
    )


class TopicMapMiniView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicMapMiniQuerySerializer,
        responses={
            200: TopicMapMiniResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """A possible new topic's place on the conversation map: its units,
        the topic it sits next to and a one-line caption."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        if not _map_on(request):
            return self._gm.not_found("Not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        item = (
            TopicReviewItem.objects.filter(id=data["review_id"], project=project)
            .select_related("merge_suggestion")
            .first()
        )
        if item is None:
            return self._gm.not_found("Review item not found")
        return self._gm.success_response(map_mini.mini(project, item))


__all__ = ["TopicMapMiniView"]
