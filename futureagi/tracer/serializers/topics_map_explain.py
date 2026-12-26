"""Request and response shapes of the map's explain (E34,
POST /tracer/topics/map/explain/): what one group, failing part or lasso
selection on the conversation map means.

The response is the E34 shape of the buildout contract in snake_case, with
the outcome buckets resolved, partial, escalated, unresolved and unclear."""

from rest_framework import serializers

MAX_UNIT_IDS = 5000
ONE_TARGET = "Choose one group, failing part or selection."
WINDOW_CHOICES = ("this", "last", "both")
CHIP_CHOICES = ("New", "No tool", "New group", "Sorting", "Map only", "Hidden")


# ─── Request ─────────────────────────────────────────────────────────────────
class TopicMapExplainTargetSerializer(serializers.Serializer):
    cluster_id = serializers.CharField(max_length=128, required=False)
    lobe_id = serializers.CharField(max_length=160, required=False)
    unit_ids = serializers.ListField(
        child=serializers.CharField(max_length=128),
        min_length=1,
        max_length=MAX_UNIT_IDS,
        required=False,
    )

    def validate(self, attrs):
        given = [key for key in ("cluster_id", "lobe_id", "unit_ids") if key in attrs]
        if len(given) != 1:
            raise serializers.ValidationError(ONE_TARGET)
        if "unit_ids" in attrs:
            seen, kept = set(), []
            for unit_id in attrs["unit_ids"]:
                if unit_id in seen:
                    continue
                seen.add(unit_id)
                kept.append(unit_id)
            attrs["unit_ids"] = kept
        return attrs


class TopicMapExplainRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    lens = serializers.CharField(max_length=64, default="want")
    # The layout the panel was drawn from; it keys the cache only.
    layout_version = serializers.CharField(
        max_length=64, required=False, allow_blank=True
    )
    target = TopicMapExplainTargetSerializer()
    window = serializers.ChoiceField(choices=WINDOW_CHOICES, default="this")


# ─── Response ────────────────────────────────────────────────────────────────
class MapKeywordSerializer(serializers.Serializer):
    term = serializers.CharField()
    here = serializers.FloatField()
    rest = serializers.FloatField()
    lift = serializers.FloatField()


class MapStandsOutSerializer(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    v = serializers.CharField()
    v_label = serializers.CharField()
    share = serializers.FloatField()
    rest = serializers.FloatField()
    lift = serializers.FloatField()
    bad_here = serializers.FloatField(allow_null=True)
    bad_rest = serializers.FloatField(allow_null=True)
    kind = serializers.ChoiceField(choices=("more", "fails"))


class MapOutcomeMixSerializer(serializers.Serializer):
    resolved = serializers.IntegerField()
    partial = serializers.IntegerField()  # type: ignore[assignment]  # the API field is named partial, as BaseSerializer's own
    escalated = serializers.IntegerField()
    unresolved = serializers.IntegerField()
    unclear = serializers.IntegerField()


class MapChangeSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    dir = serializers.ChoiceField(choices=("up", "down", "new"), allow_null=True)


class MapWhenSerializer(serializers.Serializer):
    first_day = serializers.IntegerField()
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own


class MapExampleSerializer(serializers.Serializer):
    unit_id = serializers.CharField(allow_blank=True)
    summary = serializers.CharField(allow_blank=True)
    outcome = serializers.CharField()
    day = serializers.IntegerField()
    day_label = serializers.CharField(allow_blank=True)


class MapClusterRefSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)


class MapEdgeSerializer(MapExampleSerializer):
    closer_to = MapClusterRefSerializer(allow_null=True)
    # Additive (F216): why this member is odd, e.g. "Sits nearer Billing".
    reason = serializers.CharField(required=False, allow_null=True, allow_blank=True)


class MapDiffSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    here = serializers.CharField()
    there = serializers.CharField()


class MapNeighbourSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    # At most 2: the unresolved share, then the top "stands out" value.
    diff = MapDiffSerializer(many=True)
    keywords = serializers.ListField(child=serializers.CharField())


class MapLinkSerializer(serializers.Serializer):
    lens = serializers.CharField()
    cluster_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    share = serializers.FloatField()


class MapLobeRefSerializer(serializers.Serializer):
    lobe_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    why = serializers.CharField(allow_blank=True)


class MapClusterShareSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    share = serializers.FloatField()


class MapTopicRouteSerializer(serializers.Serializer):
    lens = serializers.CharField()
    topic_id = serializers.CharField()


class MapWhyQuerySerializer(serializers.Serializer):
    metric = serializers.CharField()
    topic_id = serializers.CharField()
    lens = serializers.CharField()


class MapSplitPartSerializer(serializers.Serializer):
    name = serializers.CharField(allow_blank=True)
    unit_ids = serializers.ListField(child=serializers.CharField())
    sessions = serializers.IntegerField()


class MapMergeTargetSerializer(serializers.Serializer):
    cluster_id = serializers.CharField()
    topic_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    suggested = serializers.BooleanField()


class MapActionsSerializer(serializers.Serializer):
    topic_route = MapTopicRouteSerializer(allow_null=True)
    why_query = MapWhyQuerySerializer(allow_null=True)
    can_rename = serializers.BooleanField()
    can_split = serializers.BooleanField()
    can_merge = serializers.BooleanField()
    split = MapSplitPartSerializer(many=True)
    merge_targets = MapMergeTargetSerializer(many=True)


class TopicMapExplainSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=("cluster", "lobe", "selection"))
    cluster_id = serializers.CharField(allow_null=True)
    lobe_id = serializers.CharField(allow_null=True)
    name = serializers.CharField(allow_blank=True)
    chip = serializers.ChoiceField(choices=CHIP_CHOICES, allow_null=True)
    definition = serializers.CharField(allow_blank=True)
    sessions = serializers.IntegerField()
    dots = serializers.IntegerField()
    share = serializers.FloatField()
    change = MapChangeSerializer(allow_null=True)
    keywords = MapKeywordSerializer(many=True)
    stands_out = MapStandsOutSerializer(many=True)
    outcome_mix = MapOutcomeMixSerializer()
    bad_share = serializers.FloatField()
    bad_label = serializers.CharField()
    when = MapWhenSerializer(allow_null=True)
    typical = MapExampleSerializer(many=True)
    edge_cases = MapEdgeSerializer(many=True)
    neighbors = MapNeighbourSerializer(many=True)
    links = MapLinkSerializer(many=True)
    lobe = MapLobeRefSerializer(allow_null=True)
    clusters = MapClusterShareSerializer(many=True)
    actions = MapActionsSerializer()
    suggested_name = serializers.CharField(allow_blank=True)
    text = serializers.CharField(allow_blank=True)


class TopicMapExplainResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicMapExplainSerializer()
