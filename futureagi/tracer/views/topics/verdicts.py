"""
What people say of a unit's reading: right, or wrong and where it really broke.

GET  /tracer/topics/verdicts/?project_id=…&unit_id=…&lens=…   every person's
                                                              word on it
POST /tracer/topics/verdicts/                                 keep mine, or
                                                              take it back

A verdict belongs to the reading a person had before them: the POST names its
``read_at`` and is refused (409 ``reading_changed``) once the unit was read
again. It says what the word is, never "the other one", so sending it twice
changes nothing. Both answer with every word on the reading, the newest first.

Every view needs the topics entitlement, answers 404 while Topics is off for
the caller's organization, and reads only projects in the caller's
organization and workspace. Saying something needs write access to the
workspace, as moving a session out of a topic does. Nothing is said, or shown,
of a unit that was deleted.
"""

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import TopicConfig
from tracer.serializers.topics_verdicts import (
    TopicVerdictRequestSerializer,
    TopicVerdictsQuerySerializer,
    TopicVerdictsResponseSerializer,
)
from tracer.services.topics import store, transcript, verdicts
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    lens_ids,
    scoped_project,
    topics_off,
)

READING_CHANGED = "reading_changed"
NO_READING = "no_reading"


class _Refused(Exception):
    """A call that can't be answered, with the response that says why."""

    def __init__(self, response):
        super().__init__()
        self.response = response


class TopicVerdictsView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _find(self, request, data, *, read_only: bool):
        """The project, its settings and the unit's id, or _Refused."""
        project = scoped_project(request, data["project_id"])
        if project is None:
            raise _Refused(self._gm.not_found("Project not found"))
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=read_only)
        if config is None or refused is not None:
            raise _Refused(refused)
        unit_id = transcript.canonical_unit_id(config.unit, data["unit_id"])
        # Its reading is on its way out with it, and so is what was said.
        if transcript.marked_deleted(project.id, config.unit, [unit_id]):
            raise _Refused(self._gone())
        return project, config, unit_id

    def _gone(self):
        return self._gm.not_found("This conversation is no longer available")

    def _answer(self, request, project, lens, unit_id, fact):
        return self._gm.success_response(
            {
                "unit_id": unit_id,
                "lens": lens,
                "read_at": fact.read_at.isoformat(),
                "verdicts": verdicts.of_reading(project, lens, fact, request.user),
            }
        )

    @topics_gated
    @validated_request(
        query_serializer=TopicVerdictsQuerySerializer,
        responses={
            200: TopicVerdictsResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """What people say of one unit's reading, the newest word first."""
        data = request.validated_query_data
        try:
            project, config, unit_id = self._find(request, data, read_only=True)
        except _Refused as refused:
            return refused.response
        fact = (
            store.facts(project, unit=config.unit, unit_ids={unit_id})
            .only("pk", "read_at")
            .first()
        )
        if fact is None:
            return self._gone()
        return self._answer(request, project, data["lens"], unit_id, fact)

    @topics_gated
    @validated_request(
        request_serializer=TopicVerdictRequestSerializer,
        responses={
            200: TopicVerdictsResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Say that a unit's reading is right or wrong, and with wrong that
        nothing broke or in which turn it really broke. It takes the place of
        what the same person said before; a null verdict takes that back."""
        data = request.validated_data
        try:
            project, config, unit_id = self._find(request, data, read_only=False)
        except _Refused as refused:
            return refused.response
        if data["lens"] not in lens_ids(config):
            return self._gm.bad_request("Choose one of this project's groupings.")
        try:
            fact = verdicts.say(
                project,
                config.unit,
                unit_id,
                data["lens"],
                request.user,
                read_at=data["read_at"],
                verdict=data["verdict"],
                nothing_broke=data["nothing_broke"],
                turn=data["turn"],
            )
        except verdicts.NoReading:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "There is no AI reading of this conversation to check.",
                code=NO_READING,
            )
        except verdicts.ReadAgain:
            return self._gm.custom_error_response(
                status.HTTP_409_CONFLICT,
                "The AI read this conversation again since you opened it. "
                "Look at the new reading first.",
                code=READING_CHANGED,
            )
        return self._answer(request, project, data["lens"], unit_id, fact)
