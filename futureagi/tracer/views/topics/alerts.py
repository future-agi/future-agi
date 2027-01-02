"""
Topic alerts: the Alert me drawer on a topic page and the alerts in Topics
settings.

GET    /tracer/topics/alerts/                E39: the project's topic alerts
GET    /tracer/topics/alerts/level/          what a new one would judge now
POST   /tracer/topics/alerts/                E40: add one (or update the one
                                             already watching that condition)
PATCH  /tracer/topics/alerts/<alert_id>/     E41: change one
DELETE /tracer/topics/alerts/<alert_id>/     E42: remove one

Each alert is an Observe alert monitor, so it is listed under Observe ›
Alerts too. Every view needs the topics entitlement, answers 404 while
Topics is off for the caller's organization, reads only projects in the
caller's organization and workspace, and answers 409 until Topics is live
for the project. Writes need write access to the workspace (Viewers get
403). An alert on a hidden or merged topic is off and can't be turned on.
"""

import structlog
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from agentcc.permissions import RefusesSupportWritesMixin
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.monitor import UserAlertMonitor
from tracer.models.topics import Topic, TopicConfig, TopicStatus
from tracer.serializers.monitor import UserAlertMonitorEntitlementResponseSerializer
from tracer.serializers.topics_alerts import (
    TopicAlertCreateRequestSerializer,
    TopicAlertDeletedResponseSerializer,
    TopicAlertLevelQuerySerializer,
    TopicAlertListResponseSerializer,
    TopicAlertNowResponseSerializer,
    TopicAlertResponseSerializer,
    TopicAlertsQuerySerializer,
    TopicAlertUpdateRequestSerializer,
)
from tracer.services.topics import alerts
from tracer.services.topics.gate import topics_gated
from tracer.views._license import TopicsLicenseRequired
from tracer.views.topics._common import (
    ERROR_RESPONSES,
    request_organization,
    scoped_project,
    scoped_projects,
    topics_off,
)

logger = structlog.get_logger(__name__)

TOPIC_UNAVAILABLE = "topic_unavailable"
UNAVAILABLE_MESSAGE = "This topic is hidden or merged."
CLOSED = (TopicStatus.HIDDEN, TopicStatus.MERGED)


def _unavailable(gm):
    return gm.custom_error_response(
        status.HTTP_409_CONFLICT, UNAVAILABLE_MESSAGE, code=TOPIC_UNAVAILABLE
    )


def _topic_of(monitor):
    topic_id = alerts._uuid(monitor.metric) if monitor.metric else None
    if topic_id is None:
        return None
    return Topic.all_objects.filter(id=topic_id, project_id=monitor.project_id).first()


def _closed(topic) -> bool:
    return topic is None or getattr(topic, "deleted", False) or topic.status in CLOSED


