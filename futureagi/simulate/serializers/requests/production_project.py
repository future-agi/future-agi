"""Shared request fields and validation for agent tracing project selection."""

from __future__ import annotations

from rest_framework import serializers

from simulate.services.production_project import (
    PROJECT_NAME_LIMIT,
    ProductionProjectError,
    validate_project_name,
)

PRODUCTION_PROJECT_FIELD_NAMES = (
    "production_project_id",
    "production_project_name",
    "reserve_project",
    "confirm_move",
)


class ProductionProjectFieldsMixin(serializers.Serializer):
    """Optional flat tracing project fields shared across connect, create, and edit.

    Callers may omit all fields (no project is auto-created), pass an existing
    ``production_project_id`` (with optional ``confirm_move``), or reserve a
    new empty Observe project via ``production_project_name`` / ``reserve_project``.
    """

    production_project_id = serializers.UUIDField(required=False, allow_null=True)
    production_project_name = serializers.CharField(
        max_length=PROJECT_NAME_LIMIT,
        required=False,
        allow_null=True,
        allow_blank=False,
        trim_whitespace=False,
    )
    reserve_project = serializers.BooleanField(required=False, default=False)
    confirm_move = serializers.BooleanField(required=False, default=False)

    def validate_production_project_name(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return validate_project_name(value)
        except ProductionProjectError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    def validate(self, attrs):
        attrs = super().validate(attrs)
        has_id = attrs.get("production_project_id") is not None
        has_reserve = attrs.get("production_project_name") is not None or bool(
            attrs.get("reserve_project")
        )
        if has_id and has_reserve:
            raise serializers.ValidationError(
                {
                    "production_project_id": (
                        "Choose either an existing production_project_id or "
                        "reserve a new project, not both."
                    )
                }
            )
        return attrs
