"""Contracts of the public Observe query API (``/tracer/public/v1/``).

Query serializers validate the request shape; the expression, ``select`` and
``order`` grammars are validated by :mod:`tracer.services.public_query`.
Response serializers describe the stable public rows. Every row field is
optional because ``select=`` may project a subset (``id`` is always present).
"""

from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers
from rest_framework.utils import html

from model_hub.models.choices import AnnotationTypeChoices, ScoreSource
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import JsonValueField
from tracer.models.observe_comment import (
    OBSERVE_COMMENT_BODY_MAX_LENGTH,
    ObserveCommentTargetType,
)
from tracer.serializers.observe_comment import MAX_MENTIONS_PER_COMMENT
from tracer.serializers.usage_coverage import CostCoverageSerializer
from tracer.services.public_query.comments import (
    DEFAULT_COMMENTS_LIMIT,
    MAX_COMMENTS_LIMIT,
)
from tracer.services.public_query.expression import MAX_EXPRESSION_CHARS
from tracer.services.public_query.fields import (
    RUN_FIELDS,
    RUNS,
    THREAD_FIELDS,
    THREADS,
    TRACE_FIELDS,
    TRACES,
    order_choices,
)
from tracer.services.public_query.projects import (
    DEFAULT_PROJECTS_LIMIT,
    MAX_PROJECTS_LIMIT,
)
from tracer.services.public_query.scores import (
    DEFAULT_SCORES_LIMIT,
    MAX_SCORES_LIMIT,
    WINDOW_ON_CHOICES,
    WINDOW_ON_CREATED,
)
from tracer.services.public_query.service import (
    ATTRIBUTE_GROUP_PREFIX,
    DEFAULT_GROUPS_LIMIT,
    DEFAULT_LIMIT,
    DEFAULT_METRICS_DAYS,
    DEFAULT_METRICS_LIMIT,
    GROUP_DIMENSIONS,
    MAX_GROUP_KEY_CHARS,
    MAX_GROUPS_LIMIT,
    MAX_LIMIT,
    MAX_METRICS_DAYS,
    MAX_METRICS_LIMIT,
    MAX_SERIES_POINTS,
    METRIC_NAMES,
    METRICS_INTERVALS,
    series_point_bound,
)
from tracer.services.public_query.users import (
    DEFAULT_USERS_LIMIT,
    MAX_USERS_LIMIT,
)

FILTER_HELP = (
    "Filter expression, for example "
    'and(eq(run_type, "llm"), gt(latency, 1000), contains(name, "chat"), '
    'in(status, ["ERROR", "OK"]), eq(metadata.customer, "acme"), '
    'gte(start_time, "2026-11-01T00:00:00Z")). Operators: eq, neq, gt, gte, '
    "lt, lte, in, contains; and(...) combines conditions (or/not are not "
    "supported)."
)
FILTER_FIELDS_HELP = {
    RUNS: "Run fields: name, run_type (span_kind), status, error, latency (ms), "
    "tokens (total_tokens), prompt_tokens, completion_tokens, cost, tags, model, "
    "provider, trace_id, session_id, start_time, end_time, metadata.<key>, "
    "attributes.<key>.",
    TRACES: "Trace fields (Observe trace-list semantics: name, latency, tokens and "
    "cost apply to the root run; other fields match when any run of the trace "
    "matches): name, run_type, status, error, latency, tokens, prompt_tokens, "
    "completion_tokens, cost, tags, model, provider, trace_id, session_id, "
    "start_time, end_time, metadata.<key>, attributes.<key>.",
    THREADS: "Thread fields: id (session_id), start_time, latency (ms), cost, "
    "tokens (total_tokens), trace_count.",
}
SELECT_HELP = (
    "Comma-separated response fields; id is always returned. Default: all of {}."
)


def _list_query_serializer(resource, fields):
    class _Serializer(StrictInputSerializer):
        filter = serializers.CharField(
            required=False,
            allow_blank=True,
            max_length=MAX_EXPRESSION_CHARS,
            trim_whitespace=False,
            help_text=f"{FILTER_HELP} {FILTER_FIELDS_HELP[resource]}",
        )
        select = serializers.CharField(
            required=False,
            allow_blank=True,
            max_length=2048,
            help_text=SELECT_HELP.format(", ".join(fields)),
        )
        order = serializers.ChoiceField(
            choices=order_choices(resource),
            required=False,
            default="-start_time",
            help_text="Sort order; a leading '-' sorts descending.",
        )
        limit = serializers.IntegerField(
            required=False,
            default=DEFAULT_LIMIT,
            min_value=1,
            max_value=MAX_LIMIT,
            help_text=f"Page size (1-{MAX_LIMIT}).",
        )
        cursor = serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=8192,
            help_text="Opaque next_cursor from the previous page of the same query.",
        )
        start_time = serializers.DateTimeField(
            required=False,
            help_text="Inclusive lower bound on start_time (default: 30 days ago).",
        )
        end_time = serializers.DateTimeField(
            required=False,
            help_text="Exclusive upper bound on start_time (default: now).",
        )

        def validate(self, attrs):
            start, end = attrs.get("start_time"), attrs.get("end_time")
            if start is not None and end is not None and start >= end:
                raise serializers.ValidationError(
                    {"end_time": ["end_time must be after start_time."]}
                )
            return attrs

    return _Serializer


