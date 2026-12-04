"""
Why did this change? Read-only APIs that explain a change in a project's metric.

GET    /tracer/why/events/                      prompt and model changes per lane
POST   /tracer/why/series/                      a metric as hourly or daily points
POST   /tracer/why/change-points/               when a series changed, and its band
POST   /tracer/why/decompose/                   how much each segment carries

Every view needs the Insights entitlement (InsightsLicenseRequired) and reads
only projects in the caller's organization and workspace.
"""

import math
from datetime import UTC, datetime, timedelta

from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.services.clickhouse.query_builders.eval_metrics import (
    CHOICES,
    normalize_eval_output_type,
)
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders.why_decompose import (
    ATTRIBUTE_PREFIX,
    MAX_VALUE_CHARS,
    SPAN_VALUES,
)
from tracer.services.clickhouse.v2.query_builders.why_series import (
    BUCKETS,
    SYSTEM_METRICS,
)
from tracer.services.why import change_points, decompose, events, series
from tracer.services.why.lanes import LANES, STATES
from tracer.utils.attribute_suggestion_contract import ATTRIBUTE_KEY_MAX_UTF8_BYTES
from tracer.utils.helper import eval_output_type_for_config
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
# Two weeks after a change plus the four weeks its normal band reads.
MAX_SERIES_WINDOW = timedelta(days=42)
MAX_POINTS = 2000
MAX_VALUE = 1e12
# In characters, so it never refuses a key the key check, which counts its
# UTF-8 bytes, would accept.
MAX_SEGMENT_KEY = len(ATTRIBUTE_PREFIX) + ATTRIBUTE_KEY_MAX_UTF8_BYTES
# Span and eval times are never earlier than this.
EARLIEST = datetime(1970, 1, 1, tzinfo=UTC)


def _project(request, project_id):
    return project_queryset_for_request(request).filter(id=project_id).first()


def _with_eval_output(gm, project, metric):
    """``(metric, None)`` with an eval metric's output type added, or
    ``(None, response)``: 404 for an eval config outside the project, 400 for
    a choices eval."""
    if metric["type"] != series.EVAL_METRIC:
        return metric, None
    config = (
        CustomEvalConfig.objects.filter(id=metric["id"], project=project, deleted=False)
        .select_related("eval_template")
        .first()
    )
    if config is None:
        return None, gm.not_found("Eval not found")
    output = normalize_eval_output_type(eval_output_type_for_config(config))
    if output == CHOICES:
        return None, gm.bad_request(
            "This eval returns choices, so it has no single series."
        )
    return {**metric, "output": output}, None


def _read(gm, read):
    """A bounded ClickHouse read that ran out of budget, or a read with no
    cluster to run on, answers 503."""
    try:
        return gm.success_response(read())
    except events.NotConnected:
        return gm.custom_error_response(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "This deployment has no analytics cluster to read from.",
            code="not_connected",
        )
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


class WhyMetricSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=series.METRIC_TYPES)
    # A system metric name, or an eval config id.
    id = serializers.CharField(max_length=64)

    def validate(self, data):
        if data["type"] == series.SYSTEM_METRIC:
            if data["id"] not in SYSTEM_METRICS:
                raise serializers.ValidationError({"id": "Unknown system metric."})
        else:
            data["id"] = str(serializers.UUIDField().to_internal_value(data["id"]))
        return data


class WhySeriesRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    metric = WhyMetricSerializer()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    bucket = serializers.ChoiceField(choices=list(BUCKETS), default="hour")

    def validate(self, data):
        return _check_window(data, MAX_SERIES_WINDOW)


class WhyPointSerializer(serializers.Serializer):
    t = serializers.DateTimeField()
    # Far above any rate, latency, cost or count, and far enough below the
    # float limit that squares and sums in change-point detection stay finite.
    value = serializers.FloatField(min_value=-MAX_VALUE, max_value=MAX_VALUE)
    n = serializers.IntegerField(min_value=0)

    def validate_value(self, value):
        if not math.isfinite(value):
            raise serializers.ValidationError("Must be a finite number.")
        return value


