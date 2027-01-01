"""Contracts of the webhook setup of a connected app. A vendor's own signing
secret appears in a request and never in a response; a generated one only in
the answer to an explicit request to see or rotate it."""

from rest_framework import serializers

MAX_EVENT_CHARS = 128
MAX_VENDOR_SECRET_CHARS = 512


class ConnectorWebhookEventRequestSerializer(serializers.Serializer):
    event = serializers.CharField(max_length=MAX_EVENT_CHARS)


class ConnectorWebhookVendorSecretRequestSerializer(
    ConnectorWebhookEventRequestSerializer
):
    # Not trimmed: a value with surrounding spaces is refused, never altered.
    secret = serializers.CharField(
        write_only=True,
        trim_whitespace=False,
        max_length=MAX_VENDOR_SECRET_CHARS,
        help_text="The signing secret as the vendor shows it. Stored encrypted "
        "and never returned.",
    )


class ConnectorWebhookHealthSerializer(serializers.Serializer):
    triggers = serializers.IntegerField(
        help_text="How many agent triggers use this event."
    )
    last_received_at = serializers.DateTimeField(allow_null=True)
    last_fired_at = serializers.DateTimeField(allow_null=True)
    last_status = serializers.CharField(allow_null=True)


class ConnectorWebhookEventSerializer(serializers.Serializer):
    event = serializers.CharField()
    description = serializers.CharField(allow_blank=True)
    webhook_url = serializers.CharField(
        allow_null=True,
        help_text="Register this address with the vendor. Null when the "
        "deployment has not configured the public address this vendor signs.",
    )
    secret_mode = serializers.ChoiceField(
        choices=["generated", "vendor"],
        help_text="Which secret deliveries are verified with: the one Future "
        "AGI generated, or the one the vendor issued.",
    )
    has_vendor_secret = serializers.BooleanField()
    vendor_secret_set_at = serializers.DateTimeField(allow_null=True)
    vendor_issued = serializers.BooleanField(
        help_text="Whether this vendor issues the secret itself."
    )
    health = ConnectorWebhookHealthSerializer()


class ConnectorWebhookSetupSerializer(serializers.Serializer):
    server_id = serializers.CharField()
    personal = serializers.BooleanField(
        help_text="Whether these are the webhooks of your own account."
    )
    can_manage = serializers.BooleanField()
    events = ConnectorWebhookEventSerializer(many=True)


class ConnectorWebhookSetupResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorWebhookSetupSerializer()


class ConnectorWebhookSecretSerializer(serializers.Serializer):
    event = serializers.CharField()
    secret = serializers.CharField(help_text="Enter it at the vendor.")


class ConnectorWebhookSecretResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ConnectorWebhookSecretSerializer()
