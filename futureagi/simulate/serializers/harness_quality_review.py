from rest_framework import serializers

from simulate.models.harness_named_suites import MAX_SCENARIO_KEY_LENGTH
from simulate.models.harness_quality_review import (
    MAX_BULK_QUALITY_REVIEW_KEYS,
    MAX_QUALITY_REVIEW_NOTE_LENGTH,
    QualityReviewStatus,
)
from tfc.utils.api_serializers import StrictInputSerializer


class HarnessScenarioActorRefSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class HarnessQualityReviewActorSerializer(HarnessScenarioActorRefSerializer):
    pass


class HarnessScenarioQualityReviewSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=QualityReviewStatus.choices)
    note = serializers.CharField(allow_blank=True)
    reviewed_by = HarnessQualityReviewActorSerializer(allow_null=True)
    reviewed_at = serializers.DateTimeField(allow_null=True)
    stale = serializers.BooleanField()

    class Meta:
        # A scenario row's quality_review is null until someone reviews it.
        swagger_schema_fields = {"x-nullable": True}


class HarnessQualityReviewCountsSerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0)
    unreviewed = serializers.IntegerField(min_value=0)
    looks_good = serializers.IntegerField(min_value=0)
    flagged = serializers.IntegerField(min_value=0)
    set_aside = serializers.IntegerField(min_value=0)
    stale = serializers.IntegerField(min_value=0)


class HarnessScenarioQualityReviewWriteSerializer(StrictInputSerializer):
    status = serializers.ChoiceField(choices=QualityReviewStatus.choices)
    note = serializers.CharField(
        max_length=MAX_QUALITY_REVIEW_NOTE_LENGTH,
        required=False,
        allow_blank=True,
    )


class HarnessScenarioQualityReviewResultSerializer(serializers.Serializer):
    scenario_key = serializers.CharField()
    quality_review = HarnessScenarioQualityReviewSerializer()


class HarnessScenarioQualityReviewBulkSerializer(StrictInputSerializer):
    scenario_keys = serializers.ListField(
        child=serializers.CharField(max_length=MAX_SCENARIO_KEY_LENGTH),
        min_length=1,
        max_length=MAX_BULK_QUALITY_REVIEW_KEYS,
    )
    status = serializers.ChoiceField(choices=QualityReviewStatus.choices)
    note = serializers.CharField(
        max_length=MAX_QUALITY_REVIEW_NOTE_LENGTH,
        required=False,
        allow_blank=True,
    )


class HarnessScenarioQualityReviewBulkResultSerializer(serializers.Serializer):
    reviews = HarnessScenarioQualityReviewResultSerializer(many=True)
