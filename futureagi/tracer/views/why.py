"""
Why did this change? APIs that explain a change in a project's metric.

GET    /tracer/why/events/                      prompt, model and release changes
POST   /tracer/why/series/                      a metric as hourly or daily points
POST   /tracer/why/change-points/               when a series changed, and its band
POST   /tracer/why/compare/                     a metric with and without a change
POST   /tracer/why/decompose/                   how much each segment carries, or
                                                cost's tokens and price factors
POST   /tracer/why/behaviour/                   what runs with a change do differently
POST   /tracer/why/explanations/                start building a saved explanation
GET    /tracer/why/explanations/                a project's saved explanations
GET    /tracer/why/explanations/<id>/           one explanation, its run or snapshot
POST   /tracer/why/explanations/<id>/expected/  mark the change it found as expected
POST   /tracer/why/explanations/<id>/saved/     keep it in the project's changes
DELETE /tracer/why/explanations/<id>/saved/     stop keeping it there
POST   /tracer/why/markers/                     record a release, from CI or the app
GET    /tracer/why/markers/                     a project's newest release markers
DELETE /tracer/why/markers/<id>/                remove a marker

Every view needs the Insights entitlement (InsightsLicenseRequired) and reads
only projects in the caller's organization and workspace. Reading or
explaining an Ask answer's share needs the Instant eval entitlement too:
without it an Ask answer's explanation answers 402 when read or marked, and
its list row keeps its run but none of its words.
Starting an explanation, marking a change as expected, saving one to the
project's changes and recording or removing a marker are the writes, so
Viewers can read explanations but not change anything. Those writes, and the
marker list, answer 404 while the explainer is off for the organization
(``gate``).
"""

import math
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from functools import wraps
from hashlib import sha256
from typing import NamedTuple
from uuid import UUID

import structlog
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Case, TextField, When
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from accounts.authentication import is_browser_session, workspace_read_only
from accounts.models.organization_membership import org_admin_q
from accounts.models.workspace import Workspace
from agentcc.permissions import RefusesSupportWritesMixin
from tfc.constants.levels import Level
from tfc.routers import primary_required
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiErrorObjectSerializer,
    ApiErrorResponseSerializer,
    EmptyRequestSerializer,
)
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.serializer_fields import JsonValueField
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import (
    COMPLETED,
    EXPECTED,
    MARKER_NAME_MAX,
    OPEN,
    RELEASE,
    RESCORE_CONFIG_KEY,
    SENT_KINDS,
    SOURCE_API,
    SOURCE_UI,
    ChangeMarker,
    WhyExplanation,
    validate_marker_at,
    validate_marker_metadata,
    validate_marker_name,
)
from tracer.serializers.filters import SessionFilterListField
from tracer.services.clickhouse.query_builders.eval_metrics import (
    CHOICES,
    normalize_eval_output_type,
)
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders import why_behaviour, why_compare
from tracer.services.clickhouse.v2.query_builders.why_decompose import (
    ATTRIBUTE_PREFIX,
    COST_METRIC,
    MAX_VALUE_CHARS,
    SPAN_VALUES,
)
from tracer.services.clickhouse.v2.query_builders.why_series import (
    BUCKETS,
    MAX_SCOPE_FILTERS,
    SCOPE_OPS,
    SYSTEM_METRICS,
    scope_attribute,
)
from tracer.services.why import (
    behaviour,
    change_journey,
    change_points,
    compare,
    decompose,
    events,
    explanations,
    gate,
    groups,
    pairs,
    prompt_restore,
    series,
    topic_series,
)
from tracer.services.why.collectors.model import SPEECH_PART
from tracer.services.why.explain import MEASUREMENT, NOISE
from tracer.services.why.lanes import LANES, STATES, utc
from tracer.utils.attribute_suggestion_contract import ATTRIBUTE_KEY_MAX_UTF8_BYTES
from tracer.utils.helper import eval_output_type_for_config
from tracer.utils.workspace_scope import (
    get_request_organization,
    project_queryset_for_request,
)
from tracer.views._license import InsightsLicenseRequired

ERROR_RESPONSES = {
    400: ApiErrorResponseSerializer,
    402: ApiErrorResponseSerializer,
    403: ApiErrorResponseSerializer,
    404: ApiErrorResponseSerializer,
    503: ApiErrorResponseSerializer,
}
MAX_EVENTS_WINDOW = timedelta(days=31)
# The longest value a scope filter compares against.
MAX_SCOPE_VALUE = 1000
# Reads start a week before the window and end on the hour after it, so a
# window must stay far from the first and last dates Python can hold.
EARLIEST_START = datetime(2000, 1, 1, tzinfo=UTC)
LATEST_END_AHEAD = timedelta(days=1)
# Two weeks after a change plus the four weeks its normal band reads.
MAX_SERIES_WINDOW = timedelta(days=42)
# A topic's last 30 days against the 30 before them, as its page compares
# them: its sessions are counted in PostgreSQL, a day at a time.
MAX_STRETCHES_WINDOW = timedelta(days=60)
MAX_COMPARE_WINDOW = timedelta(days=31)
MAX_POINTS = 2000
MAX_VALUE = 1e12
# In characters, so it never refuses a key the key check, which counts its
# UTF-8 bytes, would accept.
MAX_SEGMENT_KEY = len(ATTRIBUTE_PREFIX) + ATTRIBUTE_KEY_MAX_UTF8_BYTES
# Span and eval times are never earlier than this.
EARLIEST = datetime(1970, 1, 1, tzinfo=UTC)
MAX_BEHAVIOUR_WINDOW = timedelta(days=31)
# Each explanation makes a few bounded reads: a limit on what one
# organization can start in an hour.
EXPLANATIONS_PER_HOUR = 30
MAX_LISTED = 50
# Saved explanations older than the newest MAX_LISTED are listed after them,
# the most recently saved first, up to this many.
MAX_SAVED_LISTED = 50
# Topic filters a saved explanation's own window and person replace.
TOPIC_WINDOW_COLUMNS = ("created_at", "start_time", "my_annotations")
START_FAILED = "The explanation could not be started. Try again shortly."
# Markers one project can record in an hour: releases and changes marked as
# expected together.
MARKERS_PER_HOUR = 60
MAX_MARKERS_LISTED = 100
# With ``recent``, the list is what the Compare menu offers: the newest
# releases of the last 30 days, none timed later than now.
MAX_RECENT_MARKERS = 10
RECENT_MARKERS_SINCE = timedelta(days=30)
SESSION_ONLY = "Use the app while signed in to do this."
# API key types that may record a release marker.
MARKER_KEY_TYPES = frozenset({"system", "user"})
MARKER_KEY_REFUSED = "Record releases with a system or user API key."

logger = structlog.get_logger(__name__)


def _can_read_workspace(user, project) -> bool:
    """Whether ``user`` may read the project's workspace (else its
    organization's default one); with neither, only a user who reads every
    workspace of the organization may."""
    workspace = project.workspace
    if workspace is None:
        workspace = (
            Workspace.no_workspace_objects.filter(
                organization_id=project.organization_id,
                is_default=True,
                is_active=True,
            )
            .select_related("organization")
            .first()
        )
    if workspace is None:
        allowed: bool = user.has_global_workspace_access(project.organization)
        return allowed
    return (
        workspace.is_active
        and not workspace.deleted
        and workspace.organization_id == project.organization_id
        and user.can_access_workspace(workspace)
    )


def _project(request, project_id):
    """The project when it is in the caller's scope and the caller may read
    its workspace, before anything is read; else None. The organization is
    the one authentication bound to the request, else the user's, as the why
    gate and ``project_queryset_for_request`` read it."""
    organization = get_request_organization(request)
    if organization is None:
        return None
    workspace = getattr(request, "workspace", None)
    if workspace is None:
        if not request.user.has_global_workspace_access(organization):
            return None
        projects = Project.no_workspace_objects.filter(deleted=False)
    else:
        if (
            workspace.deleted
            or not workspace.is_active
            or workspace.organization_id != organization.id
        ):
            return None
        projects = project_queryset_for_request(request)
    project = (
        projects.filter(id=project_id, organization=organization)
        .select_related("organization", "workspace__organization")
        .first()
    )
    if project is None or not _can_read_workspace(request.user, project):
        return None
    return project


def _eval_output(project, config_id):
    """The output type of an eval config of ``project``, None when there is
    no such config. A change explanation's re-score config is never one.
    """
    config = (
        CustomEvalConfig.objects.filter(id=config_id, project=project, deleted=False)
        .exclude(config__has_key=RESCORE_CONFIG_KEY)
        .select_related("eval_template")
        .first()
    )
    if config is None:
        return None
    return normalize_eval_output_type(eval_output_type_for_config(config))


def _with_eval_output(gm, project, metric, *, missing_code="not_found"):
    """``(metric, None)`` with an eval metric's output type added, or
    ``(None, response)``: 404 for an eval config outside the project, 400 for
    a choices eval."""
    if metric["type"] != series.EVAL_METRIC:
        return metric, None
    output = _eval_output(project, metric["id"])
    if output is None:
        return None, gm.custom_error_response(
            status.HTTP_404_NOT_FOUND, "Eval not found", code=missing_code
        )
    if output == CHOICES:
        return None, gm.bad_request(
            "This eval returns choices, so it has no single series."
        )
    return {**metric, "output": output}, None


def _require_instant_eval(project) -> None:
    """An Ask answer's share is Instant eval data, so reading or explaining
    it needs that entitlement as well as Insights. A refusal raises the
    shared 402, as the Instant eval views answer."""
    from tfc.ee_gating import EEFeature, check_ee_feature

    check_ee_feature(EEFeature.INSTANT_EVAL, org_id=str(project.organization_id))


