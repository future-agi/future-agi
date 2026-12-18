from rest_framework import serializers


class TranslationQuerySerializer(serializers.Serializer):
    include_statistics = serializers.BooleanField(required=False, default=True)
    row_id = serializers.UUIDField(required=False)
    version = serializers.CharField(required=False, max_length=36)


class TranslationRequestSerializer(serializers.Serializer):
    row_id = serializers.UUIDField(required=False, allow_null=True)
    column_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list, max_length=16
    )
    target = serializers.CharField(required=False, default="", max_length=32)


class TranslationLanguageSerializer(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()


class TranslationFieldSerializer(serializers.Serializer):
    column_id = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.CharField(allow_null=True)
    character_count = serializers.IntegerField(min_value=0, allow_null=True)
    language = serializers.CharField(allow_null=True)
    language_name = serializers.CharField(allow_null=True)
    available = serializers.ListField(child=serializers.CharField())


class TranslationOtherRowsSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0)
    row_ids = serializers.ListField(child=serializers.UUIDField())


class TranslationLimitsSerializer(serializers.Serializer):
    max_fields = serializers.IntegerField(min_value=1)
    max_characters = serializers.IntegerField(min_value=1)


class TranslationInfoSerializer(serializers.Serializer):
    statistics_included = serializers.BooleanField()
    limits = TranslationLimitsSerializer()
    dataset_language = serializers.CharField(allow_null=True)
    dataset_language_name = serializers.CharField(allow_null=True)
    other_language_rows = TranslationOtherRowsSerializer()
    languages = TranslationLanguageSerializer(many=True)
    model = serializers.CharField(allow_null=True)
    fields = TranslationFieldSerializer(many=True)  # type: ignore[assignment]
    row_id = serializers.UUIDField(required=False)
    read_only = serializers.CharField(required=False)  # type: ignore[assignment]


class TranslationItemSerializer(serializers.Serializer):
    column_id = serializers.UUIDField()
    name = serializers.CharField()
    source_language = serializers.CharField(allow_null=True)
    text = serializers.CharField(trim_whitespace=False)
    cached = serializers.BooleanField()


class TranslationResultSerializer(serializers.Serializer):
    target = serializers.CharField()
    target_name = serializers.CharField()
    model = serializers.CharField()
    translations = TranslationItemSerializer(many=True)
    cost_usd = serializers.FloatField(allow_null=True, min_value=0)


class TranslationInfoResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TranslationInfoSerializer()


class TranslationResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = TranslationResultSerializer()
