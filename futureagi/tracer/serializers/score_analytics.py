from datetime import timedelta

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


class _OffsetPreservingDateTimeField(serializers.DateTimeField):
    """Preserve an incoming aware offset instead of normalizing to default TZ."""

    def enforce_timezone(self, value):
        if timezone.is_aware(value):
            return value
        return super().enforce_timezone(value)


class ScoreAnalyticsQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    label_id = serializers.UUIDField(required=False)
    compare_label_id = serializers.UUIDField(required=False)
    start_date = _OffsetPreservingDateTimeField(required=False)
    end_date = _OffsetPreservingDateTimeField(required=False)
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

    def validate(self, attrs):
        end = attrs.get("end_date") or timezone.now()
        start = attrs.get("start_date") or end - timedelta(days=DEFAULT_WINDOW_DAYS)
        if start >= end:
            raise serializers.ValidationError(
                {"end_date": "The end of the date range must be after its start."}
            )
        if end - start > timedelta(days=SCORE_ANALYTICS_MAX_DAYS):
            raise serializers.ValidationError(
                {
                    "start_date": "Score analytics covers at most "
                    f"{SCORE_ANALYTICS_MAX_DAYS} days; narrow the date range."
                }
            )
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
        attrs["start_date"], attrs["end_date"] = start, end
        return attrs


class ScoreAnalyticsLabelSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    type = serializers.CharField()


class ScoreAnalyticsWindowSerializer(serializers.Serializer):
    start = serializers.DateTimeField()
    end = serializers.DateTimeField()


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


class ScoreAnalyticsRatioSerializer(serializers.Serializer):
    value = serializers.CharField()
    ratio = serializers.FloatField()


class ScoreAnalyticsTrendPointSerializer(serializers.Serializer):
    date = serializers.DateField()
    n = serializers.IntegerField()
    mean = serializers.FloatField(allow_null=True)
    ratios = ScoreAnalyticsRatioSerializer(many=True)


class ScoreAnalyticsPointSerializer(serializers.Serializer):
    x = serializers.FloatField()
    y = serializers.FloatField()
    # One of the two: trace scores pair by trace, span scores by span.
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


class ScoreAnalyticsResponseSerializer(serializers.Serializer):
    labels = ScoreAnalyticsLabelSerializer(many=True)
    labels_truncated = serializers.BooleanField()
    window = ScoreAnalyticsWindowSerializer()
    distribution = ScoreAnalyticsDistributionSerializer(allow_null=True)
    trend = ScoreAnalyticsTrendPointSerializer(many=True)
    agreement = ScoreAnalyticsAgreementSerializer(allow_null=True)
