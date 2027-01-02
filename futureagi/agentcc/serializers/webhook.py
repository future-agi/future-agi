from rest_framework import serializers

from agentcc.models.webhook import AgentccWebhook, AgentccWebhookEvent
from agentcc.serializers.notification_filters import NotificationFiltersSerializer
from agentcc.services.notification_filters import FilterError, normalize_filters
from agentcc.services.org_config_secrets import (
    OrgConfigTextRefused,
    mask_url,
    refuse_control_characters,
)
from agentcc.services.secret_mask import MASKED_SECRET
from agentcc.services.url_safety import (
    WEBHOOK_PRIVATE_URL_ERROR,
    WEBHOOK_UNRESOLVABLE_URL_ERROR,
    ensure_public_http_url,
)
from agentcc.services.webhook_credential_access import (
    read_delivery_material,
    read_masked_headers,
)
from agentcc.services.webhook_credential_storage import (
    WebhookCredentialStorageError,
)
from agentcc.services.webhook_credential_updates import (
    create_webhook,
    update_webhook,
)
from agentcc.services.webhook_delivery import shown_delivery_error
from agentcc.services.webhook_headers import (
    UnsupportedHeaders,
    header_map,
)
from agentcc.validators import validate_safe_agentcc_name

VALID_EVENTS = [e[0] for e in AgentccWebhook.EVENT_CHOICES]


WEBHOOK_NAME_TAKEN = "A webhook with this name already exists."


class AgentccWebhookSerializer(serializers.ModelSerializer):
    filters = NotificationFiltersSerializer(required=False)

    class Meta:
        model = AgentccWebhook
        fields = [
            "id",
            "organization",
            "name",
            "url",
            "secret",
            "events",
            "is_active",
            "headers",
            "description",
            "filters",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "secret": {"write_only": True},
        }

    def _refuse_taken_name(self, name):
        webhook = self.instance if isinstance(self.instance, AgentccWebhook) else None
        organization = (
            webhook.organization if webhook else self.context.get("organization")
        )
        if organization is None:
            return
        taken = AgentccWebhook.no_workspace_objects.filter(
            organization=organization, name=name, deleted=False
        )
        if webhook:
            taken = taken.exclude(pk=webhook.pk)
        if taken.exists():
            raise serializers.ValidationError(WEBHOOK_NAME_TAKEN)

    def validate_events(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("events must be a JSON array")
        for event in value:
            if event not in VALID_EVENTS:
                raise serializers.ValidationError(
                    f"Invalid event '{event}'. Valid events: {', '.join(VALID_EVENTS)}"
                )
        return value

    def validate_filters(self, value):
        try:
            return normalize_filters(value)
        except FilterError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate_name(self, value):
        try:
            name = validate_safe_agentcc_name(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        self._refuse_taken_name(name)
        return name

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if isinstance(data.get("url"), str) and data["url"]:
            data["url"] = mask_url(data["url"])
        if isinstance(instance, AgentccWebhook):
            data["headers"] = read_masked_headers(instance)
        else:
            raw_headers = data.get("headers")
            try:
                normalized = header_map(raw_headers)
            except UnsupportedHeaders:
                normalized = {}
            data["headers"] = dict.fromkeys(normalized, MASKED_SECRET)
        return data

    def validate_url(self, value):
        try:
            refuse_control_characters("url", value)
        except OrgConfigTextRefused as exc:
            raise serializers.ValidationError(str(exc)) from exc
        if (
            self.instance is not None
            and isinstance(value, str)
            and isinstance(self.instance.url, str)
            and value == mask_url(self.instance.url)
        ):
            return self.instance.url
        try:
            ensure_public_http_url(
                value,
                WEBHOOK_PRIVATE_URL_ERROR,
                unresolvable_message=WEBHOOK_UNRESOLVABLE_URL_ERROR,
            )
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value

    def validate_headers(self, value):
        try:
            refuse_control_characters("headers", value)
        except OrgConfigTextRefused as exc:
            raise serializers.ValidationError(str(exc)) from exc
        try:
            normalized = header_map(value)
        except UnsupportedHeaders as exc:
            raise serializers.ValidationError(str(exc)) from exc
        for name, val in normalized.items():
            if any(ch in name for ch in ("\r", "\n")) or (
                isinstance(val, str) and any(ch in val for ch in ("\r", "\n"))
            ):
                raise serializers.ValidationError(
                    "headers holds a control character. Remove it and save again."
                )
        return normalized

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if "headers" not in attrs:
            return attrs
        incoming_headers = attrs["headers"]
        if not incoming_headers:
            return attrs

        if self.instance is None:
            for name, val in incoming_headers.items():
                if val == MASKED_SECRET:
                    raise serializers.ValidationError(
                        {
                            "headers": (
                                f"Header {name!r} is the saved-secret placeholder, "
                                "but no saved value exists to keep."
                            )
                        }
                    )
            return attrs

        try:
            saved_headers = read_delivery_material(self.instance).headers
        except WebhookCredentialStorageError:
            saved_headers = {}
        new_url = attrs.get("url", self.instance.url)
        url_changed = new_url != self.instance.url

        restored = {}
        for name, val in incoming_headers.items():
            if val == MASKED_SECRET:
                if url_changed:
                    raise serializers.ValidationError(
                        {
                            "headers": (
                                "Re-enter webhook header values when changing "
                                "the webhook URL."
                            )
                        }
                    )
                if name not in saved_headers:
                    raise serializers.ValidationError(
                        {
                            "headers": (
                                f"Header {name!r} is the saved-secret placeholder, "
                                "but no saved value exists to keep."
                            )
                        }
                    )
                restored[name] = saved_headers[name]
            else:
                restored[name] = val
        attrs["headers"] = restored
        return attrs

    def create(self, validated_data):
        return create_webhook(validated_data)

    def update(self, instance, validated_data):
        return update_webhook(instance, validated_data)


class AgentccWebhookEventSerializer(serializers.ModelSerializer):
    webhook_name = serializers.CharField(source="webhook.name", read_only=True)

    class Meta:
        model = AgentccWebhookEvent
        fields = [
            "id",
            "organization",
            "webhook",
            "webhook_name",
            "event_type",
            "payload",
            "status",
            "attempts",
            "max_attempts",
            "last_attempt_at",
            "last_response_code",
            "last_error",
            "next_retry_at",
            "created_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["last_error"] = shown_delivery_error(data["last_error"])
        return data


class AgentccWebhookListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccWebhookSerializer(many=True)


class AgentccWebhookEventListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccWebhookEventSerializer(many=True)