class TopicAlertsView(RefusesSupportWritesMixin, TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicAlertsQuerySerializer,
        responses={
            200: TopicAlertListResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """The project's topic alerts, newest first: one topic's with
        `topic_id`, else every one (project-wide ones included)."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        rows = alerts.alert_rows(project, data.get("topic_id"))
        return self._gm.success_response({"alerts": rows})

    @topics_gated
    @validated_request(
        request_serializer=TopicAlertCreateRequestSerializer,
        responses={
            200: TopicAlertResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
            402: UserAlertMonitorEntitlementResponseSerializer,
        },
    )
    def post(self, request):
        """Add an alert on a topic (or on the whole project for a drop,
        growth or new-topic alert). A second one for the same topic,
        grouping, condition and measure updates the first."""
        data = request.validated_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config)
        if refused is not None:
            return refused
        topic = None
        if data.get("topic_id"):
            topic = Topic.objects.filter(project=project, id=data["topic_id"]).first()
            if topic is None or _closed(topic) or topic.lens != data["lens"]:
                return _unavailable(self._gm)
        try:
            monitor = alerts.save_alert(
                project,
                organization=request_organization(request),
                workspace=getattr(project, "workspace", None),
                user=request.user,
                topic=topic,
                lens=data["lens"],
                kind=data["kind"],
                measure=data["measure"],
                threshold=data["threshold"],
                slack_webhook_url=data.get("slack_webhook_url"),
                emails=data.get("emails") or [],
                name=(data.get("name") or "").strip() or None,
            )
        except alerts.NoDestination as exc:
            return self._gm.bad_request(str(exc))
        logger.info(
            "topic_alert_saved",
            project_id=str(project.id),
            monitor_id=str(monitor.id),
            kind=data["kind"],
        )
        return self._gm.success_response(
            {"alert": alerts.alert_row(monitor, topic=topic, topic_known=True)}
        )


class TopicAlertLevelView(TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @topics_gated
    @validated_request(
        query_serializer=TopicAlertLevelQuerySerializer,
        responses={
            200: TopicAlertNowResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def get(self, request):
        """What an alert on the topic would judge if it was saved now: the
        measure as the hourly check reads it, on how many days and how far from
        its line it must be, or that the topic holds too few sessions to judge.
        For a count, and for a rate without a line, also the goal to start one
        from."""
        data = request.validated_query_data
        project = scoped_project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        config = TopicConfig.objects.filter(project=project).first()
        refused = topics_off(self._gm, config, read_only=True)
        if refused is not None:
            return refused
        topic = Topic.objects.filter(project=project, id=data["topic_id"]).first()
        if topic is None:
            return self._gm.not_found("Topic not found")
        now = timezone.now()
        asked = (project, str(topic.id), topic.lens)
        level = alerts.judged_now(
            *asked,
            kind=data["kind"],
            measure=data["measure"],
            threshold=data["threshold"],
            now=now,
        )
        goal: float | None = None
        behind: bool | None = None
        if data["kind"] == "volume_below":
            goal = alerts.count_level_goal(*asked, level, now)
        elif not data["threshold"]:
            goal, behind = alerts.level_goal(*asked, data["measure"], level, now)
        return self._gm.success_response(
            {
                "value": level.value,
                "level": alerts.level_row(level),
                "goal": goal,
                "behind": behind,
            }
        )


class TopicAlertDetailView(RefusesSupportWritesMixin, TopicsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    def _monitor(self, request, alert_id):
        return (
            UserAlertMonitor.no_workspace_objects.filter(
                id=alert_id,
                project__in=scoped_projects(request),
                metric_type__in=alerts.TOPIC_METRIC_TYPES,
            )
            .select_related("project")
            .first()
        )

    @topics_gated
    @validated_request(
        request_serializer=TopicAlertUpdateRequestSerializer,
        responses={
            200: TopicAlertResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def patch(self, request, alert_id):
        """Change an alert's threshold, condition, destinations, or mute it."""
        data = request.validated_data
        monitor = self._monitor(request, alert_id)
        if monitor is None:
            return self._gm.not_found("Alert not found")
        config = TopicConfig.objects.filter(project=monitor.project).first()
        refused = topics_off(self._gm, config)
        if refused is not None:
            return refused
        topic = _topic_of(monitor)
        kind = data.get("kind") or alerts._kind_of(monitor) or "measure_below"
        if kind == "new_topic" and monitor.metric:
            return self._gm.bad_request(
                "A new-topic alert watches a grouping, not a topic."
            )
        if kind in alerts.TOPIC_ONLY_KINDS and not monitor.metric:
            return self._gm.bad_request("This alert watches no topic.")
        threshold = data.get("threshold")
        if threshold is None and "kind" in data:
            threshold = monitor.critical_threshold_value
        if threshold is not None and kind != "new_topic":
            problem = alerts.threshold_problem(kind, threshold)
            if problem:
                return self._gm.bad_request(problem)
        if data.get("is_mute") is False and monitor.metric and _closed(topic):
            return _unavailable(self._gm)
        monitor = alerts.update_alert(monitor, data, topic=topic)
        return self._gm.success_response(
            {"alert": alerts.alert_row(monitor, topic=topic, topic_known=True)}
        )

    @topics_gated
    @validated_request(
        responses={
            200: TopicAlertDeletedResponseSerializer,
            409: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def delete(self, request, alert_id):
        """Remove an alert. It leaves Observe › Alerts too."""
        monitor = self._monitor(request, alert_id)
        if monitor is None:
            return self._gm.not_found("Alert not found")
        config = TopicConfig.objects.filter(project=monitor.project).first()
        refused = topics_off(self._gm, config)
        if refused is not None:
            return refused
        monitor.delete()
        return self._gm.success_response({"deleted": True})