def _instant_eval_allowed(project) -> bool:
    """Whether the project's organization has Instant eval, as
    ``_require_instant_eval`` checks it; a refusal, or a check that could
    not be answered, is no."""
    from tfc.ee_gating import FeatureUnavailable

    try:
        _require_instant_eval(project)
    except FeatureUnavailable:
        return False
    return True


def _explains_ask_answer(explanation: WhyExplanation) -> bool:
    metric = (explanation.request or {}).get("metric") or {}
    return bool(metric.get("type") == series.ASK_ANSWER)


def why_gated(handler):
    """Answers 404 while the explainer is off for the caller's organization.

    Wraps ``validated_request`` from outside, so it runs after authentication
    and the licence check and before the request is validated or a project is
    looked up.
    """

    @wraps(handler)
    def gated(self, request, *args, **kwargs):
        if not gate.why_enabled(request):
            return self._gm.not_found("Not found")
        return handler(self, request, *args, **kwargs)

    return gated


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


def _latest_end() -> datetime:
    """The latest a window the server derives may end: a day after the
    current hour began, so the same question asked again within the hour
    reads the same window."""
    hour = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return hour + LATEST_END_AHEAD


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
    # Parts of a connected lane left unchecked because their read was over
    # budget: "speech", the model lane's speech models.
    unchecked = serializers.ListField(
        child=serializers.ChoiceField(choices=[SPEECH_PART])
    )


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
        # Tool changes are a lane of their own too, read from tool spans.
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


ASK_FIELDS = ("task_id", "config_id", "label")


class WhyMetricSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=series.METRIC_TYPES)
    # A system metric name, or an eval config id. Not sent for an Ask answer.
    id = serializers.CharField(max_length=64, required=False)
    # An Ask answer's share: the run's task, its question's eval config and
    # the answer. Sent only for an Ask answer.
    task_id = serializers.UUIDField(required=False)
    config_id = serializers.UUIDField(required=False)
    label = serializers.CharField(max_length=255, required=False)  # type: ignore[assignment]  # the API field is named label, as Field's own

    def validate(self, data):
        if data["type"] == series.ASK_ANSWER:
            missing = {
                key: "Required for an Ask answer."
                for key in ASK_FIELDS
                if data.get(key) in (None, "")
            }
            if missing:
                raise serializers.ValidationError(missing)
            if "id" in data:
                raise serializers.ValidationError({"id": "Not used for an Ask answer."})
            if data["label"] in series.ASK_NO_ANSWER:
                raise serializers.ValidationError({"label": "Not an answer."})
            return {
                "type": series.ASK_ANSWER,
                "task_id": str(data["task_id"]),
                "config_id": str(data["config_id"]),
                "label": data["label"],
            }
        extra = {
            key: "Only used for an Ask answer." for key in ASK_FIELDS if key in data
        }
        if extra:
            raise serializers.ValidationError(extra)
        if not data.get("id"):
            raise serializers.ValidationError({"id": "This field is required."})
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
        metric = data["metric"]
        # An Ask answer's share is read only while the explainer is on.
        if metric["type"] == series.ASK_ANSWER and not gate.why_enabled(request):
            return self._gm.not_found("Not found")
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        if metric["type"] == series.ASK_ANSWER:
            _require_instant_eval(project)
            if not series.ask_question_readable(project.id, metric):
                return self._gm.not_found("Question not found")
        else:
            metric, refused = _with_eval_output(self._gm, project, metric)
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
        # A series that never reads below zero (a rate, a cost, a latency)
        # has no normal range below zero either. The band is held at zero
        # where it is shown, as explanations show theirs (``explain.bounded``).
        band = result["normal_band"]
        never_negative = all(float(p["value"]) >= 0 for p in data["points"])
        if never_negative and band.get("lo") is not None and band["lo"] < 0:
            result = {**result, "normal_band": {**band, "lo": 0.0}}
        return self._gm.success_response(result)


# The agent lane's name for a release: a candidate of this kind is compared
# as the release its spans name, as explanations compare one.
AGENT_RELEASE = "agent"


class WhyCandidateSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=(*why_compare.KINDS, AGENT_RELEASE))
    # A prompt version id, a model as the model lane names it
    # ("provider/model"), or a release by the name its spans carry
    # ("service.version").
    value = serializers.CharField(max_length=200)

    def validate(self, data):
        if data["kind"] == AGENT_RELEASE:
            data["kind"] = why_compare.RELEASE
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
        # An Ask answer's share is explained through its saved explanation,
        # which never compares it, so it is refused here too.
        if metric["type"] == series.ASK_ANSWER:
            raise serializers.ValidationError(
                {"metric": "An Ask answer cannot be compared."}
            )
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


class WhyGridCellSerializer(serializers.Serializer):
    value = serializers.FloatField()
    # Traces; a cell with fewer than compare.MIN_TRACES is null.
    n = serializers.IntegerField(min_value=0)
    # The eval rows or spans the value is the mean of.
    items = serializers.IntegerField(min_value=0)
    # The cell's own 95% half-width.
    ci = serializers.FloatField()


class WhyGridColumnSerializer(serializers.Serializer):
    level = serializers.CharField()
    without = WhyGridCellSerializer(allow_null=True)

    def get_fields(self):
        fields = super().get_fields()
        # "with" is a Python keyword, so it cannot be declared above.
        fields["with"] = WhyGridCellSerializer(allow_null=True)
        return fields


class WhyInteractionGridSerializer(serializers.Serializer):
    # The other lane, whose largest levels are the columns.
    by = serializers.ChoiceField(choices=why_compare.KINDS)
    columns = WhyGridColumnSerializer(many=True)


class WhySidesSerializer(serializers.Serializer):
    # The candidate's own lane; each group's share of traces per level.
    by = serializers.ChoiceField(choices=why_compare.KINDS)
    with_dist = serializers.DictField(child=serializers.FloatField())
    without_dist = serializers.DictField(child=serializers.FloatField())


class WhyCompareResultSerializer(serializers.Serializer):
    without = WhyCompareSideSerializer()
    # The gap inside each day, weighted by the with group's items.
    effect = serializers.FloatField(allow_null=True)
    # Tests reweighted_effect when balance.balanced is False, else effect.
    p = serializers.FloatField(allow_null=True)
    share = serializers.FloatField(allow_null=True)
    # The same share over the level a number moved to, in an explanation's own
    # comparison; null here, where no move is asked about.
    later_share = serializers.FloatField(allow_null=True)
    balance = WhyBalanceSerializer()
    reweighted_effect = serializers.FloatField(allow_null=True)
    also_moved = WhyAlsoMovedSerializer(many=True)
    # Both groups by the other lane's largest levels; null when that lane is
    # not balanced on or no day had both groups.
    interaction_grid = WhyInteractionGridSerializer(allow_null=True)
    # What each group ran on the candidate's own lane; null when no day had
    # both groups.
    sides = WhySidesSerializer(allow_null=True)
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


TOPIC_SPLIT_ONLY = "Splitting by topic works only for a measure over all topics."
ALL_TOPICS_SPLIT = "A measure over all topics splits only by topic."
ONE_TOPIC_SPLIT = (
    "Splitting by topic works only for a measure over all topics, not one topic."
)


class WhyDecomposeMetricSerializer(WhyMetricSerializer):
    """A span or eval metric, or a topic measure over every topic of a lens
    (All topics: a lens and no topic), which splits by topic."""

    type = serializers.ChoiceField(choices=(*series.METRIC_TYPES, topic_series.TYPE))
    lens = serializers.CharField(max_length=64, required=False)

    def to_internal_value(self, data):
        # One topic's measure has no topics to split by. Its topic is not a
        # field here, so it is looked for before it would be dropped and the
        # measure read as All topics.
        if (
            isinstance(data, dict)
            and data.get("type") == topic_series.TYPE
            and data.get("topic_id")
        ):
            raise serializers.ValidationError(ONE_TOPIC_SPLIT)
        return super().to_internal_value(data)

    def validate(self, data):
        if data["type"] != topic_series.TYPE:
            if "lens" in data:
                raise serializers.ValidationError("Choose a topic measure first.")
            return super().validate(data)
        if not data.get("id") or not data.get("lens"):
            raise serializers.ValidationError("A lens and a measure are required.")
        return {"type": topic_series.TYPE, "id": data["id"], "lens": data["lens"]}


class WhyDecomposeRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    metric = WhyDecomposeMetricSerializer()
    before = WhyWindowSerializer()
    after = WhyWindowSerializer()
    # "service_name", "attr:<key>", or "topic" for a topic measure over every
    # topic; keys are opaque, so never trimmed. Cost splits into factors, not
    # segments, so it needs none.
    segment_key = serializers.CharField(
        required=False, trim_whitespace=False, max_length=MAX_SEGMENT_KEY
    )
    candidate = WhyDecomposeCandidateSerializer(required=False)
    top = serializers.IntegerField(min_value=1, max_value=10, default=decompose.TOP)

    def validate_metric(self, value):
        if value["type"] == topic_series.TYPE:
            return value
        if value["type"] == series.ASK_ANSWER:
            raise serializers.ValidationError(
                "An Ask answer does not split into segments."
            )
        splits = (*SPAN_VALUES, COST_METRIC)
        if value["type"] == series.SYSTEM_METRIC and value["id"] not in splits:
            raise serializers.ValidationError(
                "This metric does not split into segments."
            )
        return value

    def validate_segment_key(self, value):
        # A split by topic is checked against the metric below.
        return value if value == decompose.TOPIC else _segment_key(value)

    def validate(self, data):
        before, after = data["before"], data["after"]
        if after["start"] < before["end"]:
            raise serializers.ValidationError(
                {"after": "Must start after the before window ends."}
            )
        if after["end"] - before["start"] > MAX_SERIES_WINDOW:
            raise serializers.ValidationError({"before": "The windows are too long."})
        metric = data["metric"]
        topic = metric["type"] == topic_series.TYPE
        if topic or data.get("segment_key") == decompose.TOPIC:
            if not topic:
                raise serializers.ValidationError({"segment_key": TOPIC_SPLIT_ONLY})
            if data.get("segment_key") != decompose.TOPIC:
                raise serializers.ValidationError({"segment_key": ALL_TOPICS_SPLIT})
            return data
        if metric["type"] == series.SYSTEM_METRIC and metric["id"] == COST_METRIC:
            # Cost reads no segment, so its key, if sent, is ignored.
            data["segment_key"] = None
            return data
        if "segment_key" not in data:
            raise serializers.ValidationError(
                {"segment_key": "This field is required."}
            )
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


