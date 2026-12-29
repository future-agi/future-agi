from typing import Any

from django.core.validators import URLValidator
from rest_framework import serializers

from simulate.services.agent_definition import (
    mask_websocket_headers,
    mask_websocket_url,
)

CHAT_ENDPOINT_URL_SCHEMES = ("http", "https", "ws", "wss")


class ChatEndpointUrlField(serializers.URLField):
    """A URL field accepting only HTTP(S) and WebSocket schemes."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.validators = [
            validator
            for validator in self.validators
            if not isinstance(validator, URLValidator)
        ] + [
            URLValidator(
                schemes=list(CHAT_ENDPOINT_URL_SCHEMES),
                message=self.error_messages["invalid"],
            )
        ]


class WebsocketHeadersField(serializers.JSONField):
    def to_representation(self, value):
        headers: Any = super().to_representation(value)
        return mask_websocket_headers(headers)


class WebsocketUrlField(ChatEndpointUrlField):
    def to_representation(self, value):
        return mask_websocket_url(super().to_representation(value))
