from rest_framework import serializers

from common.utils.page_limits import PageSizeIntegerField
from tracer.models.project import Project
from tracer.serializers.filters import (
    OBSERVE_GRAPH_METRIC_STATISTIC_CHOICES,
    JsonValueField,
    MetricSortParamListField,
    ObserveGraphMetricConfigField,
    StrictInputSerializer,
    filter_list_query_param_field,
    skill_filter_list_field,
)
from tracer.serializers.usage_coverage import CostCoverageBucketSerializer
from tracer.utils.pii_custom_rules import CustomRuleError, validate_custom_rules
from tracer.services.user_filter_capabilities import validate_users_filter_capabilities
from tracer.utils.project_tags import TAGS_TOO_DEEP, tag_validation_error


def validate_project_move(instance, destination):
    """Do not carry previously stored span or trace fields into a redacting project."""
    if instance is None or destination is None or instance.project_id == destination.pk:
        return

    from tracer.utils.create_otel_span import project_pii_redaction_enabled

    if project_pii_redaction_enabled(destination):
        raise serializers.ValidationError(
            {"project": "Existing records cannot be moved into a redacting project."}
        )


class ProjectTagsField(JsonValueField):
    """A JSON value PostgreSQL jsonb can store, checked before it reaches the DB."""

    def to_internal_value(self, data):
        if self.binary or getattr(data, "is_json_string", False):
            # Form input is JSON text: decode it before checking the value.
            try:
                data = super().to_internal_value(data)
            except RecursionError:
                raise serializers.ValidationError(TAGS_TOO_DEEP) from None
            error = tag_validation_error(data)
        else:
            # Check first: DRF's own json.dumps check can run out of stack.
            error = tag_validation_error(data)
            if error is None:
                data = super().to_internal_value(data)
        if error:
            raise serializers.ValidationError(error)
        return data


class CustomPiiRulesField(serializers.ListField):
    """Up to 20 {name, regex, replacement} rules in the RE2 subset Go and Python share."""

    def __init__(self, **kwargs):
        super().__init__(child=serializers.JSONField(), **kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, list):
            raise serializers.ValidationError("Custom rules must be a list.")
        try:
            return validate_custom_rules(data)
        except CustomRuleError as exc:
            raise serializers.ValidationError(str(exc)) from None


PRIVACY_SETTING_KEYS = (
    "pii_redaction_enabled",
    "pii_redaction_mode",
    "pii_custom_rules",
    "media_offload_enabled",
)


class ProjectPrivacySettingsSerializer(serializers.Serializer):
    pii_redaction_enabled = serializers.BooleanField(required=False)
    pii_redaction_mode = serializers.ChoiceField(
        choices=("mask_pii", "hide_io"), required=False
    )
    pii_custom_rules = CustomPiiRulesField(required=False)
    media_offload_enabled = serializers.BooleanField(required=False)


class ProjectSerializer(serializers.ModelSerializer):
    config = JsonValueField(required=False, allow_null=True)
    session_config = JsonValueField(required=False, allow_null=True)
    tags = JsonValueField(required=False, allow_null=True)
    pii_redaction_enabled = serializers.BooleanField(required=False)
    pii_redaction_mode = serializers.ChoiceField(
        choices=("mask_pii", "hide_io"), required=False
    )
    pii_custom_rules = CustomPiiRulesField(required=False)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Non-object metadata (a list or string on older projects) is unconfigured.
        metadata = data.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        data["pii_redaction_enabled"] = bool(
            metadata.get("pii_redaction_enabled", False)
        )
        data["pii_redaction_mode"] = metadata.get("pii_redaction_mode", "mask_pii")
        rules = metadata.get("pii_custom_rules")
        data["pii_custom_rules"] = rules if isinstance(rules, list) else []
        return data

    def validate(self, attrs):
        attrs = super().validate(attrs)
        privacy = {
            key: attrs.pop(key)
            for key in PRIVACY_SETTING_KEYS
            if key in attrs
        }
        if privacy:
            # Flat privacy updates preserve metadata unless explicitly supplied.
            metadata = attrs.get("metadata", getattr(self.instance, "metadata", None))
            base = metadata if isinstance(metadata, dict) else {}
            attrs["metadata"] = {**base, **privacy}
        return attrs

    def validate_metadata(self, value):
        if value is None:
            return value
        if not isinstance(value, dict):
            raise serializers.ValidationError("Metadata must be an object.")
        privacy = ProjectPrivacySettingsSerializer(data=value)
        privacy.is_valid(raise_exception=True)
        return {**value, **privacy.validated_data}

    class Meta:
        model = Project
        fields = [
            "id",
            "model_type",
            "name",
            "trace_type",
            "metadata",
            "pii_redaction_enabled",
            "pii_redaction_mode",
            "pii_custom_rules",
            "organization",
            "workspace",
            "created_at",
            "updated_at",
            "config",
            "source",
            "session_config",
            "sampling_contact_attribute",
            "tags",
        ]
        read_only_fields = ["organization", "workspace"]


class LinkedAgentRefSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()


class ProjectDetailResultSerializer(ProjectSerializer):
    sampling_rate = serializers.FloatField()
    linked_agent = LinkedAgentRefSerializer(required=False, allow_null=True)
    has_traces = serializers.BooleanField(required=False, allow_null=True)

    class Meta(ProjectSerializer.Meta):
        fields = ProjectSerializer.Meta.fields + [
            "sampling_rate",
            "linked_agent",
            "has_traces",
        ]


class ProjectDetailQuerySerializer(StrictInputSerializer):
    """Query contract for ``GET /tracer/project/{id}/``."""

    include_has_traces = serializers.BooleanField(required=False, default=False)


class ProjectDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ProjectDetailResultSerializer()


class ProjectIdListItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    trace_type = serializers.CharField()


class ProjectIdListResultSerializer(serializers.Serializer):
    projects = ProjectIdListItemSerializer(many=True)


class ProjectIdListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ProjectIdListResultSerializer()


class ProjectListMetadataSerializer(serializers.Serializer):
    total_rows = serializers.IntegerField(min_value=0)
    page_number = serializers.IntegerField(min_value=0)
    page_size = serializers.IntegerField(min_value=1, max_value=100)
    total_pages = serializers.IntegerField(min_value=0)


class ProjectListItemSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    last_30_days_vol = serializers.IntegerField(min_value=0, allow_null=True)
    daily_volume = serializers.ListField(
        child=serializers.IntegerField(min_value=0), allow_null=True
    )
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()
    last_active = serializers.DateTimeField(allow_null=True)
    activity_query_complete = serializers.BooleanField()
    activity_error_code = serializers.CharField(allow_null=True)
    activity_query_exact = serializers.BooleanField()
    activity_query_provenance = serializers.CharField()
    run_count = serializers.IntegerField(min_value=0)
    issues = serializers.IntegerField(min_value=0)
    tags = serializers.ListField(child=serializers.CharField())
    linked_agent = LinkedAgentRefSerializer(required=False, allow_null=True)


class ProjectListResultSerializer(serializers.Serializer):
    metadata = ProjectListMetadataSerializer()
    table = ProjectListItemSerializer(many=True)


class ProjectListResponseSerializer(serializers.Serializer):
    """Wire contract for ``GET /tracer/project/list_projects/``."""

    status = serializers.BooleanField(default=True)
    result = ProjectListResultSerializer()


class ProjectTableRowSerializer(ProjectSerializer):
    """A ``GET /tracer/project/`` row: the project and its annotated counts."""

    trace_count = serializers.IntegerField()
    run_count = serializers.IntegerField()

    class Meta(ProjectSerializer.Meta):
        fields = ProjectSerializer.Meta.fields + ["trace_count", "run_count"]


class ProjectTableResultSerializer(serializers.Serializer):
    projects = ProjectTableRowSerializer(many=True, read_only=True)
    total_count = serializers.IntegerField()


class ProjectTableApiResponseSerializer(serializers.Serializer):
    """Wire contract for ``GET /tracer/project/`` (``ProjectView.list``)."""

    status = serializers.BooleanField(default=True)
    result = ProjectTableResultSerializer()

    class Meta:
        ref_name = None


class ProjectListQuerySerializer(StrictInputSerializer):
    """Zero-based bounded query contract for the project table and pickers."""

    name = serializers.CharField(required=False, allow_blank=True)
    project_type = serializers.CharField(required=False, allow_blank=True)
    tags = serializers.CharField(required=False, allow_blank=True)
    filters = filter_list_query_param_field(
        required=False,
        allow_blank=True,
        default=list,
    )
    sort_by = serializers.CharField(
        required=False,
        allow_blank=True,
        default="created_at",
    )
    sort_direction = serializers.ChoiceField(
        required=False,
        choices=("asc", "desc"),
        default="desc",
    )
    page_number = serializers.IntegerField(required=False, default=0, min_value=0)
    page_size = serializers.IntegerField(
        required=False,
        default=20,
        min_value=1,
        max_value=100,
    )


