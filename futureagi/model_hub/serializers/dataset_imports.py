"""Strict nested allowlists: saved sources cannot contain connector credentials."""

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField

# The windows tracer.services.dataset_sources.SOURCE_WINDOWS reads; named here
# so this module does not import the tracer app.
SOURCE_WINDOW_CHOICES = ["24h", "7d", "14d", "30d"]


class StrictSerializer(serializers.Serializer):
    def not_accepted(self, data):
        """Declared fields this payload may not carry; they are refused as unknown."""
        return set()

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = (set(data) - set(self.fields)) | (
                self.not_accepted(data) & set(data)
            )
            if unknown:
                raise serializers.ValidationError(
                    dict.fromkeys(unknown, "Unknown field.")
                )
        return super().to_internal_value(data)


class NewTargetSerializer(StrictSerializer):
    name = serializers.CharField(max_length=200)
    # The sheet's dataset kind ("rows", "conversations"); recorded, not used
    # to pick columns.
    kind = serializers.CharField(max_length=40, required=False)

    def validate_name(self, value):
        if not value.strip():
            raise serializers.ValidationError("Name the new dataset.")
        return value.strip()


class TargetSerializer(StrictSerializer):
    """An existing dataset, or a new one the import creates (exactly one)."""

    dataset_id = serializers.UUIDField(required=False)
    new = NewTargetSerializer(required=False)

    def validate(self, attrs):
        if ("dataset_id" in attrs) == ("new" in attrs):
            raise serializers.ValidationError(
                "Name either an existing dataset_id or a new dataset."
            )
        return attrs


class TraceConditionSerializer(StrictSerializer):
    key = serializers.CharField(max_length=200)
    op = serializers.ChoiceField(choices=["=", "≠", "contains"])
    value = serializers.CharField(max_length=1000, required=False, allow_blank=True)


class TraceFiltersSerializer(StrictSerializer):
    window = serializers.ChoiceField(choices=["24h", "7d", "30d"], required=False)
    conditions = TraceConditionSerializer(  # type: ignore[call-arg]
        many=True, required=False, max_length=20
    )


class MatchSerializer(StrictSerializer):
    """How a trace finds its row: a trace metadata key that holds the row id, or
    the trace's input or session id compared with a column of the target."""

    by = serializers.ChoiceField(choices=["metadata", "input", "session"])
    key = serializers.CharField(required=False, max_length=200)
    column = serializers.CharField(required=False, max_length=200)

    def validate(self, attrs):
        if attrs["by"] == "metadata":
            if "column" in attrs:
                raise serializers.ValidationError(
                    {"column": "A metadata match names a key, not a column."}
                )
            attrs.setdefault("key", "row_id")
        else:
            if "key" in attrs:
                raise serializers.ValidationError(
                    {"key": "Only a metadata match names a key."}
                )
            if not attrs.get("column"):
                raise serializers.ValidationError({"column": "Choose a column."})
        return attrs