class WhyCostFactorSerializer(serializers.Serializer):
    before = serializers.FloatField()
    after = serializers.FloatField()
    # after / before - 1; one plus each factor's change multiply to the
    # after/before ratio of cost per trace.
    change = serializers.FloatField()


class WhyCostFactorsSerializer(serializers.Serializer):
    tokens_per_trace = WhyCostFactorSerializer()
    # USD per token.
    cost_per_token = WhyCostFactorSerializer()


class WhyDecomposeTracesSerializer(serializers.Serializer):
    before = serializers.IntegerField()
    after = serializers.IntegerField()


class WhyDecomposeResultSerializer(serializers.Serializer):
    unit = serializers.CharField()
    # The split's own totals over the units it reads. The rows add up to these,
    # and they can differ slightly from the series, so show delta_display
    # beside the rows. For cost they are cost per trace, with no rows, not the
    # series' total cost: scale the factors from after / before. A cost side
    # with no traces or with usage of unknown price is null, and so are the
    # change and the factors; a side that cost nothing is zero.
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
    # Cost only: the change in cost per trace as tokens per trace times cost
    # per token. Null for other metrics and when a window has no tokens, no
    # cost or usage of unknown price.
    factors = WhyCostFactorsSerializer(allow_null=True)
    # Cost only: the traces read on each side, so cost per trace times traces
    # gives each side's total cost. Null for other metrics.
    traces = WhyDecomposeTracesSerializer(allow_null=True)
    # A split by topic only: ``{before, after, delta, new_part, same_part,
    # counterfactual, new_topics, shares, steps, rest, rest_display,
    # delta_display}``, what topics new after the change and the topics
    # already asked carry (``topic_mix``). Its rows also carry ``topic_id``
    # and ``new``. Absent for every other split.
    mix = serializers.JSONField(required=False, allow_null=True)


class WhyDecomposeResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyDecomposeResultSerializer()


def _split_projects(request):
    projects = Project.no_workspace_objects
    organization = get_request_organization(request)
    if organization is None:
        return projects.none()
    workspace = getattr(request, "workspace", None)
    if workspace is not None:
        if workspace.organization_id != organization.id:
            return projects.none()
        return project_queryset_for_request(request)
    return projects.filter(
        org_admin_q("organization__user_memberships__"),
        deleted=False,
        organization=organization,
        organization__user_memberships__user=request.user,
        organization__user_memberships__is_active=True,
        organization__user_memberships__deleted=False,
    )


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
        change is even across them; for cost, its split into tokens per trace
        and cost per token."""
        data = request.validated_data
        project = _split_projects(request).filter(id=data["project_id"]).first()
        if project is None:
            return self._gm.custom_error_response(
                status.HTTP_404_NOT_FOUND, "Project not found", code="project_not_found"
            )
        before, after = data["before"], data["after"]
        if data["metric"]["type"] == topic_series.TYPE:
            return self._by_topic(request, project, data["metric"], before, after)
        metric, refused = _with_eval_output(
            self._gm, project, data["metric"], missing_code="eval_not_found"
        )
        if refused is not None:
            return refused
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

    def _by_topic(self, request, project, asked, before, after):
        """A topic measure over every topic of a lens, split by its topics
        (``topic_mix``): the split as every split reads, with ``mix``, what
        new topics and the topics already asked carry. Topics' own Postgres
        rows; no span is read."""
        from tracer.services.topics.gate import topics_enabled
        from tracer.services.why import topic_mix

        if not topics_enabled(request):
            return self._gm.not_found("Topic not found")
        metric = topic_series.resolve(project, asked)
        if metric is None:
            return self._gm.not_found("Topic or measure not found")
        try:
            found = topic_mix.split(
                project,
                metric,
                (before["start"], before["end"]),
                (after["start"], after["end"]),
            )
        except decompose.TooManySegments as exc:
            return self._gm.bad_request(str(exc))
        split = found["split"] or {
            **decompose._empty(),
            "unit": topic_series.unit_of(metric),
        }
        return self._gm.success_response(
            {**split, "factors": None, "traces": None, "mix": found["mix"]}
        )


class WhyBehaviourCandidateSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=why_behaviour.KINDS)
    # A prompt version id, or a model as the model lane names it
    # ("provider/model").
    value = serializers.CharField(max_length=200)

    def validate(self, data):
        if data["kind"] == why_behaviour.PROMPT:
            version = serializers.UUIDField().to_internal_value(data["value"])
            data["value"] = str(version)
        return data


class WhyBehaviourRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    candidate = WhyBehaviourCandidateSerializer()
    # The metric being explained. With a pass/fail eval, a matched pair flips
    # on that eval's pass; otherwise on whether a span errored.
    metric = WhyMetricSerializer(required=False, allow_null=True)

    def validate(self, data):
        return _check_window(data, MAX_BEHAVIOUR_WINDOW)


class WhyBehaviourSideSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own


class WhyBehaviourRowSerializer(serializers.Serializer):
    key = serializers.CharField()
    # A tool row's label is its span name; an empty one is labelled
    # "Unnamed tool".
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    # Side a ran another version or model; side b ran the candidate.
    a = serializers.FloatField(allow_null=True)
    b = serializers.FloatField(allow_null=True)
    unit = serializers.CharField()
    # Side b minus side a over the pooled per-run spread; rows come largest
    # first.
    change = serializers.FloatField(allow_null=True)


class WhyPathStepSerializer(serializers.Serializer):
    # The step's span name; an empty one is shown as "Unnamed step".
    name = serializers.CharField()
    # A step only the other side's path has.
    ghost = serializers.BooleanField()
    # The step's median time in ms over the side's runs on this path; null
    # for a ghost step or when its spans recorded no time.
    ms = serializers.IntegerField(min_value=0, allow_null=True, required=False)


class WhyPathSideSerializer(serializers.Serializer):
    share = serializers.FloatField(min_value=0, max_value=1)
    # The path goes on past its first steps; its share is of the runs that
    # begin with them, and it carries no ghost step.
    truncated = serializers.BooleanField()
    steps = WhyPathStepSerializer(many=True)


class WhyPathSerializer(serializers.Serializer):
    a = WhyPathSideSerializer()
    b = WhyPathSideSerializer()


class WhyBehaviourTracesSerializer(serializers.Serializer):
    a = serializers.IntegerField(min_value=0)
    b = serializers.IntegerField(min_value=0)


class WhyFlipsSerializer(serializers.Serializer):
    # Matched pairs where only the run with the change failed, only the other
    # run failed, or neither or both did.
    worse = serializers.IntegerField(min_value=0)
    better = serializers.IntegerField(min_value=0)
    same = serializers.IntegerField(min_value=0)
    # What the runs of a pair share.
    matched_on = serializers.CharField()


class WhyTurnSerializer(serializers.Serializer):
    role = serializers.ChoiceField(choices=pairs.ROLES)
    text = serializers.CharField()
    # The first turn where the two runs differ.
    differs = serializers.BooleanField()


class WhyExampleSideSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    trace_id = serializers.CharField()
    turns = WhyTurnSerializer(many=True)


class WhyExamplePairSerializer(serializers.Serializer):
    # Before ran without the change and passed; after ran with it and failed.
    before = WhyExampleSideSerializer()
    after = WhyExampleSideSerializer()


class WhyBehaviourResultSerializer(serializers.Serializer):
    a = WhyBehaviourSideSerializer()
    b = WhyBehaviourSideSerializer()
    rows = WhyBehaviourRowSerializer(many=True, allow_null=True)
    path = WhyPathSerializer(allow_null=True)
    traces = WhyBehaviourTracesSerializer()
    # Why rows and path are null.
    reason = serializers.ChoiceField(choices=behaviour.REASONS, allow_null=True)
    flips = WhyFlipsSerializer(allow_null=True)
    example_pair = WhyExamplePairSerializer(allow_null=True)
    # Why flips are null when rows are not.
    pairs_reason = serializers.ChoiceField(choices=pairs.REASONS, allow_null=True)


class WhyBehaviourResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyBehaviourResultSerializer()


@workspace_read_only
class WhyBehaviourView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        request_serializer=WhyBehaviourRequestSerializer,
        responses={200: WhyBehaviourResponseSerializer, **ERROR_RESPONSES},
    )
    def post(self, request):
        """What runs that had a prompt version or model do differently from
        runs on the same days that did not."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        candidate = data["candidate"]
        if candidate["kind"] == why_behaviour.PROMPT:
            resolved = behaviour.prompt_candidate(project, candidate["value"])
            if resolved is None:
                return self._gm.not_found("Prompt version not found")
        else:
            resolved = behaviour.model_candidate(candidate["value"])
        outcome = None
        metric = data.get("metric")
        if metric is not None and metric["type"] == series.EVAL_METRIC:
            config = (
                CustomEvalConfig.objects.filter(
                    id=metric["id"], project=project, deleted=False
                )
                .select_related("eval_template")
                .first()
            )
            if config is None:
                return self._gm.not_found("Eval not found")
            output = normalize_eval_output_type(eval_output_type_for_config(config))
            outcome = pairs.outcome_for_metric(
                {"id": config.id, "output": output, "reverse_output": _reverses(config)}
            )
        return _read(
            self._gm,
            lambda: pairs.shown(
                behaviour.summarise(
                    project, data["start"], data["end"], resolved, outcome=outcome
                )
            ),
        )


