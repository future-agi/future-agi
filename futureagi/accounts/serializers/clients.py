"""Serializers for GET /accounts/clients/."""

from rest_framework import serializers


class ClientReplacementSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    package = serializers.CharField()


class ClientMigrationRowSerializer(serializers.Serializer):
    label = serializers.CharField()  # type: ignore[assignment]  # the API field is named label, as Field's own
    old = serializers.CharField()
    new = serializers.CharField()


class ClientLibraryItemSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    package = serializers.CharField(allow_blank=True)
    language = serializers.ChoiceField(
        choices=["python", "typescript", "go"], allow_null=True
    )
    version = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(
        choices=[
            "current",
            "maintained",
            "deprecated",
            "unsupported",
            "removed",
            "unidentified",
        ]
    )
    unsupported_from = serializers.DateField(allow_null=True)
    removed_in = serializers.CharField(allow_null=True)
    replacement = ClientReplacementSerializer(allow_null=True)
    guide_url = serializers.URLField(allow_null=True)
    last_seen_at = serializers.DateTimeField()


class ClientNoticeSerializer(serializers.Serializer):
    client_id = serializers.CharField()
    client_name = serializers.CharField()
    package = serializers.CharField()
    replacement = ClientReplacementSerializer(allow_null=True)
    status = serializers.ChoiceField(choices=["deprecated", "unsupported", "removed"])
    unsupported_from = serializers.DateField(allow_null=True)
    removed_in = serializers.CharField(allow_null=True)
    guide_url = serializers.URLField(allow_null=True)
    import_notice = serializers.CharField()
    migration = ClientMigrationRowSerializer(many=True)
    rollback_pin = serializers.CharField(allow_null=True)


class ClientRegistryEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    package = serializers.CharField()
    language = serializers.ChoiceField(choices=["python", "typescript", "go"])
    status = serializers.ChoiceField(
        choices=["current", "maintained", "deprecated", "unsupported", "removed"]
    )
    import_patterns = serializers.ListField(child=serializers.CharField())
    unsupported_from = serializers.DateField(allow_null=True)
    removed_in = serializers.CharField(allow_null=True)
    guide_url = serializers.URLField(allow_null=True)
    replacement_id = serializers.CharField(allow_null=True)


class ClientLibrariesResponseSerializer(serializers.Serializer):
    window_days = serializers.IntegerField()
    clients = ClientLibraryItemSerializer(many=True)
    notice = ClientNoticeSerializer(allow_null=True)
    registry = ClientRegistryEntrySerializer(many=True)