class SourceSerializer(StrictSerializer):
    kind = serializers.ChoiceField(
        choices=["dataset", "traces", "sessions", "generate"]
    )
    dataset_id = serializers.UUIDField(required=False)
    project_id = serializers.UUIDField(required=False)
    trace_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=100, allow_empty=False
    )
    row_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, max_length=50, allow_empty=False
    )
    # The Observe selection cap (DatasetSourcePreviewSerializer.session_ids).
    session_ids = serializers.ListField(
        child=serializers.CharField(max_length=255),
        required=False,
        max_length=200,
        allow_empty=False,
    )
    basis = serializers.ChoiceField(
        choices=["description", "rows", "all", "kb"], required=False
    )
    description = serializers.CharField(
        required=False, max_length=12000, allow_blank=True
    )
    instructions = serializers.CharField(
        required=False, max_length=12000, allow_blank=True
    )
    model = serializers.CharField(required=False, max_length=255, allow_blank=True)
    n = serializers.IntegerField(required=False, min_value=1, max_value=100)
    kb_id = serializers.UUIDField(required=False)
    keep = serializers.ListField(
        child=serializers.CharField(), required=False, max_length=0
    )
    # kb_refresh re-reads the knowledge base the dataset cites (or kb_id) and
    # proposes only the passages the dataset does not cite yet.
    mode = serializers.ChoiceField(choices=["kb_refresh"], required=False)
    # A dataset copy into a new dataset: the version to read (the latest) and
    # which source columns to copy, under which new names.
    version = serializers.ChoiceField(choices=["latest"], required=False)
    column_map = serializers.DictField(
        child=serializers.CharField(max_length=200),
        required=False,
        allow_empty=False,
    )
    project_version = serializers.UUIDField(required=False)
    filters = TraceFiltersSerializer(required=False)
    # How far back an unpinned session or trace source reads (7 days without
    # one). Pinned ids are read wherever they are, so they take no window.
    window = serializers.ChoiceField(choices=SOURCE_WINDOW_CHOICES, required=False)

    def not_accepted(self, data):
        # Only a traces source carries these; elsewhere they stay unknown fields.
        return set() if data.get("kind") == "traces" else {"filters", "project_version"}

    def validate_column_map(self, value):
        if len(value) > 100:
            raise serializers.ValidationError("Copy at most 100 columns.")
        return value

    def validate(self, attrs):
        kind = attrs["kind"]
        if attrs.get("mode") and kind != "generate":
            raise serializers.ValidationError(
                "Fields do not apply to this source kind."
            )
        if attrs.get("mode") == "kb_refresh":
            if set(attrs) - {"kind", "mode", "kb_id"}:
                raise serializers.ValidationError(
                    "Fields do not apply to this source kind."
                )
            return attrs
        allowed = {
            "dataset": {"dataset_id", "row_ids", "version", "column_map"},
            "traces": {
                "project_id",
                "trace_ids",
                "project_version",
                "filters",
                "window",
            },
            "sessions": {"project_id", "session_ids", "window"},
            "generate": {
                "basis",
                "description",
                "instructions",
                "model",
                "n",
                "row_ids",
                "kb_id",
                "keep",
            },
        }[kind] | {"kind"}
        if set(attrs) - allowed:
            raise serializers.ValidationError(
                "Fields do not apply to this source kind."
            )
        required = {
            "dataset": ["dataset_id"],
            "traces": ["project_id"],
            "sessions": ["project_id"],
            "generate": ["basis", "n"],
        }[kind]
        for field in required:
            if field not in attrs:
                raise serializers.ValidationError({field: "Required."})
        if "window" in attrs and ("trace_ids" in attrs or "session_ids" in attrs):
            raise serializers.ValidationError(
                {"window": "Selected sessions or traces are read without a window."}
            )
        if kind == "generate":
            basis = attrs["basis"]
            if basis == "rows" and not attrs.get("row_ids"):
                raise serializers.ValidationError({"row_ids": "Select saved rows."})
            if basis == "kb" and not attrs.get("kb_id"):
                raise serializers.ValidationError({"kb_id": "Select a knowledge base."})
            if (
                "row_ids" in attrs
                and basis != "rows"
                or "kb_id" in attrs
                and basis != "kb"
            ):
                raise serializers.ValidationError(
                    "References must match the selected basis."
                )
        return attrs


class MappingFromSerializer(StrictSerializer):
    field = serializers.CharField(required=False, max_length=200)
    empty = serializers.BooleanField(required=False)

    def validate(self, attrs):
        if len(attrs) != 1 or ("empty" in attrs and not attrs["empty"]):
            raise serializers.ValidationError("Choose a field or empty:true.")
        return attrs


class MappingSerializer(StrictSerializer):
    target = serializers.CharField(max_length=200)
    from_ = MappingFromSerializer(source="from")

    def get_fields(self):
        fields = super().get_fields()
        fields["from"] = fields.pop("from_")
        fields["from"].source = None
        return fields


