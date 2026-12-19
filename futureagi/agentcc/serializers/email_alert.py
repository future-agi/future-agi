import logging

from rest_framework import serializers

from agentcc.models.email_alert import AgentccEmailAlert
from agentcc.serializers.notification_filters import NotificationFiltersSerializer
from agentcc.services.notification_filters import FilterError, normalize_filters
from agentcc.services.url_safety import (
    SMTP_PRIVATE_HOST_ERROR,
    ensure_public_smtp_host_port,
)
from integrations.services.credentials import CredentialManager

logger = logging.getLogger(__name__)

VALID_EVENTS = [e[0] for e in AgentccEmailAlert.EVENT_CHOICES]
VALID_PROVIDERS = [p[0] for p in AgentccEmailAlert.PROVIDER_CHOICES]
CREDENTIAL_KEYS = ("api_key", "password")
MASKED_CREDENTIAL = "****"
SENSITIVE_CONFIG_KEYS = frozenset({"api_key", "password"})


class AgentccEmailAlertSerializer(serializers.ModelSerializer):
    provider_config = serializers.SerializerMethodField()
    # Whether a Temporal worker is sending event emails, set by the list view
    # (None elsewhere): with none, events are not emailed.
    delivery_worker_available = serializers.SerializerMethodField()
    filters = NotificationFiltersSerializer(read_only=True)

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
            "filters",
            "last_triggered_at",
            "last_error",
            "last_error_at",
            "delivery_worker_available",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "last_triggered_at",
            "last_error",
            "last_error_at",
            "created_at",
            "updated_at",
        ]

    def get_delivery_worker_available(self, obj):
        return self.context.get("delivery_worker_available")

    def get_provider_config(self, obj):
        """Return masked config (hide sensitive values)."""
        if not obj.encrypted_config:
            return {}
        try:
            config = CredentialManager.decrypt(bytes(obj.encrypted_config))
            masked = {}
            for key, value in config.items():
                if (
                    isinstance(key, str)
                    and key.lower() in SENSITIVE_CONFIG_KEYS
                    and value
                ):
                    masked[key] = MASKED_CREDENTIAL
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
    filters = NotificationFiltersSerializer(required=False)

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
            "filters",
        ]

    def validate_filters(self, value):
        try:
            return normalize_filters(value)
        except FilterError as exc:
            raise serializers.ValidationError(str(exc)) from exc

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
        for key in CREDENTIAL_KEYS:
            if key in value and not isinstance(value[key], str):
                raise serializers.ValidationError(f"{key} must be a string")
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
            effective_config = _merge_smtp_provider_config(
                current_config, incoming_config or {}
            )
        else:
            effective_config = _merge_smtp_provider_config({}, incoming_config or {})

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
        if validated_data.get("provider") == "smtp" and provider_config:
            provider_config = _merge_smtp_provider_config({}, provider_config)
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
            if instance.provider == "smtp":
                merged_config = _merge_smtp_provider_config(
                    current_config, provider_config
                )
            else:
                merged_config = {**current_config, **provider_config}
            instance.encrypted_config = CredentialManager.encrypt(merged_config)
        instance.save()
        return instance


def _normalize_smtp_host(host) -> str:
    return host.strip().lower() if isinstance(host, str) else ""


def _merge_smtp_provider_config(current_config: dict, incoming_config: dict) -> dict:
    """Merge SMTP provider_config updates with secure TLS reset on relay host change.

    ``use_tls: null`` is treated as unset (never as an explicit False override).
    When the relay ``host`` changes, ``use_tls`` resets to ``True`` unless the
    caller explicitly changes it to a different boolean than the previous relay's
    setting (so a UI dialog resending an unchanged ``use_tls: false`` still
    resets to ``True`` on host change).
    """
    merged = {**current_config, **incoming_config}
    old_host = _normalize_smtp_host(current_config.get("host"))
    new_host = _normalize_smtp_host(merged.get("host"))
    host_changed = bool(old_host and new_host and old_host != new_host)

    current_tls = current_config.get("use_tls")
    current_tls_bool = current_tls if isinstance(current_tls, bool) else True
    has_incoming_tls = "use_tls" in incoming_config
    incoming_tls = incoming_config.get("use_tls")

    if host_changed:
        if isinstance(incoming_tls, bool) and incoming_tls != current_tls_bool:
            merged["use_tls"] = incoming_tls
        else:
            merged["use_tls"] = True
    elif has_incoming_tls and incoming_tls is None:
        merged["use_tls"] = current_tls_bool
    elif "use_tls" not in merged or merged["use_tls"] is None:
        merged["use_tls"] = True

    return merged


class AgentccEmailAlertTestSerializer(serializers.Serializer):
    recipient_override = serializers.EmailField(required=False)
