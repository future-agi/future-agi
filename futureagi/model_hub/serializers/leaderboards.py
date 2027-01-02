"""Strict leaderboard inputs and the caller's read envelopes."""

from rest_framework import serializers as s

from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
from model_hub.serializers.results_runs import StrictQuerySerializer
from tfc.utils.api_serializers import StrictInputSerializer
from tfc.utils.serializer_fields import StringOrObjectField


class BoardColumnSerializer(StrictInputSerializer):
    key = s.CharField(max_length=256)
    label = s.CharField(
        max_length=200, allow_null=True, allow_blank=True, required=False, default=None
    )


class BoardSortSerializer(StrictInputSerializer):
    column = s.CharField(max_length=256)
    dir = s.ChoiceField(choices=["asc", "desc"])


class BoardWriteSerializer(StrictInputSerializer):
    name = s.CharField(
        max_length=200,
        error_messages={
            "blank": "Give the leaderboard a name.",
            "required": "Give the leaderboard a name.",
        },
    )
    dataset_ids = s.ListField(
        child=s.UUIDField(),
        min_length=1,
        max_length=20,
        error_messages={
            "min_length": "Pick at least one dataset.",
        },
    )
    columns = BoardColumnSerializer(
        many=True,
        allow_empty=False,
        max_length=50,
        error_messages={"empty": "Pick at least one column."},
    )
    run_filter = s.CharField(max_length=2000, allow_blank=True, default="")
    sort = BoardSortSerializer(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        if "columns" in attrs and any("key" not in c for c in attrs["columns"]):
            raise s.ValidationError({"columns": "Every column needs a key."})
        if "columns" in attrs:
            keys = [column["key"] for column in attrs["columns"]]
            if len(keys) != len(set(keys)):
                raise s.ValidationError({"columns": "Column keys must be unique."})
        if attrs.get("sort") is not None and set(attrs["sort"]) != {"column", "dir"}:
            raise s.ValidationError({"sort": "Sort needs a column and direction."})
        return attrs


class BoardPatchSerializer(BoardWriteSerializer):
    # A source can be soft-deleted after the board is created. PATCH must be
    # able to remove that last unavailable source from the definition.
    dataset_ids = s.ListField(
        child=s.UUIDField(),
        min_length=0,
        max_length=20,
    )
    updated_at = s.DateTimeField(
        required=False,
        help_text=(
            "The updated_at the edit was made from. When it no longer matches, "
            "the edit is refused with 409 instead of reverting a newer save."
        ),
    )


class BoardQuerySerializer(StrictQuerySerializer):
    snapshot = s.RegexField(r"^[a-f0-9]{64}$", required=False)
    limit = s.IntegerField(min_value=1, max_value=500, default=100)
    offset = s.IntegerField(min_value=0, max_value=1000000, default=0)


class BoardDefinitionSerializer(BoardWriteSerializer):
    id = s.UUIDField()
    created_by = s.CharField(allow_blank=True)
    created_at = s.DateTimeField()
    updated_at = s.DateTimeField()


class BoardDatasetSerializer(s.Serializer):
    id = s.UUIDField()
    name = s.CharField()


class BoardRowSerializer(s.Serializer):
    rank = s.IntegerField(allow_null=True)
    run_id = s.UUIDField()
    label = s.CharField(allow_null=True)
    name = s.CharField(allow_null=True, allow_blank=True)
    experiment_id = s.UUIDField(allow_null=True)
    experiment_name = s.CharField(allow_null=True, allow_blank=True)
    dataset_id = s.UUIDField()
    dataset = s.CharField()
    tags = s.ListField(child=s.CharField())
    status = s.CharField(allow_null=True)
    created_at = s.DateTimeField(allow_null=True)
    values = s.DictField(child=s.FloatField(allow_null=True))
    n = s.DictField(child=s.IntegerField(allow_null=True))


class BoardPageSerializer(s.Serializer):
    snapshot = s.CharField()
    count = s.IntegerField()
    limit = s.IntegerField()
    offset = s.IntegerField()
    next = s.IntegerField(allow_null=True)


class BoardReadSerializer(BoardPageSerializer):
    definition = BoardDefinitionSerializer()
    unavailable_dataset_count = s.IntegerField(
        help_text=(
            "Sources the caller cannot read (deleted, moved or not shared with "
            "them). They are counted, not named, and left out of dataset_ids."
        )
    )
    datasets = BoardDatasetSerializer(many=True)
    columns = s.ListField(child=s.DictField())
    rows = BoardRowSerializer(many=True)
    unranked = BoardRowSerializer(many=True)
    left_out = s.DictField(child=s.IntegerField())
    matched = s.IntegerField()
    filter_error = s.CharField(allow_null=True)
    empty_reason = s.ChoiceField(
        choices=["no_runs", "legacy_only", "filter_mismatch"],
        allow_null=True,
        help_text=(
            "Why the board lists no run; null when it lists any. legacy_only: "
            "the datasets' experiments predate tracked runs; no_runs: the "
            "datasets have no runs; filter_mismatch: no finished run matches "
            "the board's filter."
        ),
    )


class BoardSummarySerializer(BoardDefinitionSerializer):
    unavailable_dataset_count = s.IntegerField(
        help_text=(
            "Sources the caller cannot read (deleted, moved or not shared with "
            "them). They are counted, not named, and left out of dataset_ids."
        )
    )
    datasets = BoardDatasetSerializer(many=True)
    row_count = s.IntegerField(
        allow_null=True,
        help_text="Ranked rows; null when the board's runs could not be read.",
    )
    read_error = s.CharField(
        allow_null=True,
        help_text="Why the board's runs could not be read; null when they were.",
    )


class BoardListSerializer(BoardPageSerializer):
    results = BoardSummarySerializer(many=True)


class BoardResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = BoardReadSerializer()


class BoardListResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = BoardListSerializer()


class BoardDeletedSerializer(s.Serializer):
    deleted = s.UUIDField()


class BoardDeletedResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = BoardDeletedSerializer()


class BoardValidationResultSerializer(s.Serializer):
    message = s.CharField()
    errors = s.DictField(child=s.CharField())


class BoardErrorResultField(StringOrObjectField):
    class Meta:
        swagger_schema_fields = {
            "type": "object",
            "x-string-or-object": True,
            "properties": {
                "message": {"type": "string"},
                "errors": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
            },
            "required": ["message", "errors"],
        }

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if isinstance(value, dict):
            serializer = BoardValidationResultSerializer(data=value)
            serializer.is_valid(raise_exception=True)
            return serializer.validated_data
        return value


class BoardErrorResponseSerializer(ModelHubErrorResponseSerializer):
    result = BoardErrorResultField(required=False, allow_null=True)
