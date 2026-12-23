"""Strict wire schemas for Skills webhook settings. No secret ciphertext or full URL."""

from rest_framework import serializers as s

from model_hub.serializers.skills_hub_v11 import Boolean, HubV11Serializer, Integer
from model_hub.services.skills_hub.events.outbox import EVENT_TYPES

DELIVERY_STATUSES = ["pending", "in_flight", "succeeded", "failed", "cancelled"]
ERROR_CODES = [
    "",
    "destination_blocked",
    "http_error",
    "timeout",
    "network_error",
    "secret_unavailable",
    "interrupted",
]


class WebhookSerializer(HubV11Serializer):
    def __init_subclass__(cls, **kwargs):
        explicit_meta = "Meta" in cls.__dict__
        super().__init_subclass__(**kwargs)
        if not explicit_meta:
            cls.Meta = type("Meta", (), {"ref_name": f"SkillsWebhook{cls.__name__}"})


class WebhookEndpointInput(WebhookSerializer):
    url = s.CharField(
        max_length=2048,
        trim_whitespace=False,
        help_text="A public HTTPS URL. Stored encrypted; only its origin is shown.",
    )
    description = s.CharField(
        max_length=200, required=False, allow_blank=True, default=""
    )
    # Membership is checked by the service so that unknown types report
    # invalid_webhook_events rather than a generic validation code.
    event_types = s.ListField(
        child=s.CharField(max_length=64),
        required=False,
        max_length=len(EVENT_TYPES) + 4,
        help_text="Defaults to skill.label.moved. Supported events: "
        + ", ".join(sorted(EVENT_TYPES)),
    )


class WebhookEndpointUpdate(WebhookSerializer):
    enabled = Boolean()
    revision = Integer(min_value=1)


class WebhookEndpointOut(WebhookSerializer):
    id = s.UUIDField()
    url_display = s.CharField(
        help_text="Scheme, host and port only; never a path, query or credentials."
    )
    url_redacted = s.BooleanField(
        help_text="True when the destination has a path or query that is not shown."
    )
    description = s.CharField(allow_blank=True)
    event_types = s.ListField(child=s.CharField())
    enabled = s.BooleanField()
    disabled_at = s.DateTimeField(allow_null=True)
    revision = Integer(min_value=1)
    secret_hint = s.CharField()
    created_at = s.DateTimeField()
    updated_at = s.DateTimeField()


class WebhookEndpointCreated(WebhookSerializer):
    endpoint = WebhookEndpointOut()
    secret = s.CharField(
        allow_null=True, help_text="Returned once; never available on replay or list."
    )
    secret_available = s.BooleanField()


class WebhookEndpointPage(WebhookSerializer):
    results = WebhookEndpointOut(many=True)
    count = Integer()
    page = Integer()
    page_size = Integer()
    total_pages = Integer()


class WebhookDeliveryOut(WebhookSerializer):
    id = s.UUIDField()
    event_id = s.UUIDField()
    event_type = s.CharField()
    skill_id = s.UUIDField(allow_null=True)
    # The API field shadows Field.label on purpose; the wire name stays "label".
    label = s.CharField(allow_null=True)  # type: ignore[assignment]
    status = s.ChoiceField(choices=DELIVERY_STATUSES)
    attempts = Integer(min_value=0)
    last_status_code = Integer(allow_null=True)
    last_error_code = s.ChoiceField(choices=ERROR_CODES, allow_blank=True)
    next_attempt_at = s.DateTimeField()
    last_attempt_at = s.DateTimeField(allow_null=True)
    delivered_at = s.DateTimeField(allow_null=True)
    created_at = s.DateTimeField()


class WebhookDeliveryPage(WebhookSerializer):
    results = WebhookDeliveryOut(many=True)
    count = Integer()
    page = Integer()
    page_size = Integer()
    total_pages = Integer()
