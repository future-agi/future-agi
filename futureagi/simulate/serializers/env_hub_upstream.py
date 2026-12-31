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
    DISCOVERED = "discovered"
    POINTER = "pointer"
    MATERIALIZING = "materializing"
    CERTIFYING = "certifying"
    SEALED = "sealed"
    FAILED = "failed"
    REFUSED = "refused"
    TOMBSTONED = "tombstoned"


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
    """Strict body validator for ``POST /simulate/api/hub/environments/{handle}/{name}/prepare/``.

    Path parameters ``handle`` and ``name`` come solely from the URL route; the
    JSON body accepts only an optional strict semver ``version``.
    """

    version = serializers.CharField(
        required=False,
        allow_blank=True,
        allow_null=True,
        trim_whitespace=False,
        max_length=32,
    )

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
    """Response contract for 200 OK (GET/sealed) and 202 Accepted (POST materializing/certifying)."""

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
    started_at = serializers.DateTimeField(required=False, allow_null=True)
    error_code = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    error_message = serializers.CharField(
        required=False, allow_null=True, allow_blank=True
    )
    stale = serializers.BooleanField(required=False)


class UpstreamPrepareErrorResponseSerializer(serializers.Serializer):
    """Error envelope for 409/410 prepare responses including BYO hints and pin metadata."""

    message = serializers.CharField(required=False, allow_blank=True)
    code = serializers.CharField(required=False, allow_blank=True)
    statusCode = serializers.IntegerField(required=False)
    hint = serializers.CharField(required=False, allow_blank=True)
    cli_command = serializers.CharField(required=False, allow_blank=True)
    upstream_url = serializers.CharField(required=False, allow_blank=True)
    license_spdx = serializers.CharField(required=False, allow_blank=True)
    pin_id = serializers.UUIDField(required=False, allow_null=True)


__all__ = [
    "HANDLE_RE",
    "NAME_RE",
    "UpstreamPrepareErrorResponseSerializer",
    "UpstreamPrepareRequestSerializer",
    "UpstreamPrepareResponseSerializer",
    "UpstreamPrepareStatus",
    "normalize_and_validate_handle",
    "validate_environment_name",
]
