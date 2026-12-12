"""Concrete contracts for immutable dataset-version comparisons."""

from rest_framework import serializers

from tfc.utils.serializer_fields import JsonValueField


class VersionChangeCountsSerializer(serializers.Serializer):
    added = serializers.IntegerField(min_value=0)
    modified = serializers.IntegerField(min_value=0)
    deleted = serializers.IntegerField(min_value=0)
    split_changes = serializers.IntegerField(min_value=0)
    status_changes = serializers.IntegerField(min_value=0)


class VersionChangeCellSerializer(serializers.Serializer):
    column_name = serializers.CharField(allow_blank=True)
    before = JsonValueField(allow_null=True)
    after = JsonValueField(allow_null=True)


class VersionChangeSplitsSerializer(serializers.Serializer):
    before = serializers.ListField(child=serializers.CharField())
    after = serializers.ListField(child=serializers.CharField())


class VersionChangePreviewSerializer(serializers.Serializer):
    column_id = serializers.CharField()
    column_name = serializers.CharField(allow_blank=True)
    value = serializers.CharField()


class VersionChangeIdentitySerializer(serializers.Serializer):
    row_id = serializers.UUIDField()
    order = serializers.IntegerField(allow_null=True)
    row_label = serializers.CharField()


class VersionChangeRowSerializer(VersionChangeIdentitySerializer):
    kind = serializers.ChoiceField(choices=["added", "modified", "deleted", "splits"])
    version = serializers.IntegerField(min_value=1)
    cells = serializers.DictField(child=VersionChangeCellSerializer())
    splits = VersionChangeSplitsSerializer()
    preview = VersionChangePreviewSerializer(allow_null=True)


class VersionChangeStatusSerializer(VersionChangeIdentitySerializer):
    # Explicit snapshots preserve the caller's original status metadata.
    before = JsonValueField(allow_null=True)
    after = JsonValueField(allow_null=True)


class VersionChangeSplitDefinitionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    color = serializers.CharField()


class DatasetVersionChangesResultSerializer(serializers.Serializer):
    from_version = serializers.IntegerField(min_value=0)
    to = serializers.IntegerField(min_value=1)
    counts = VersionChangeCountsSerializer()
    rows = VersionChangeRowSerializer(many=True)
    status_rows = VersionChangeStatusSerializer(many=True)
    split_defs = VersionChangeSplitDefinitionSerializer(many=True)
    emptied_by_type_change = serializers.ListField(
        child=serializers.CharField(),
        max_length=0,
    )
    has_more = serializers.BooleanField()

    def get_fields(self):
        fields = super().get_fields()
        # The wire key is a Python keyword, not "from_version".
        fields["from"] = fields.pop("from_version")
        return fields


class DatasetVersionChangesResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = DatasetVersionChangesResultSerializer()
