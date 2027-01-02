from django.db import transaction
from rest_framework import serializers

from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices

# Providers whose api-key / assistant verification is actually implemented.
VERIFIABLE_PROVIDERS = [
    ProviderChoices.VAPI.value,
    ProviderChoices.RETELL.value,
    ProviderChoices.BLAND.value,
]


class ObservabilityProviderSerializer(serializers.ModelSerializer):
    project_name = serializers.CharField(
        write_only=True,
        required=False,
        help_text="Name of the project. If it doesn't exist, it will be created.",
    )
    sync_health = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = ObservabilityProvider
        fields = [
            "id",
            "project",
            "project_name",
            "provider",
            "enabled",
            "organization",
            "workspace",
            "metadata",
            "last_fetched_at",
            "sync_health",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "organization",
            "workspace",
            "project",
            "last_fetched_at",
            "sync_health",
        ]

    def get_sync_health(self, obj: ObservabilityProvider) -> dict | None:
        state = obj.poll_state if isinstance(obj.poll_state, dict) else {}
        health = state.get("sync_health")
        if not isinstance(health, dict):
            return None
        return {k: v for k, v in health.items() if k != "credential_fingerprint"}

    def create(self, validated_data):
        """
        Custom create method to handle the `project_name` field.
        """
        validated_data.pop("project_name", None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        """
        Custom update method to prevent changing the project.
        """
        if "project_name" in self.initial_data or "project" in self.initial_data:
            raise serializers.ValidationError(
                {"project": "Project cannot be changed after creation."}
            )
        # Use the current enabled flag and checkpoint, not the snapshot used
        # for validation. An ordinary settings save must not renew poll grace.
        with transaction.atomic():
            row = (
                ObservabilityProvider.objects.using("default")
                .select_for_update(of=("self",), no_key=True)
                .get(pk=instance.pk, organization_id=instance.organization_id)
            )
            was_polling_retell = row.enabled and row.provider == ProviderChoices.RETELL
            row.provider = validated_data.get("provider", row.provider)
            row.enabled = validated_data.get("enabled", row.enabled)
            is_polling_retell = row.enabled and row.provider == ProviderChoices.RETELL
            if is_polling_retell and not was_polling_retell:
                row.mark_poll_start()
            row.clear_sync_backoff()
            return super().update(row, validated_data)


class VerifyApiKeyRequestSerializer(serializers.Serializer):
    """verify_api_key body. provider is constrained to the providers the verify
    logic actually supports, so the contract advertises only those (not the full
    enum) and an unsupported provider is rejected at validation."""

    provider = serializers.ChoiceField(choices=VERIFIABLE_PROVIDERS)
    api_key = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    agent_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class VerifyAssistantIdRequestSerializer(serializers.Serializer):
    """verify_assistant_id body; provider constrained to the verifiable set."""

    provider = serializers.ChoiceField(choices=VERIFIABLE_PROVIDERS)
    assistant_id = serializers.CharField(
        required=False, allow_blank=True, allow_null=True
    )
    api_key = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    agent_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class VerifyResponseSerializer(serializers.Serializer):
    """verify_* success envelope: a status flag and a human-readable message."""

    status = serializers.BooleanField(default=True)
    result = serializers.CharField()


class ObservabilityProviderListMetadataSerializer(serializers.Serializer):
    total_count = serializers.IntegerField()
    current_page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    total_pages = serializers.IntegerField()
    next_page = serializers.IntegerField(allow_null=True)


class ObservabilityProviderListResultSerializer(serializers.Serializer):
    metadata = ObservabilityProviderListMetadataSerializer()
    providers = ObservabilityProviderSerializer(many=True)


class ObservabilityProviderListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ObservabilityProviderListResultSerializer()
