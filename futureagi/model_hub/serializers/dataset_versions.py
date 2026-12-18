"""Snapshot creation and read contracts for the dataset-version API."""

import re

from django.db.models import Count, Exists, OuterRef, Q, Subquery
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.serializers.dataset_version_operations import (
    DatasetVersionOperationSerializer,
)
from model_hub.services.dataset_environments import is_environment
from model_hub.services.dataset_version_counts import version_count_annotations
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import JsonValueField


class SnapshotTextField(serializers.CharField):
    """Preserve provenance text without accepting numeric string coercion."""

    def to_internal_value(self, data: object) -> str:
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class DatasetVersionUpdateSerializer(StrictInputSerializer):
    tag = SnapshotTextField(required=False, allow_null=True, allow_blank=True)
    description = SnapshotTextField(
        required=False, allow_blank=True, trim_whitespace=False
    )
    note = SnapshotTextField(
        required=False, allow_blank=True, max_length=200, trim_whitespace=False
    )

    def validate_tag(self, value):
        if value is None:
            return value
        value = value.lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,29}", value):
            raise serializers.ValidationError(
                "Use lowercase letters, numbers, dots, dashes or underscores (max 30)."
            )
        return value

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


class SnapshotInputField(JsonValueField):
    class Meta:
        swagger_schema_fields = {
            "x-json-value": True,
            "x-nullable": False,
            "description": "Any non-null JSON value; nested nulls are allowed.",
        }


class DatasetVersionItemCreateSerializer(StrictInputSerializer):
    input = SnapshotInputField()
    expected = JsonValueField(required=False, allow_null=True)
    metadata = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    example_id = serializers.UUIDField(required=False, allow_null=True)
    external_id = SnapshotTextField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=500,
        trim_whitespace=False,
    )
    source_trace_id = SnapshotTextField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=255,
        trim_whitespace=False,
    )
    source_span_id = SnapshotTextField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=255,
        trim_whitespace=False,
    )
    legacy_row_id = serializers.UUIDField(required=False, allow_null=True)

    class Meta:
        swagger_schema_fields = {"additionalProperties": False}


def _version_create_shapes():
    """Document the same disjoint request modes enforced by validate()."""
    json_value = {"x-json-value": True, "x-nullable": True}
    description = {"type": "string"}
    uuid = {"type": "string", "format": "uuid", "x-nullable": True}
    row_fields = {
        "base_version_id": uuid,
        "description": description,
        "tag": {
            "type": "string",
            "minLength": 1,
            "pattern": "^[a-z0-9][a-z0-9._-]{0,29}$",
        },
    }
    modes = [
        (
            ["items"],
            {
                "items": {
                    "type": "array",
                    "items": {"$ref": "#/definitions/DatasetVersionItemCreate"},
                    "maxItems": 10_000,
                },
                "parent_version_id": uuid,
                "description": description,
                "metadata": {
                    "type": "object",
                    "additionalProperties": json_value,
                },
                "source_revision": {"type": "string", "maxLength": 255},
            },
        ),
        (
            ["base_version_id", "operations"],
            {
                **row_fields,
                "operations": {
                    "type": "array",
                    "maxItems": 10_000,
                    "items": {"$ref": "#/definitions/DatasetVersionOperation"},
                },
            },
        ),
        (
            ["base_version_id", "restore_from"],
            {
                **row_fields,
                "restore_from": {"x-json-value": True, "x-nullable": False},
            },
        ),
    ]
    return [
        {
            "type": "object",
            "required": required,
            "properties": properties,
            "additionalProperties": False,
        }
        for required, properties in modes
    ]


class DatasetVersionCreateSerializer(StrictInputSerializer):
    base_version_id = serializers.UUIDField(required=False, allow_null=True)
    operations = serializers.ListField(
        child=DatasetVersionOperationSerializer(),
        required=False,
        max_length=10_000,
    )
    restore_from = JsonValueField(required=False)
    tag = SnapshotTextField(required=False)

    def validate_tag(self, value):
        return DatasetVersionUpdateSerializer().validate_tag(value)

    def validate(self, attrs):
        if "items" in attrs:
            if {"operations", "restore_from", "base_version_id", "tag"} & attrs.keys():
                raise serializers.ValidationError("Do not mix items and row changes.")
        elif "base_version_id" not in attrs or ("operations" in attrs) == (
            "restore_from" in attrs
        ):
            raise serializers.ValidationError(
                "Supply base_version_id and exactly one of operations or restore_from."
            )
        elif {"parent_version_id", "metadata", "source_revision"} & attrs.keys():
            raise serializers.ValidationError("Snapshot metadata is server-owned.")
        return attrs

    items = serializers.ListField(
        child=DatasetVersionItemCreateSerializer(), max_length=10_000, required=False
    )
    parent_version_id = serializers.UUIDField(required=False, allow_null=True)
    description = SnapshotTextField(
        required=False,
        allow_blank=True,
        trim_whitespace=False,
    )
    metadata = serializers.DictField(
        child=JsonValueField(allow_null=True), required=False
    )
    source_revision = SnapshotTextField(
        required=False,
        allow_blank=True,
        max_length=255,
        trim_whitespace=False,
    )

    class Meta:
        swagger_schema_fields = {
            "additionalProperties": False,
            "x-oneOf": _version_create_shapes(),
        }