class PublicRunListQuerySerializer(_list_query_serializer(RUNS, RUN_FIELDS)):
    pass


class PublicTraceListQuerySerializer(_list_query_serializer(TRACES, TRACE_FIELDS)):
    pass


class PublicThreadListQuerySerializer(_list_query_serializer(THREADS, THREAD_FIELDS)):
    pass


def _detail_query_serializer(fields):
    class _Serializer(StrictInputSerializer):
        select = serializers.CharField(
            required=False,
            allow_blank=True,
            max_length=2048,
            help_text=SELECT_HELP.format(", ".join(fields)),
        )

    return _Serializer


class PublicRunDetailQuerySerializer(_detail_query_serializer(RUN_FIELDS)):
    pass


class PublicTraceDetailQuerySerializer(_detail_query_serializer(TRACE_FIELDS)):
    pass


class PublicThreadDetailQuerySerializer(_detail_query_serializer(THREAD_FIELDS)):
    pass


def _opt_str(**kwargs):
    return serializers.CharField(
        required=False, allow_null=True, allow_blank=True, **kwargs
    )


def _opt_int():
    return serializers.IntegerField(required=False, allow_null=True)


def _opt_float():
    return serializers.FloatField(required=False, allow_null=True)


def _opt_datetime():
    return serializers.CharField(
        required=False, allow_null=True, help_text="ISO-8601 UTC timestamp."
    )


class _SpanFieldsSerializer(serializers.Serializer):
    session_id = _opt_str(help_text="Thread (session) id, when the run has one.")
    project_id = _opt_str()
    name = _opt_str()
    run_type = _opt_str(help_text="Observation type, for example llm, chain, tool.")
    status = _opt_str()
    status_message = _opt_str()
    error = serializers.BooleanField(required=False)
    start_time = _opt_datetime()
    end_time = _opt_datetime()
    latency_ms = _opt_int()
    model = _opt_str()
    provider = _opt_str()
    prompt_tokens = _opt_int()
    completion_tokens = _opt_int()
    total_tokens = _opt_int()
    cost = _opt_float()
    tags = serializers.ListField(child=JsonValueField(), required=False)
    inputs = JsonValueField(required=False, allow_null=True)
    outputs = JsonValueField(required=False, allow_null=True)


class PublicRunSerializer(_SpanFieldsSerializer):
    id = serializers.CharField(help_text="Span id.")
    trace_id = _opt_str()
    parent_run_id = _opt_str()
    attributes = serializers.DictField(
        child=JsonValueField(), required=False, help_text="Span attributes."
    )


class PublicTraceSerializer(_SpanFieldsSerializer):
    id = serializers.CharField(help_text="Trace id.")
    root_run_id = _opt_str()


class PublicThreadSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Thread (session) id.")
    name = _opt_str(help_text="The session id the application reported.")
    project_id = _opt_str()
    start_time = _opt_datetime()
    end_time = _opt_datetime()
    latency_ms = _opt_int()
    trace_count = _opt_int()
    run_count = _opt_int()
    error_count = _opt_int()
    prompt_tokens = _opt_int()
    completion_tokens = _opt_int()
    total_tokens = _opt_int()
    cost = _opt_float()


class _PageFields(serializers.Serializer):
    next_cursor = serializers.CharField(
        allow_null=True, help_text="Pass as cursor= to fetch the next page."
    )
    has_more = serializers.BooleanField()


class PublicRunListResponseSerializer(_PageFields):
    data = PublicRunSerializer(many=True)


class PublicTraceListResponseSerializer(_PageFields):
    data = PublicTraceSerializer(many=True)


class PublicThreadListResponseSerializer(_PageFields):
    data = PublicThreadSerializer(many=True)


class PublicRunDetailResponseSerializer(serializers.Serializer):
    data = PublicRunSerializer()


class PublicTraceDetailResponseSerializer(serializers.Serializer):
    data = PublicTraceSerializer()


class PublicThreadDetailResponseSerializer(serializers.Serializer):
    data = PublicThreadSerializer()


# ---------------------------------------------------------------------------
# daily metrics (``.../metrics/daily/``)
# ---------------------------------------------------------------------------

MAX_METRICS_TAGS = 20


class _TagListField(serializers.Field):
    """Comma-separated tags, for example ``tags=prod,beta``."""

    default_error_messages = {
        "invalid": "tags must be a comma-separated list of non-empty tags.",
        "too_many": f"At most {MAX_METRICS_TAGS} tags may be given.",
    }

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        tags = [part.strip() for part in data.split(",")]
        if not tags or any(not tag or len(tag) > 256 for tag in tags):
            self.fail("invalid")
        if len(tags) > MAX_METRICS_TAGS:
            self.fail("too_many")
        return tags

    def to_representation(self, value):
        return ",".join(value)


MAX_METRICS_ENVIRONMENTS = 20
# An environment value is capped at this many characters at ingest
# (tracer.services.clickhouse.v2.adapter.MAX_DIMENSION_LEN).
MAX_ENVIRONMENT_CHARS = 256


class _EnvironmentListField(serializers.Field):
    """Environments as a comma list and/or a repeated parameter.

    ``environment=production,staging`` and
    ``environment=production&environment=staging`` are the same pick.
    """

    default_error_messages = {
        "invalid": "environment must be a comma-separated list of non-empty "
        f"environments of at most {MAX_ENVIRONMENT_CHARS} characters.",
        "too_many": f"At most {MAX_METRICS_ENVIRONMENTS} environments may be given.",
    }

    def get_value(self, dictionary):
        if html.is_html_input(dictionary) and self.field_name in dictionary:
            return dictionary.getlist(self.field_name)
        return super().get_value(dictionary)

    def to_internal_value(self, data):
        parts = data if isinstance(data, list) else [data]
        if not parts or not all(isinstance(part, str) for part in parts):
            self.fail("invalid")
        environments = [value.strip() for part in parts for value in part.split(",")]
        if any(
            not value or len(value) > MAX_ENVIRONMENT_CHARS for value in environments
        ):
            self.fail("invalid")
        environments = list(dict.fromkeys(environments))
        if len(environments) > MAX_METRICS_ENVIRONMENTS:
            self.fail("too_many")
        return environments

    def to_representation(self, value):
        return ",".join(value)


def _daily_metrics_query_serializer():
    # ``from`` is a Python keyword, so the fields are declared by name.
    attrs = {
        "from": serializers.DateTimeField(
            required=False,
            help_text="Inclusive start of the window (UTC; default: 30 days "
            "before `to`). Days are UTC calendar days.",
        ),
        "to": serializers.DateTimeField(
            required=False,
            help_text="Exclusive end of the window (UTC; default: now). The "
            f"window may span at most {MAX_METRICS_DAYS} days.",
        ),
        "name": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=512,
            help_text="Only traces whose root run has this name (whole-name "
            "match, ignoring case).",
        ),
        "user_id": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=512,
            help_text="Only traces of this end user, by the external user id "
            "your SDK sends (the id the Observe Users view lists, for example "
            "`alice`). A trace matches when any of its runs carries the user.",
        ),
        "tags": _TagListField(
            required=False,
            help_text="Comma-separated tags; only traces carrying any of them.",
        ),
        "environment": _EnvironmentListField(
            required=False,
            help_text="Only traces in any of these environments: a "
            "comma-separated list (`environment=production,staging`) and/or a "
            "repeated parameter, at most "
            f"{MAX_METRICS_ENVIRONMENTS}. A trace matches when any of its runs "
            "carries the environment, as in the Observe environment picker; "
            "runs without one are in `default`. An unknown environment matches "
            "no traces (zero rows), it is not an error.",
        ),
        "limit": serializers.IntegerField(
            required=False,
            default=DEFAULT_METRICS_LIMIT,
            min_value=1,
            max_value=MAX_METRICS_LIMIT,
            help_text=f"Days per page (1-{MAX_METRICS_LIMIT}).",
        ),
        "page": serializers.IntegerField(
            required=False,
            default=1,
            min_value=1,
            help_text="1-based page of days, newest days first.",
        ),
    }

    def validate(self, attrs):
        end = attrs.get("to") or timezone.now()
        start = attrs.get("from") or end - timedelta(days=DEFAULT_METRICS_DAYS)
        if start >= end:
            raise serializers.ValidationError({"to": ["to must be after from."]})
        if end - start > timedelta(days=MAX_METRICS_DAYS):
            raise serializers.ValidationError(
                {"to": [f"The window may span at most {MAX_METRICS_DAYS} days."]}
            )
        attrs["from"], attrs["to"] = start, end
        return attrs

    attrs["validate"] = validate
    return type("_DailyMetricsQuery", (StrictInputSerializer,), attrs)


class PublicDailyMetricsQuerySerializer(_daily_metrics_query_serializer()):
    pass


class PublicDailyModelUsageSerializer(serializers.Serializer):
    model = serializers.CharField(help_text="Model name reported by the runs.")
    count = serializers.IntegerField(help_text="Runs that used the model.")
    cost = serializers.FloatField()
    input_tokens = serializers.IntegerField()
    output_tokens = serializers.IntegerField()


class PublicDailyMetricsSerializer(serializers.Serializer):
    date = serializers.CharField(help_text="UTC calendar day, YYYY-MM-DD.")
    trace_count = serializers.IntegerField()
    observation_count = serializers.IntegerField(
        help_text="Runs (spans) of the matching traces, bucketed by their own "
        "start day. Filtered or not, the population is the same: runs of "
        "traces whose root run starts in the window (a run whose trace root "
        "is outside the window, or that has no root, is not counted)."
    )
    total_cost = serializers.FloatField()
    input_tokens = serializers.IntegerField()
    output_tokens = serializers.IntegerField()
    latency_p50 = serializers.FloatField(
        allow_null=True,
        help_text="Median trace (root run) latency in ms. Percentiles are "
        "exact ranks without interpolation: the value at position "
        "floor(level * n) of the sorted latencies, so the median of "
        "[1000, 3000] is 3000.",
    )
    latency_p95 = serializers.FloatField(
        allow_null=True,
        help_text="95th percentile trace latency in ms (exact rank, as latency_p50).",
    )
    usage = PublicDailyModelUsageSerializer(
        many=True, help_text="Usage by model, highest cost first."
    )


