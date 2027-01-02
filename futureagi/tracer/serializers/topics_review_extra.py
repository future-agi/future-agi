"""Request and response shapes of the review queue (E23, E24) as extended by
the Topics buildout, and of a suggestion's mini-map (E35).

The frozen ``tracer.serializers.topics`` keeps the original review shapes;
these subclass them, so the old names stay importable for the tests and
views that use them."""

from rest_framework import serializers

from tracer.serializers.topics import (
    TopicReviewDecisionRequestSerializer,
    TopicReviewDecisionSerializer,
    TopicReviewItemSerializer,
)

# What a person can do with a possible new topic. ``reopen`` undoes an
# ignore or a merge within a day.
REVIEW_ACTIONS_V2 = ("accept", "merge", "ignore", "reopen")
# Whether accepting started sorting the last 30 days into the new topic.
RESORT_STATES = ("none", "queued")
MINI_POINT_CLASSES = ("bg", "island", "target")


# ─── E23 ─────────────────────────────────────────────────────────────────────
class TopicReviewItemV2Serializer(TopicReviewItemSerializer):
    description = serializers.CharField(allow_blank=True)
    # Whether the suggestion has a mini-map to draw (E35).
    mini_map = serializers.BooleanField()
    # The last day the 14 daily counts cover; null when they are not 14.
    daily_end = serializers.DateField(allow_null=True)


class TopicReviewListV2Serializer(serializers.Serializer):
    items = TopicReviewItemV2Serializer(many=True)


class TopicReviewListV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicReviewListV2Serializer()


# ─── E24 ─────────────────────────────────────────────────────────────────────
class TopicReviewDecisionV2RequestSerializer(TopicReviewDecisionRequestSerializer):
    action = serializers.ChoiceField(choices=REVIEW_ACTIONS_V2)
    # The topic to merge into.
    into = serializers.UUIDField(required=False, allow_null=True)
    # The accepted topic's name; the proposed one when left out.
    name = serializers.CharField(
        max_length=255, required=False, allow_null=True, allow_blank=True
    )

    def validate(self, attrs):
        if attrs["action"] == "merge" and not attrs.get("into"):
            raise serializers.ValidationError(
                {"into": "Choose the topic to merge into."}
            )
        return attrs


class TopicReviewDecisionV2Serializer(TopicReviewDecisionSerializer):
    # The accepted topic, or the one merged into; null when ignored or
    # reopened.
    topic_id = serializers.UUIDField(allow_null=True)
    taxonomy_version = serializers.IntegerField(allow_null=False)
    resort = serializers.ChoiceField(choices=RESORT_STATES)


class TopicReviewDecisionV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicReviewDecisionV2Serializer()


# ─── E35 ─────────────────────────────────────────────────────────────────────
class TopicMapMiniQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    review_id = serializers.UUIDField()


class TopicMapMiniPointSerializer(serializers.Serializer):
    x = serializers.FloatField()
    y = serializers.FloatField()
    cls = serializers.ChoiceField(choices=MINI_POINT_CLASSES)


class TopicMapMiniRingSerializer(serializers.Serializer):
    centroid = serializers.ListField(
        child=serializers.FloatField(), min_length=2, max_length=2
    )
    radius = serializers.FloatField()


class TopicMapMiniTargetSerializer(TopicMapMiniRingSerializer):
    topic_id = serializers.UUIDField()
    name = serializers.CharField()


class TopicMapMiniBoundsSerializer(serializers.Serializer):
    min = serializers.ListField(
        child=serializers.FloatField(), min_length=2, max_length=2
    )
    max = serializers.ListField(
        child=serializers.FloatField(), min_length=2, max_length=2
    )


class TopicMapMiniSerializer(serializers.Serializer):
    points = TopicMapMiniPointSerializer(many=True)
    island = TopicMapMiniRingSerializer(allow_null=True)
    target = TopicMapMiniTargetSerializer(allow_null=True)
    # "Sits next to <topic> · 1,180 sessions"; the map's accessible name.
    caption = serializers.CharField(allow_blank=True)
    bounds = TopicMapMiniBoundsSerializer(allow_null=True)


class TopicMapMiniResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicMapMiniSerializer()
