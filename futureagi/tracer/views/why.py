"""
Why did this change? Read-only APIs that explain a change in a project's metric.

GET    /tracer/why/events/                      prompt and model changes per lane
POST   /tracer/why/series/                      a metric as hourly or daily points
POST   /tracer/why/change-points/               when a series changed, and its band
POST   /tracer/why/compare/                     a metric with and without a change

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
from tracer.services.clickhouse.v2.query_builders import why_compare
from tracer.services.clickhouse.v2.query_builders.why_series import (
    BUCKETS,
    SYSTEM_METRICS,
)
from tracer.services.why import change_points, compare, events, series
from tracer.services.why.lanes import LANES, STATES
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
MAX_COMPARE_WINDOW = timedelta(days=31)
MAX_POINTS = 2000
MAX_VALUE = 1e12


def _project(request, project_id):
    return project_queryset_for_request(request).filter(id=project_id).first()


def _eval_output(project, config_id):
    """The output type of an eval config of ``project``, None when there is
    no such config."""
    config = (
        CustomEvalConfig.objects.filter(id=config_id, project=project, deleted=False)
        .select_related("eval_template")
        .first()
    )
    if config is None:
        return None
    return normalize_eval_output_type(eval_output_type_for_config(config))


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
        metric = data["metric"]
        if metric["type"] == series.EVAL_METRIC:
            output = _eval_output(project, metric["id"])
            if output is None:
                return self._gm.not_found("Eval not found")
            if output == CHOICES:
                return self._gm.bad_request(
                    "This eval returns choices, so it has no single series."
                )
            metric = {**metric, "output": output}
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


class WhyCandidateSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=why_compare.KINDS)
    # A prompt version id, or a model as the model lane names it
    # ("provider/model").
    value = serializers.CharField(max_length=200)

    def validate(self, data):
        if data["kind"] == why_compare.PROMPT:
            version = serializers.UUIDField().to_internal_value(data["value"])
            data["value"] = str(version)
        return data


class WhyCompareRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    metric = WhyMetricSerializer()
    unit = serializers.ChoiceField(choices=["trace"], default="trace")
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    candidate = WhyCandidateSerializer()
    # Defaults to the day, which is reweighted but not judged, and the other
    # lane.
    balance_on = serializers.ListField(
        child=serializers.ChoiceField(choices=why_compare.DIMENSIONS),
        required=False,
        max_length=len(why_compare.DIMENSIONS),
    )

    def validate(self, data):
        data = _check_window(data, MAX_COMPARE_WINDOW)
        metric = data["metric"]
        if (
            metric["type"] == series.SYSTEM_METRIC
            and metric["id"] not in why_compare.SYSTEM_METRICS
        ):
            raise serializers.ValidationError(
                {"metric": "This metric is not a mean, so it cannot be compared."}
            )
        kind = data["candidate"]["kind"]
        dims = data.get("balance_on")
        dims = compare.default_balance(kind) if dims is None else dims
        if kind in dims:
            raise serializers.ValidationError(
                {"balance_on": "The candidate's own lane cannot be balanced on."}
            )
        data["balance_on"] = list(dict.fromkeys(dims))
        return data


class WhyCompareSideSerializer(serializers.Serializer):
    value = serializers.FloatField(allow_null=True)
    # Traces; ``items`` are the eval rows or spans the value is the mean of.
    n = serializers.IntegerField(min_value=0)
    items = serializers.IntegerField(min_value=0)
    # This side's 95% part of the half-width of the gap that ``p`` tests.
    ci = serializers.FloatField(allow_null=True)


class WhyBalanceDimensionSerializer(serializers.Serializer):
    name = serializers.ChoiceField(choices=why_compare.DIMENSIONS)
    with_dist = serializers.DictField(child=serializers.FloatField())
    without_dist = serializers.DictField(child=serializers.FloatField())
    smd = serializers.FloatField()


class WhyBalanceSerializer(serializers.Serializer):
    dimension = WhyBalanceDimensionSerializer(many=True)
    balanced = serializers.BooleanField(allow_null=True)


class WhyAlsoMovedSerializer(serializers.Serializer):
    metric = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    without = serializers.FloatField(allow_null=True)
    unit = serializers.CharField()

    def get_fields(self):
        fields = super().get_fields()
        # "with" is a Python keyword, so it cannot be declared above.
        fields["with"] = serializers.FloatField(allow_null=True)
        return fields


class WhyCompareResultSerializer(serializers.Serializer):
    without = WhyCompareSideSerializer()
    # The gap inside each day, weighted by the with group's items.
    effect = serializers.FloatField(allow_null=True)
    # Tests reweighted_effect when balance.balanced is False, else effect.
    p = serializers.FloatField(allow_null=True)
    share = serializers.FloatField(allow_null=True)
    balance = WhyBalanceSerializer()
    reweighted_effect = serializers.FloatField(allow_null=True)
    also_moved = WhyAlsoMovedSerializer(many=True)
    days = serializers.IntegerField(min_value=0)
    unit = serializers.CharField()
    # An eval's rows in the window that score a session: they have no trace,
    # so they are in neither group and not in share's whole. 0 for a span
    # metric.
    skipped_session_rows = serializers.IntegerField(min_value=0)

    def get_fields(self):
        fields = super().get_fields()
        # "with" is a Python keyword, so it cannot be declared above.
        fields["with"] = WhyCompareSideSerializer()
        return fields


class WhyCompareResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyCompareResultSerializer()


@workspace_read_only
class WhyCompareView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WhyCompareRequestSerializer,
        responses={200: WhyCompareResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """A metric for traces that ran a prompt version or model against
        traces on the same days that did not."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        metric = data["metric"]
        if metric["type"] == series.EVAL_METRIC:
            output = _eval_output(project, metric["id"])
            if output is None:
                return self._gm.not_found("Eval not found")
            if output == CHOICES:
                return self._gm.bad_request(
                    "This eval returns choices, so it has no single value to compare."
                )
            metric = {**metric, "output": output}
        candidate = data["candidate"]
        if candidate["kind"] == why_compare.PROMPT:
            peers = compare.prompt_peers(project, candidate["value"])
            if peers is None:
                return self._gm.not_found("Prompt version not found")
            candidate = {**candidate, "peers": peers}
        try:
            return _read(
                self._gm,
                lambda: compare.compare(
                    project,
                    metric,
                    data["start"],
                    data["end"],
                    candidate,
                    data["balance_on"],
                ),
            )
        except compare.SessionsOnly:
            return self._gm.bad_request(
                "In this window the eval scored only sessions, which have no "
                "trace to compare by."
            )
