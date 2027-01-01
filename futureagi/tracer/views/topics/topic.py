"""
A live topic's page.

GET /tracer/topics/<topic_id>/?project_id&start&end&compare&measure&filters&part
    E10: the topic, its numbers, its trend, its parts and where it is
    concentrated (tracer.services.topics.topic_detail.detail). ``part=head``
    reads only the header and the number strip, marked ``partial``, so the
    page shows them while the whole read runs.
GET /tracer/topics/<topic_id>/concentration/?…&property=<json>&kind=measure|incidence
    E10b: one "Which groups" card for an attribute the person picked.
GET /tracer/topics/<topic_id>/units/?project_id&start&end&filters&limit
    E10u: the topic's unit ids, newest first, for Ask and New report.

Each needs the Topics entitlement, answers 404 while Topics is off for the
caller's organization, reads only projects in the caller's organization and
workspace, and answers 409 until Topics is live for the project. Reads, so
Viewers may call them. A topic of another project, or an unknown one, is
404. The hub filters narrow every number through
``scope.matching_unit_ids`` over the window, its compare window and the 14
days the trend draws.
"""

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig, TopicStatus
from tracer.serializers.topics_topic import (
    TopicConcentrationQuerySerializer,
    TopicConcentrationResponseSerializer,
    TopicDetailQuerySerializer,
    TopicDetailResponseSerializer,
    TopicUnitsQuerySerializer,
    TopicUnitsResponseSerializer,
)
from tracer.services.topics import detail_warm, topic_detail
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    TopicFilterError,
    filtered_unit_ids,
    ids_unread,
    read_beside,
    scoped_project,
    topics_off,
)

UNKNOWN_MEASURE = "Unknown measure."
RESPONSES_409 = {409: ApiErrorResponseSerializer, 503: ApiErrorResponseSerializer}


class _Refused(Exception):
    """A request answered before the topic is read: the response to send."""

    def __init__(self, response):
        super().__init__("refused")
        self.response = response


def _removed(topic) -> bool:
    ref = topic.origin_ref if isinstance(topic.origin_ref, dict) else {}
    return topic.status == TopicStatus.HIDDEN and bool(ref.get("removed"))


class _TopicReadView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _topic(self, request, data, topic_id):
        """``(project, config, topic)`` or raises _Refused."""
        project = scoped_project(request, data["project_id"])
        if project is None:
            raise _Refused(self._gm.not_found("Project not found"))
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            raise _Refused(refused)
        topic = Topic.objects.filter(project=project, id=topic_id).first()
        # A removed topic (one a person added, hidden or undone, or a split's
        # part whose split was undone) is gone, not hidden: its page has
        # nothing to show and no "Show it" to offer.
        if topic is None or _removed(topic):
            raise _Refused(self._gm.not_found("Topic not found"))
        # A page whose address names another lens: not found, at once.
        lens = str(data.get("lens") or "").strip()
        if lens and topic.lens != lens:
            raise _Refused(self._gm.not_found("Topic not found"))
        return project, config, topic

    def _measure(self, project, topic, data) -> str:
        measure_id = (
            data.get("measure") or ""
        ).strip() or topic_detail.default_measure(topic.lens)
        if not topic_detail.known_measure(project, topic.lens, measure_id):
            raise _Refused(
                self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST, UNKNOWN_MEASURE, code="unknown_measure"
                )
            )
        return measure_id

    def _unit_ids(self, request, project, config, filters, window):
        unit = getattr(config, "unit", "") or "sessions"
        try:
            found = filtered_unit_ids(request, project, unit, filters, window)
        except TopicFilterError as exc:
            raise _Refused(exc.response(self._gm)) from exc
        # A set as it came (scope.AllUnits stays one).
        if found is None or isinstance(found, set):
            return found
        return set(found)


class TopicDetailView(_TopicReadView):
    @topics_gated
    @validated_request(
        query_serializer=TopicDetailQuerySerializer,
        responses={
            200: TopicDetailResponseSerializer,
            **RESPONSES_409,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, topic_id):
        """The topic page: its row, numbers, trend, parts and groups."""
        data = request.validated_query_data
        try:
            project, config, topic = self._topic(request, data, topic_id)
            measure_id = self._measure(project, topic, data)
            window = (data["start"], data["end"])
            compare = data.get("compare") or "prev7"
            cw = topic_detail.compare_window(project, window, compare)
            part = data.get("part") or topic_detail.PART_ALL
            filters = data.get("filters") or []
            span = topic_detail.read_window(window, cw)

            def page() -> tuple[dict, set[str] | None]:
                kept = self._unit_ids(request, project, config, filters, span)
                return (
                    topic_detail.detail(
                        project,
                        topic,
                        window=window,
                        compare=compare,
                        measure_id=measure_id,
                        unit_ids=kept,
                        part=part,
                    ),
                    kept,
                )

            if part == topic_detail.PART_ALL and ids_unread(
                project, config, filters, span
            ):
                # The page's release marks don't depend on the filters: read
                # beside them, not after them.
                result, unit_ids = read_beside(
                    page,
                    lambda: topic_detail.read_markers_ahead(
                        project, topic, window=window, measure_id=measure_id
                    ),
                )
            else:
                result, unit_ids = page()
        except _Refused as refused:
            return refused.response
        # Read ahead for the next hour by the sweep, so the page is not cold
        # again once the hour turns.
        detail_warm.note_read(
            project,
            topic,
            window=window,
            compare=compare,
            measure_id=measure_id,
            unit_ids=unit_ids,
        )
        return self._gm.success_response(result)


class TopicConcentrationView(_TopicReadView):
    @topics_gated
    @validated_request(
        query_serializer=TopicConcentrationQuerySerializer,
        responses={
            200: TopicConcentrationResponseSerializer,
            **RESPONSES_409,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, topic_id):
        """One "Which groups" card of the topic for a picked attribute."""
        data = request.validated_query_data
        filters = data.get("filters") or []
        try:
            project, config, topic = self._topic(request, data, topic_id)
            measure_id = self._measure(project, topic, data)
            window = (data["start"], data["end"])
            unit_ids = self._unit_ids(request, project, config, filters, window)
        except _Refused as refused:
            return refused.response
        card = topic_detail.concentration_card(
            project,
            topic,
            prop=data["property"],
            kind=data.get("kind") or "measure",
            window=window,
            measure_id=measure_id,
            unit_ids=unit_ids,
            filters=filters,
        )
        return self._gm.success_response({"card": card})


class TopicUnitsView(_TopicReadView):
    @topics_gated
    @validated_request(
        query_serializer=TopicUnitsQuerySerializer,
        responses={
            200: TopicUnitsResponseSerializer,
            **RESPONSES_409,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request, topic_id):
        """The topic's unit ids in the window, newest first, at most
        ``limit``; ``truncated`` says more exist."""
        data = request.validated_query_data
        try:
            project, config, topic = self._topic(request, data, topic_id)
            window = (data["start"], data["end"])
            unit_ids = self._unit_ids(
                request, project, config, data.get("filters") or [], window
            )
        except _Refused as refused:
            return refused.response
        return self._gm.success_response(
            topic_detail.topic_units(
                project,
                topic,
                window=window,
                unit_ids=unit_ids,
                limit=data.get("limit") or topic_detail.UNITS_LIMIT,
            )
        )


__all__ = ["TopicConcentrationView", "TopicDetailView", "TopicUnitsView"]
