"""Request and response shapes of E29, tracking a topic: POST and GET
/tracer/topics/track/.

The frozen shapes in ``tracer.serializers.topics`` stay importable; these
subclasses add what the Reports bridge needs:

- POST takes ``force``: add a topic even when Topics already counts the same
  thing (``existing``).
- POST answers with ``existing`` (the topic that already counts it, and why)
  and ``near_duplicate`` (an open topic whose name looks close).
- GET lists the categories of one report already tracked as topics, for the
  "In Topics" marker on the report's table.
"""

from rest_framework import serializers

from tracer.models.topics import TopicStatus
from tracer.serializers.topics import (
    TopicTrackRequestSerializer,
    TopicTrackResultSerializer,
)

# Why an existing topic was returned instead of a new one.
EXISTING_REASONS = ("same_source", "matches", "same_name")


class TopicTrackV2RequestSerializer(TopicTrackRequestSerializer):
    """E29 POST. ``from`` stays declared by the parent's ``get_fields``; an
    Ask answer may already be any label."""

    force = serializers.BooleanField(required=False, default=False)


class TopicTrackExistingSerializer(serializers.Serializer):
    """The topic that already counts what was asked to be tracked."""

    topic_id = serializers.UUIDField()
    name = serializers.CharField()
    lens = serializers.CharField()
    # Units sorted into it over the last 7 days; null when unknown.
    sessions_week = serializers.IntegerField(allow_null=True)
    reason = serializers.ChoiceField(choices=EXISTING_REASONS)


class TopicTrackNearDuplicateSerializer(serializers.Serializer):
    """An open topic of the lens whose name shares two or more words."""

    topic_id = serializers.UUIDField()
    name = serializers.CharField()


class TopicTrackV2ResultSerializer(TopicTrackResultSerializer):
    # Absent on the same-source path, which keeps the legacy three keys.
    existing = TopicTrackExistingSerializer(required=False, allow_null=True)
    near_duplicate = TopicTrackNearDuplicateSerializer(required=False, allow_null=True)


class TopicTrackV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicTrackV2ResultSerializer()


# ─── GET: what a report already tracks ───────────────────────────────────────
class TopicTrackedQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # The Insights report (its config) whose categories were tracked.
    config_id = serializers.UUIDField()
    # The Topics lens the report's categories go to: with it, the categories
    # an active topic of that lens already counts by name come back too.
    lens = serializers.CharField(required=False, max_length=64)


class TopicTrackedItemSerializer(serializers.Serializer):
    category_id = serializers.CharField()
    # The live topic: a merged topic is followed into the one it went into.
    topic_id = serializers.UUIDField()
    lens = serializers.CharField()
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=TopicStatus.choices)
    # Sessions are still being sorted into it.
    sorting = serializers.BooleanField()


class TopicTrackedMatchSerializer(serializers.Serializer):
    """A category of the report that an active topic already counts under
    the same name: the row's menu opens that topic instead of adding it."""

    category_id = serializers.CharField()
    topic_id = serializers.UUIDField()
    name = serializers.CharField()
    lens = serializers.CharField()
    reason = serializers.ChoiceField(choices=["same_name"])


class TopicTrackedResultSerializer(serializers.Serializer):
    tracked = TopicTrackedItemSerializer(many=True)
    # Only with a lens asked for; categories already tracked are left out.
    matches = TopicTrackedMatchSerializer(many=True, required=False)


class TopicTrackedResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicTrackedResultSerializer()