class DatasetVersionPageQuerySerializer(serializers.Serializer):
    limit = serializers.IntegerField(default=100, min_value=1, max_value=500)
    offset = serializers.IntegerField(default=0, min_value=0, max_value=2147483647)


class DatasetVersionResolveQuerySerializer(StrictInputSerializer):
    """Pick one version of a dataset by tag name or by point in time."""

    tag = serializers.CharField(required=False, max_length=30)
    as_of = serializers.DateTimeField(required=False)

    def validate_tag(self, value):
        return value.strip().lower()

    def validate(self, attrs):
        if ("tag" in attrs) == ("as_of" in attrs):
            raise serializers.ValidationError("Provide exactly one of tag or as_of.")
        return attrs


class DatasetVersionItemReadSerializer(serializers.ModelSerializer):
    """Stable example identity and source provenance for one version item."""

    input = SnapshotInputField(read_only=True)
    expected = JsonValueField(read_only=True, allow_null=True)
    metadata = serializers.DictField(
        child=JsonValueField(allow_null=True), read_only=True
    )
    external_id = serializers.CharField(
        read_only=True, allow_blank=True, allow_null=True
    )
    source_trace_id = serializers.CharField(read_only=True, allow_blank=True)
    source_span_id = serializers.CharField(read_only=True, allow_blank=True)
    content_hash = serializers.CharField(read_only=True, allow_blank=True)

    class Meta:
        model = DatasetVersionItem
        fields = [
            "id",
            "example_id",
            "external_id",
            "input",
            "expected",
            "metadata",
            "source_trace_id",
            "source_span_id",
            "content_hash",
            "legacy_row",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


def dataset_version_order():
    """Count tombstones too, so hiding a version never renumbers its successors."""
    versions = DatasetVersion.all_objects.filter(dataset_id=OuterRef("dataset_id"))
    earlier = versions.filter(
        Q(created_at__lt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), id__lte=OuterRef("id"))
    )
    later = versions.filter(
        Q(created_at__gt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), id__gt=OuterRef("id")),
        deleted=False,
    )
    return {
        "number": Subquery(
            earlier.order_by()
            .values("dataset_id")
            .annotate(total=Count("id"))
            .values("total")[:1]
        ),
        "is_latest": ~Exists(later),
    }


