"""
A live topic's page.

GET /tracer/topics/<topic_id>/?project_id&start&end&compare&measure&filters
    E10: the topic, its numbers, its trend, its parts and where it is
    concentrated (tracer.services.topics.topic_detail.detail).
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

import importlib

import structlog
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.topics import Topic, TopicConfig
from tracer.serializers.topics_topic import (
    TopicConcentrationQuerySerializer,
    TopicConcentrationResponseSerializer,
    TopicDetailQuerySerializer,
    TopicDetailResponseSerializer,
    TopicUnitsQuerySerializer,
    TopicUnitsResponseSerializer,
)
from tracer.services.topics import topic_detail
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import ERROR_RESPONSES, scoped_project, topics_off

logger = structlog.get_logger(__name__)

UNKNOWN_MEASURE = "Unknown measure."
RESPONSES_409 = {409: ApiErrorResponseSerializer, 503: ApiErrorResponseSerializer}


class _Refused(Exception):
    """A request answered before the topic is read: the response to send."""

    def __init__(self, response):
        super().__init__("refused")
        self.response = response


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
        if topic is None:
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
        """The units the hub filters keep over ``window``, or None when no
        filter narrows (or the filters' reader is not installed)."""
        if not filters:
            return None
        try:
            scope = importlib.import_module("tracer.services.topics.scope")
        except ImportError:
            scope = None
        if scope is None:
            logger.warning("topic_page_scope_missing", project_id=str(project.id))
            return None
        unit = getattr(config, "unit", "") or "sessions"
        bind = getattr(scope, "bound_filters", None)
        unreadable = tuple(
            error for error in (getattr(scope, "ScopeUnavailable", None),) if error
        )
        try:
            bound = bind(request, filters) if bind else filters
            found = scope.matching_unit_ids(str(project.id), unit, bound, window)
        except unreadable as exc:
            respond = getattr(scope, "unavailable_response", None)
            response = (
                respond(self._gm, exc)
                if respond
                else self._gm.custom_error_response(
                    status.HTTP_400_BAD_REQUEST, str(exc), code="filters_unreadable"
                )
            )
            raise _Refused(response) from exc
        return None if found is None else set(found)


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
            unit_ids = self._unit_ids(
                request,
                project,
                config,
                data.get("filters") or [],
                topic_detail.read_window(window, cw),
            )
        except _Refused as refused:
            return refused.response
        return self._gm.success_response(
            topic_detail.detail(
                project,
                topic,
                window=window,
                compare=compare,
                measure_id=measure_id,
                unit_ids=unit_ids,
            )
        )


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