class WhySeriesResultSerializer(serializers.Serializer):
    points = WhyPointSerializer(many=True)
    unit = serializers.CharField()


class WhySeriesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhySeriesResultSerializer()


class WhyChangePointsRequestSerializer(serializers.Serializer):
    points = WhyPointSerializer(many=True, max_length=MAX_POINTS)  # type: ignore[call-arg]  # forwarded to ListSerializer; stubs omit it
    min_effect = serializers.FloatField(min_value=0, default=0)
    max_breaks = serializers.IntegerField(min_value=1, max_value=3, default=3)
    baseline = serializers.ChoiceField(
        choices=["same_weekday_4w"], default="same_weekday_4w"
    )

    def validate_points(self, value):
        return sorted(value, key=lambda point: point["t"])


class WhyOnsetSerializer(serializers.Serializer):
    t = serializers.DateTimeField()
    direction = serializers.ChoiceField(choices=["up", "down"])
    delta = serializers.FloatField()
    p = serializers.FloatField()


class WhySegmentSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    mean = serializers.FloatField()
    ci_lo = serializers.FloatField()
    ci_hi = serializers.FloatField()


class WhyBandSerializer(serializers.Serializer):
    lo = serializers.FloatField(allow_null=True)
    hi = serializers.FloatField(allow_null=True)
    method = serializers.ChoiceField(
        choices=["same_weekday_4w", "before_change", "none"]
    )


class WhyChangePointsResultSerializer(serializers.Serializer):
    onset = WhyOnsetSerializer(allow_null=True)
    segments = WhySegmentSerializer(many=True)
    normal_band = WhyBandSerializer()
    is_noise = serializers.BooleanField()


class WhyChangePointsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyChangePointsResultSerializer()