STATUSES = [choice for choice, _ in WhyExplanation.STATUS_CHOICES]
TRUTH_STATUSES = [choice for choice, _ in WhyExplanation.TRUTH_CHOICES]


def _take(key: str, per_hour: int) -> bool:
    """Takes one of the hour's uses of ``key``; False once they are spent."""
    cache.add(key, 0, timeout=3600)
    try:
        return bool(cache.incr(key) <= per_hour)
    except ValueError:
        cache.set(key, 1, timeout=3600)
        return True


def _spend(org_id) -> bool:
    return _take(f"why-explanation:{org_id}", EXPLANATIONS_PER_HOUR)


def _start(explanation: WhyExplanation) -> None:
    """Start the run; a run Temporal never took ends failed, not pending."""
    try:
        from tfc.temporal.why.client import start_why_explanation

        explanation.workflow_id = start_why_explanation(str(explanation.id))
        explanation.save(update_fields=["workflow_id", "updated_at"])
    except Exception:
        logger.exception(
            "why_explanation_start_failed", explanation_id=str(explanation.id)
        )
        explanations.fail(str(explanation.id), START_FAILED)
        explanation.refresh_from_db(fields=["status", "stage", "error"])


def _read_result(explanation: WhyExplanation) -> dict:
    """A completed snapshot as it reads now. A run saved before a window with
    nothing measured was told apart from a steady number said the number
    stayed within its normal ups and downs; it reads as a run answers it now,
    "No data in this window" (``explanations._no_data``), on the page and in
    the list alike. Only the whole project's number with no point saved at
    all, and not one counted as zero when nothing arrives (cost, span
    count), reads so, as the run decides it. Nothing is written back."""
    result: dict = explanation.result or {}
    asked: dict = explanation.request or {}
    metric = asked.get("metric") or {}
    kept = result.get("series")
    if (
        result.get("family") != NOISE
        or not isinstance(kept, dict)
        or kept.get("points") != []
        or metric.get("type") == topic_series.TYPE
        or metric.get("id") in series.ZERO_WHEN_EMPTY
        or explanations.scope_filters(asked)
    ):
        return result
    return {**result, **explanations._no_data(result)}


def _topic_id(value) -> str:
    """A topic's id as it is saved, or "" for a value that is none."""
    try:
        return str(UUID(str(value)))
    except ValueError:
        return ""


def _topic_of(explanation: WhyExplanation) -> str:
    """The id of the topic the number is of, or "": any other number, and a
    report sample's topic, which lives in its run."""
    metric = (explanation.request or {}).get("metric") or {}
    if metric.get("type") != topic_series.TYPE or metric.get("run_id"):
        return ""
    return _topic_id(metric.get("topic_id"))


def _topics_gone(project_id, topic_ids) -> set[str]:
    """Those of ``topic_ids`` that are no longer in the project: erased, or
    removed. Their page answers "Topic not found", so nothing links to it."""
    asked = {topic_id for topic_id in topic_ids if topic_id}
    if not asked:
        return set()
    from tracer.models.topics import Topic
    from tracer.views.topics.topic import _removed

    found = Topic.no_workspace_objects.filter(project_id=project_id, id__in=asked)
    kept = found.only("id", "status", "origin_ref")
    return asked - {str(topic.pk) for topic in kept if not _removed(topic)}


def _summary(explanation: WhyExplanation, gone: Collection[str] = ()) -> dict:
    """What a list row shows; the snapshot's numbers only once completed.
    ``gone`` is ``_topics_gone``."""
    asked = explanation.request or {}
    result = _read_result(explanation) if explanation.status == COMPLETED else {}
    verdict = result.get("verdict") or {}
    return {
        "id": explanation.id,
        "project_id": explanation.project_id,
        "status": explanation.status,
        "stage": explanation.stage,
        "metric": asked.get("metric") or {},
        "label": asked.get("label") or "",
        "window": asked.get("window") or {},
        "headline": verdict.get("headline"),
        "family": result.get("family"),
        "confidence": result.get("confidence"),
        "truth_status": explanation.truth_status,
        "truth_checked_at": explanation.truth_checked_at,
        "recovered_at": explanation.recovered_at,
        "snapshot_at": explanation.snapshot_at,
        "saved_at": explanation.saved_at,
        "created_at": explanation.created_at,
        "topic_gone": _topic_of(explanation) in gone,
    }


def _without_answer(summary: dict) -> dict:
    """An Ask answer's list row without its words: the answer its metric
    names, its label and its headline all quote the answer. Its id, run,
    window and times stay, and so does the kind of change it found, so the
    row is still listed where it was."""
    metric = {key: value for key, value in summary["metric"].items() if key != "label"}
    return {**summary, "metric": metric, "label": "", "headline": None}


def _event_topics(result: dict) -> list[str]:
    """The topics the snapshot's changes name (a new kind of request)."""
    found = [event for event in result.get("events") or [] if _is_dict(event)]
    diffs = [event.get("diff") for event in found]
    return [_topic_id(diff.get("topic_id")) for diff in diffs if _is_dict(diff)]


def _served(result: dict, gone: Collection[str] = ()) -> dict:
    """A saved snapshot as the API serves it: its example pair without when
    the pair's runs arrived, which only source retention reads, a change
    that names a topic in ``gone`` without its id, which only opens its
    page, and each change marked with whether the run can split traces by it
    (``explanations._comparable``), so the page checks only those."""
    if gone and result.get("events"):
        events_shown = []
        for event in result["events"]:
            diff = event.get("diff") if isinstance(event, dict) else None
            if isinstance(diff, dict) and _topic_id(diff.get("topic_id")) in gone:
                event = {**event, "diff": {**diff, "topic_id": None}}
            events_shown.append(event)
        result = {**result, "events": events_shown}
    found = result.get("events")
    if isinstance(found, list):
        result = {
            **result,
            "events": [
                (
                    {**event, "splits_traces": explanations._comparable(event)}
                    if _is_dict(event) and event.get("kind")
                    else event
                )
                for event in found
            ],
        }
    behaviour = result.get("behaviour")
    summary = behaviour.get("summary") if isinstance(behaviour, dict) else None
    if not isinstance(behaviour, dict) or not isinstance(summary, dict):
        return result
    return {**result, "behaviour": {**behaviour, "summary": pairs.shown(summary)}}


def _detail(explanation: WhyExplanation) -> dict:
    progress = dict(explanation.progress or {})
    code = progress.pop("error_code", "")
    done = explanation.status == COMPLETED
    asked = explanation.request or {}
    scope = dict(asked.get("scope") or {})
    filters = scope.pop("topic_filters", None)
    if filters:
        # The worker needs the exact selection for later checks. Project
        # viewers only receive its size, never user-entered filter values.
        asked = {**asked, "scope": {**scope, "filter_count": len(filters)}}
    result = _read_result(explanation) if done else {}
    gone = _topics_gone(
        explanation.project_id, [_topic_of(explanation), *_event_topics(result)]
    )
    return {
        **_summary(explanation, gone),
        "progress": progress,
        "request": asked,
        "result": _served(result, gone) if done else {},
        "error": explanation.error,
        "error_code": code,
    }


def _unknown_fields(serializer, data) -> dict:
    """An error for each member of ``data`` the serializer does not name, so
    a misspelt or unsupported member is refused rather than dropped."""
    if not isinstance(data, dict):
        return {}
    known = serializer.fields
    return {name: ["Not a known field."] for name in data if name not in known}


class WhyScopeFilterSerializer(serializers.Serializer):
    # "service_name", or a span attribute as "attr:<key>"; the key is kept
    # exactly as sent.
    key = serializers.CharField(trim_whitespace=False)
    op = serializers.ChoiceField(choices=list(SCOPE_OPS))
    value = serializers.CharField(max_length=MAX_SCOPE_VALUE, trim_whitespace=False)

    def to_internal_value(self, data):
        # The value is compared as text, so it must arrive as text: a number
        # is refused rather than turned into its digits.
        errors = _unknown_fields(self, data)
        if isinstance(data, dict) and not isinstance(data.get("value", ""), str):
            errors["value"] = ["Use text."]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)

    def validate_key(self, value):
        try:
            scope_attribute(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value


class WhyScopeSerializer(serializers.Serializer):
    # Spans that match every filter; none is the whole project.
    filters = WhyScopeFilterSerializer(  # type: ignore[call-arg]  # forwarded to ListSerializer; stubs omit it
        many=True, required=False, max_length=MAX_SCOPE_FILTERS
    )

    def to_internal_value(self, data):
        # Only the members named here are accepted.
        errors = _unknown_fields(self, data)
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)

    def validate_filters(self, value):
        keys = [item["key"] for item in value]
        if len(set(keys)) != len(keys):
            raise serializers.ValidationError("Use each key once.")
        return value


