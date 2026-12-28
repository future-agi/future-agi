"""
What Close the loop made for a topic.

GET /tracer/topics/<topic_id>/loop/?project_id=…
    → {"eval": {...} | null, "dataset": {...} | null, "tests": [{...}]}

The topic's live eval, the newest dataset built from it and, for each Simulate
environment its sessions were sent to, how many are drafts and tests there.
Each is found by the topic's id (services/topics/loop.py), so a renamed topic
keeps what was made for it and a topic of the same name never shows it.

It needs the topics entitlement (TopicsLicenseRequired), answers 404 while
Topics is off for the caller's organization, 409 while Topics is not live
for the project, and reads only projects in the caller's organization and
workspace. It writes nothing and calls no model, so Viewers can read it.
"""

from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics_loop import (
    TopicLoopQuerySerializer,
    TopicLoopResponseSerializer,
)
from tracer.services.topics.gate import topics_gated
from tracer.services.topics.loop import loop_of
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off


# A read: it writes nothing and spends nothing, so it is open to Viewers.
@workspace_read_only
class TopicLoopView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicLoopQuerySerializer,
        responses={
            200: TopicLoopResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, topic_id):
        """What Close the loop made for the topic: its live eval, its dataset
        and its tests in Simulate environments."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        if not Topic.objects.filter(project=project, id=topic_id).exists():
            return self._gm.not_found("Topic not found")
        return self._gm.success_response(
            loop_of(project, topic_id, workspace=getattr(request, "workspace", None))
        )


__all__ = ["TopicLoopView"]