@workspace_read_only
class WhySeriesView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WhySeriesRequestSerializer,
        responses={200: WhySeriesResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """A project metric as hourly or daily points over a window."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        metric, refused = _with_eval_output(self._gm, project, data["metric"])
        if refused is not None:
            return refused
        return _read(
            self._gm,
            lambda: series.build(
                project, metric, data["start"], data["end"], data["bucket"]
            ),
        )


@workspace_read_only
class WhyChangePointsView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WhyChangePointsRequestSerializer,
        responses={200: WhyChangePointsResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """When a series started to change, by how much, and its normal band."""
        data = request.validated_data
        result = change_points.detect(
            data["points"], data["min_effect"], data["max_breaks"]
        )
        return self._gm.success_response(result)


def _segment_key(value):
    try:
        return decompose.parse_segment_key(value)
    except ValueError as exc:
        raise serializers.ValidationError(str(exc)) from exc


class WhyWindowSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()

    def validate(self, data):
        if data["start"] < EARLIEST:
            raise serializers.ValidationError({"start": "Must be after 1970."})
        if data["end"] <= data["start"]:
            raise serializers.ValidationError({"end": "Must be after start."})
        return data


class WhyDecomposeCandidateSerializer(serializers.Serializer):
    """The change being explained."""

    kind = serializers.ChoiceField(choices=LANES)
    # The segment key the change is a value of, when it is one.
    key = serializers.CharField(
        required=False, trim_whitespace=False, max_length=MAX_SEGMENT_KEY
    )
    value = serializers.CharField(required=False, allow_blank=True, max_length=4096)

    def validate_key(self, value):
        return _segment_key(value)


class WhyDecomposeRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    metric = WhyMetricSerializer()
    before = WhyWindowSerializer()
    after = WhyWindowSerializer()
    # "service_name" or "attr:<key>"; keys are opaque, so never trimmed.
    segment_key = serializers.CharField(
        trim_whitespace=False, max_length=MAX_SEGMENT_KEY
    )
    candidate = WhyDecomposeCandidateSerializer(required=False)
    top = serializers.IntegerField(min_value=1, max_value=10, default=decompose.TOP)

    def validate_metric(self, value):
        if value["type"] == series.SYSTEM_METRIC and value["id"] not in SPAN_VALUES:
            raise serializers.ValidationError(
                "This metric does not split into segments."
            )
        return value

    def validate_segment_key(self, value):
        return _segment_key(value)

    def validate(self, data):
        before, after = data["before"], data["after"]
        if after["start"] < before["end"]:
            raise serializers.ValidationError(
                {"after": "Must start after the before window ends."}
            )
        if after["end"] - before["start"] > MAX_SERIES_WINDOW:
            raise serializers.ValidationError({"before": "The windows are too long."})
        candidate = data.get("candidate")
        if candidate and data["segment_key"] in decompose.own_keys(candidate):
            raise serializers.ValidationError(
                {"segment_key": "The change itself is a value of this split."}
            )
        return data


class WhyDecomposeSegmentSerializer(serializers.Serializer):
    # Null for the not-set and Other rows; a value is cut to its first
    # MAX_VALUE_CHARS characters.
    key = serializers.CharField(
        allow_null=True, allow_blank=True, max_length=MAX_VALUE_CHARS
    )
    kind = serializers.ChoiceField(choices=decompose.KINDS)
    n0 = serializers.IntegerField()
    n1 = serializers.IntegerField()
    w0 = serializers.FloatField()
    w1 = serializers.FloatField()
    r0 = serializers.FloatField(allow_null=True)
    r1 = serializers.FloatField(allow_null=True)
    change = serializers.FloatField(allow_null=True)
    # Null for a row on one side only or with fewer than MIN_SIDE_UNITS units
    # on a side; such a row never makes a split uneven.
    range = serializers.FloatField(allow_null=True)
    mix = serializers.FloatField()
    behaviour = serializers.FloatField()
    contribution = serializers.FloatField()
    contribution_display = serializers.FloatField()
    # When the split is uneven, the one uneven row that moved furthest past
    # the typical change within segments in its direction, or, when every
    # uneven row sits the other side of it, the furthest from it.
    worst = serializers.BooleanField()


class WhyDecomposeResultSerializer(serializers.Serializer):
    unit = serializers.CharField()
    # The split's own totals over the units it reads. The rows add up to these,
    # and they can differ slightly from the series, so show delta_display
    # beside the rows.
    before = serializers.FloatField(allow_null=True)
    after = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)
    delta_display = serializers.FloatField(allow_null=True)
    digits = serializers.IntegerField()
    mix_part = serializers.FloatField(allow_null=True)
    behaviour_part = serializers.FloatField(allow_null=True)
    counterfactual_value = serializers.FloatField(allow_null=True)
    even = serializers.BooleanField(allow_null=True)
    # The worst row's key; also null when that row is the not-set row, so the
    # row's own worst flag is the one to read.
    worst = serializers.CharField(
        allow_null=True, allow_blank=True, max_length=MAX_VALUE_CHARS
    )
    score = serializers.FloatField(allow_null=True)
    # The read merged small segments into the Other row, so the mix and
    # behaviour parts and the counterfactual are approximate.
    folded = serializers.BooleanField()
    segments = WhyDecomposeSegmentSerializer(many=True)


class WhyDecomposeResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyDecomposeResultSerializer()


@workspace_read_only
class WhyDecomposeView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WhyDecomposeRequestSerializer,
        responses={200: WhyDecomposeResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """How much of a metric change each segment carries, and whether the
        change is even across them."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        metric, refused = _with_eval_output(self._gm, project, data["metric"])
        if refused is not None:
            return refused
        before, after = data["before"], data["after"]
        try:
            return _read(
                self._gm,
                lambda: decompose.build(
                    project,
                    metric,
                    (before["start"], before["end"]),
                    (after["start"], after["end"]),
                    data["segment_key"],
                    data["top"],
                ),
            )
        except decompose.TooManySegments as exc:
            return self._gm.bad_request(str(exc))
