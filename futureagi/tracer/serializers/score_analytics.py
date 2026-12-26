from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.utils import timezone
from rest_framework import serializers

from model_hub.models.choices import ScoreSource
from tracer.services.score_analytics import (
    DEFAULT_BINS,
    MAX_BINS,
    OBSERVE_SOURCE_TYPES,
    SCORE_ANALYTICS_MAX_DAYS,
)

DEFAULT_WINDOW_DAYS = 30


def validate_score_window(attrs):
    """Fills in the default range and refuses an empty or a too long one."""
    end = attrs.get("end_date") or timezone.now()
    start = attrs.get("start_date") or end - timedelta(days=DEFAULT_WINDOW_DAYS)
    if start >= end:
        raise serializers.ValidationError(
            {"end_date": "The end of the date range must be after its start."}
        )
    if end - start > timedelta(days=SCORE_ANALYTICS_MAX_DAYS):
        raise serializers.ValidationError(
            {
                "start_date": "Annotation scores cover at most "
                f"{SCORE_ANALYTICS_MAX_DAYS} days; narrow the date range."
            }
        )
    attrs["start_date"], attrs["end_date"] = start, end
    return attrs


class ScoreAnalyticsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    label_id = serializers.UUIDField(required=False)
    compare_label_id = serializers.UUIDField(required=False)
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)
    score_source = serializers.ChoiceField(
        choices=[source.value for source in ScoreSource], required=False
    )
    source_type = serializers.ChoiceField(
        choices=list(OBSERVE_SOURCE_TYPES), required=False
    )
    annotator_id = serializers.UUIDField(required=False)
    bins = serializers.IntegerField(
        required=False, min_value=1, max_value=MAX_BINS, default=DEFAULT_BINS
    )
    timezone = serializers.CharField(
        required=False,
        max_length=64,
        default="UTC",
        help_text=(
            "IANA time zone the days of the trend are in, for example "
            "Asia/Kolkata. UTC when left out."
        ),
    )

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            raise serializers.ValidationError("Unknown time zone.") from None
        return value

    def validate(self, attrs):
        attrs = validate_score_window(attrs)
        if attrs.get("compare_label_id") and not attrs.get("label_id"):
            raise serializers.ValidationError(
                {"label_id": "Pick a score before comparing it."}
            )
        if attrs.get("compare_label_id") and attrs.get("compare_label_id") == attrs.get(
            "label_id"
        ):
            raise serializers.ValidationError(
                {"compare_label_id": "Pick two different scores to compare."}
            )
        return attrs


class ScoreOverviewQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    start_date = serializers.DateTimeField(required=False)
    end_date = serializers.DateTimeField(required=False)
    score_source = serializers.ChoiceField(
        choices=[source.value for source in ScoreSource], required=False
    )
    source_type = serializers.ChoiceField(
        choices=list(OBSERVE_SOURCE_TYPES), required=False
    )
    annotator_id = serializers.UUIDField(required=False)

    def validate(self, attrs):
        return validate_score_window(attrs)


class ScoreAnalyticsLabelSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()


class ScoreAnalyticsWindowSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()


class ScoreItemCountsSerializer(serializers.Serializer):
    """How many different traces, spans and sessions some scores are about."""

    traces = serializers.IntegerField()
    spans = serializers.IntegerField()
    sessions = serializers.IntegerField()


class ScoreItemRefSerializer(serializers.Serializer):
    """What was scored. ``title`` is how the trace began, when it is known."""

    source_type = serializers.ChoiceField(choices=list(OBSERVE_SOURCE_TYPES))
    trace_id = serializers.CharField(allow_null=True)
    span_id = serializers.CharField(allow_null=True)
    session_id = serializers.CharField(allow_null=True)
    title = serializers.CharField(allow_null=True)


class ScoreHeadlineSerializer(serializers.Serializer):
    """The number read first: an average, or the share (0 to 1) of ``category``."""

    value = serializers.FloatField(allow_null=True)
    category = serializers.CharField(allow_null=True)


class ScoreBeforeSerializer(serializers.Serializer):
    n = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)


class ScoreChangeSerializer(serializers.Serializer):
    delta = serializers.FloatField()
    clear = serializers.BooleanField(
        help_text="Whether the change is larger than chance would explain."
    )
    better = serializers.BooleanField(
        allow_null=True,
        help_text="Null where no direction is known to be good, or none is clear.",
    )


