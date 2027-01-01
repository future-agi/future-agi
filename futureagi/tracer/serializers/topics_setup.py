"""Request and response shapes of Topics setup, settings and new lenses
(E01-E06, E30, E32), as subclasses of the frozen shapes in
``tracer.serializers.topics``. The frozen names stay importable there."""

from rest_framework import serializers

from tracer.models.topics import TopicConfigStatus
from tracer.serializers.topics import (
    BUILTIN_LENSES,
    LENS_MODES,
    MAX_LENS_LABELS,
    MAX_LENSES,
    SETUP_SAMPLE_SIZE,
    TopicConfigSerializer,
    TopicConfigUpdateSerializer,
    TopicCoverageSerializer,
    TopicCreditsSerializer,
    TopicEstimateSerializer,
    TopicLensCreateRequestSerializer,
    TopicLensInputSerializer,
    TopicLensSerializer,
    TopicSetupPreviewSerializer,
    custom_lens_answers,
)

UNITS = ("sessions", "traces")
READING_MODELS = ("fast", "balanced", "thorough")
READING_MODES = ("model", "basic")
PREVIEW_KINDS = ("setup", "lens")
# The lens the map reads; it is never stored or sent by a person.
MAP_ONLY_LENS = "did"
LENS_FROM_KINDS = ("ask",)


# ─── E01 / E02 config ────────────────────────────────────────────────────────
class TopicSortingSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SetupTopicSorting"

    done = serializers.IntegerField()
    total = serializers.IntegerField(allow_null=True)
    pct = serializers.FloatField(allow_null=True)


class TopicLensV2Serializer(TopicLensSerializer):
    enabled = serializers.BooleanField()
    map_only = serializers.BooleanField()
    # Set while a new lens's sessions are still being sorted.
    sorting = TopicSortingSerializer(allow_null=True)
    # The lens's sorting stopped before it finished.
    failed = serializers.BooleanField(required=False)


class TopicCoverageV2Serializer(TopicCoverageSerializer):
    sorting = TopicSortingSerializer(allow_null=True)


class TopicCreditsV2Serializer(TopicCreditsSerializer):
    week_estimate = serializers.FloatField(allow_null=True)
    cap = serializers.FloatField(allow_null=True)
    used = serializers.FloatField(allow_null=True)
    paused = serializers.BooleanField()
    # False on self-hosted and OSS: every credit number is hidden.
    billed = serializers.BooleanField()


class TopicUnitLabelSerializer(serializers.Serializer):
    class Meta:
        ref_name = "SetupTopicUnitLabel"

    one = serializers.CharField()
    many = serializers.CharField()  # type: ignore[assignment]  # the API field is named many, as BaseSerializer's own


class TopicBackfillSerializer(serializers.Serializer):
    done = serializers.IntegerField()
    total = serializers.IntegerField(allow_null=True)
    # Whether the first sort stops at the most sessions it reads, this week's
    # first, rather than at the end of the 30 days.
    capped = serializers.BooleanField()
    started_at = serializers.CharField(allow_null=True, allow_blank=True)


class TopicPipelineSerializer(serializers.Serializer):
    last_refit_at = serializers.DateTimeField(allow_null=True)
    next_refit_at = serializers.DateTimeField()
    embed_model = serializers.CharField(allow_blank=True)


class TopicConfigV2Serializer(TopicConfigSerializer):
    paused_reason = serializers.CharField(allow_blank=True)
    unit = serializers.ChoiceField(choices=UNITS)
    unit_label = TopicUnitLabelSerializer()
    environment = serializers.CharField(allow_blank=True)
    reading_model = serializers.ChoiceField(choices=READING_MODELS)
    # How the newest sessions were read. basic_only is the saved choice: with
    # it off they are still read without a model while none can be used.
    reading_mode = serializers.ChoiceField(choices=READING_MODES)
    basic_only = serializers.BooleanField()
    # What the project says its agent does; empty when it was not said.
    agent_description = serializers.CharField(allow_blank=True)
    backfill = TopicBackfillSerializer(allow_null=True)
    topics_per_lens = serializers.DictField(child=serializers.IntegerField())
    pipeline = TopicPipelineSerializer()
    lenses = TopicLensV2Serializer(many=True)
    coverage = TopicCoverageV2Serializer()
    credits = TopicCreditsV2Serializer()


class TopicConfigV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicConfigV2Serializer()


class TopicLensInputV2Serializer(TopicLensInputSerializer):
    """A lens entry of a PUT, which may also turn the lens off."""

    enabled = serializers.BooleanField(required=False, default=True)

    def validate(self, attrs):
        if attrs.get("id") == MAP_ONLY_LENS:
            # GET lists the map-only lens while the map is on; sent back, it
            # is left out (``TopicConfigUpdateV2Serializer.validate_lenses``)
            # and never stored.
            return {"id": MAP_ONLY_LENS, "enabled": True}
        result = super().validate(attrs)
        result["enabled"] = bool(attrs.get("enabled", True))
        return result


class TopicConfigUpdateV2Serializer(TopicConfigUpdateSerializer):
    # One more than MAX_LENSES: the map-only lens GET may list comes back.
    lenses = TopicLensInputV2Serializer(  # type: ignore[call-arg]  # forwarded to ListSerializer; stubs omit it
        many=True, required=False, min_length=1, max_length=MAX_LENSES + 1
    )
    # Only while Topics is off.
    unit = serializers.ChoiceField(choices=UNITS, required=False)
    # Empty: every environment.
    environment = serializers.CharField(max_length=32, required=False, allow_blank=True)
    reading_model = serializers.ChoiceField(choices=READING_MODELS, required=False)
    reading_mode = serializers.ChoiceField(choices=READING_MODES, required=False)
    # What the agent does, as long as a report's: given with each session the
    # model reads. Empty: not said.
    agent_description = serializers.CharField(
        max_length=500, required=False, allow_blank=True
    )
    # Monthly Topics credits for this project; null: no Topics-only cap.
    credit_cap = serializers.FloatField(required=False, allow_null=True, min_value=0)

    def validate_lenses(self, value):
        value = [lens for lens in value if lens.get("id") != MAP_ONLY_LENS]
        if not value:
            raise serializers.ValidationError("Keep at least one grouping on.")
        if len(value) > MAX_LENSES:
            raise serializers.ValidationError(
                f"A project can have up to {MAX_LENSES} groupings."
            )
        value = super().validate_lenses(value)
        if not any(lens.get("enabled", True) for lens in value):
            raise serializers.ValidationError("Keep at least one grouping on.")
        return value

    def validate_environment(self, value):
        return value.strip()


# ─── E03 / E04 setup preview ─────────────────────────────────────────────────
class TopicDailyCountSerializer(serializers.Serializer):
    date = serializers.CharField()
    sessions = serializers.IntegerField()


class TopicFirstFindingSerializer(serializers.Serializer):
    lens = serializers.CharField()
    name = serializers.CharField()
    sessions = serializers.IntegerField()
    share = serializers.FloatField()
    text = serializers.CharField()


class TopicEstimateV2Serializer(TopicEstimateSerializer):
    credits_per_week = serializers.FloatField(allow_null=True)
    credits_30_days = serializers.FloatField(allow_null=True)


class TopicSetupPreviewV2Serializer(TopicSetupPreviewSerializer):
    kind = serializers.ChoiceField(choices=PREVIEW_KINDS)
    # Units per day over the last 30 days, oldest first; [] until filled.
    daily = TopicDailyCountSerializer(many=True)
    # False when the sample was read without a model (the free preview): the
    # outcomes then say nothing of how a session ended.
    judged = serializers.BooleanField()
    first_finding = TopicFirstFindingSerializer(allow_null=True)
    estimate = TopicEstimateV2Serializer()
    # On a failed preview only, why as a code: "no_model" when the models
    # refuse this install, "no_values" when no unit read holds the
    # attribute a grouping splits by: trying again won't help either.
    error_code = serializers.CharField(required=False, allow_blank=True)


class TopicSetupPreviewV2ResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSetupPreviewV2Serializer()


# ─── E05 / E06 enable and disable ────────────────────────────────────────────
class TopicSetupEnableRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    # The setup preview the user saw; its sample is sorted first.
    preview_id = serializers.UUIDField(required=False, allow_null=True)
    confirm = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if not attrs.get("confirm"):
            raise serializers.ValidationError({"confirm": "Confirm to turn on Topics."})
        return attrs


class TopicProgressSerializer(serializers.Serializer):
    done = serializers.IntegerField()
    total = serializers.IntegerField(allow_null=True)


class TopicSetupEnableResultSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=TopicConfigStatus.choices)
    progress = TopicProgressSerializer()
    workflow_id = serializers.CharField(allow_blank=True)


class TopicSetupEnableResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSetupEnableResultSerializer()


class TopicSetupDisableRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()


class TopicSetupDisableResultSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=TopicConfigStatus.choices)


class TopicSetupDisableResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TopicSetupDisableResultSerializer()


# ─── E30 / E32 lenses ────────────────────────────────────────────────────────
class TopicLensFromSerializer(serializers.Serializer):
    """Where a new lens came from: an Ask question's categories."""

    kind = serializers.ChoiceField(choices=LENS_FROM_KINDS)
    task_id = serializers.UUIDField()
    config_id = serializers.UUIDField(required=False, allow_null=True)

    def validate(self, attrs):
        config_id = attrs.get("config_id")
        return {
            "kind": attrs["kind"],
            "task_id": str(attrs["task_id"]),
            "config_id": str(config_id) if config_id else None,
        }


def lens_attribute(attrs) -> str:
    """The attribute a grouping is split by, checked: one Split by can split
    whose values are read back, on a grouping that finds its own groups (a
    list grouping sorts by its labels instead). "" for none."""
    from tracer.services.topics import lens_attribute as attribute_lens

    key = (attrs.get("attribute") or "").strip()
    if not key:
        return ""
    if not attribute_lens.readable(key):
        raise serializers.ValidationError(
            {"attribute": "This attribute can't split a grouping."}
        )
    if (attrs.get("mode") or "auto") != "auto":
        raise serializers.ValidationError(
            {"attribute": "A grouping by your list isn't split by an attribute."}
        )
    return key


# The attribute key a grouping is split by (New grouping's attribute picks).
def _attribute_field():
    return serializers.CharField(max_length=255, required=False, allow_blank=True)


class TopicLensCreateV2RequestSerializer(TopicLensCreateRequestSerializer):
    def get_fields(self):
        # "from" is a Python keyword, so it can't be declared on the class.
        fields = super().get_fields()
        fields["from"] = TopicLensFromSerializer(required=False, allow_null=True)
        fields["attribute"] = _attribute_field()
        return fields

    def validate(self, attrs):
        result = super().validate(attrs)
        if attrs.get("from"):
            result["from"] = attrs["from"]
        attribute = lens_attribute(attrs)
        if attribute:
            result["attribute"] = attribute
        return result


class TopicLensGroupsPreviewRequestSerializer(serializers.Serializer):
    project_id = serializers.UUIDField()
    name = serializers.CharField(max_length=80)
    question = serializers.CharField(max_length=500)
    mode = serializers.ChoiceField(choices=LENS_MODES, required=False, default="auto")
    labels = serializers.ListField(
        child=serializers.CharField(max_length=60),
        required=False,
        max_length=MAX_LENS_LABELS,
    )
    sample_size = serializers.IntegerField(
        required=False,
        min_value=1,
        max_value=SETUP_SAMPLE_SIZE,
        default=SETUP_SAMPLE_SIZE,
    )

    def get_fields(self):
        fields = super().get_fields()
        fields["attribute"] = _attribute_field()
        return fields

    def validate(self, attrs):
        name = attrs["name"].strip()
        if not name:
            raise serializers.ValidationError({"name": "Name the grouping."})
        attribute = lens_attribute(attrs)
        return {
            "project_id": attrs["project_id"],
            "name": name,
            "sample_size": attrs["sample_size"],
            **custom_lens_answers(attrs),
            **({"attribute": attribute} if attribute else {}),
        }


__all__ = [
    "BUILTIN_LENSES",
    "MAP_ONLY_LENS",
    "READING_MODELS",
    "UNITS",
    "TopicConfigUpdateV2Serializer",
    "TopicConfigV2ResponseSerializer",
    "TopicConfigV2Serializer",
    "TopicLensCreateV2RequestSerializer",
    "TopicLensGroupsPreviewRequestSerializer",
    "TopicLensInputV2Serializer",
    "TopicSetupDisableRequestSerializer",
    "TopicSetupDisableResponseSerializer",
    "TopicSetupEnableRequestSerializer",
    "TopicSetupEnableResponseSerializer",
    "TopicSetupPreviewV2ResponseSerializer",
    "TopicSetupPreviewV2Serializer",
]