class WhyGroupSplitSerializer(serializers.Serializer):
    # The attribute the two groups differ by: "attr:<key>", or for a system
    # metric "service_name"; the key is kept exactly as sent.
    key = serializers.CharField(trim_whitespace=False)
    # The group asked about ("Spanish"), and the group it is held against
    # ("English"), compared as text.
    a = serializers.CharField(max_length=MAX_SCOPE_VALUE, trim_whitespace=False)
    b = serializers.CharField(max_length=MAX_SCOPE_VALUE, trim_whitespace=False)

    def to_internal_value(self, data):
        # The values are compared as text, so they must arrive as text.
        errors = _unknown_fields(self, data)
        if isinstance(data, dict):
            for name in ("a", "b"):
                if not isinstance(data.get(name, ""), str):
                    errors[name] = ["Use text."]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)

    def validate_key(self, value):
        try:
            scope_attribute(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value

    def validate(self, data):
        if data["a"].lower() == data["b"].lower():
            raise serializers.ValidationError("Choose two different groups.")
        return data


class WhyExplanationMetricSerializer(WhyMetricSerializer):
    """Topic measures belong only to saved explanations. Other metric
    endpoints cannot accidentally interpret them as whole-project reads."""

    type = serializers.ChoiceField(choices=(*series.METRIC_TYPES, topic_series.TYPE))
    topic_id = serializers.CharField(max_length=64, required=False)
    run_id = serializers.UUIDField(required=False)
    lens = serializers.CharField(max_length=64, required=False)

    def validate(self, data):
        if data["type"] != topic_series.TYPE:
            if any(key in data for key in ("topic_id", "run_id", "lens")):
                raise serializers.ValidationError("Choose a topic measure first.")
            return super().validate(data)
        # A lens with no topic asks about every topic of it (All topics).
        every = not data.get("topic_id") and not data.get("run_id")
        if every and data.get("lens") and data.get("id"):
            if any(key in data for key in ASK_FIELDS):
                raise serializers.ValidationError(
                    "A topic cannot use Ask answer fields."
                )
            data.pop("topic_id", None)
            return data
        if not data.get("topic_id") or not data.get("id"):
            raise serializers.ValidationError("A topic and measure are required.")
        if any(key in data for key in ASK_FIELDS):
            raise serializers.ValidationError("A topic cannot use Ask answer fields.")
        if data.get("run_id"):
            data["run_id"] = str(data["run_id"])
        else:
            data["topic_id"] = str(
                serializers.UUIDField().to_internal_value(data["topic_id"])
            )
        return data


class WhyExplanationRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    metric = WhyExplanationMetricSerializer()
    # The window the change is looked for in, with the weeks before it that
    # the normal band reads.
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    bucket = serializers.ChoiceField(choices=list(BUCKETS), default="hour")
    # "before_marker" reads the days either side of the release ``marker_id``
    # names instead: each side as long as the window above, at most 21 days.
    # "groups" reads one group of sessions against another over the window,
    # the two groups ``split`` names.
    compare = serializers.ChoiceField(
        choices=list(explanations.COMPARE_MODES), default=explanations.AUTO
    )
    marker_id = serializers.UUIDField(required=False)
    split = WhyGroupSplitSerializer(required=False)
    # Explain the change inside these filters only; system metrics only.
    scope = WhyScopeSerializer(required=False)
    topic_filters = SessionFilterListField(required=False, allow_empty=False)
    # A live topic asked again from one of the project's explanations: the
    # server copies that explanation's topic filters, so their values never
    # reach the page. Not sent together with topic_filters.
    filters_from = serializers.UUIDField(required=False)
    # A time inside the window to read the change across rather than search
    # for one: when an Ask page saw its share step, or the start of the last
    # days compared with the days before them (Compare's "Previous 7 days").
    split_at = serializers.DateTimeField(required=False)
    # Where the days before end, when that is not at split_at: a live topic's
    # day set against the same day last week. The days between are in
    # neither, and are still looked in for what changed.
    before_end = serializers.DateTimeField(required=False)

    def validate(self, data):
        filters = (data.get("scope") or {}).get("filters") or []
        if filters and data["metric"]["type"] != series.SYSTEM_METRIC:
            raise serializers.ValidationError(
                {"scope": "Filters work with system metrics only."}
            )
        if "topic_filters" in data:
            if (
                data["metric"]["type"] != topic_series.TYPE
                or data["metric"].get("run_id")
                or data.get("compare") != explanations.AUTO
            ):
                raise serializers.ValidationError(
                    {"topic_filters": "Choose a live topic first."}
                )
            for item in data["topic_filters"]:
                if item.get("column_id") in TOPIC_WINDOW_COLUMNS:
                    raise serializers.ValidationError(
                        {
                            "topic_filters": "Use the topic window and shared filters only."
                        }
                    )
        if "filters_from" in data and (
            data["metric"]["type"] != topic_series.TYPE
            or data["metric"].get("run_id")
            or data.get("compare") != explanations.AUTO
            or "topic_filters" in data
        ):
            raise serializers.ValidationError(
                {"filters_from": "Choose a live topic first."}
            )
        if "split_at" in data:
            if data["compare"] != explanations.AUTO:
                raise serializers.ValidationError(
                    {"split_at": "Not used to compare before a release."}
                )
            if not data["start"] < data["split_at"] < data["end"]:
                raise serializers.ValidationError(
                    {"split_at": "Must be inside the window."}
                )
        if "before_end" in data:
            live = data["metric"]["type"] == topic_series.TYPE
            if not live or data["metric"].get("run_id") or "split_at" not in data:
                raise serializers.ValidationError(
                    {"before_end": "Only used to compare a live topic's days."}
                )
            if not data["start"] < data["before_end"] <= data["split_at"]:
                raise serializers.ValidationError(
                    {"before_end": "Must be after the start, by split_at."}
                )
        if data["compare"] == explanations.BEFORE_MARKER:
            if data.get("marker_id") is None:
                raise serializers.ValidationError(
                    {"marker_id": "Choose the release to compare before."}
                )
        elif "marker_id" in data:
            raise serializers.ValidationError(
                {"marker_id": "Only used to compare before a release."}
            )
        if data["compare"] == explanations.GROUPS:
            _check_groups(data, filters)
        elif "split" in data:
            raise serializers.ValidationError(
                {"split": "Only used to compare two groups."}
            )
        topic = data["metric"]["type"] == topic_series.TYPE
        stretches = topic and "split_at" in data
        return _check_window(
            data, MAX_STRETCHES_WINDOW if stretches else MAX_SERIES_WINDOW
        )


def _check_groups(data, filters) -> None:
    """A group comparison names its two groups, and compares a system metric
    by a span attribute or a live topic's measure by a session attribute. A
    scope filter cannot also be the split's key, and the split's filter
    counts toward the scope's limit."""
    split = data.get("split")
    if split is None:
        raise serializers.ValidationError(
            {"split": "Choose the two groups to compare."}
        )
    metric = data["metric"]
    topic = metric["type"] == topic_series.TYPE
    if not topic and metric["type"] != series.SYSTEM_METRIC:
        raise serializers.ValidationError(
            {"compare": "Compare groups on a system metric or a topic."}
        )
    if topic and (metric.get("run_id") or scope_attribute(split["key"]) is None):
        raise serializers.ValidationError(
            {"split": "Compare a live topic's groups by a session attribute."}
        )
    if any(item["key"] == split["key"] for item in filters):
        raise serializers.ValidationError(
            {"split": "The scope already holds this key at one value."}
        )
    if len(filters) >= MAX_SCOPE_FILTERS:
        raise serializers.ValidationError(
            {"scope": f"Use at most {MAX_SCOPE_FILTERS - 1} filters with groups."}
        )


class WhyExplanationsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()


class WhyExplanationLicenseResponseSerializer(ApiErrorResponseSerializer):
    error = ApiErrorObjectSerializer()  # type: ignore[assignment]
    upgrade_required = serializers.BooleanField()
    upgrade_cta = JsonValueField(required=False)


class WhyExplanationCreatedSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=STATUSES)


class WhyExplanationCreatedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyExplanationCreatedSerializer()


class WhyExplanationSummarySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project_id = serializers.UUIDField()
    # The run: pending, running, completed or failed.
    status = serializers.ChoiceField(choices=STATUSES)
    stage = serializers.CharField(allow_blank=True)
    metric = serializers.JSONField()
    label = serializers.CharField(allow_blank=True)  # type: ignore[assignment]
    window = serializers.JSONField()
    # Null until the snapshot is saved.
    headline = serializers.CharField(allow_null=True)
    family = serializers.CharField(allow_null=True)
    confidence = serializers.CharField(allow_null=True)
    # Whether the change still holds since the snapshot.
    truth_status = serializers.ChoiceField(choices=TRUTH_STATUSES)
    truth_checked_at = serializers.DateTimeField(allow_null=True)
    recovered_at = serializers.DateTimeField(allow_null=True)
    snapshot_at = serializers.DateTimeField(allow_null=True)
    # When it was saved to the project's changes; null when it is not kept
    # there.
    saved_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField()
    # Whether the topic the number is of is no longer in the project, so it
    # has no page to open. Read live, not part of the snapshot.
    topic_gone = serializers.BooleanField()


class WhyExplanationListResultSerializer(serializers.Serializer):
    explanations = WhyExplanationSummarySerializer(many=True)


class WhyExplanationListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyExplanationListResultSerializer()


class WhyPromptVersionRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    # The version's name in Prompts, e.g. "v2.3".
    version = serializers.CharField()
    is_default = serializers.BooleanField()


class WhyPromptRestoreSerializer(serializers.Serializer):
    template_id = serializers.UUIDField()
    template_name = serializers.CharField(allow_blank=True)
    # The version that caused the change, and the newest non-draft version
    # of its template from before it, which Restore makes the default.
    cause = WhyPromptVersionRefSerializer()
    restore = WhyPromptVersionRefSerializer()