class ScoreSourceCountSerializer(serializers.Serializer):
    score_source = serializers.CharField()
    n = serializers.IntegerField()


class ScoreAnalyticsBucketSerializer(serializers.Serializer):
    lower = serializers.FloatField()
    upper = serializers.FloatField()
    count = serializers.IntegerField()


class ScoreAnalyticsCategorySerializer(serializers.Serializer):
    value = serializers.CharField()
    count = serializers.IntegerField()


class ScoreAnalyticsDistributionSerializer(serializers.Serializer):
    label = ScoreAnalyticsLabelSerializer()  # type: ignore[assignment]  # shadows Field.label
    kind = serializers.ChoiceField(choices=["numeric", "categorical", "text"])
    n = serializers.IntegerField()
    mean = serializers.FloatField(allow_null=True)
    min = serializers.FloatField(allow_null=True)
    max = serializers.FloatField(allow_null=True)
    buckets = ScoreAnalyticsBucketSerializer(many=True)
    categories = ScoreAnalyticsCategorySerializer(many=True)
    categories_truncated = serializers.BooleanField()
    bucket_items = ScoreItemCountsSerializer(
        many=True, help_text="One entry per bucket, in the same order."
    )
    category_items = ScoreItemCountsSerializer(
        many=True, help_text="One entry per category, in the same order."
    )


class ScoreAnalyticsRatioSerializer(serializers.Serializer):
    value = serializers.CharField()
    ratio = serializers.FloatField()


class ScoreAnalyticsTrendPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    n = serializers.IntegerField()
    mean = serializers.FloatField(allow_null=True)
    ratios = ScoreAnalyticsRatioSerializer(many=True)
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()
    items = ScoreItemCountsSerializer()


class ScoreAnalyticsPointSerializer(serializers.Serializer):
    x = serializers.FloatField()
    y = serializers.FloatField()
    # One of the two: trace scores pair by trace, span scores by span.
    trace_id = serializers.CharField(allow_null=True)
    span_id = serializers.CharField(allow_null=True)


class ScoreAnalyticsPairSerializer(serializers.Serializer):
    a = serializers.CharField()
    b = serializers.CharField()
    # One of the two, as in a point.
    trace_id = serializers.CharField(allow_null=True)
    span_id = serializers.CharField(allow_null=True)


class ScoreAnalyticsAgreementSerializer(serializers.Serializer):
    label = ScoreAnalyticsLabelSerializer()  # type: ignore[assignment]  # shadows Field.label
    kind = serializers.ChoiceField(choices=["numeric", "categorical", "incompatible"])
    status = serializers.ChoiceField(
        choices=["ok", "insufficient_overlap", "incompatible"]
    )
    n = serializers.IntegerField()
    min_overlap = serializers.IntegerField()
    pearson = serializers.FloatField(allow_null=True)
    spearman = serializers.FloatField(allow_null=True)
    kappa = serializers.FloatField(allow_null=True)
    accuracy = serializers.FloatField(allow_null=True)
    labels = serializers.ListField(child=serializers.CharField())
    matrix = serializers.ListField(
        child=serializers.ListField(child=serializers.IntegerField())
    )
    points = ScoreAnalyticsPointSerializer(many=True)
    points_truncated = serializers.BooleanField()
    pairs = ScoreAnalyticsPairSerializer(
        many=True,
        help_text=(
            "Of two categorical scores: the items that have both, those on "
            "which they differ first."
        ),
    )


class ScoreGiverSerializer(serializers.Serializer):
    """One person, or all end users, API calls or imports together."""

    score_source = serializers.CharField()
    annotator_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_null=True)
    n = serializers.IntegerField()
    value = serializers.FloatField(allow_null=True)
    items = ScoreItemCountsSerializer()
    last_at = serializers.DateTimeField()


class ScoreReviewerAnswerSerializer(serializers.Serializer):
    annotator_id = serializers.CharField()
    name = serializers.CharField(allow_null=True)
    value = serializers.FloatField(allow_null=True)
    values = serializers.ListField(child=serializers.CharField())


class ScoreDifferenceSerializer(serializers.Serializer):
    item = ScoreItemRefSerializer()
    at = serializers.DateTimeField()
    gap = serializers.FloatField(allow_null=True)
    answers = ScoreReviewerAnswerSerializer(many=True)