class PublicDailyMetricsResponseSerializer(serializers.Serializer):
    data = PublicDailyMetricsSerializer(many=True)
    page = serializers.IntegerField()
    limit = serializers.IntegerField()
    total_days = serializers.IntegerField(help_text="Days in the whole window.")
    has_more = serializers.BooleanField()


# ---------------------------------------------------------------------------
# metrics with group-by (``.../metrics/``)
# ---------------------------------------------------------------------------


class _MetricListField(serializers.Field):
    """Comma-separated metric names, for example ``metrics=total_cost,span_count``."""

    default_error_messages = {
        "invalid": "metrics must be a comma-separated list of: "
        + ", ".join(METRIC_NAMES)
        + "."
    }

    def get_value(self, dictionary):
        # An empty ``metrics=`` is an error, not "left out".
        return dictionary.get(self.field_name, serializers.empty)

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        names = [part.strip() for part in data.split(",")]
        if any(name not in METRIC_NAMES for name in names):
            self.fail("invalid")
        return list(dict.fromkeys(names))

    def to_representation(self, value):
        return ",".join(value)


class _GroupByField(serializers.Field):
    """One of the group dimensions, or ``attribute:<key>`` for one span attribute."""

    default_error_messages = {
        "invalid": "group_by must be one of: "
        + ", ".join(GROUP_DIMENSIONS)
        + f", or {ATTRIBUTE_GROUP_PREFIX}<key> (a key of at most "
        f"{MAX_GROUP_KEY_CHARS} characters).",
    }

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        if data in GROUP_DIMENSIONS:
            return data
        key = data[len(ATTRIBUTE_GROUP_PREFIX) :]
        if (
            data.startswith(ATTRIBUTE_GROUP_PREFIX)
            and 0 < len(key) <= MAX_GROUP_KEY_CHARS
            and "\x00" not in key
        ):
            return data
        self.fail("invalid")

    def to_representation(self, value):
        return value


def _metrics_query_serializer():
    # ``from`` is a Python keyword, so the fields are declared by name.
    attrs = {
        "from": serializers.DateTimeField(
            help_text="Inclusive start of the window on the runs' start time "
            "(UTC). Required.",
        ),
        "to": serializers.DateTimeField(
            help_text="Exclusive end of the window (UTC). Required. The window "
            f"may span at most {MAX_METRICS_DAYS} days.",
        ),
        "interval": serializers.ChoiceField(
            choices=list(METRICS_INTERVALS),
            required=False,
            default="day",
            help_text="Width of a point: `hour` or `day` (UTC buckets), or "
            "`none` for one point over the whole window (`t` is null). "
            "Buckets without runs are left out, not filled with zeros.",
        ),
        "group_by": _GroupByField(
            required=False,
            help_text="Split the series by `model`, `end_user` (the external "
            "user id your SDK sends), `environment`, `release`, or "
            f"`{ATTRIBUTE_GROUP_PREFIX}<key>` for the value of one span "
            f"attribute (key of at most {MAX_GROUP_KEY_CHARS} characters). A "
            "run without a value is in the group `null`. Without group_by "
            "there is one series with group `null`. `environment` has no "
            "`null` group: a run without an environment reads as `default`. An "
            "end user missing from the end-user directory is labelled by its "
            "internal id.",
        ),
        "metrics": _MetricListField(
            required=False,
            help_text="Comma-separated metrics to return (default: all): "
            + ", ".join(METRIC_NAMES)
            + ".",
        ),
        "limit": serializers.IntegerField(
            required=False,
            default=DEFAULT_GROUPS_LIMIT,
            min_value=1,
            max_value=MAX_GROUPS_LIMIT,
            help_text=f"Groups to return (1-{MAX_GROUPS_LIMIT}), highest total "
            "cost first, then by group key.",
        ),
    }

    def validate(self, attrs):
        start, end = attrs["from"], attrs["to"]
        if start >= end:
            raise serializers.ValidationError({"to": ["to must be after from."]})
        if end - start > timedelta(days=MAX_METRICS_DAYS):
            raise serializers.ValidationError(
                {"to": [f"The window may span at most {MAX_METRICS_DAYS} days."]}
            )
        points = series_point_bound(start, end, attrs["interval"], attrs["limit"])
        if points > MAX_SERIES_POINTS:
            raise serializers.ValidationError(
                {
                    "interval": [
                        "Too many points: choose a coarser interval, a shorter "
                        "window or a smaller limit."
                    ]
                }
            )
        attrs.setdefault("metrics", list(METRIC_NAMES))
        return attrs

    attrs["validate"] = validate
    return type("_MetricsQuery", (StrictInputSerializer,), attrs)


class PublicMetricsQuerySerializer(_metrics_query_serializer()):
    pass


