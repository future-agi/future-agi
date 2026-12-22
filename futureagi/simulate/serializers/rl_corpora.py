"""Serializers for the BYO corpus registration endpoint (`POST /simulate/api/harness-corpora/`)."""

from __future__ import annotations

import json
from typing import Any

from rest_framework import serializers

from simulate.models import HarnessCorpusSource


def _coerce_json_object(value: Any, field_name: str) -> dict[str, Any] | None:
    if value in (None, ""):
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError as exc:
            raise serializers.ValidationError(
                f"{field_name} must be valid JSON."
            ) from exc
        if not isinstance(parsed, dict):
            raise serializers.ValidationError(f"{field_name} must be a JSON object.")
        return parsed
    raise serializers.ValidationError(f"{field_name} must be a JSON object.")


BYO_CORPUS_PROVIDER_CHOICES: tuple[tuple[str, str], ...] = tuple(
    choice
    for choice in HarnessCorpusSource.Provider.choices
    if choice[0] != HarnessCorpusSource.Provider.PLATFORM
)


class HarnessCorpusRegisterRequestSerializer(serializers.Serializer):
    """Request body (JSON or multipart/form-data) to register a BYO corpus release."""

    provider = serializers.ChoiceField(choices=BYO_CORPUS_PROVIDER_CHOICES)
    bucket = serializers.CharField(max_length=255)
    endpoint = serializers.CharField(
        max_length=2048, required=False, allow_blank=True, default=""
    )
    region = serializers.CharField(
        max_length=64, required=False, allow_blank=True, default=""
    )
    prefix = serializers.CharField(
        max_length=1024, required=False, allow_blank=True, default=""
    )
    archive = serializers.FileField(required=False, allow_null=True)
    archive_b64 = serializers.CharField(required=False, allow_blank=True, default="")
    credentials = serializers.JSONField(required=False, allow_null=True)
    license_acknowledgement = serializers.JSONField(required=False, allow_null=True)

    def validate_credentials(self, value: Any) -> dict[str, Any] | None:
        return _coerce_json_object(value, "credentials")

    def validate_license_acknowledgement(self, value: Any) -> dict[str, Any] | None:
        return _coerce_json_object(value, "license_acknowledgement")


class HarnessCorpusReleaseRefSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    digest = serializers.CharField()


class HarnessCorpusSourceSummarySerializer(serializers.Serializer):
    id = serializers.CharField()
    provider = serializers.CharField()
    bucket = serializers.CharField()
    license_spdx = serializers.CharField()
    commercial_use = serializers.BooleanField()
    acknowledged_at = serializers.CharField(allow_null=True)


class HarnessCorpusRegisterResponseSerializer(serializers.Serializer):
    environment = HarnessCorpusReleaseRefSerializer()
    suite = HarnessCorpusReleaseRefSerializer()
    source = HarnessCorpusSourceSummarySerializer()  # type: ignore[assignment]
    env_name = serializers.CharField()
