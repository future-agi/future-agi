import logging

from rest_framework import serializers

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.services.url_safety import (
    SMTP_PRIVATE_HOST_ERROR,
    ensure_public_smtp_host_port,
)
from integrations.services.credentials import CredentialManager

logger = logging.getLogger(__name__)

VALID_EVENTS = [e[0] for e in AgentccEmailAlert.EVENT_CHOICES]
VALID_PROVIDERS = [p[0] for p in AgentccEmailAlert.PROVIDER_CHOICES]


class AgentccEmailAlertSerializer(serializers.ModelSerializer):
    provider_config = serializers.SerializerMethodField()

    class Meta:
        model = AgentccEmailAlert
        fields = [
            "id",
            "organization",
            "name",
            "recipients",
            "events",
            "thresholds",
            "provider",
            "provider_config",
            "is_active",
            "cooldown_minutes",
            "last_triggered_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "last_triggered_at",
            "created_at",
            "updated_at",
        ]

    def get_provider_config(self, obj):
        """Return masked config (hide sensitive values)."""
        if not obj.encrypted_config:
            return {}
        try:
            config = CredentialManager.decrypt(bytes(obj.encrypted_config))
            masked = {}
            for key, value in config.items():
                if key in ("api_key", "password") and value:
                    masked[key] = (
                        value[:4] + "..." + value[-4:] if len(value) > 8 else "****"
                    )
                else:
                    masked[key] = value
            return masked
        except Exception:
            logger.exception(
                "Failed to decrypt email alert config for alert %s", obj.id
            )
            return {}


class AgentccEmailAlertWriteSerializer(serializers.ModelSerializer):
    provider_config = serializers.JSONField(required=False, default=dict)

    class Meta:
        model = AgentccEmailAlert
        fields = [
            "name",
            "recipients",
            "events",
            "thresholds",
            "provider",
            "provider_config",
            "is_active",
            "cooldown_minutes",
        ]

    def validate_recipients(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("recipients must be a JSON array")
        for email in value:
            if not isinstance(email, str) or "@" not in email:
                raise serializers.ValidationError(f"Invalid email: {email}")
        return value

    def validate_events(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("events must be a JSON array")
        for event in value:
            if event not in VALID_EVENTS:
                raise serializers.ValidationError(
                    f"Invalid event '{event}'. Valid: {', '.join(VALID_EVENTS)}"
                )
        return value

    def validate_provider(self, value):
        if value not in VALID_PROVIDERS:
            raise serializers.ValidationError(
                f"Invalid provider '{value}'. Valid: {', '.join(VALID_PROVIDERS)}"
            )
        return value

    def validate_provider_config(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("provider_config must be a JSON object")
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        instance = (
            self.instance if isinstance(self.instance, AgentccEmailAlert) else None
        )
        default_provider = instance.provider if instance is not None else "sendgrid"
        effective_provider = attrs.get("provider", default_provider)
        if effective_provider != "smtp":
            return attrs

        incoming_config = attrs.get("provider_config")
        if instance is not None:
            if "provider" not in attrs and "provider_config" not in attrs:
                return attrs
            current_config = {}
            if instance.encrypted_config:
                current_config = CredentialManager.decrypt(
                    bytes(instance.encrypted_config)
                )
            effective_config = {**current_config, **(incoming_config or {})}
        else:
            effective_config = incoming_config or {}

        host = effective_config.get("host")
        port = effective_config.get("port", 587)
        if host is not None or "port" in effective_config:
            try:
                ensure_public_smtp_host_port(host, port, SMTP_PRIVATE_HOST_ERROR)
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"provider_config": str(exc)}
                ) from None
        return attrs

    def create(self, validated_data):
        provider_config = validated_data.pop("provider_config", {})
        instance = AgentccEmailAlert.no_workspace_objects.create(**validated_data)
        if provider_config:
            instance.encrypted_config = CredentialManager.encrypt(provider_config)
            instance.save(update_fields=["encrypted_config"])
        return instance

    def update(self, instance, validated_data):
        provider_config = validated_data.pop("provider_config", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        if provider_config is not None:
            current_config = {}
            if instance.encrypted_config:
                current_config = CredentialManager.decrypt(
                    bytes(instance.encrypted_config)
                )
            instance.encrypted_config = CredentialManager.encrypt(
                {**current_config, **provider_config}
            )
        instance.save()
        return instance


class AgentccEmailAlertTestSerializer(serializers.Serializer):
    recipient_override = serializers.EmailField(required=False)