class PublicMetricsPointSerializer(serializers.Serializer):
    t = serializers.DateTimeField(
        allow_null=True,
        help_text="UTC start of the bucket; null when interval is `none`.",
    )
    trace_count = serializers.IntegerField(
        required=False,
        help_text="Distinct traces with runs in this group and bucket. A trace "
        "can count in several buckets, so the points do not add up to the "
        "window's trace count.",
    )
    span_count = serializers.IntegerField(required=False)
    error_rate = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Share of runs with status ERROR, 0 to 1.",
    )
    total_cost = serializers.FloatField(required=False, allow_null=True)
    input_tokens = serializers.IntegerField(required=False, allow_null=True)
    output_tokens = serializers.IntegerField(required=False, allow_null=True)
    p50_latency_ms = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Median run latency in ms (exact rank, no interpolation). "
        "Group latency covers every run in the group, unlike metrics/daily, "
        "whose latency is the traces' root runs.",
    )
    p95_latency_ms = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="95th percentile run latency in ms (exact rank), over every "
        "run in the group like p50_latency_ms.",
    )


class PublicMetricsSeriesSerializer(serializers.Serializer):
    group = serializers.CharField(
        allow_null=True, help_text="Group value; null for runs without one."
    )
    points = PublicMetricsPointSerializer(many=True)


class PublicMetricsResponseSerializer(serializers.Serializer):
    data = PublicMetricsSeriesSerializer(many=True)
    has_more = serializers.BooleanField(
        help_text="True when more groups exist than limit."
    )


# ---------------------------------------------------------------------------
# scores (``.../scores/``)
# ---------------------------------------------------------------------------

SCORE_SOURCES = [source.value for source in ScoreSource]
SCORE_DATA_TYPES = [kind.value for kind in AnnotationTypeChoices]


def _scores_query_serializer():
    # ``from`` is a Python keyword, so the fields are declared by name.
    attrs = {
        "from": serializers.DateTimeField(
            help_text="Inclusive start of the window (UTC), on the time "
            "window_on names. Required.",
        ),
        "to": serializers.DateTimeField(
            help_text="Exclusive end of the window (UTC). Required. The window "
            f"may span at most {MAX_METRICS_DAYS} days.",
        ),
        "name": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=255,
            help_text="Only scores of the label with this name (exact match).",
        ),
        "source": serializers.ChoiceField(
            choices=SCORE_SOURCES,
            required=False,
            help_text="Only scores from this source: human (annotators), api, "
            "auto, imported or end_user (feedback from your users). Every "
            "source is listed when it is left out.",
        ),
        "trace_id": serializers.UUIDField(
            required=False,
            help_text="Only scores given on this trace (scores given on one of "
            "its spans carry span_id instead).",
        ),
        "span_id": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=255,
            help_text="Only scores given on this span (run).",
        ),
        "session_id": serializers.UUIDField(
            required=False,
            help_text="Only scores given on this thread (session).",
        ),
        "limit": serializers.IntegerField(
            required=False,
            default=DEFAULT_SCORES_LIMIT,
            min_value=1,
            max_value=MAX_SCORES_LIMIT,
            help_text=f"Page size (1-{MAX_SCORES_LIMIT}).",
        ),
        "cursor": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=8192,
            help_text="Opaque next_cursor from the previous page of the same query.",
        ),
        "window_on": serializers.ChoiceField(
            choices=list(WINDOW_ON_CHOICES),
            required=False,
            default=WINDOW_ON_CREATED,
            help_text="The time the window and the order are on. created_at "
            "(the default): live scores by creation time. updated_at: scores "
            "by the time they last changed, deleted ones included with "
            "deleted true and a null value and comment, so a copy kept in sync "
            "sees edits and deletes. A cursor works only in the mode that "
            "returned it.",
        ),
    }

    def validate(self, attrs):
        start, end = attrs["from"], attrs["to"]
        if start >= end:
            raise serializers.ValidationError({"to": ["to must be after from."]})
        if end - start > timedelta(days=MAX_METRICS_DAYS):
            raise serializers.ValidationError(
                {"to": [f"The window may span at most {MAX_METRICS_DAYS} days."]}
            )
        return attrs

    attrs["validate"] = validate
    return type("_ScoresQuery", (StrictInputSerializer,), attrs)


class PublicScoreListQuerySerializer(_scores_query_serializer()):
    pass


class PublicScoreSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Score id.")
    name = _opt_str(help_text="Name of the score's label.")
    label_id = serializers.UUIDField(help_text="Id of the score's label.")
    data_type = serializers.ChoiceField(
        choices=SCORE_DATA_TYPES,
        help_text="The label's type, which sets the shape of value.",
    )
    value = JsonValueField(
        allow_null=True,
        help_text="The answer: a boolean for thumbs_up_down (true is up), a "
        "number for numeric and star, a list of option names for categorical, "
        "a string for text; null when the stored answer does not fit its type.",
    )
    source = serializers.ChoiceField(choices=SCORE_SOURCES)
    trace_id = _opt_str(help_text="Trace the score was given on, if any.")
    span_id = _opt_str(help_text="Span (run) the score was given on, if any.")
    session_id = _opt_str(help_text="Thread (session) the score was given on, if any.")
    comment = _opt_str(help_text="The note left with the score.")
    created_at = _opt_datetime()
    updated_at = serializers.DateTimeField(
        help_text="When the score was last changed (UTC).",
    )
    deleted = serializers.BooleanField(
        help_text="True when the score was deleted (listed only with "
        "window_on=updated_at); its value and comment are then null.",
    )


class PublicScoreListResponseSerializer(_PageFields):
    data = PublicScoreSerializer(many=True)


