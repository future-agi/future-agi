"""
What Simulate found when it tried each topic's fix.

GET /tracer/topics/simulations/?project_id=…[&lens=want]
    → {"lens", "results": [{"topic_id", "with_fix", "was", "cases", "tried",
       "held", "through", "finished_at", "fix_run_id", "environment_id"}]}

For each topic of the lens whose failing units went to Simulate and whose
Run Epoch found a winning change, the newest such run: its target cases'
pass rate with the change and before it (services/topics/simulations.py).
The Topics cards say a topic's own ("88% with fix · was 61%") and offer its
fix plan; one on another topic's units, which hold some of its own, names
that topic (``through``) and is told on the topic's page alone.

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
from tracer.models.topics import TopicConfig
from tracer.serializers.topics_simulations import (
    TopicSimulationsQuerySerializer,
    TopicSimulationsResponseSerializer,
)
from tracer.services.topics.gate import topics_gated
from tracer.services.topics.simulations import simulation_results
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off


# A read: it writes nothing and spends nothing, so it is open to Viewers.
@workspace_read_only
class TopicSimulationsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicSimulationsQuerySerializer,
        responses={
            200: TopicSimulationsResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """Each topic's newest Simulate run with a winning change: its cases'
        pass rate with the fix and before it."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        lens = data["lens"]
        return self._gm.success_response(
            {"lens": lens, "results": simulation_results(project, lens)}
        )


__all__ = ["TopicSimulationsView"]