class ScoreReviewersSerializer(serializers.Serializer):
    """How the people who scored the same things agree."""

    n = serializers.IntegerField()
    items = ScoreItemCountsSerializer()
    min_overlap = serializers.IntegerField()
    agreed = serializers.IntegerField()
    expected = serializers.FloatField(
        allow_null=True,
        help_text="How many would be the same if the answers were dealt at random.",
    )
    alpha = serializers.FloatField(allow_null=True, help_text="Krippendorff's alpha.")
    typical_gap = serializers.FloatField(allow_null=True)
    random_gap = serializers.FloatField(allow_null=True)
    differ = serializers.IntegerField()
    differences = ScoreDifferenceSerializer(many=True)


class ScoreWrittenSerializer(serializers.Serializer):
    """A written answer, or the comment left beside another answer."""

    text = serializers.CharField()
    value = serializers.FloatField(allow_null=True)
    values = serializers.ListField(child=serializers.CharField())
    score_source = serializers.CharField()
    name = serializers.CharField(allow_null=True)
    at = serializers.DateTimeField()
    item = ScoreItemRefSerializer()


class ScoreScaleSerializer(serializers.Serializer):
    """The lowest and highest answer the score allows, where it says so."""

    min = serializers.FloatField(allow_null=True)
    max = serializers.FloatField(allow_null=True)


class ScoreDetailsSerializer(serializers.Serializer):
    headline = ScoreHeadlineSerializer()
    scale = ScoreScaleSerializer()
    items = ScoreItemCountsSerializer()
    before = ScoreBeforeSerializer(allow_null=True)
    before_window = ScoreAnalyticsWindowSerializer()
    before_too_many = serializers.BooleanField()
    change = ScoreChangeSerializer(allow_null=True)
    people = ScoreGiverSerializer(many=True)
    people_total = serializers.IntegerField()
    reviewers = ScoreReviewersSerializer(allow_null=True)
    written = ScoreWrittenSerializer(many=True)
    last_at = serializers.DateTimeField(allow_null=True)


class ScoreAnalyticsResponseSerializer(serializers.Serializer):
    labels = ScoreAnalyticsLabelSerializer(many=True)
    labels_truncated = serializers.BooleanField()
    window = ScoreAnalyticsWindowSerializer()
    distribution = ScoreAnalyticsDistributionSerializer(allow_null=True)
    trend = ScoreAnalyticsTrendPointSerializer(many=True)
    trend_step = serializers.ChoiceField(choices=["day", "week"])
    agreement = ScoreAnalyticsAgreementSerializer(allow_null=True)
    details = ScoreDetailsSerializer(allow_null=True)


class ScoreSpreadBarSerializer(serializers.Serializer):
    """A bar of the small drawing: a category, or a range of numbers. Neither
    is set on the bar that holds the remaining categories."""

    value = serializers.CharField(allow_null=True)
    lower = serializers.FloatField(allow_null=True)
    upper = serializers.FloatField(allow_null=True)
    count = serializers.IntegerField()


class ScoreOverviewRowSerializer(serializers.Serializer):
    label = ScoreAnalyticsLabelSerializer()  # type: ignore[assignment]  # shadows Field.label
    kind = serializers.ChoiceField(choices=["numeric", "categorical", "text"])
    n = serializers.IntegerField()
    headline = ScoreHeadlineSerializer()
    latest = serializers.CharField(allow_null=True)
    scale = ScoreScaleSerializer()
    spread = ScoreSpreadBarSerializer(many=True)
    before = ScoreBeforeSerializer(allow_null=True)
    change = ScoreChangeSerializer(allow_null=True)
    people = serializers.IntegerField()
    sources = ScoreSourceCountSerializer(many=True)
    last_at = serializers.DateTimeField()


class ScoreOverviewResponseSerializer(serializers.Serializer):
    window = ScoreAnalyticsWindowSerializer()
    before_window = ScoreAnalyticsWindowSerializer()
    labels_truncated = serializers.BooleanField()
    n = serializers.IntegerField()
    items = ScoreItemCountsSerializer()
    people = serializers.IntegerField()
    sources = ScoreSourceCountSerializer(many=True)
    counted_from = serializers.DateTimeField(
        allow_null=True,
        help_text="Set when the range holds more scores than are read: the "
        "numbers cover those given from then on.",
    )
    before_counted = serializers.BooleanField()
    scores = ScoreOverviewRowSerializer(many=True)
    unscored = ScoreAnalyticsLabelSerializer(many=True)
    last_at = serializers.DateTimeField(allow_null=True)
