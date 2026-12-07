"""
Why did this change? Read-only APIs that explain a change in a project's metric.

GET    /tracer/why/events/                      prompt and model changes per lane

Every view needs the Insights entitlement (InsightsLicenseRequired) and reads
only projects in the caller's organization and workspace.
"""

from datetime import UTC, datetime, timedelta

from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.why import events
from tracer.services.why.lanes import LANES, STATES
from tracer.utils.workspace_scope import project_queryset_for_request
from tracer.views._license import InsightsLicenseRequired

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    402: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}
MAX_EVENTS_WINDOW = timedelta(days=31)
# Reads start a week before the window and end on the hour after it, so a
# window must stay far from the first and last dates Python can hold.
EARLIEST_START = datetime(2000, 1, 1, tzinfo=UTC)
LATEST_END_AHEAD = timedelta(days=1)


def _project(request, project_id):
    return project_queryset_for_request(request).filter(id=project_id).first()


def _read(gm, read):
    """A bounded ClickHouse read that ran out of budget answers 503."""
    try:
        return gm.success_response(read())
    except Exception as exc:
        if not is_clickhouse_api_read_unavailable_error(exc):
            raise
        return gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "The changes in this window cannot be read right now.",
            code="read_budget_exceeded",
        )


def _check_window(data, longest):
    if data["end"] <= data["start"]:
        raise serializers.ValidationError({"end": "Must be after start."})
    if data["end"] - data["start"] > longest:
        raise serializers.ValidationError({"start": "The window is too long."})
    if data["start"] < EARLIEST_START:
        raise serializers.ValidationError({"start": "Must be in 2000 or later."})
    if data["end"] > datetime.now(UTC) + LATEST_END_AHEAD:
        raise serializers.ValidationError({"end": "Must be at most a day ahead."})
    return data


class WhyEventsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    kinds = serializers.CharField(required=False, allow_blank=True, max_length=200)

    def validate_kinds(self, value):
        kinds = {kind.strip() for kind in value.split(",") if kind.strip()}
        if kinds - set(LANES):
            raise serializers.ValidationError("Unknown kind.")
        return kinds

    def validate(self, data):
        return _check_window(data, MAX_EVENTS_WINDOW)


class WhySourceSerializer(serializers.Serializer):
    source = serializers.ChoiceField(choices=LANES)  # type: ignore[assignment]  # the API field is named source, as Field's own
    state = serializers.ChoiceField(choices=STATES)
    origin = serializers.CharField(allow_blank=True)


class WhyRampPointSerializer(serializers.Serializer):
    t = serializers.DateTimeField()
    share = serializers.FloatField()


class WhyEventSerializer(serializers.Serializer):
    id = serializers.CharField()
    kind = serializers.ChoiceField(choices=LANES)
    at = serializers.DateTimeField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    ramp = WhyRampPointSerializer(many=True, allow_null=True)
    origin = serializers.CharField()
    ref = serializers.CharField(allow_blank=True)
    diff = serializers.JSONField(allow_null=True)


class WhyEventsResultSerializer(serializers.Serializer):
    sources = WhySourceSerializer(many=True)
    events = WhyEventSerializer(many=True)


class WhyEventsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyEventsResultSerializer()


class WhyEventsView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=WhyEventsQuerySerializer,
        responses={200: WhyEventsResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """Prompt and model changes in a window, and which lanes were checked."""
        data = request.validated_query_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        return _read(
            self._gm,
            lambda: events.collect(
                project, data["start"], data["end"], data.get("kinds")
            ),
        )