class ProjectViewSetListQuerySerializer(ProjectListQuerySerializer):
    """GET /tracer/project/ supports pages up to the shared read ceiling.

    `list_projects` retains its narrower ProjectListQuerySerializer contract.
    """

    page_size = PageSizeIntegerField(
        required=False,
        default=20,
        min_value=1,
    )


class ProjectNameUpdateSerializer(ProjectPrivacySettingsSerializer):
    sampling_contact_attribute = serializers.CharField(
        max_length=200, allow_blank=True, required=False
    )
    project_id = serializers.UUIDField(required=True)
    name = serializers.CharField(required=True)
    sampling_rate = serializers.FloatField(required=False, min_value=0.0, max_value=1.0)


class ProjectVersionExportSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=True)
    runs_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_null=True, default=list
    )
    filters = skill_filter_list_field(required=False, default=list)
    sort_params = MetricSortParamListField(required=False, default=list)


class ProjectGraphDataQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    interval = serializers.CharField(required=False, default="hour", allow_blank=False)
    filters = filter_list_query_param_field(required=False, default=list)
    allow_sampled = serializers.BooleanField(
        required=False,
        default=False,
        help_text=(
            "Deprecated compatibility parameter; accepted but ignored. "
            "Aggregate graph results are always exact."
        ),
    )
    refresh = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Recompute and atomically replace the last complete exact result.",
    )


class ProjectGraphDataResultSerializer(serializers.Serializer):
    """Legacy primary-graph envelope returned by ``get_graph_data``.

    ``system_metrics`` contains four named time-series plus the additive
    bounded-read metadata emitted by the shared graph dispatcher. The metric
    point fields differ by series, so keep that nested object recursive JSON
    while still documenting the real GeneralMethods envelope.
    """

    system_metrics = JsonValueField()
    cost_coverage = CostCoverageBucketSerializer(many=True, required=False)
    system_metric_statistics = serializers.DictField(
        child=serializers.ChoiceField(choices=OBSERVE_GRAPH_METRIC_STATISTIC_CHOICES),
        required=False,
        help_text=(
            "Statistic of each ``system_metrics`` series per bucket, e.g. "
            '{"latency": "mean", "tokens": "sum", "cost": "mean", '
            '"traffic": "count"}. Latency is always the mean (avg) span latency.'
        ),
    )
    evaluations = JsonValueField()


class ProjectGraphDataResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ProjectGraphDataResultSerializer()


class ProjectUserMetricsRequestSerializer(StrictInputSerializer):
    end_user_id = serializers.UUIDField()
    project_id = serializers.UUIDField()
    interval = serializers.CharField(required=False, default="day", allow_blank=False)
    filters = skill_filter_list_field(required=False, default=list)

    def validate_filters(self, value):
        return validate_users_filter_capabilities(value)


class ProjectUsersAggregateGraphDataRequestSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    interval = serializers.CharField(required=False, default="day", allow_blank=False)
    filters = skill_filter_list_field(required=False, default=list)
    property = serializers.CharField(
        required=False, default="average", allow_blank=False
    )
    req_data_config = ObserveGraphMetricConfigField(
        required=False,
        help_text="Defaults to the active_users system metric when omitted.",
    )

    def validate(self, attrs):
        attrs.setdefault(
            "req_data_config", {"id": "active_users", "type": "SYSTEM_METRIC"}
        )
        return attrs

    def validate_filters(self, value):
        return validate_users_filter_capabilities(value)


class ProjectUserGraphDataQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    end_user_id = serializers.UUIDField()


class ProjectUserGraphDataRequestSerializer(StrictInputSerializer):
    interval = serializers.CharField(required=False, default="hour", allow_blank=False)
    filters = skill_filter_list_field(required=False, default=list)

    def validate_filters(self, value):
        return validate_users_filter_capabilities(value)


class ProjectUserGraphDataResultSerializer(serializers.Serializer):
    """Five exact per-user time-series and optional monetary coverage by bucket."""

    cost_coverage = CostCoverageBucketSerializer(many=True, required=False)

    session = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    trace = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    cost = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    input_tokens = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    output_tokens = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )


class ProjectUserGraphDataResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ProjectUserGraphDataResultSerializer()
