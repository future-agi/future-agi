"""Request and response shapes of the Topics conversation map (E33,
GET /tracer/topics/map/).

The response is drawn as it is, in snake_case. Dict-valued fields whose keys
are data (attributes, links, outcome counts, flags) are JSON fields."""

import json

from rest_framework import serializers

from tracer.serializers.filters import SessionFilterListField

MAX_POINTS = 6000
MIN_POINTS = 100


class TopicMapQuerySerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64, default="want")
    # The 14 days drawn end at `end` (now when left out).
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    # The hub's filters as a URL-encoded JSON list in the Observe wire format.
    filters = serializers.CharField(required=False, allow_blank=True)
    # The topic a topic page focuses on.
    topic_id = serializers.UUIDField(required=False, allow_null=True)
    max_points = serializers.IntegerField(
        default=MAX_POINTS, min_value=MIN_POINTS, max_value=MAX_POINTS
    )
    compare = serializers.IntegerField(default=0, min_value=0, max_value=1)

    def validate_filters(self, value):
        if value in (None, ""):
            return []
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            raise serializers.ValidationError("filters must be a JSON list") from None
        if not isinstance(parsed, list):
            raise serializers.ValidationError("filters must be a JSON list")
        try:
            return SessionFilterListField().run_validation(parsed)
        except serializers.ValidationError:
            raise serializers.ValidationError("filters must be a JSON list") from None


# ─── Response ────────────────────────────────────────────────────────────────
class TopicMapUnitLabelSerializer(serializers.Serializer):
    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class TopicMapPointSerializer(serializers.Serializer):
    id = serializers.CharField()
    x = serializers.FloatField()
    y = serializers.FloatField()
    z = serializers.FloatField()
    cluster_id = serializers.CharField()
    topic_id = serializers.CharField(allow_null=True)
    outcome = serializers.CharField()
    feeling = serializers.CharField(allow_blank=True)
    day = serializers.IntegerField()
    # The unit's own start date (ISO, UTC); its day of the 14 can hold two.
    date = serializers.CharField(allow_null=True, required=False)
    placed = serializers.BooleanField()
    attrs = serializers.JSONField()
    summary = serializers.CharField(allow_blank=True)
    sessions = serializers.FloatField()
    lobe_id = serializers.CharField(allow_null=True)
    sub_topic_id = serializers.CharField(allow_null=True)
    edge = serializers.BooleanField()
    matches = serializers.BooleanField()
    links = serializers.JSONField()


class TopicMapLobeSerializer(serializers.Serializer):
    # Lobes come from map_lobes (map-4); only the id and name are certain.
    id = serializers.CharField()
    name = serializers.CharField()
    centroid = serializers.ListField(child=serializers.FloatField(), required=False)
    radius = serializers.FloatField(required=False)
    size = serializers.IntegerField(required=False)
    dots = serializers.IntegerField(required=False)
    outcome_mix = serializers.JSONField(required=False)
    top_attrs = serializers.JSONField(required=False)
    since_day = serializers.IntegerField(allow_null=True, required=False)
    # The first unit's own date (ISO) on since_day: what "since" names.
    since_date = serializers.CharField(allow_null=True, required=False)
    why = serializers.CharField(allow_blank=True, allow_null=True, required=False)
    # Additive (map-4): a part that is most of its group, a scattered part,
    # and the rule that found it.
    whole = serializers.BooleanField(required=False)
    whole_share = serializers.FloatField(required=False, allow_null=True)
    scattered = serializers.BooleanField(required=False)
    rule = serializers.JSONField(required=False, allow_null=True)


class TopicMapPartSerializer(serializers.Serializer):
    id = serializers.CharField()
    topic_id = serializers.CharField(allow_null=True)
    name = serializers.CharField()
    centroid = serializers.ListField(child=serializers.FloatField())
    radius = serializers.FloatField()
    dots = serializers.IntegerField()
    share = serializers.FloatField()


class TopicMapMergeIntoSerializer(serializers.Serializer):
    topic_id = serializers.CharField()
    name = serializers.CharField()


class TopicMapEmergingSerializer(serializers.Serializer):
    review_id = serializers.CharField()
    first_seen = serializers.CharField(allow_null=True)
    sessions = serializers.IntegerField()
    daily = serializers.ListField(child=serializers.IntegerField())
    merge_into = TopicMapMergeIntoSerializer(allow_null=True)


class TopicMapLinkSerializer(serializers.Serializer):
    lens = serializers.CharField()
    cluster_id = serializers.CharField()
    name = serializers.CharField()
    share = serializers.FloatField()


class TopicMapSubtopicSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    sessions = serializers.IntegerField()