class ImportRequestSerializer(StrictSerializer):
    op = serializers.ChoiceField(choices=["preview", "commit"], default="preview")
    source = SourceSerializer()  # type: ignore[assignment]
    target = TargetSerializer()
    estimate_only = serializers.BooleanField(default=False)
    preview_id = serializers.UUIDField(required=False)
    idempotency_key = serializers.UUIDField(required=False)
    temp_ids = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False, max_length=100
    )
    edits = serializers.DictField(
        child=serializers.DictField(child=serializers.JSONField()), required=False
    )
    mapping = MappingSerializer(  # type: ignore[call-arg]
        many=True, required=False, max_length=100
    )
    expected = serializers.ChoiceField(
        choices=["empty", "production_output"], default="empty"
    )
    shape = serializers.ChoiceField(
        choices=["row", "rows", "per_trace", "match_rows"], required=False
    )
    match = MatchSerializer(required=False)
    max_trials = serializers.IntegerField(required=False, min_value=1, max_value=100)
    granularity = serializers.ChoiceField(choices=["per_trace"], required=False)
    # Production sources skip a session or trace already imported into the
    # target dataset (its row metadata names it); "none" keeps every row.
    dedupe = serializers.ChoiceField(
        choices=["none", "source_session_id", "source_trace_id"], required=False
    )

    def validate(self, attrs):
        self._validate_shapes(attrs)
        if attrs["op"] == "commit":
            if (
                attrs["estimate_only"]
                or not attrs.get("preview_id")
                or not attrs.get("idempotency_key")
            ):
                raise serializers.ValidationError(
                    "Commit needs preview_id and idempotency_key, and cannot be an estimate."
                )
        elif any(
            key in attrs
            for key in ("preview_id", "idempotency_key", "temp_ids", "edits")
        ):
            raise serializers.ValidationError(
                "Selection and replay fields are commit-only."
            )
        return attrs

    @staticmethod
    def _validate_shapes(attrs):
        source, target = attrs["source"], attrs["target"]
        matching = attrs.get("shape") == "match_rows"
        if matching:
            if source["kind"] != "traces" or "dataset_id" not in target:
                raise serializers.ValidationError(
                    "Matching reads traces into an existing dataset."
                )
            if "match" not in attrs:
                raise serializers.ValidationError({"match": "Required."})
            if "window" in source:
                raise serializers.ValidationError(
                    {"window": "A match reads its window from filters."}
                )
        elif "match" in attrs or "max_trials" in attrs:
            raise serializers.ValidationError(
                "Match fields apply only to the match_rows shape."
            )
        if "new" in target and (
            source["kind"] not in ("dataset", "sessions", "traces") or matching
        ):
            raise serializers.ValidationError(
                "A new dataset is created from a dataset, session or trace source."
            )
        dedupe = attrs.get("dedupe", "none")
        if dedupe != "none" and (
            matching
            or {"source_session_id": "sessions", "source_trace_id": "traces"}[dedupe]
            != source["kind"]
        ):
            raise serializers.ValidationError(
                {"dedupe": "Dedupe by session for sessions, by trace for traces."}
            )
        if source.get("mode") and "dataset_id" not in target:
            raise serializers.ValidationError("Refresh an existing dataset.")
        if ("column_map" in source or "version" in source) and "new" not in target:
            raise serializers.ValidationError(
                "column_map and version apply when creating a new dataset."
            )


class SourceCreateSerializer(StrictSerializer):
    name = serializers.CharField(max_length=200)
    import_ = ImportRequestSerializer(source="import")
    window = serializers.ChoiceField(choices=["7d"], default="7d")
    on_refresh = serializers.ChoiceField(choices=["append"], default="append")
    paused = serializers.BooleanField(default=False)

    def get_fields(self):
        fields = super().get_fields()
        fields["import"] = fields.pop("import_")
        fields["import"].source = None
        return fields

    def validate(self, attrs):
        config = attrs["import"]
        if (
            config["source"]["kind"] not in ("dataset", "traces")
            or config["op"] != "preview"
            or config["estimate_only"]
            or config.get("shape") == "match_rows"
            or "new" in config["target"]
        ):
            raise serializers.ValidationError(
                "Save only credential-free dataset or trace preview sources."
            )
        return attrs


