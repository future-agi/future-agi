"""DRF serializers for Environment Hub upstream pull-through prepare API."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from rest_framework import serializers

from omega_hub.services import refs as omega_refs

HANDLE_RE = re.compile(r"^[a-z][a-z0-9-]{1,38}\Z", re.ASCII)
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,39}\Z", re.ASCII)


class UpstreamPrepareStatus(StrEnum):
    SEALED = "sealed"
    MATERIALIZING = "materializing"
    CERTIFYING = "certifying"


def normalize_and_validate_handle(raw_handle: Any) -> str:
    """Strip an optional leading '@' and validate against the Hub publisher handle pattern."""
    if not isinstance(raw_handle, str):
        raise serializers.ValidationError("handle must be a string.")
    cleaned = raw_handle[1:] if raw_handle.startswith("@") else raw_handle
    if not HANDLE_RE.fullmatch(cleaned):
        raise serializers.ValidationError(
            "handle must match ^[a-z][a-z0-9-]{1,38}$ (optional leading '@')."
        )
    return cleaned


def validate_environment_name(raw_name: Any) -> str:
    """Validate an Environment Hub entry name against the manifest pattern."""
    if not isinstance(raw_name, str) or not NAME_RE.fullmatch(raw_name):
        raise serializers.ValidationError(
            "name must match ^[a-z][a-z0-9-]{2,39}$."
        )
    return raw_name


class UpstreamPrepareRequestSerializer(serializers.Serializer):
    """Strict validator for ``POST /simulate/api/hub/environments/{handle}/{name}/prepare/``."""

    handle = serializers.CharField(
        required=False,
        allow_blank=False,
        trim_whitespace=False,
        max_length=41,
    )
    name = serializers.CharField(
        required=False,
        allow_blank=False,
        trim_whitespace=False,
        max_length=40,
    )
    version = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        trim_whitespace=False,
        max_length=32,
    )

    def validate_handle(self, value: str) -> str:
        return normalize_and_validate_handle(value)

    def validate_name(self, value: str) -> str:
        return validate_environment_name(value)

    def validate_version(self, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if value != cleaned or not omega_refs.is_semver(cleaned):
            raise serializers.ValidationError(
                "version must be strict MAJOR.MINOR.PATCH semver."
            )
        return cleaned

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if isinstance(self.initial_data, Mapping):
            unknown = sorted(set(self.initial_data.keys()) - set(self.fields.keys()))
            if unknown:
                raise serializers.ValidationError(
                    {field: "Unknown field." for field in unknown}
                )
        return attrs


class UpstreamPrepareResponseSerializer(serializers.Serializer):
    """Response contract for 200 OK (sealed) and 202 Accepted (materializing/certifying)."""

    status = serializers.ChoiceField(
        choices=tuple(item.value for item in UpstreamPrepareStatus)
    )
    ref = serializers.CharField(required=False, allow_blank=True)
    handle = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    version = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    package_digest = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    environment_digest = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    suite_digest = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    workflow_id = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    poll_after_seconds = serializers.IntegerField(
        required=False, allow_null=True, min_value=1
    )
    pin_id = serializers.UUIDField(required=False, allow_null=True)


__all__ = [
    "HANDLE_RE",
    "NAME_RE",
    "UpstreamPrepareRequestSerializer",
    "UpstreamPrepareResponseSerializer",
    "UpstreamPrepareStatus",
    "normalize_and_validate_handle",
    "validate_environment_name",
]