# ---------------------------------------------------------------------------
# comments (``.../comments/``)
# ---------------------------------------------------------------------------

COMMENT_TARGET_FIELDS = ("trace_id", "span_id", "session_id")


def _comment_target_fields(purpose):
    return {
        "trace_id": serializers.UUIDField(
            required=False, help_text=f"{purpose} this trace."
        ),
        "span_id": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=255,
            help_text=f"{purpose} this span (run).",
        ),
        "session_id": serializers.UUIDField(
            required=False, help_text=f"{purpose} this thread (session)."
        ),
    }


def _comments_query_serializer():
    # ``from`` is a Python keyword, so the fields are declared by name.
    attrs = {
        "from": serializers.DateTimeField(
            help_text="Inclusive start of the window on the comment's creation "
            "time (UTC). Required.",
        ),
        "to": serializers.DateTimeField(
            help_text="Exclusive end of the window (UTC). Required. The window "
            f"may span at most {MAX_METRICS_DAYS} days.",
        ),
        **_comment_target_fields("Only comments on"),
        "limit": serializers.IntegerField(
            required=False,
            default=DEFAULT_COMMENTS_LIMIT,
            min_value=1,
            max_value=MAX_COMMENTS_LIMIT,
            help_text=f"Page size (1-{MAX_COMMENTS_LIMIT}).",
        ),
        "cursor": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=8192,
            help_text="Opaque next_cursor from the previous page of the same query.",
        ),
    }

    def validate(self, attrs):
        start, end = attrs["from"], attrs["to"]
        if start >= end:
            raise serializers.ValidationError({"to": ["to must be after from."]})
        if end - start > timedelta(days=MAX_METRICS_DAYS):
            raise serializers.ValidationError(
                {"to": [f"The window may span at most {MAX_METRICS_DAYS} days."]}
            )
        if sum(name in attrs for name in COMMENT_TARGET_FIELDS) > 1:
            raise serializers.ValidationError(
                "Filter by at most one of trace_id, span_id and session_id."
            )
        return attrs

    attrs["validate"] = validate
    return type("_CommentsQuery", (StrictInputSerializer,), attrs)


class PublicCommentListQuerySerializer(_comments_query_serializer()):
    pass


class PublicCommentCreateRequestSerializer(StrictInputSerializer):
    """Exactly one target (``trace_id``, ``span_id`` or ``session_id``)."""

    trace_id = serializers.UUIDField(required=False, help_text="Comment on this trace.")
    span_id = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=255,
        help_text="Comment on this span (run).",
    )
    session_id = serializers.UUIDField(
        required=False, help_text="Comment on this thread (session)."
    )
    # Markdown: leading indentation is meaningful, so the body is stored as
    # sent and only checked for content after stripping.
    body = serializers.CharField(
        max_length=OBSERVE_COMMENT_BODY_MAX_LENGTH,
        trim_whitespace=False,
        help_text="The comment (Markdown), up to "
        f"{OBSERVE_COMMENT_BODY_MAX_LENGTH} characters.",
    )
    mentioned_user_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        default=list,
        max_length=MAX_MENTIONS_PER_COMMENT,
        help_text="Ids of people to mention and notify by email (at most "
        f"{MAX_MENTIONS_PER_COMMENT}); each must be able to open the project's "
        "workspace.",
    )

    def validate_body(self, value):
        if not value.strip():
            raise serializers.ValidationError("Comment body cannot be blank.")
        return value

    def validate(self, attrs):
        if sum(name in attrs for name in COMMENT_TARGET_FIELDS) != 1:
            raise serializers.ValidationError(
                "Give exactly one of trace_id, span_id and session_id."
            )
        return attrs


class PublicCommentUserSerializer(serializers.Serializer):
    """A person by id and name; email addresses are never returned."""

    id = serializers.UUIDField()
    name = _opt_str()


class PublicCommentSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Comment id.")
    target_type = serializers.ChoiceField(
        choices=ObserveCommentTargetType.choices,
        help_text="What the comment is on; the matching id field is set.",
    )
    trace_id = _opt_str(help_text="Trace the comment is on, if any.")
    span_id = _opt_str(help_text="Span (run) the comment is on, if any.")
    session_id = _opt_str(help_text="Thread (session) the comment is on, if any.")
    body = serializers.CharField(help_text="The comment (Markdown).")
    author = PublicCommentUserSerializer(allow_null=True)
    mentioned_users = PublicCommentUserSerializer(many=True)
    created_at = serializers.DateTimeField(help_text="When the comment was made (UTC).")


class PublicCommentListResponseSerializer(_PageFields):
    data = PublicCommentSerializer(many=True)


class PublicCommentResponseSerializer(serializers.Serializer):
    data = PublicCommentSerializer()


# ---------------------------------------------------------------------------
# users (``.../users/``)
# ---------------------------------------------------------------------------


