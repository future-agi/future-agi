"""Bounded, strict contracts for dataset correction proposals and decisions."""

from rest_framework import serializers as s


class StrictSerializer(s.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = set(data) - set(self.fields)
            if unknown:
                raise s.ValidationError({key: ["Unknown field."] for key in unknown})
        return super().to_internal_value(data)


class ExactText(s.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            raise s.ValidationError("Expected text.")
        return super().to_internal_value(data)


class CorrectionSourceSerializer(StrictSerializer):
    queue_id = s.UUIDField()
    queue_name = ExactText(required=False, max_length=255)
    item_id = s.UUIDField(required=False)


class CorrectionCreateSerializer(StrictSerializer):
    row_id = s.UUIDField()
    column_id = s.UUIDField()
    value = ExactText(
        allow_blank=True, allow_null=True, trim_whitespace=False, max_length=100000
    )
    reason = ExactText(max_length=2000)
    source = CorrectionSourceSerializer(required=False)  # type: ignore[assignment]


class CorrectionQuerySerializer(StrictSerializer):
    page = s.IntegerField(default=0, min_value=0, max_value=10000)
    page_size = s.IntegerField(default=100, min_value=1, max_value=100)
    queue_id = s.UUIDField(required=False)
    status = s.ChoiceField(
        choices=["suggested", "applied", "dismissed"], required=False
    )


class CorrectionPatchSerializer(StrictSerializer):
    status = s.ChoiceField(choices=["applied", "dismissed"])


class CorrectionPersonSerializer(s.Serializer):
    id = s.UUIDField(allow_null=True)
    name = s.CharField()


class CorrectionSerializer(s.Serializer):
    id = s.UUIDField()
    dataset_id = s.UUIDField()
    row_id = s.UUIDField()
    row_label = s.CharField()
    column_id = s.UUIDField()
    column_name = s.CharField()
    reviewer = CorrectionPersonSerializer()
    before = s.CharField(allow_null=True, allow_blank=True)
    after = s.CharField(allow_null=True, allow_blank=True)
    current = s.CharField(allow_null=True, allow_blank=True)
    reason = s.CharField()
    source = s.JSONField()  # type: ignore[assignment]
    status = s.ChoiceField(choices=["suggested", "applied", "dismissed"])
    stale = s.BooleanField()
    in_dataset = s.BooleanField()
    applied_version = s.IntegerField(allow_null=True)
    created_at = s.DateTimeField()
    updated_at = s.DateTimeField()


class CorrectionResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = CorrectionSerializer()


class CorrectionListResultSerializer(s.Serializer):
    corrections = CorrectionSerializer(many=True)
    can_apply = s.BooleanField()
    total = s.IntegerField()
    page = s.IntegerField()
    page_size = s.IntegerField()
    has_more = s.BooleanField()


class CorrectionListResponseSerializer(s.Serializer):
    status = s.BooleanField()
    result = CorrectionListResultSerializer()


class CorrectionErrorSerializer(s.Serializer):
    status = s.BooleanField()
    result = s.CharField()
    details = s.JSONField(required=False)