class WhyExplanationDetailSerializer(WhyExplanationSummarySerializer):
    progress = serializers.JSONField()
    request = serializers.JSONField()
    # The snapshot: the verdict, family, confidence, lane states, waterfall,
    # checks, series, change point, events, comparisons, split and
    # behaviour. Empty until the run completes.
    result = serializers.JSONField()
    error = serializers.CharField(allow_blank=True)
    # "license" when only an administrator can fix the failure, else "".
    error_code = serializers.CharField(allow_blank=True)
    # Whether the change the snapshot found is marked as expected. Only sent
    # while the explainer is on, for a completed explanation that names one.
    marked_expected = serializers.BooleanField(required=False)
    # Fresh observations and currently visible release notes are not part of
    # the frozen result. They can change independently of the saved snapshot.
    recovery_evidence = serializers.JSONField(required=False)
    change_context = serializers.ListField(
        child=serializers.JSONField(), required=False
    )
    # Read live, not part of the snapshot: the prompt version Restore would
    # make the default again, for a completed explanation whose cause is a
    # prompt version Prompts knows; null without one. Only sent while the
    # explainer is on.
    prompt_restore = WhyPromptRestoreSerializer(required=False, allow_null=True)
    # Read live, not part of the snapshot: the newest re-score of a change
    # in how the number is measured (rescore_results.read), or null without
    # one. Only sent while the explainer is on.
    rescore = serializers.JSONField(required=False, allow_null=True)
    # Read live: whether a new re-score may start. Only sent with ``rescore``.
    rescore_allowed = serializers.BooleanField(required=False)


class WhyExplanationDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyExplanationDetailSerializer()


def _explained_metric(gm, project, metric):
    """``(metric, label, refusal)``: an eval metric gains its output type,
    whether its verdict is reversed, and its name, and one that is not the
    project's, or returns choices, is refused, as is an Ask answer whose run
    is not the project's. An Ask answer without the Instant eval
    entitlement raises its 402."""
    if metric["type"] == series.ASK_ANSWER:
        _require_instant_eval(project)
        if not series.ask_question_readable(project.id, metric):
            return None, "", gm.not_found("Question not found")
        return metric, explanations.metric_label(metric), None
    if metric["type"] != series.EVAL_METRIC:
        return metric, explanations.metric_label(metric), None
    config = (
        CustomEvalConfig.objects.filter(id=metric["id"], project=project, deleted=False)
        .exclude(config__has_key=RESCORE_CONFIG_KEY)
        .select_related("eval_template")
        .first()
    )
    if config is None:
        return None, "", gm.not_found("Eval not found")
    output = normalize_eval_output_type(eval_output_type_for_config(config))
    if output == CHOICES:
        refusal = gm.bad_request(
            "This eval returns choices, so it has no single value to explain."
        )
        return None, "", refusal
    label = explanations.metric_label(metric, config.name or "")
    saved: dict = {**metric, "output": output}
    # Kept only when set: the page reads no better side into the pass rate
    # of an eval whose verdict is reversed.
    if _reverses(config):
        saved["reverse_output"] = True
    return saved, label, None


def _reverses(config: CustomEvalConfig) -> bool:
    """Whether an eval config's verdict is reversed."""
    template_config = getattr(config.eval_template, "config", None) or {}
    return bool(template_config.get("reverse_output"))