def _users_query_serializer():
    # ``from`` is a Python keyword, so the fields are declared by name.
    attrs = {
        "from": serializers.DateTimeField(
            help_text="Inclusive start of the activity window (UTC). Required.",
        ),
        "to": serializers.DateTimeField(
            help_text="Exclusive end of the activity window (UTC). Required. The "
            f"window may span at most {MAX_METRICS_DAYS} days.",
        ),
        "limit": serializers.IntegerField(
            required=False,
            default=DEFAULT_USERS_LIMIT,
            min_value=1,
            max_value=MAX_USERS_LIMIT,
            help_text=f"Page size (1-{MAX_USERS_LIMIT}).",
        ),
        "cursor": serializers.CharField(
            required=False,
            allow_blank=False,
            max_length=8192,
            help_text="Opaque next_cursor from the previous page of the same query.",
        ),
    }

    def validate(self, attrs):
        start, end = attrs["from"], attrs["to"]
        if start >= end:
            raise serializers.ValidationError({"to": ["to must be after from."]})
        if end - start > timedelta(days=MAX_METRICS_DAYS):
            raise serializers.ValidationError(
                {"to": [f"The window may span at most {MAX_METRICS_DAYS} days."]}
            )
        return attrs

    attrs["validate"] = validate
    return type("_UsersQuery", (StrictInputSerializer,), attrs)


class PublicUserListQuerySerializer(_users_query_serializer()):
    pass


class PublicUserSerializer(serializers.Serializer):
    id = _opt_str(help_text="Id of the end user within this project.")
    user_id = _opt_str(help_text="The external user id your SDK sends.")
    user_id_type = _opt_str(help_text="Kind of user id, for example email.")
    first_active = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="ISO-8601 UTC timestamp. The user's lifetime first sighting "
        "in the project, so it may be before `from`.",
    )
    last_active = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="ISO-8601 UTC timestamp. The latest end of the user's runs "
        "that started in the window, so it may be slightly after `to`.",
    )
    trace_count = _opt_int()
    session_count = _opt_int()
    error_trace_count = _opt_int()
    llm_call_count = _opt_int()
    guardrails_triggered = _opt_int()
    active_days = _opt_int()
    total_cost = _opt_float()
    cost_coverage = CostCoverageSerializer(required=False)
    input_tokens = _opt_int()
    output_tokens = _opt_int()
    total_tokens = _opt_int()
    avg_trace_latency_ms = serializers.FloatField(
        required=False, allow_null=True, help_text="Average trace latency in ms."
    )
    avg_session_duration_s = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Average session duration in seconds.",
    )
    eval_pass_rate = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="Percent (0-100) of the user's boolean eval results that passed.",
    )


class PublicUserListResponseSerializer(_PageFields):
    data = PublicUserSerializer(many=True)
    degraded = serializers.BooleanField(
        help_text="True when the read was cut short: the users shown are exact "
        "and in order, but the page may hold fewer than `limit` while "
        "`has_more` is true."
    )


MAX_DELETE_IDS = 1000
MAX_DELETE_ID_CHARS = 128


class PublicTraceBulkDeleteRequestSerializer(StrictInputSerializer):
    trace_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_DELETE_ID_CHARS),
        min_length=1,
        max_length=MAX_DELETE_IDS,
        help_text=f"Ids of the project's traces to delete (1 to {MAX_DELETE_IDS}).",
    )


class PublicTraceBulkDeleteResponseSerializer(serializers.Serializer):
    deleted = serializers.ListField(
        child=serializers.CharField(), help_text="Trace ids deleted by this call."
    )
    not_found = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Requested ids that are not live traces of the project (absent, "
            "already deleted or in another project)."
        ),
    )
    failed = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Only on a 207: ids whose ClickHouse tombstones could not be "
            "written; retry with just these ids. Ids in `deleted` are done."
        ),
    )


MAX_TAG_TRACE_IDS = MAX_DELETE_IDS
MAX_TAGS_PER_REQUEST = 64
MAX_TAG_CHARS = 200


class _TagNameField(serializers.CharField):
    """A tag name: a non-empty string. Numbers and objects are refused, not
    turned into strings."""

    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class PublicTraceTagsRequestSerializer(StrictInputSerializer):
    # No max_length: more than MAX_TAG_TRACE_IDS distinct ids answers 413.
    trace_ids = serializers.ListField(
        child=serializers.CharField(max_length=MAX_DELETE_ID_CHARS),
        min_length=1,
        help_text=(
            f"Ids of the project's traces to tag (1 to {MAX_TAG_TRACE_IDS} "
            "distinct ids; more answers 413)."
        ),
    )
    add = serializers.ListField(
        child=_TagNameField(max_length=MAX_TAG_CHARS),
        required=False,
        help_text="Tags to add to every listed trace.",
    )
    remove = serializers.ListField(
        child=_TagNameField(max_length=MAX_TAG_CHARS),
        required=False,
        help_text="Tags to remove from every listed trace.",
    )

    def validate(self, attrs):
        add = list(dict.fromkeys(attrs.get("add") or []))
        remove = list(dict.fromkeys(attrs.get("remove") or []))
        if not add and not remove:
            raise serializers.ValidationError("Send at least one tag in add or remove.")
        if len(add) + len(remove) > MAX_TAGS_PER_REQUEST:
            raise serializers.ValidationError(
                f"Send at most {MAX_TAGS_PER_REQUEST} tags in add and remove together."
            )
        return {**attrs, "add": add, "remove": remove}


