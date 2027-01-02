import json
import re
from datetime import UTC
from typing import cast

from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware
from rest_framework import serializers

from model_hub.models.run_prompt import PromptVersion
from tfc.utils.serializer_fields import JsonValueField
from tracer.constants.provider_logos import PROVIDER_LOGOS
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.observation_span import EvalLogger, ObservationSpan
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.models.trace import Trace
from tracer.serializers.attribute_key import ExactAttributeKeyField
from tracer.serializers.cursor_pagination import (
    CURSOR_HELP_TEXT,
    validate_cursor_exclusivity,
)
from tracer.serializers.filters import (
    BOUNDED_PAGE_NUMBER_HELP_TEXT,
    StrictInputSerializer,
    bounded_filter_list_query_param_field,
    filter_list_query_param_field,
)
from tracer.serializers.project import validate_project_move
from tracer.serializers.trace import (
    RUN_SCOPE_KEYS,
    JSONOrCommaSeparatedStringListField,
    RunScopeQueryMixin,
    validate_attribute_keys,
)
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_enabled
from tracer.utils.skill_files_read import (
    events_as_sent,
    stored_events,
    stored_file_attributes,
)


class ProjectScopeQueryParamField(serializers.CharField):
    class Meta:
        swagger_schema_fields = {
            "type": "string",
            "description": 'JSON-encoded object with canonical key: {"project_id": "<uuid>"}.',
        }

    def to_internal_value(self, data):
        value = data
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise serializers.ValidationError(
                    "filters must be valid JSON."
                ) from exc
        if not isinstance(value, dict):
            raise serializers.ValidationError("filters must be an object.")
        extra_keys = sorted(set(value) - {"project_id"})
        if extra_keys:
            raise serializers.ValidationError(
                f"Unknown filter keys: {', '.join(extra_keys)}"
            )
        project_id = value.get("project_id")
        if not project_id:
            raise serializers.ValidationError("project_id is required.")
        return {"project_id": str(serializers.UUIDField().run_validation(project_id))}


class ObservationAttributeListQuerySerializer(serializers.Serializer):
    filters = ProjectScopeQueryParamField()
    row_type = serializers.ChoiceField(
        choices=["spans", "traces", "sessions", "voiceCalls"],
        required=False,
        default="spans",
    )
    q = ExactAttributeKeyField(required=False)


class ObservationAttributeListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.ListField(child=serializers.CharField())
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=["complete", "sampled", "degraded"], required=False
    )
    query_error_code = serializers.ChoiceField(
        choices=["sample_limit", "read_budget_exceeded", "query_failed"],
        required=False,
    )
    query_window_start = serializers.DateTimeField(required=False)
    query_window_end = serializers.DateTimeField(required=False)


class RootSpansQuerySerializer(serializers.Serializer):
    # Repeated query params: ?trace_ids=<id>&trace_ids=<id> (DRF ListField reads
    # QueryDict.getlist). CharField (not UUID): collector ids are hash strings.
    trace_ids = serializers.ListField(child=serializers.CharField(), allow_empty=False)
    project_ids = serializers.ListField(
        child=serializers.CharField(), required=False, allow_empty=True
    )


class RootSpansResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = serializers.DictField(child=serializers.CharField())


class _SpanReferenceTimestampField(serializers.DateTimeField):
    """Require an explicit timezone and never silently truncate microseconds."""

    def __init__(self, **kwargs):
        super().__init__(default_timezone=UTC, **kwargs)

    def to_internal_value(self, data):
        if not isinstance(data, str) or re.search(r"[.,]\d{7,}", data):
            self.fail(
                "invalid",
                format="ISO-8601 with timezone and at most 6 fractional digits",
            )
        try:
            parsed = parse_datetime(data)
        except ValueError:
            parsed = None
        if parsed is None or not is_aware(parsed):
            self.fail("invalid", format="ISO-8601 with explicit timezone")
        return super().to_internal_value(data)


class _SpanReferenceVersionField(serializers.CharField):
    def to_internal_value(self, data):
        if (
            not isinstance(data, str)
            or re.fullmatch(r"(?:0|[1-9][0-9]{0,19})", data) is None
            or int(data) > 2**64 - 1
        ):
            raise serializers.ValidationError(
                "Expected a canonical UInt64 decimal string."
            )
        return data


