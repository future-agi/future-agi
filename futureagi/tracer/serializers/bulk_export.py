from typing import Any

from rest_framework import serializers

from tracer.models.bulk_export import BulkExportJob
from tracer.serializers.filters import JsonObjectQueryParamField, StrictInputSerializer
from tracer.serializers.observation_span import SpanObserveListQuerySerializer
from tracer.serializers.topics_assignments import (
    TraceObserveListTopicQuerySerializer,
    TraceSessionListTopicQuerySerializer,
)

QUERY_SERIALIZERS = {
    "traces": TraceObserveListTopicQuerySerializer,
    "spans": SpanObserveListQuerySerializer,
    "sessions": TraceSessionListTopicQuerySerializer,
}


def validate_export_query(row_type, options, project_id):
    # Pagination, scope and approximation are always owned by the worker.
    if not isinstance(options, dict) or set(options) & {
        "project_id",
        "page_number",
        "page_size",
        "cursor",
        "cursor_mode",
        "allow_sampled",
    }:
        raise serializers.ValidationError("Invalid export filter options.")
    serializer = QUERY_SERIALIZERS[row_type](
        data={**options, "project_id": str(project_id)}
    )
    serializer.is_valid(raise_exception=True)
    validated = serializer.validated_data
    if row_type == "sessions":
        # TODO: session exports ignore custom attribute columns until the
        # export catalog offers them (the bounded CSV export does the same).
        validated["attribute_keys"] = []
    return validated


# Stable row keys not represented by the display-column configuration. Pinned to
# TraceView.list_traces_of_session, ObservationSpanView.list_spans_observe (and
# _span_identity_payload), and the ClickHouse session list projection respectively.
EXPORT_ROW_FIELDS = {
    "traces": ("project_id", "created_at", "node_type"),
    "spans": (
        "project_id",
        "created_at",
        "node_type",
        "observation_type",
        "service_name",
        "_version",
    ),
    "sessions": ("project_id", "session_name", "created_at"),
}


def get_export_columns(row_type, project_id, validated_query=None):
    """Catalog project metadata and keys projected by validated export options."""
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.project import Project
    from tracer.utils.helper import (
        get_annotation_labels_for_project,
        get_default_project_session_config,
        get_default_span_config,
        get_default_trace_config,
        get_session_annotation_labels_for_project,
        update_column_config_based_on_eval_config,
        update_span_column_config_based_on_annotations,
    )

    if row_type == "sessions":
        saved = (
            Project.objects.filter(pk=project_id)
            .values_list("session_config", flat=True)
            .first()
        )
        # A saved display configuration may omit standard exported row keys.
        columns = [*(saved or []), *get_default_project_session_config()]
        columns = [
            *columns,
            *[
                {"id": str(label.id), "name": label.name}
                for label in get_session_annotation_labels_for_project(project_id)
                if str(label.id) not in {column["id"] for column in columns}
            ],
        ]
    else:
        columns = (
            get_default_trace_config()
            if row_type == "traces"
            else get_default_span_config(include_user_fields=True)
        )
        configs = CustomEvalConfig.objects.filter(
            project_id=project_id, deleted=False
        ).select_related("eval_template")
        columns = update_column_config_based_on_eval_config(
            columns,
            list(configs),
            skip_choices=True,
            count_mode=True,
        )
        columns = update_span_column_config_based_on_annotations(
            columns,
            get_annotation_labels_for_project(project_id),
            project_id=project_id,
        )
    columns = [
        *columns,
        *[{"id": key, "name": key} for key in EXPORT_ROW_FIELDS[row_type]],
    ]
    if row_type == "traces":
        # The authoritative trace list hydrates explicit keys plus attributes
        # referenced by filters. Do not infer keys from the requested subset:
        # fields alone must never make an unknown column valid.
        query = validated_query or {}
        attribute_keys = [
            *(query.get("attribute_keys") or []),
            *[
                item["column_id"]
                for item in query.get("filters", [])
                if item["filter_config"].get("col_type") == "SPAN_ATTRIBUTE"
            ],
        ]
        columns = [*columns, *[{"id": key, "name": key} for key in attribute_keys]]
    # TODO: sessions accept attribute_keys but validate_export_query drops
    # them; the export catalog does not offer them as columns yet.
    # Keep display labels and ordering while eliminating overlapping schema keys.
    catalog: dict[str, dict[str, Any]] = {}
    for column in columns:
        key = column["id"]
        catalog.setdefault(key, {"id": key, "name": column.get("name", key)})
    return list(catalog.values())


def validate_export_fields(fields, row_type, project_id, validated_query=None):
    if not fields:
        return fields
    known = {
        column["id"]
        for column in get_export_columns(row_type, project_id, validated_query)
    }
    unknown = [name for name in fields if name not in known]
    if unknown:
        raise serializers.ValidationError(
            {"fields": "Unknown export field: " + unknown[0]}
        )
    if len(set(fields)) != len(fields):
        raise serializers.ValidationError(
            {"fields": "Export fields must not contain duplicates."}
        )
    return fields


class ExportOptionsSerializer(StrictInputSerializer):
    fields = serializers.ListField(  # type: ignore[assignment]  # field name shadows DRF Serializer.fields
        child=serializers.CharField(max_length=512),
        required=False,
        default=list,
        max_length=1000,
    )
    compression = serializers.ChoiceField(choices=("none", "gzip"), default="none")


class ExportColumnsQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    row_type = serializers.ChoiceField(choices=BulkExportJob.ROW_TYPES, required=False)
    filters = JsonObjectQueryParamField(required=False, default=dict)

    def validate(self, attrs):
        if attrs.get("row_type"):
            attrs["filters"] = validate_export_query(
                attrs["row_type"], attrs["filters"], attrs["project_id"]
            )
        return attrs


class BulkExportCreateSerializer(ExportOptionsSerializer):
    project_id = serializers.UUIDField()
    row_type = serializers.ChoiceField(choices=BulkExportJob.ROW_TYPES)
    filters = serializers.JSONField(required=False, default=dict)
    format = serializers.ChoiceField(choices=BulkExportJob.FORMATS, default="csv")

    def validate(self, attrs):
        validated = validate_export_query(
            attrs["row_type"], attrs["filters"], attrs["project_id"]
        )
        validate_export_fields(
            attrs["fields"], attrs["row_type"], attrs["project_id"], validated
        )
        return attrs


class BulkExportStatusSerializer(serializers.ModelSerializer):
    download_url = serializers.CharField(read_only=True, allow_null=True)

    class Meta:
        model = BulkExportJob
        fields = [
            "id",
            "project_id",
            "row_type",
            "format",
            "fields",
            "compression",
            "status",
            "row_count",
            "error",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "download_url",
        ]
        read_only_fields = fields


class BulkExportColumnSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()


class BulkExportListResponseSerializer(serializers.Serializer):
    # A query with row_type answers the column catalog in "fields"; any other
    # query answers the caller's recent exports in "jobs". Never both.
    jobs = BulkExportStatusSerializer(many=True, required=False)

    def get_fields(self):
        fields = super().get_fields()
        # As a class attribute, "fields" would shadow DRF's Serializer.fields.
        fields["fields"] = BulkExportColumnSerializer(many=True, required=False)
        return fields
