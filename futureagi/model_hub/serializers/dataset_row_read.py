"""Wire contract for reading one dataset row."""

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField

ROW_SOURCE_TYPES = (
    "trace",
    "span",
    "session",
    "file",
    "huggingface",
    "generated",
    "copied",
)


class DatasetRowReadCellMetadataSerializer(serializers.Serializer):
    response_time_ms = serializers.FloatField(allow_null=True)
    token_count = serializers.IntegerField(allow_null=True)
    annotation = serializers.ChoiceField(
        choices=["auto", "verified", "human"], allow_null=True
    )


class DatasetRowReadCellSerializer(serializers.Serializer):
    """One column's value in the row, as get-row-data returns it."""

    cell_id = serializers.UUIDField()
    cell_value = serializers.CharField(allow_null=True, allow_blank=True)
    metadata = DatasetRowReadCellMetadataSerializer()
    status = serializers.CharField(allow_blank=True)
    value_infos = JsonValueField(allow_null=True)
    feedback_info = JsonValueField(allow_null=True)


class DatasetRowReadSourceSerializer(serializers.Serializer):
    """Where the row came from. Ids are present only when the source has them."""

    type = serializers.ChoiceField(choices=ROW_SOURCE_TYPES)
    label = serializers.CharField()  # type: ignore[assignment]
    project_id = serializers.UUIDField(required=False)
    trace_id = serializers.CharField(required=False)
    span_id = serializers.CharField(required=False)
    session_id = serializers.CharField(required=False)
    file_name = serializers.CharField(required=False)
    expired = serializers.BooleanField(required=False)


class _RowKindField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class _ExpectedSourceField(serializers.DictField):
    def to_internal_value(self, data):
        if isinstance(data, str):
            data = {"kind": data}
        value = super().to_internal_value(data)
        kind = value.get("kind")
        if not isinstance(kind, str) or not kind.strip() or len(kind) > 64:
            raise serializers.ValidationError("Expected source requires a text kind.")
        return value


class _ProductionContextField(serializers.DictField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        for key in ("outcome", "criterion", "reason", "reply", "template_id"):
            if value.get(key) is not None and not isinstance(value[key], str):
                raise serializers.ValidationError({key: "Expected text or null."})
        turn = value.get("failing_turn")
        if turn is not None and (type(turn) is not int or turn < 1):
            raise serializers.ValidationError(
                {"failing_turn": "Expected a positive integer or null."}
            )
        return value


class DatasetRowContextSerializer(serializers.Serializer):
    """Mutable imported context, not authoritative RowSource provenance."""

    kind = _RowKindField(required=False, allow_null=True, max_length=64)
    expected_source = _ExpectedSourceField(
        child=JsonValueField(allow_null=True),
        required=False,
        allow_null=True,
    )
    content = serializers.DictField(
        child=JsonValueField(allow_null=True),
        required=False,
        allow_null=True,
    )


class DatasetRowReadMetaSerializer(serializers.Serializer):
    production = _ProductionContextField(
        child=JsonValueField(allow_null=True),
        required=False,
        allow_null=True,
        help_text="Imported failure context; not trusted source provenance.",
    )
    source = DatasetRowReadSourceSerializer(required=False)  # type: ignore[assignment]
    metadata = serializers.DictField(
        child=JsonValueField(allow_null=True),
        required=False,
        help_text="User metadata, including tags; never trusted provenance.",
    )
    status = serializers.ChoiceField(
        choices=["draft", "needs_review", "approved", "archived"],
        required=False,
    )
    status_reason = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
    )


class DatasetRowReadResultSerializer(DatasetRowContextSerializer):
    row_id = serializers.UUIDField()
    order = serializers.IntegerField()
    row_meta = DatasetRowReadMetaSerializer()
    # One entry per visible column, keyed by the column id.
    cells = serializers.DictField(child=DatasetRowReadCellSerializer())


class DatasetRowReadResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetRowReadResultSerializer()