class PublicTraceTagsResponseSerializer(serializers.Serializer):
    updated = serializers.ListField(
        child=serializers.CharField(), help_text="Trace ids whose tags changed."
    )
    unchanged = serializers.ListField(
        child=serializers.CharField(),
        help_text="Trace ids whose tags were already as asked.",
    )
    not_found = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Requested ids that are not live traces of the project (absent, "
            "deleted or in another project)."
        ),
    )
    failed = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text=(
            "Only on a 207: ids whose ClickHouse tag write could not be done; "
            "retry with just these ids."
        ),
    )


MAX_EXPORT_DAYS = 31
EXPORT_FORMATS = ("csv", "parquet")
EXPORT_STATUSES = ("queued", "running", "completed", "failed")


def _export_request_serializer():
    # ``from`` is a Python keyword, so the fields are declared by name.
    attrs = {
        "from": serializers.DateTimeField(
            help_text="Inclusive start of the window on the trace's start time, "
            "the start time of its root span (UTC). Required.",
        ),
        "to": serializers.DateTimeField(
            help_text="Exclusive end of the window on the root span's start time "
            f"(UTC). Required. The window may span at most {MAX_EXPORT_DAYS} days.",
        ),
        "format": serializers.ChoiceField(
            choices=EXPORT_FORMATS,
            default="csv",
            help_text="File format of the export.",
        ),
        "fields": serializers.ListField(
            child=serializers.CharField(max_length=512),
            required=False,
            default=list,
            max_length=1000,
            help_text="Columns to export, by the ids the Observe export "
            "offers; every column when left out or empty.",
        ),
        "compression": serializers.ChoiceField(
            choices=("none", "gzip"),
            default="none",
            help_text="Compression of the exported file: `gzip` wraps the "
            "whole file. A `parquet` export carries its own column "
            "compression, so it takes `none` only.",
        ),
    }

    def validate(self, attrs):
        if attrs["format"] == "parquet" and attrs["compression"] != "none":
            raise serializers.ValidationError(
                {
                    "compression": [
                        "Parquet files are already compressed; use compression "
                        "none with format parquet, or format csv for gzip."
                    ]
                }
            )
        start, end = attrs["from"], attrs["to"]
        if start >= end:
            raise serializers.ValidationError({"to": ["to must be after from."]})
        if end - start > timedelta(days=MAX_EXPORT_DAYS):
            raise serializers.ValidationError(
                {"to": [f"The window may span at most {MAX_EXPORT_DAYS} days."]}
            )
        return attrs

    attrs["validate"] = validate
    return type("_ExportRequest", (StrictInputSerializer,), attrs)


class PublicExportRequestSerializer(_export_request_serializer()):
    pass


class PublicExportStartResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Id of the export; poll it with this.")
    status = serializers.ChoiceField(choices=EXPORT_STATUSES)


class PublicExportStatusSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=EXPORT_STATUSES)
    created_at = serializers.DateTimeField(help_text="When the export was started.")
    finished_at = serializers.DateTimeField(allow_null=True)
    row_count = serializers.IntegerField(
        help_text="Rows written so far (final when completed)."
    )
    download_url = serializers.CharField(
        allow_null=True,
        help_text="Short-lived URL of the file; only when completed.",
    )
    error = serializers.CharField(
        allow_null=True,
        help_text="A fixed message; when the export failed, or when it completed "
        "and its file is unavailable (start a new export).",
    )
    fields = serializers.ListField(
        child=serializers.CharField(),
        help_text="The columns the export was started with; empty means every column.",
    )
    compression = serializers.ChoiceField(
        choices=("none", "gzip"),
        help_text="The compression the export was started with.",
    )


class PublicSessionDeleteRequestSerializer(StrictInputSerializer):
    confirm = serializers.BooleanField(
        help_text=(
            "Must be true. Deleting a whole session cannot be undone, so the "
            "call is refused unless it says so."
        ),
    )


class PublicSessionDeleteResponseSerializer(serializers.Serializer):
    deleted = serializers.IntegerField(
        help_text="Number of the session's traces deleted by this call."
    )
    failed = serializers.ListField(
        child=serializers.CharField(),
        help_text=(
            "Trace ids whose ClickHouse tombstones could not be written; "
            "they are still live. Retry the call to delete them."
        ),
    )


# ---------------------------------------------------------------------------
# projects (``/public/v1/projects/``)
# ---------------------------------------------------------------------------


class PublicProjectListQuerySerializer(StrictInputSerializer):
    limit = serializers.IntegerField(
        required=False,
        default=DEFAULT_PROJECTS_LIMIT,
        min_value=1,
        max_value=MAX_PROJECTS_LIMIT,
        help_text=f"Page size (1-{MAX_PROJECTS_LIMIT}).",
    )
    cursor = serializers.CharField(
        required=False,
        allow_blank=False,
        max_length=8192,
        help_text="Opaque next_cursor from the previous page of the same query.",
    )


class PublicProjectSerializer(serializers.Serializer):
    id = serializers.UUIDField(help_text="Project id, as used in the project routes.")
    name = serializers.CharField()
    trace_type = serializers.CharField(help_text="Project type: observe or experiment.")
    created_at = serializers.DateTimeField(
        help_text="When the project was created (UTC)."
    )


class PublicProjectListResponseSerializer(_PageFields):
    data = PublicProjectSerializer(many=True)