class TopicMapClusterSerializer(serializers.Serializer):
    id = serializers.CharField()
    kind = serializers.ChoiceField(
        choices=["topic", "other", "emerging", "added", "behaviour", "feeling"]
    )
    topic_id = serializers.CharField(allow_null=True)
    name = serializers.CharField()
    short_name = serializers.CharField()
    centroid = serializers.ListField(child=serializers.FloatField())
    radius = serializers.FloatField()
    size = serializers.IntegerField()
    prev_size = serializers.IntegerField()
    share = serializers.FloatField()
    dots = serializers.IntegerField()
    outcome_mix = serializers.JSONField()
    flags = serializers.JSONField()
    since = serializers.CharField(allow_null=True)
    emerging = TopicMapEmergingSerializer(allow_null=True)
    lobes = TopicMapLobeSerializer(many=True)
    neighbors = serializers.ListField(child=serializers.CharField())
    region = serializers.CharField(allow_null=True)
    links = TopicMapLinkSerializer(many=True)
    merged_into = serializers.CharField(allow_null=True)
    color_index = serializers.IntegerField(allow_null=True)
    # Additive: the top 3 want topics inside a feeling (lens feel only).
    parts = TopicMapPartSerializer(many=True, required=False)
    # Additive: the focus topic's subtopics when topic_id is sent.
    subtopics = TopicMapSubtopicSerializer(many=True, required=False)
    # Additive: how many of the group's units failed with no error logged
    # (lens did only, where a group is painted for it).
    quiet = serializers.IntegerField(required=False)


class TopicMapHighlightSerializer(serializers.Serializer):
    # Highlights come from map_lobes (map-4).
    id = serializers.CharField()
    kind = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    cluster_id = serializers.CharField(allow_null=True, required=False)
    lobe_id = serializers.CharField(allow_null=True, required=False)
    # Additive (map-4).
    text = serializers.CharField(required=False, allow_blank=True)


class TopicMapReleaseSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    at = serializers.CharField()
    day = serializers.IntegerField(allow_null=True)


class TopicMapAnswerSerializer(serializers.Serializer):
    text = serializers.CharField(allow_blank=True)
    # The part of the text that is bad, drawn after a red marker.
    bad = serializers.CharField(allow_null=True, required=False)
    cluster_id = serializers.CharField(allow_null=True, required=False)


class TopicMapWindowSerializer(serializers.Serializer):
    this = serializers.ListField(child=serializers.IntegerField())
    last = serializers.ListField(child=serializers.IntegerField())


class TopicMapMetaSerializer(serializers.Serializer):
    lens = serializers.CharField()
    lens_label = serializers.CharField()
    unit = serializers.CharField()
    unit_label = TopicMapUnitLabelSerializer()
    # Additive: the outcome buckets in the project's words.
    outcome_labels = serializers.DictField(
        child=serializers.CharField(), required=False
    )
    sessions_per_point = serializers.IntegerField()
    min_dots = serializers.IntegerField()
    total = serializers.IntegerField()
    total_all = serializers.IntegerField()
    # Additive: "all sessions +65%", where every unit together moved by a tenth
    # or more against last week; null where they held.
    all_change = serializers.CharField(allow_null=True, required=False)
    days = serializers.ListField(child=serializers.CharField())
    # Additive: when the first of the days begins (each is 24 hours from it).
    starts_at = serializers.CharField(required=False)
    window = TopicMapWindowSerializer()
    releases = TopicMapReleaseSerializer(many=True)
    highlights = TopicMapHighlightSerializer(many=True)
    answer = TopicMapAnswerSerializer(allow_null=True)
    caption = serializers.CharField(allow_null=True)
    attr_keys = serializers.ListField(child=serializers.CharField())
    story_key = serializers.CharField(allow_null=True)
    # Additive: every story attribute, first first, and the value each one
    # tells the story in (keys are attribute keys).
    story_keys = serializers.ListField(child=serializers.CharField(), required=False)
    story_values = serializers.JSONField(required=False)
    filter_note = serializers.CharField(allow_null=True)
    matched = serializers.IntegerField(allow_null=True)
    state = serializers.ChoiceField(choices=["ok", "sorting", "no_layout"])
    sorting_pct = serializers.FloatField(allow_null=True)
    # Additive: a layout was asked for because none exists yet.
    layout_queued = serializers.BooleanField()
    # Additive: this is the last build, served while a newer one is being
    # built: read again in a few seconds, the newer one answers.
    refreshing = serializers.BooleanField(required=False)


class TopicMapBoundsSerializer(serializers.Serializer):
    min = serializers.ListField(child=serializers.FloatField())
    max = serializers.ListField(child=serializers.FloatField())


class TopicMapResultSerializer(serializers.Serializer):
    layout_version = serializers.CharField(allow_null=True)
    refreshed_at = serializers.CharField(allow_null=True)
    bounds = TopicMapBoundsSerializer(allow_null=True)
    meta = TopicMapMetaSerializer()
    points = TopicMapPointSerializer(many=True)
    clusters = TopicMapClusterSerializer(many=True)


class TopicMapResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicMapResultSerializer()