class SpanReferenceQuerySerializer(RunScopeQueryMixin, StrictInputSerializer):
    """An empty selector preserves bare GET; ``project_id`` alone pins the bare
    span id to one project; any other selector requires every field. The run
    parameters are never part of the selector."""

    project_id = serializers.UUIDField(required=False)
    trace_id = serializers.CharField(
        required=False, allow_blank=False, trim_whitespace=False
    )
    start_hour = _SpanReferenceTimestampField(required=False)
    observation_type = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )
    service_name = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )
    expected_start_time = _SpanReferenceTimestampField(required=False)
    expected_version = _SpanReferenceVersionField(required=False, trim_whitespace=False)

    def to_internal_value(self, data):
        if hasattr(data, "getlist"):
            repeated = [name for name in self.fields if len(data.getlist(name)) > 1]
            if repeated:
                raise serializers.ValidationError(
                    dict.fromkeys(repeated, "Supply this selector once.")
                )
        return super().to_internal_value(data)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        self.reject_both(attrs)
        selector = attrs.keys() - RUN_SCOPE_KEYS
        if not selector or selector == {"project_id"}:
            return attrs
        if self.context.get("for_agent") and selector <= {"project_id", "trace_id"}:
            # An agent names the trace it is reading beside the span.
            return attrs
        missing = (self.fields.keys() - RUN_SCOPE_KEYS) - attrs.keys()
        if missing:
            raise serializers.ValidationError(
                dict.fromkeys(
                    sorted(missing), "The span reference selector is all-or-none."
                )
            )
        hour = attrs["start_hour"]
        if hour.minute or hour.second or hour.microsecond:
            raise serializers.ValidationError(
                {"start_hour": "Must be aligned to a UTC hour."}
            )
        if (
            attrs["expected_start_time"].replace(minute=0, second=0, microsecond=0)
            != hour
        ):
            raise serializers.ValidationError(
                {"expected_start_time": "Must belong to start_hour."}
            )
        return attrs


class ObservationSpanDetailResultSerializer(serializers.Serializer):
    observation_span = serializers.DictField(child=JsonValueField(allow_null=True))
    evals_metrics = serializers.DictField(
        child=JsonValueField(allow_null=True), allow_null=True
    )
    enrichment = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )


class ObservationSpanDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ObservationSpanDetailResultSerializer()


def _config_belongs_to_project(config_id, project_id) -> bool:
    return (
        CustomEvalConfig._base_manager.using("default")
        .filter(pk=config_id, project_id=project_id)
        .exists()
    )


def _validate_span_eval_config_move(instance, destination) -> None:
    """Refuse moving a span whose live eval logs point at another project's config."""
    if instance is None or destination is None or instance.project_id == destination.pk:
        return

    has_foreign_eval_logs = (
        EvalLogger._base_manager.using("default")
        .filter(
            observation_span_id=instance.pk,
            deleted=False,
            custom_eval_config__isnull=False,
        )
        .exclude(custom_eval_config__project_id=destination.pk)
        .exists()
    )
    if has_foreign_eval_logs:
        raise serializers.ValidationError(
            {
                "project": (
                    "Span cannot be moved while live eval logs reference another "
                    "project's eval config."
                )
            }
        )


class ObservationSpanSerializer(serializers.ModelSerializer):
    project = serializers.PrimaryKeyRelatedField(
        queryset=Project.objects.all(), many=False
    )
    trace = serializers.PrimaryKeyRelatedField(
        queryset=Trace.objects.using("default").all(), many=False
    )
    project_version = serializers.PrimaryKeyRelatedField(
        queryset=ProjectVersion.objects.all(), many=False, required=False
    )
    provider_logo = serializers.SerializerMethodField()
    span_attributes = serializers.SerializerMethodField()

    class Meta:
        model = ObservationSpan
        fields = [
            "id",
            "project",
            "project_version",
            "trace",
            "parent_span_id",
            "name",
            "observation_type",
            "start_time",
            "end_time",
            "input",
            "output",
            "model",
            "model_parameters",
            "latency_ms",
            "org_id",
            "org_user_id",
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "response_time",
            "eval_id",
            "cost",
            "status",
            "status_message",
            "tags",
            "metadata",
            "span_events",
            "provider",
            "provider_logo",
            "span_attributes",
            "custom_eval_config",
            "eval_status",
            "prompt_version",
        ]
        read_only_fields = ["provider_logo", "span_attributes"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # With FI_SAVED_TAGS_ENABLED on, tags change only through the tags
        # endpoint, which writes the saved tags. Creation still takes them as
        # source data.
        if self.instance is not None and saved_tags_enabled():
            self.fields["tags"].read_only = True
        request = self.context.get("request")
        if not request:
            return

        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        if not organization:
            return

        workspace = getattr(request, "workspace", None)
        project_scope = Q(organization=organization)
        related_project_scope = Q(project__organization=organization)

        if workspace:
            if getattr(workspace, "is_default", False):
                project_workspace_scope = (
                    Q(workspace=workspace)
                    | Q(
                        workspace__is_default=True, workspace__organization=organization
                    )
                    | Q(workspace__isnull=True)
                )
                related_workspace_scope = (
                    Q(project__workspace=workspace)
                    | Q(
                        project__workspace__is_default=True,
                        project__workspace__organization=organization,
                    )
                    | Q(project__workspace__isnull=True)
                )
            else:
                project_workspace_scope = Q(workspace=workspace)
                related_workspace_scope = Q(project__workspace=workspace)

            project_scope &= project_workspace_scope
            related_project_scope &= related_workspace_scope

        project_manager = getattr(Project, "no_workspace_objects", Project.objects)
        trace_manager = getattr(Trace, "no_workspace_objects", Trace.objects)
        version_manager = getattr(
            ProjectVersion, "no_workspace_objects", ProjectVersion.objects
        )

        self.fields["project"].queryset = project_manager.filter(
            project_scope, deleted=False
        )
        self.fields["trace"].queryset = trace_manager.using("default").filter(
            related_project_scope, deleted=False
        )
        self.fields["project_version"].queryset = version_manager.filter(
            related_project_scope, deleted=False
        )
        # Prompt versions carry no organization of their own; match the
        # ingestion lookup, which resolves them through their template.
        prompt_versions = PromptVersion.no_workspace_objects.filter(
            original_template__organization=organization
        )
        prompt_field = cast(
            serializers.PrimaryKeyRelatedField, self.fields["prompt_version"]
        )
        prompt_field.queryset = prompt_versions
        # Eval configs carry no organization of their own; they belong to the
        # request organization through their project.
        configs = CustomEvalConfig.no_workspace_objects.filter(
            related_project_scope, deleted=False
        )
        config_field = cast(
            serializers.PrimaryKeyRelatedField, self.fields["custom_eval_config"]
        )
        config_field.queryset = configs

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = getattr(self, "instance", None)
        project = attrs.get("project") or getattr(instance, "project", None)
        trace = attrs.get("trace")
        if trace is None and instance is not None and instance.trace_id:
            # The relation may have changed since the replica's last applied
            # write. The base manager, like ``instance.trace``, also finds a
            # soft-deleted parent, so that span still validates as before.
            trace = (
                Trace._base_manager.using("default")
                .filter(pk=instance.trace_id)
                .first()
            )
        project_version = attrs.get("project_version") or getattr(
            instance, "project_version", None
        )

        if project and trace and trace.project_id != project.id:
            raise serializers.ValidationError(
                {"trace": "Trace must belong to the selected project."}
            )

        if project and project_version and project_version.project_id != project.id:
            raise serializers.ValidationError(
                {
                    "project_version": (
                        "Project version must belong to the selected project."
                    )
                }
            )

        # Check an explicit config against the target project; on a project move
        # below, an omitted config from another project is cleared rather than kept.
        custom_eval_config = attrs.get("custom_eval_config")
        if (
            project
            and custom_eval_config
            and custom_eval_config.project_id != project.id
        ):
            raise serializers.ValidationError(
                {
                    "custom_eval_config": (
                        "Eval config must belong to the selected project."
                    )
                }
            )

        # Create and update store the same bounded file-read evidence as
        # bulk_create: no file names or other emitter text in event attributes.
        # Events without it are kept as sent, and text stays text, so redaction
        # reads them in the form they were sent.
        if attrs.get("span_events") is not None:
            attrs["span_events"] = events_as_sent(attrs["span_events"])

        destination = attrs.get("project")
        validate_project_move(instance, destination)
        _validate_span_eval_config_move(instance, destination)
        if (
            instance is not None
            and destination is not None
            and instance.project_id != destination.pk
            and "custom_eval_config" not in attrs
            and instance.custom_eval_config_id
            and not _config_belongs_to_project(
                instance.custom_eval_config_id, destination.pk
            )
        ):
            attrs = {**attrs, "custom_eval_config": None}
        return attrs

    def update(self, instance, validated_data):
        destination = validated_data.get("project")
        if destination is None or destination.pk == instance.project_id:
            return super().update(instance, validated_data)

        with transaction.atomic(using="default"):
            locked = (
                ObservationSpan._base_manager.using("default")
                .select_for_update()
                .filter(pk=instance.pk)
                .first()
            )
            if locked is not None and locked.project_id != destination.pk:
                _validate_span_eval_config_move(locked, destination)
                if (
                    "custom_eval_config" not in validated_data
                    and locked.custom_eval_config_id
                    and not _config_belongs_to_project(
                        locked.custom_eval_config_id, destination.pk
                    )
                ):
                    validated_data = {**validated_data, "custom_eval_config": None}
            return super().update(instance, validated_data)

    def get_provider_logo(self, obj):
        provider = obj.provider
        if provider:
            return PROVIDER_LOGOS.get(provider.lower())
        return None

    def get_span_attributes(self, obj):
        """
        Return span_attributes as the canonical source.
        Falls back to eval_attributes for old data.
        Neither serves attachment references (``without_attachment_attributes``)
        nor skill file-read evidence (``stored_file_attributes``).
        """
        from simulate.utils.recording_visibility import without_attachment_attributes

        if obj.span_attributes and obj.span_attributes != {}:
            attributes = without_attachment_attributes(obj.span_attributes)
        else:
            attributes = without_attachment_attributes(obj.eval_attributes or {})
        return stored_file_attributes(attributes)

    # Span content this serializer serves with no attachment reference in it.
    _CONTENT_FIELDS = ("input", "output", "metadata", "span_events")

    def to_representation(self, instance):
        """The span as stored, with no attachment reference in its content
        (``without_attachment_references``) and no skill file-read evidence in
        its events (``stored_events``): attachments are served only by the
        trace and voice detail reads, beside their authorized projection.
        """
        from simulate.utils.recording_visibility import (
            without_attachment_references,
        )

        data = super().to_representation(instance)
        if data.get("span_events"):
            data["span_events"] = stored_events(data["span_events"])
        for field in self._CONTENT_FIELDS:
            if field in data:
                data[field] = without_attachment_references(data[field])
        return data


class SpanExportQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)


class SpanListQuerySerializer(StrictInputSerializer):
    project_version_id = serializers.UUIDField()
    filters = bounded_filter_list_query_param_field(required=False, default=list)
    page_number = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text=BOUNDED_PAGE_NUMBER_HELP_TEXT,
    )
    page_size = serializers.IntegerField(
        required=False, default=30, min_value=1, max_value=500
    )
    allow_sampled = serializers.BooleanField(
        required=False,
        help_text=(
            "Omit for backward-compatible complete bounded pages, which may "
            "label total_rows as a lower bound. Send false to require an exact "
            "total, or true to opt in explicitly to lower-bound totals."
        ),
    )


class SpanObserveListQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField(required=False, allow_null=True)
    user_id = serializers.CharField(required=False, allow_blank=True)
    filters = bounded_filter_list_query_param_field(required=False, default=list)
    page_number = serializers.IntegerField(
        required=False,
        default=0,
        min_value=0,
        help_text=BOUNDED_PAGE_NUMBER_HELP_TEXT,
    )
    page_size = serializers.IntegerField(
        required=False, default=30, min_value=1, max_value=500
    )
    cursor = serializers.CharField(
        required=False, allow_blank=False, max_length=4096, help_text=CURSOR_HELP_TEXT
    )
    cursor_mode = serializers.BooleanField(required=False, default=False)
    allow_sampled = serializers.BooleanField(
        required=False,
        help_text=(
            "Omit for backward-compatible complete bounded pages, which may "
            "label total_rows as a lower bound. Send false to require an exact "
            "total, or true to opt in explicitly to lower-bound totals."
        ),
    )
    attribute_keys = JSONOrCommaSeparatedStringListField(
        required=False,
        help_text=(
            "JSON-encoded list of span attribute keys to serve on each row; "
            "only these keys are returned, and [] returns none. Omit to "
            "return every attribute."
        ),
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "attribute_keys" in attrs:
            attrs["attribute_keys"] = validate_attribute_keys(attrs["attribute_keys"])
        return validate_cursor_exclusivity(self, attrs, page_field="page_number")


class SpanListMetadataSerializer(serializers.Serializer):
    """Metadata shared by prototype and Observe span list responses."""

    total_rows = serializers.IntegerField(min_value=0)
    total_rows_exact = serializers.IntegerField(
        required=False, min_value=0, allow_null=True
    )
    total_rows_is_lower_bound = serializers.BooleanField(required=False)
    has_more = serializers.BooleanField(required=False)
    next_cursor = serializers.CharField(required=False, allow_null=True)
    next_cursor_fingerprint = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False, allow_null=True
    )
    query_complete = serializers.BooleanField(required=False)
    query_status = serializers.ChoiceField(
        choices=("complete", "degraded"), required=False
    )
    query_error_code = serializers.CharField(required=False, allow_null=True)
    query_elapsed_ms = serializers.FloatField(required=False, min_value=0)
    query_count = serializers.IntegerField(required=False, min_value=0)
    query_rows_returned = serializers.IntegerField(required=False, min_value=0)
    query_result_payload_bytes = serializers.IntegerField(required=False, min_value=0)
    query_applied_filter_version = serializers.ChoiceField(
        choices=("canonical-json-sha256-v1",), required=False
    )
    query_applied_filter_sha256 = serializers.RegexField(
        r"^[0-9a-f]{64}$", required=False
    )
    query_applied_filter_count = serializers.IntegerField(required=False, min_value=0)
    # Exactness is published on every successful list page, next to the
    # completeness it qualifies; see tracer.services.clickhouse.
    # list_page_contract.
    query_exact = serializers.BooleanField(required=False)
    ordering_exact = serializers.BooleanField(required=False)