class SourcePatchSerializer(StrictSerializer):
    name = serializers.CharField(max_length=200, required=False)
    window = serializers.ChoiceField(choices=["7d"], required=False)
    on_refresh = serializers.ChoiceField(choices=["append"], required=False)
    paused = serializers.BooleanField(required=False)


class PageSerializer(StrictSerializer):
    page = serializers.IntegerField(default=0, min_value=0, max_value=1000000)
    page_size = serializers.IntegerField(default=25, min_value=1, max_value=100)


class RefreshSerializer(StrictSerializer):
    idempotency_key = serializers.UUIDField()


class EmptySerializer(StrictSerializer):
    pass


class DatasetImportColumnSerializer(serializers.Serializer):
    # A column of a dataset the import will create has no id yet.
    id = serializers.UUIDField(required=False)
    name = serializers.CharField()
    data_type = serializers.CharField()


class DatasetImportTraceLinkSerializer(serializers.Serializer):
    trace_id = serializers.CharField()
    span_id = serializers.CharField()
    project_id = serializers.UUIDField()
    start_time = serializers.CharField()


class DatasetImportPreviewItemSerializer(serializers.Serializer):
    temp_id = serializers.CharField()
    # "match": an existing row that the listed traces attach to.
    status = serializers.ChoiceField(choices=["new", "match"])
    cells = serializers.DictField(child=JsonValueField(allow_null=True))
    row_id = serializers.UUIDField(required=False)
    row_label = serializers.CharField(required=False)
    traces = DatasetImportTraceLinkSerializer(many=True, required=False)
    session_id = serializers.CharField(required=False)
    trace_id = serializers.CharField(required=False)
    # A session's own ids, which deduplication also matches on.
    source_session_ids = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    # The traces a session row holds; a later trace import skips them.
    source_trace_ids = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class DatasetImportSkippedItemSerializer(serializers.Serializer):
    temp_id = serializers.CharField()
    session_id = serializers.CharField(required=False)
    trace_id = serializers.CharField(required=False)


class DatasetImportUnmatchedItemsSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    listed = serializers.ListField(child=serializers.CharField())


class DatasetImportNewDatasetSerializer(serializers.Serializer):
    name = serializers.CharField()
    rows = serializers.IntegerField(min_value=0)
    columns = serializers.IntegerField(min_value=0)
    note = serializers.CharField()


class DatasetImportPreviewSummarySerializer(serializers.Serializer):
    add = serializers.IntegerField(min_value=0)
    skip_duplicates = serializers.IntegerField(min_value=0)
    needs_review = serializers.IntegerField(min_value=0)
    rejected = serializers.IntegerField(min_value=0)
    # match_rows only: rows that got a trace, the rows and traces left over
    # (the first 50 listed), and how many traces a row's latest ones replaced.
    matched = serializers.IntegerField(min_value=0, required=False)
    unmatched_rows = serializers.IntegerField(min_value=0, required=False)
    unmatched_row_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False
    )
    unmatched_row_labels = serializers.ListField(
        child=serializers.CharField(), required=False
    )
    unmatched_items = DatasetImportUnmatchedItemsSerializer(required=False)
    rows_with_more_than_trials = serializers.IntegerField(min_value=0, required=False)
    superseded_traces = serializers.IntegerField(min_value=0, required=False)


class DatasetImportEstimateSerializer(StrictSerializer):
    columns = DatasetImportColumnSerializer(many=True)
    estimate = serializers.ChoiceField(choices=[None], allow_null=True)
    supported_basis = serializers.ListField(
        child=serializers.ChoiceField(choices=["description", "rows", "all", "kb"])
    )
    # Creating a new dataset: what the first version will hold.
    v1 = DatasetImportNewDatasetSerializer(required=False)