class DatasetVersionReadSerializer(serializers.ModelSerializer):
    """Version metadata returned by list and detail endpoints."""

    tags = serializers.ListField(
        child=serializers.CharField(), source="tag_names", read_only=True
    )
    created_by = serializers.SerializerMethodField()
    counts = serializers.SerializerMethodField()

    @swagger_serializer_method(serializer_or_field=JsonValueField(allow_null=True))
    def get_created_by(self, instance):
        if self.context.get("explicit_items"):
            return str(instance.created_by_id) if instance.created_by_id else None
        actor = instance.created_by
        return {"id": str(actor.pk), "name": actor.name or "Member"} if actor else None

    @swagger_serializer_method(
        serializer_or_field=serializers.DictField(
            child=serializers.IntegerField(allow_null=True)
        )
    )
    def get_counts(self, instance):
        counts = {
            key: getattr(instance, "count_" + key)
            for key in (
                "added",
                "modified",
                "deleted",
                "split_changes",
            )
        }
        summary = instance.metadata.get("row_change_summary", {})
        if (
            instance.metadata.get("snapshot_format") == "dataset-rows-v1"
            and isinstance(summary, dict)
            and type(summary.get("restored")) is int
            and 0 < summary["restored"] <= counts["added"]
        ):
            source = summary.get("restored_from")
            counts.update(
                restored=summary["restored"],
                restored_from=(source if type(source) is int and source > 0 else None),
            )
        return counts

    environment_labels = serializers.ListField(
        child=serializers.CharField(),
        source="dataset.dataset_config.environment_labels",
        default=list,
        read_only=True,
    )
    labels = serializers.SerializerMethodField()
    label_moves = serializers.SerializerMethodField()

    @swagger_serializer_method(
        serializer_or_field=serializers.ListField(child=serializers.DictField())
    )
    def get_labels(self, instance):
        return [
            {
                "name": name,
                "kind": "environment"
                if is_environment(
                    instance.dataset,
                    name,
                )
                else "tag",
            }
            for name in instance.tag_names
        ]

    @swagger_serializer_method(
        serializer_or_field=serializers.ListField(child=serializers.DictField())
    )
    def get_label_moves(self, instance):
        return [
            move
            for move in (instance.dataset.dataset_config or {}).get(
                "label_moves",
                [],
            )
            if move.get("to") == instance.number
        ]

    number = serializers.IntegerField(read_only=True)
    is_latest = serializers.BooleanField(read_only=True)
    row_count = serializers.IntegerField(source="item_count", read_only=True)
    item_count = serializers.IntegerField(read_only=True)
    content_hash = serializers.CharField(read_only=True, allow_blank=True)
    description = serializers.CharField(read_only=True, allow_blank=True)
    source_revision = serializers.CharField(read_only=True, allow_blank=True)

    def to_representation(self, instance):
        if not hasattr(instance, "count_added"):
            annotations = {**dataset_version_order(), **version_count_annotations()}
            values = (
                DatasetVersion.all_objects.annotate(**annotations)
                .values(
                    *annotations,
                )
                .get(pk=instance.pk)
            )
            for key, value in values.items():
                setattr(instance, key, value)
        return super().to_representation(instance)

    class Meta:
        model = DatasetVersion
        fields = [
            "id",
            "dataset",
            "parent_version",
            "created_by",
            "organization",
            "workspace",
            "content_hash",
            "description",
            "metadata",
            "source_revision",
            "created_at",
            "updated_at",
            "item_count",
            "tags",
            "number",
            "is_latest",
            "row_count",
            "counts",
            "labels",
            "environment_labels",
            "label_moves",
        ]
        read_only_fields = fields


class DatasetVersionListResultSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    versions = DatasetVersionReadSerializer(many=True)
    limit = serializers.IntegerField()
    offset = serializers.IntegerField()
    has_more = serializers.BooleanField()


def _version_create_result_shapes():
    """The two disjoint 201 bodies, told apart by their required keys."""
    uuid = {"type": "string", "format": "uuid"}
    return [
        {
            "type": "object",
            "required": ["version", "row_id_map"],
            "properties": {
                "version": {"$ref": "#/definitions/DatasetVersionRead"},
                "row_id_map": {
                    "type": "object",
                    "additionalProperties": uuid,
                },
            },
        },
        {
            "type": "object",
            "required": ["id", "dataset", "content_hash", "created_at"],
            "properties": {
                "id": uuid,
                "dataset": uuid,
                "created_by": {**uuid, "x-nullable": True},
                "content_hash": {"type": "string"},
                "created_at": {"type": "string", "format": "date-time"},
            },
        },
    ]


class DatasetVersionCreateResultSerializer(DatasetVersionReadSerializer):
    """Row changes return {version, row_id_map}; explicit items return the version itself."""

    version = DatasetVersionReadSerializer(read_only=True)
    row_id_map = serializers.DictField(child=serializers.UUIDField(), read_only=True)

    @swagger_serializer_method(
        serializer_or_field=serializers.UUIDField(allow_null=True)
    )
    def get_created_by(self, instance):
        return super().get_created_by(instance)

    class Meta(DatasetVersionReadSerializer.Meta):
        fields = [*DatasetVersionReadSerializer.Meta.fields, "version", "row_id_map"]
        read_only_fields = fields
        swagger_schema_fields = {"x-oneOf": _version_create_result_shapes()}


class DatasetVersionCreateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionCreateResultSerializer()


class DatasetVersionListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionListResultSerializer()


class DatasetVersionDetailResultSerializer(serializers.Serializer):
    version = DatasetVersionReadSerializer()
    items = DatasetVersionItemReadSerializer(many=True)
    limit = serializers.IntegerField()
    offset = serializers.IntegerField()
    has_more = serializers.BooleanField()


class DatasetVersionDetailResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionDetailResultSerializer()


class DatasetVersionResolveResultSerializer(serializers.Serializer):
    version = DatasetVersionReadSerializer()


class DatasetVersionResolveResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionResolveResultSerializer()


class DatasetVersionUpdateResultSerializer(serializers.Serializer):
    version = DatasetVersionReadSerializer()
    tag_moved_from = serializers.UUIDField(allow_null=True)


class DatasetVersionUpdateResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionUpdateResultSerializer()