class SpanListColumnConfigSerializer(serializers.Serializer):
    """Typed wire form of ``tracer.utils.helper.FieldConfig``."""

    id = serializers.CharField()
    name = serializers.CharField()
    is_visible = serializers.BooleanField()
    group_by = serializers.CharField(required=False, allow_null=True)
    output_type = serializers.CharField(required=False, allow_null=True)
    reverse_output = serializers.BooleanField(required=False, allow_null=True)
    annotation_label_type = serializers.CharField(required=False, allow_null=True)
    choices = serializers.ListField(
        child=serializers.CharField(allow_null=True),
        required=False,
        allow_null=True,
    )
    settings = JsonValueField(required=False, allow_null=True)
    choices_map = JsonValueField(required=False, allow_null=True)
    eval_template_id = serializers.CharField(required=False, allow_null=True)
    target_type = serializers.ChoiceField(
        choices=("span", "trace"), required=False, allow_null=True
    )
    annotators = JsonValueField(required=False, allow_null=True)
    source_field = serializers.CharField(required=False, allow_null=True)
    parent_eval_id = serializers.CharField(required=False, allow_null=True)
    property_id = serializers.CharField(required=False, allow_null=True)
    property_kind = serializers.CharField(required=False, allow_null=True)
    property_source = serializers.CharField(required=False, allow_null=True)


class SpanPrototypeListResultSerializer(serializers.Serializer):
    column_config = SpanListColumnConfigSerializer(many=True)
    metadata = SpanListMetadataSerializer()
    table = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )


class SpanPrototypeListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SpanPrototypeListResultSerializer()


class SpanObserveListResultSerializer(serializers.Serializer):
    metadata = SpanListMetadataSerializer()
    table = serializers.ListField(
        child=serializers.DictField(child=JsonValueField(allow_null=True))
    )
    config = SpanListColumnConfigSerializer(many=True)


class SpanObserveListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = SpanObserveListResultSerializer()


class SpanIndexQuerySerializer(StrictInputSerializer):
    span_id = serializers.CharField()
    project_version_id = serializers.UUIDField()
    filters = filter_list_query_param_field(required=False, default=list)


class SpanObserveIndexQuerySerializer(StrictInputSerializer):
    span_id = serializers.CharField()
    project_id = serializers.UUIDField()
    user_id = serializers.CharField(required=False, allow_blank=True)
    filters = filter_list_query_param_field(required=False, default=list)


class SubmitFeedbackActionTypeSerializer(serializers.Serializer):
    observation_span_id = serializers.CharField(required=True)
    action_type = serializers.ChoiceField(
        choices=["retune", "recalculate"], required=True
    )
    custom_eval_config_id = serializers.UUIDField(required=True)
    feedback_id = serializers.UUIDField(required=True)
    value = serializers.CharField(required=False)
    # The user's note; stored in Feedback.feedback_improvement, matching
    # submit_feedback. Feedback.explanation keeps the eval's explanation.
    explanation = serializers.CharField(
        required=False, max_length=5000, allow_blank=True
    )


class SubmitFeedbackSerializer(serializers.Serializer):
    observation_span_id = serializers.CharField(required=True)
    custom_eval_config_id = serializers.UUIDField(required=True)
    feedback_value = serializers.CharField(required=True)
    feedback_explanation = serializers.CharField(
        required=False, max_length=5000, allow_blank=True
    )
    feedback_improvement = serializers.CharField(
        required=False, max_length=5000, allow_blank=True
    )
