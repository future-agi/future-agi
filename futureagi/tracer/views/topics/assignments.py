"""
Each listed unit's topic, for the Topic column of the Sessions and Trace
lists (E36).

POST /tracer/topics/assignments/lookup/
    {"project_id", "unit_ids": [≤500], "lenses": null | ["want"]}
    → {"topics": {"<unit_id>": [{"lens", "topic_id", "name", "status",
       "sorting"}]}}

Unit ids are answered under the id asked for; a session id is matched in
any spelling of the same uuid. A unit Topics has not read gets an empty
list; one in Other (or in a hidden topic) gets an entry named "Other" with
no topic id; a merged topic reads as the topic it went into. Every lens but
the map-only one is answered unless ``lenses`` names them.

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
from tracer.serializers.topics_assignments import (
    TopicAssignmentsLookupRequestSerializer,
    TopicAssignmentsLookupResponseSerializer,
)
from tracer.services.topics import store
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off


def lookup(project, unit_ids, lenses) -> dict:
    """``{"topics": {asked id: entries}}`` for the asked ids."""
    asked: dict[str, str] = {}
    for unit_id in unit_ids:
        asked.setdefault(unit_id, store.canonical_unit_id(unit_id))
    found = store.topics_for_units(
        project, sorted(set(asked.values())), list(lenses) if lenses else None
    )
    return {
        "topics": {
            unit_id: found.get(canonical, []) for unit_id, canonical in asked.items()
        }
    }


# A read: it writes nothing and spends nothing, so it is open to Viewers.
@workspace_read_only
class TopicAssignmentsLookupView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        request_serializer=TopicAssignmentsLookupRequestSerializer,
        responses={
            200: TopicAssignmentsLookupResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """The topic of each listed session or trace in every lens, for the
        Topic column."""
        data = request.validated_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        return self._gm.success_response(
            lookup(project, data["unit_ids"], data.get("lenses"))
        )