# Not read-only: starting an explanation writes, so Viewers get the
# workspace write check's 403 on POST and can still list.
class WhyExplanationsView(RefusesSupportWritesMixin, InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        query_serializer=WhyExplanationsQuerySerializer,
        responses={200: WhyExplanationListResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """A project's explanations: the newest MAX_LISTED, newest first,
        then the saved ones older than those, the most recently saved first
        and at most MAX_SAVED_LISTED. Without Instant eval an Ask answer's
        explanation is still listed, by its id and run, but without the
        answer, its label or its headline."""
        project = _project(request, request.validated_query_data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        found = WhyExplanation.no_workspace_objects.filter(project=project)
        rows = list(found.order_by("-created_at")[:MAX_LISTED])
        kept = (
            found.filter(saved_at__isnull=False)
            .exclude(id__in=[row.id for row in rows])
            .order_by("-saved_at")[:MAX_SAVED_LISTED]
        )
        rows += list(kept)
        asks = [_explains_ask_answer(row) for row in rows]
        # One entitlement check, and only when an Ask answer is listed.
        hidden = any(asks) and not _instant_eval_allowed(project)
        gone = _topics_gone(project.pk, [_topic_of(row) for row in rows])
        listed = [
            _without_answer(_summary(row, gone))
            if hidden and ask
            else _summary(row, gone)
            for row, ask in zip(rows, asks, strict=True)
        ]
        return self._gm.success_response({"explanations": listed})

    @why_gated
    @validated_request(
        request_serializer=WhyExplanationRequestSerializer,
        responses={
            **ERROR_RESPONSES,
            200: WhyExplanationCreatedResponseSerializer,
            402: WhyExplanationLicenseResponseSerializer,
            429: ApiErrorResponseSerializer,
        },
    )
    def post(self, request):
        """Start building an explanation of a metric's change in a window, or
        in the days either side of a recorded release. The same question
        while one is still running returns that one."""
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        if data["metric"]["type"] == topic_series.TYPE:
            from tracer.services.topics.gate import topics_enabled
            from tracer.services.topics_bridge.gate import topics_explore_enabled

            check_gate = (
                topics_explore_enabled
                if data["metric"].get("run_id")
                else topics_enabled
            )
            if not check_gate(request):
                return self._gm.not_found("Topic not found")
            metric = topic_series.resolve(project, data["metric"])
            if metric is None:
                return self._gm.not_found("Topic or measure not found")
            label = f"{metric['name']} · {metric['measure_label']}"
        else:
            metric, label, refusal = _explained_metric(
                self._gm, project, data["metric"]
            )
            if refusal is not None:
                return refusal
        topic_filters = data.get("topic_filters")
        if data.get("filters_from") is not None:
            # The detail serves only how many filters an explanation had, so
            # asking its topic again copies them here, checked as if sent.
            source = (
                _scoped_explanations(request)
                .filter(id=data["filters_from"], project=project)
                .only("request")
                .first()
            )
            if source is None:
                return self._gm.not_found("Explanation not found")
            carried = ((source.request or {}).get("scope") or {}).get("topic_filters")
            if carried:
                checked = SessionFilterListField(allow_empty=False)
                try:
                    topic_filters = checked.run_validation(carried)
                except serializers.ValidationError:
                    return self._gm.bad_request(
                        "Use shared filters for a saved explanation."
                    )
                if any(
                    item.get("column_id") in TOPIC_WINDOW_COLUMNS
                    for item in topic_filters
                ):
                    return self._gm.bad_request(
                        "Use the topic window and shared filters only."
                    )
        start, end = data["start"], data["end"]
        compare: dict | None = None
        if data["compare"] == explanations.BEFORE_MARKER:
            marker = ChangeMarker.no_workspace_objects.filter(
                id=data["marker_id"], project=project, kind=RELEASE
            ).first()
            if marker is None:
                return self._gm.not_found("Marker not found")
            compare = explanations.before_marker(marker, end - start, _latest_end())
            start, end = compare["before"]["start"], compare["after"]["end"]
            if end - start > MAX_SERIES_WINDOW:
                return self._gm.bad_request("The window is too long.")
        elif data["compare"] == explanations.GROUPS:
            compare = groups.compare_part()
        filters = (data.get("scope") or {}).get("filters")
        asked = explanations.request_for(
            metric,
            label,
            start,
            end,
            data["bucket"],
            compare,
            filters,
            data.get("split_at"),
            data.get("split"),
            data.get("before_end"),
        )
        if topic_filters:
            from tracer.services.topics.scope import bound_filters

            bound = bound_filters(request, topic_filters)
            if not bound or bound != topic_filters:
                return self._gm.bad_request(
                    "Use shared filters for a saved explanation."
                )
            asked["scope"]["topic_filters"] = explanations.plain(bound)
        # A run older than any workflow lives is not joined: the lost-run
        # sweep fails it.
        recent = WhyExplanation.no_workspace_objects.filter(
            project=project,
            status__in=OPEN,
            created_at__gte=datetime.now(UTC) - explanations.ACTIVE_RUN_WINDOW,
        )
        if compare is None or compare.get("mode") != explanations.BEFORE_MARKER:
            running = recent.filter(request=asked).first()
        else:
            # The after side's end moves with the hour, so a run around the
            # same release is matched on everything else. A run around it
            # that finished within the same window is that answer too: a
            # second click on a chart's release label opens it again rather
            # than asking a new one. An open run is joined first.
            key = explanations.question_key(asked)
            same_release = WhyExplanation.no_workspace_objects.filter(
                project=project,
                status__in=[*OPEN, COMPLETED],
                created_at__gte=datetime.now(UTC) - explanations.ACTIVE_RUN_WINDOW,
                request__compare__marker_id=asked["compare"]["marker_id"],
            ).order_by(
                Case(When(status__in=OPEN, then=0), default=1),
                "-created_at",
            )
            running = next(
                (
                    row
                    for row in same_release
                    if explanations.question_key(row.request) == key
                ),
                None,
            )
        if running is not None:
            return self._gm.success_response(
                {"id": running.id, "status": running.status}
            )
        if not _spend(project.organization_id):
            return self._gm.custom_error_response(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Too many explanations this hour. Try again later.",
                code="rate_limited",
            )
        explanation = WhyExplanation.no_workspace_objects.create(
            project=project,
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            created_by=request.user,
            request=asked,
        )
        _start(explanation)
        return self._gm.success_response(
            {"id": explanation.id, "status": explanation.status}
        )


def _scoped_explanations(request):
    rows = WhyExplanation.no_workspace_objects
    organization = get_request_organization(request)
    if organization is None:
        return rows.none()
    if getattr(request, "workspace", None) is None:
        level = request.user.get_membership_level(organization)
        if level not in (Level.ADMIN, Level.OWNER):
            return rows.none()
    return rows.filter(project__in=project_queryset_for_request(request))


class WhyExplanationDetailView(InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @validated_request(
        responses={200: WhyExplanationDetailResponseSerializer, **ERROR_RESPONSES}
    )
    def get(self, request, explanation_id):
        """An explanation's progress while it runs, and its snapshot once
        completed. An Ask answer's explanation needs Instant eval as well, as
        asking it did. While the explainer is on, a completed one also says
        which prompt version Restore would make the default again."""
        explanation = _scoped_explanations(request).filter(id=explanation_id).first()
        if explanation is None:
            return self._gm.not_found("Explanation not found")
        project = _project(request, explanation.project_id)
        if project is None:
            return self._gm.not_found("Explanation not found")
        if _explains_ask_answer(explanation):
            _require_instant_eval(project)
        detail = _detail(explanation)
        if explanation.status == COMPLETED and gate.why_enabled(request):
            detail["prompt_restore"] = prompt_restore.plan(explanation)
            if (explanation.result or {}).get("family") == MEASUREMENT:
                # Loaded here: the re-score reads Instant eval's services.
                from tracer.services.why import rescore_results

                state = rescore_results.latest(explanation)
                detail["rescore"] = state
                detail["rescore_allowed"] = rescore_results.allowed(state)
            recorded = detail["result"].get("change_journey") or {}
            transitions = (recorded.get("transitions") or [])[:2]
            if explanation.recovery_evidence:
                detail["recovery_evidence"] = explanation.recovery_evidence
                transitions = (
                    transitions[:1]
                    + explanation.recovery_evidence.get("transitions", [])[:1]
                )
            if transitions:
                detail["change_context"] = change_journey.context(
                    explanation, transitions
                )
        change = _expected_change(explanation)
        if change is not None and gate.why_enabled(request):
            detail["marked_expected"] = (
                _expected_marker(explanation.project_id, change) is not None
            )
        return self._gm.success_response(detail)


def _marker_name(label) -> str:
    """A change's label as a marker name: one line of printable text, at
    most ``MARKER_NAME_MAX`` characters."""
    text = "".join(char if char.isprintable() else " " for char in str(label or ""))
    return " ".join(text.split())[:MARKER_NAME_MAX].strip()


class _ExpectedChange(NamedTuple):
    event_id: str
    name: str
    at: datetime

    @property
    def key(self) -> str:
        return sha256(self.event_id.encode()).hexdigest()


def _expected_change(explanation: WhyExplanation) -> _ExpectedChange | None:
    """The identity, name and time a completed explanation's change is marked as
    expected under: the change that leads (the cause, or else the largest
    measured part), named by its label, at its time. None when the snapshot
    names no such change."""
    if explanation.status != COMPLETED:
        return None
    result = explanation.result or {}
    lead = result.get("cause_event_id")
    if not lead:
        steps = result.get("waterfall") or []
        lead = next(filter(None, map(_step_event, steps)), None)
    if not isinstance(lead, str) or not lead:
        return None
    found = [event for event in result.get("events") or [] if _is_dict(event)]
    event = next((event for event in found if event.get("id") == lead), None)
    if event is None:
        return None
    name = _marker_name(event.get("label"))
    try:
        at = utc(datetime.fromisoformat(str(event.get("at"))))
    except ValueError:
        return None
    if not name:
        return None
    return _ExpectedChange(lead, name, at)


def _is_dict(value) -> bool:
    return isinstance(value, dict)


def _step_event(step) -> str | None:
    """The change a waterfall step measures, or None for any other row."""
    if _is_dict(step) and step.get("kind") == "step":
        return step.get("event_id") or None
    return None


def _expected_marker(project_id, change, *, upgrade=False):
    markers = ChangeMarker.no_workspace_objects.filter(
        project_id=project_id, kind=EXPECTED
    )
    found = markers.filter(metadata__event_key=change.key).first()
    if found is not None:
        return found

    # Older marks name the snapshot, not its lead event. Match the frozen
    # lead rather than its display name, which can change between snapshots.
    legacy = markers.filter(metadata__event_key__isnull=True)
    origins = (
        WhyExplanation.no_workspace_objects.alias(origin_id=Cast("pk", TextField()))
        .filter(
            project_id=project_id,
            status=COMPLETED,
            result__events__contains=[{"id": change.event_id}],
            origin_id__in=legacy.values_list(KT("metadata__explanation_id")),
        )
        .only("status", "result")
    )
    for origin in origins.iterator(chunk_size=20):
        lead = _expected_change(origin)
        if lead is None or lead.event_id != change.event_id:
            continue
        found = legacy.filter(metadata__explanation_id=str(origin.pk)).first()
        if found is not None:
            if upgrade:
                # Only the writer, holding the project lock, records the key.
                found.metadata = {**found.metadata, "event_key": change.key}
                found.save(update_fields=["metadata"])
            return found
    return None


def _available_marker_name(project_id, change):
    """The live name/time constraint also applies to unrelated events. Keep
    the display label and disambiguate the stored name only when necessary."""
    names = ChangeMarker.no_workspace_objects.filter(
        project_id=project_id, kind=EXPECTED, at=change.at
    ).values_list("name", flat=True)
    occupied = set(names)
    name = change.name
    number = 1
    while name in occupied:
        number += 1
        suffix = f" ({number})"
        name = change.name[: MARKER_NAME_MAX - len(suffix)].rstrip() + suffix
    return name


def _sent_marker_name(value) -> None:
    """``validate_marker_name`` for a name sent to the API, whose field says
    its own length limit: a name too long is refused once, not twice."""
    if isinstance(value, str) and len(value) > MARKER_NAME_MAX:
        return
    validate_marker_name(value)


class WhyMarkerRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # The label shown on the timeline; spaces around it are trimmed.
    name = serializers.CharField(
        max_length=MARKER_NAME_MAX,
        validators=[_sent_marker_name],
        error_messages={"max_length": f"Must be at most {MARKER_NAME_MAX} characters."},
    )
    # When the release went out, in ISO-8601: at most 5 minutes ahead and 30
    # days back. A retry sends the same time and gets the same marker back.
    at = serializers.DateTimeField(validators=[validate_marker_at])
    # Up to 10 text values, such as commit, environment and url; 2 KB at most.
    metadata = serializers.JSONField(
        required=False, validators=[validate_marker_metadata]
    )
    # What changed: a release by default, or another change someone marks
    # (prompt, model, tool, …). "expected" is only made by marking an
    # explanation's change as expected.
    kind = serializers.ChoiceField(choices=list(SENT_KINDS), default=RELEASE)


class WhyMarkersQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # Only the 10 newest releases of the last 30 days, none timed later than
    # now, as the Compare menu offers them.
    recent = serializers.BooleanField(default=False)
    # A chart's window, the end left out: only the releases inside it, taken
    # before the limit, so newer releases never crowd out an older chart's.
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    # The kinds listed, comma separated, or "all" for every kind a person can
    # record; releases only by default, as Compare reads them. The changes
    # marked as expected, which charts draw as breaks, are listed only when
    # asked for by name: "all" is what the Mark a change list can remove.
    kinds = serializers.CharField(required=False, default=RELEASE, max_length=200)

    def validate_kinds(self, value):
        if str(value).strip().lower() == "all":
            return list(SENT_KINDS)
        kinds = [kind.strip() for kind in str(value).split(",") if kind.strip()]
        if not kinds or set(kinds) - {*SENT_KINDS, EXPECTED}:
            raise serializers.ValidationError("Unknown kind.")
        return list(dict.fromkeys(kinds))

    def validate(self, attrs):
        start, end = attrs.get("start"), attrs.get("end")
        if start is not None and end is not None and end <= start:
            raise serializers.ValidationError({"end": "Must be after start."})
        return attrs


class WhyMarkerSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    project_id = serializers.UUIDField()
    # What was sent, or "expected" for a change marked as expected, which
    # only a list reads.
    kind = serializers.ChoiceField(choices=[*SENT_KINDS, EXPECTED])
    name = serializers.CharField()
    at = serializers.DateTimeField()
    # "api" when recorded with an API key, "ui" when signed in.
    source = serializers.ChoiceField(choices=[SOURCE_API, SOURCE_UI])  # type: ignore[assignment]  # the API field is named source, as Field's own
    metadata = serializers.JSONField()
    created_at = serializers.DateTimeField()


class WhyMarkerResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyMarkerSerializer()


class WhyMarkerListResultSerializer(serializers.Serializer):
    markers = WhyMarkerSerializer(many=True)


class WhyMarkerListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyMarkerListResultSerializer()


class WhyMarkerDeletedSerializer(serializers.Serializer):
    id = serializers.UUIDField()


class WhyMarkerDeletedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyMarkerDeletedSerializer()


def _marker(marker: ChangeMarker) -> dict:
    metadata = dict(marker.metadata or {})
    name = marker.name
    if marker.kind == EXPECTED:
        name = metadata.pop("display_name", name)
        metadata.pop("event_key", None)
    return {
        "id": marker.id,
        "project_id": marker.project_id,
        "kind": marker.kind,
        "name": name,
        "at": marker.at,
        "source": marker.source,
        "metadata": metadata,
        "created_at": marker.created_at,
    }


def _recheck_saved(project, at) -> None:
    """Reads the recorded lanes of the project's saved explanations whose
    window holds ``at`` again, so they show a change recorded or removed
    there (``explanations.recheck_recorded``). A read that fails never fails
    the request: the change is recorded either way."""
    try:
        explanations.recheck_recorded(project, at)
    except Exception:  # noqa: BLE001 - the marker stands without the recheck
        logger.exception("why_marker_recheck_failed", project_id=str(project.id))


# Not read-only: recording a release writes, so Viewers get the workspace
# write check's 403 on POST.
class WhyMarkersView(RefusesSupportWritesMixin, InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        request_serializer=WhyMarkerRequestSerializer,
        responses={
            200: WhyMarkerResponseSerializer,
            201: WhyMarkerResponseSerializer,
            429: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    def post(self, request):
        """Record a release of the project's agent, signed in or with an API
        key. The same name and time again returns the marker already
        recorded, with 200."""
        key = getattr(request, "org_api_key", None)
        if key is not None and key.type not in MARKER_KEY_TYPES:
            return self._gm.forbidden_response(MARKER_KEY_REFUSED)
        data = request.validated_data
        project = _project(request, data["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        same = {
            "project": project,
            "kind": data.get("kind") or RELEASE,
            "name": data["name"],
            "at": data["at"],
        }
        found = ChangeMarker.no_workspace_objects.filter(**same).first()
        if found is not None:
            return self._gm.success_response(_marker(found))
        if not _take(f"why-marker:{project.id}", MARKERS_PER_HOUR):
            return self._gm.custom_error_response(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Too many markers this hour. Try again later.",
                code="rate_limited",
            )
        try:
            with transaction.atomic():
                marker = ChangeMarker.no_workspace_objects.create(
                    **same,
                    organization_id=project.organization_id,
                    workspace_id=project.workspace_id,
                    source=SOURCE_API if key is not None else SOURCE_UI,
                    api_key_id=key.id if key is not None else None,
                    created_by=None if key is not None else request.user,
                    metadata=data.get("metadata") or {},
                )
        except IntegrityError:
            # A concurrent retry recorded it between the read and the write.
            found = ChangeMarker.no_workspace_objects.filter(**same).first()
            if found is None:
                raise
            return self._gm.success_response(_marker(found))
        _recheck_saved(project, marker.at)
        return self._gm.create_response(_marker(marker))

    @why_gated
    @validated_request(
        query_serializer=WhyMarkersQuerySerializer,
        responses={200: WhyMarkerListResponseSerializer, **ERROR_RESPONSES},
    )
    def get(self, request):
        """A project's newest release markers, latest first. With
        ``recent``, only the 10 newest of the last 30 days, and a release
        timed later than now is left out until its time comes. With ``start``
        or ``end``, only those from ``start`` and before ``end``. Signed-in
        sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        query = request.validated_query_data
        project = _project(request, query["project_id"])
        if project is None:
            return self._gm.not_found("Project not found")
        found = ChangeMarker.no_workspace_objects.filter(
            project=project, kind__in=query.get("kinds") or [RELEASE]
        )
        if query.get("start") is not None:
            found = found.filter(at__gte=query["start"])
        if query.get("end") is not None:
            found = found.filter(at__lt=query["end"])
        limit = MAX_MARKERS_LISTED
        if query.get("recent"):
            now = datetime.now(UTC)
            found = found.filter(at__gte=now - RECENT_MARKERS_SINCE, at__lte=now)
            limit = MAX_RECENT_MARKERS
        rows = found.order_by("-at", "-created_at")[:limit]
        return self._gm.success_response({"markers": [_marker(row) for row in rows]})


class WhyMarkerDetailView(RefusesSupportWritesMixin, InsightsLicenseRequired, APIView):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        responses={200: WhyMarkerDeletedResponseSerializer, **ERROR_RESPONSES}
    )
    def delete(self, request, marker_id):
        """Remove a marker. Signed-in sessions only; the same name and time
        can be recorded again afterwards."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        marker = ChangeMarker.no_workspace_objects.filter(
            id=marker_id, project__in=project_queryset_for_request(request)
        ).first()
        project = None if marker is None else _project(request, marker.project_id)
        if marker is None or project is None:
            return self._gm.not_found("Marker not found")
        marker.delete()
        if marker.kind != EXPECTED:
            _recheck_saved(project, marker.at)
        return self._gm.success_response({"id": marker.id})


class WhyExpectedMarkerSerializer(WhyMarkerSerializer):
    kind = serializers.ChoiceField(choices=[EXPECTED])


class WhyExpectedMarkerResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyExpectedMarkerSerializer()


# Not read-only: marking writes a marker, so Viewers get the workspace write
# check's 403.
class WhyExplanationExpectedView(
    RefusesSupportWritesMixin, InsightsLicenseRequired, APIView
):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={
            200: WhyExpectedMarkerResponseSerializer,
            201: WhyExpectedMarkerResponseSerializer,
            429: ApiErrorResponseSerializer,
            **ERROR_RESPONSES,
        },
    )
    @primary_required
    @transaction.atomic
    def post(self, request, explanation_id):
        """Mark the change a completed explanation found as expected: a
        marker named after it, at its time. Marking the same change again,
        from this explanation or another, returns the marker already
        recorded, with 200. An Ask answer's explanation needs Instant eval
        as well, as reading it does. Signed-in sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        explanation = (
            _scoped_explanations(request)
            .filter(id=explanation_id)
            .select_related("project")
            .select_for_update(of=("project",), no_key=True)
            .first()
        )
        if explanation is None:
            return self._gm.not_found("Explanation not found")
        if _explains_ask_answer(explanation):
            _require_instant_eval(explanation.project)
        change = _expected_change(explanation)
        if change is None:
            return self._gm.bad_request("This explanation names no change to mark.")
        project = explanation.project
        # Marks from different snapshots of this project share its row lock.
        # Only the first writer reserves an hourly use.
        found = _expected_marker(project.pk, change, upgrade=True)
        if found is not None:
            return self._gm.success_response(_marker(found))
        if not _take(f"why-marker:{project.id}", MARKERS_PER_HOUR):
            return self._gm.custom_error_response(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "Too many markers this hour. Try again later.",
                code="rate_limited",
            )
        name = _available_marker_name(project.pk, change)
        metadata = {"event_key": change.key, "explanation_id": str(explanation.id)}
        if name != change.name:
            metadata["display_name"] = change.name
        marker = ChangeMarker.no_workspace_objects.create(
            project=project,
            kind=EXPECTED,
            name=name,
            at=change.at,
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            source=SOURCE_UI,
            created_by=request.user,
            metadata=metadata,
        )
        return self._gm.create_response(_marker(marker))


class WhyExplanationSavedSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    # When it was saved; null once it is no longer kept.
    saved_at = serializers.DateTimeField(allow_null=True)


class WhyExplanationSavedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = WhyExplanationSavedSerializer()


def _saved(request, explanation_id) -> WhyExplanation | None:
    """The caller's explanation by id, with its project, or None."""
    found: WhyExplanation | None = (
        _scoped_explanations(request)
        .filter(id=explanation_id)
        .select_related("project")
        .first()
    )
    return found


# Not read-only: saving keeps the explanation in the project's changes for
# everyone, so Viewers get the workspace write check's 403.
class WhyExplanationSavedView(
    RefusesSupportWritesMixin, InsightsLicenseRequired, APIView
):
    permission_classes = [IsAuthenticated]
    _gm = GeneralMethods()

    @why_gated
    @validated_request(
        request_serializer=EmptyRequestSerializer,
        responses={200: WhyExplanationSavedResponseSerializer, **ERROR_RESPONSES},
    )
    @primary_required
    def post(self, request, explanation_id):
        """Keep a completed explanation in the project's changes: it stays
        listed past the newest ones until unsaved. Saving it again returns
        when it was first saved. Its snapshot does not change. An Ask
        answer's explanation needs Instant eval as well, as reading it does.
        Signed-in sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        explanation = _saved(request, explanation_id)
        if explanation is None:
            return self._gm.not_found("Explanation not found")
        if _explains_ask_answer(explanation):
            _require_instant_eval(explanation.project)
        if explanation.status != COMPLETED:
            return self._gm.bad_request("This explanation hasn't finished yet.")
        if explanation.saved_at is None:
            # Only an unsaved row is written, so a repeat keeps the first
            # save's time and person.
            WhyExplanation.no_workspace_objects.filter(
                pk=explanation.pk, saved_at__isnull=True
            ).update(saved_at=datetime.now(UTC), saved_by=request.user)
            explanation.refresh_from_db(fields=["saved_at"])
        return self._gm.success_response(
            {"id": explanation.id, "saved_at": explanation.saved_at}
        )

    @why_gated
    @validated_request(
        responses={200: WhyExplanationSavedResponseSerializer, **ERROR_RESPONSES}
    )
    @primary_required
    def delete(self, request, explanation_id):
        """Stop keeping an explanation in the project's changes; it is
        listed again only while among the newest. Signed-in sessions only."""
        if not is_browser_session(request):
            return self._gm.forbidden_response(SESSION_ONLY)
        explanation = _saved(request, explanation_id)
        if explanation is None:
            return self._gm.not_found("Explanation not found")
        if _explains_ask_answer(explanation):
            _require_instant_eval(explanation.project)
        WhyExplanation.no_workspace_objects.filter(pk=explanation.pk).update(
            saved_at=None, saved_by=None
        )
        return self._gm.success_response({"id": explanation.id, "saved_at": None})