class DatasetImportBatchSerializer(StrictSerializer):
    columns = DatasetImportColumnSerializer(many=True)
    preview_id = serializers.UUIDField()
    items = DatasetImportPreviewItemSerializer(many=True)
    total = serializers.IntegerField(min_value=0)
    summary = DatasetImportPreviewSummarySerializer()
    v1 = DatasetImportNewDatasetSerializer(required=False)
    skipped = DatasetImportSkippedItemSerializer(many=True, required=False)


class DatasetImportPreviewResultSerializer(
    DatasetImportBatchSerializer, DatasetImportEstimateSerializer
):
    """Both 200 variants include columns; estimate_only returns no preview batch."""

    class Meta:
        swagger_schema_fields = {
            "description": (
                "An estimate returns columns, estimate (null), and supported_basis. "
                "A preview returns columns, preview_id, items, total, and summary."
            )
        }

    def get_fields(self):
        # Swagger 2 has no oneOf. Document both sets of fields, requiring only
        # their intersection in the schema, but validate the actual variant.
        fields = super().get_fields()
        for name, field in fields.items():
            if name != "columns":
                field.required = False
        return fields

    def to_internal_value(self, data):
        if isinstance(data, dict) and "estimate" in data:
            return DatasetImportEstimateSerializer().to_internal_value(data)
        return DatasetImportBatchSerializer().to_internal_value(data)

    def to_representation(self, instance):
        if "estimate" in instance:
            return DatasetImportEstimateSerializer().to_representation(instance)
        return DatasetImportBatchSerializer().to_representation(instance)


class DatasetImportPreviewResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetImportPreviewResultSerializer()


class DatasetImportCompletionSerializer(serializers.Serializer):
    dataset_id = serializers.UUIDField()
    rows_created = serializers.IntegerField(min_value=0)
    added = serializers.IntegerField(min_value=0)
    # Set when the import created the dataset, or matched traces to its rows.
    dataset_name = serializers.CharField(required=False)
    rows_updated = serializers.IntegerField(min_value=0, required=False)
    matched = serializers.IntegerField(min_value=0, required=False)
    skipped_duplicates = serializers.IntegerField(min_value=0, required=False)

    class Meta:
        # Keep x-nullable on the nested object, not alongside a Swagger 2 $ref.
        ref_name = None


class DatasetImportJobResultSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()
    state = serializers.ChoiceField(choices=["preview", "queued", "failed", "done"])
    dataset_id = serializers.UUIDField()
    done = serializers.IntegerField(min_value=0)
    total = serializers.IntegerField(min_value=0)
    result = DatasetImportCompletionSerializer(allow_null=True)
    error = serializers.CharField(allow_null=True)


class DatasetImportJobResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetImportJobResultSerializer()


class DatasetImportSourceResultSerializer(SourceCreateSerializer):
    id = serializers.UUIDField()
    # These are optional on create, but always included in describe_source.
    window = serializers.ChoiceField(choices=["7d"])
    on_refresh = serializers.ChoiceField(choices=["append"])
    paused = serializers.BooleanField()


class DatasetImportSourceResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetImportSourceResultSerializer()


class DatasetImportSourceListResultSerializer(serializers.Serializer):
    sources = DatasetImportSourceResultSerializer(many=True)
    total = serializers.IntegerField(min_value=0)
    page = serializers.IntegerField(min_value=0)
    page_size = serializers.IntegerField(min_value=1, max_value=100)


class DatasetImportSourceListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetImportSourceListResultSerializer()


class DatasetImportSourceDeleteResultSerializer(serializers.Serializer):
    deleted = serializers.BooleanField()


class DatasetImportSourceDeleteResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetImportSourceDeleteResultSerializer()
