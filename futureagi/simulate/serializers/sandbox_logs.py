"""DRF serializers for normalized sandbox logs query parameters and response envelopes."""

from __future__ import annotations

from rest_framework import serializers

from simulate.services.sandbox_logs import (
    DEFAULT_LOG_LIMIT,
    MAX_LOG_LIMIT,
    VALID_LEVELS,
    VALID_SOURCES,
)


def _parse_csv_enum(raw: str, allowed: frozenset[str], field_name: str) -> list[str]:
    if not raw:
        return []
    tokens = [part.strip().lower() for part in raw.split(",") if part.strip()]
    invalid = sorted(set(tokens) - allowed)
    if invalid:
        raise serializers.ValidationError(
            f"Unsupported {field_name} value(s): {', '.join(invalid)}. "
            f"Allowed: {', '.join(sorted(allowed))}."
        )
    return tokens


class SandboxLogQuerySerializer(serializers.Serializer):
    attempt = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    level = serializers.CharField(required=False, allow_blank=True, default="")
    source = serializers.CharField(  # type: ignore[assignment]  # the API field is named source
        required=False, allow_blank=True, default=""
    )
    q = serializers.CharField(
        required=False, allow_blank=True, max_length=200, default=""
    )
    world = serializers.CharField(
        required=False, allow_blank=True, max_length=64, default=""
    )
    trial_key = serializers.CharField(
        required=False, allow_blank=True, max_length=255, default=""
    )
    limit = serializers.IntegerField(
        min_value=1, max_value=MAX_LOG_LIMIT, default=DEFAULT_LOG_LIMIT, required=False
    )
    cursor = serializers.IntegerField(min_value=0, default=0, required=False)
    download = serializers.ChoiceField(
        choices=["text", "json"],
        required=False,
        allow_blank=True,
        allow_null=True,
    )

    def validate_level(self, value: str) -> list[str]:
        return _parse_csv_enum(value, VALID_LEVELS, "level")

    def validate_source(self, value: str) -> list[str]:
        return _parse_csv_enum(value, VALID_SOURCES, "source")


class SandboxLogHostSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(
        choices=["sandbox", "platform", "endpoint", "builtin"]
    )
    label = serializers.CharField(  # type: ignore[assignment]  # the API field is named label
        allow_blank=True
    )
    where = serializers.CharField(allow_blank=True)

    class Meta:
        ref_name = "SimulateSandboxLogHost"


class SandboxLogSpanSerializer(serializers.Serializer):
    start_ms = serializers.IntegerField(min_value=0, allow_null=True)
    end_ms = serializers.IntegerField(min_value=0, allow_null=True)
    world = serializers.CharField(allow_null=True, allow_blank=True)
    err_turn = serializers.IntegerField(allow_null=True, min_value=0)
    call_execution_id = serializers.CharField(
        allow_null=True, allow_blank=True, required=False
    )
    title = serializers.CharField(allow_null=True, allow_blank=True, required=False)

    class Meta:
        ref_name = "SimulateSandboxLogSpan"


class SandboxLogEntrySerializer(serializers.Serializer):
    id = serializers.CharField()
    ts = serializers.CharField(allow_blank=True)
    ts_ms = serializers.IntegerField(min_value=0, allow_null=True)
    level = serializers.ChoiceField(choices=["debug", "info", "warn", "error"])
    source = serializers.ChoiceField(  # type: ignore[assignment]  # the API field is named source
        choices=["agent", "system", "world"]
    )
    message = serializers.CharField(allow_blank=True)
    world = serializers.CharField(allow_null=True, allow_blank=True)
    trial_key = serializers.CharField(allow_null=True, allow_blank=True)
    turn_index = serializers.IntegerField(allow_null=True, min_value=0)
    detail = serializers.CharField(allow_null=True, allow_blank=True)

    class Meta:
        ref_name = "SimulateSandboxLogEntry"


class SandboxLogStepSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.CharField()
    summary = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(
        choices=["done", "failed", "warning", "running", "pending"]
    )
    start_ms = serializers.IntegerField(allow_null=True, min_value=0)
    duration_ms = serializers.IntegerField(allow_null=True, min_value=0)
    duration_share_pct = serializers.FloatField(min_value=0.0)
    error_count = serializers.IntegerField(min_value=0)
    warning_count = serializers.IntegerField(min_value=0)
    entries = SandboxLogEntrySerializer(many=True)

    class Meta:
        ref_name = "SimulateSandboxLogStep"


class SandboxLogResponseSerializer(serializers.Serializer):
    sandbox_id = serializers.CharField(allow_blank=True)
    scope = serializers.ChoiceField(
        choices=["run", "trial", "build", "connect", "scan", "epoch"]
    )
    title = serializers.CharField(allow_blank=True)
    available = serializers.BooleanField()
    unavailable_reason = serializers.CharField(allow_null=True, allow_blank=True)
    live = serializers.BooleanField()
    outcome = serializers.ChoiceField(
        choices=["passed", "failed", "warning", "stopped", "running"]
    )
    status_line = serializers.CharField()
    exit_code = serializers.IntegerField(allow_null=True)
    cpu = serializers.IntegerField(allow_null=True)
    memory_gb = serializers.IntegerField(allow_null=True)
    disk_gb = serializers.IntegerField(allow_null=True)
    kept_days = serializers.IntegerField(min_value=1)
    total_duration_ms = serializers.IntegerField(allow_null=True, min_value=0)
    slowest_step_id = serializers.CharField(allow_null=True, allow_blank=True)
    error_count = serializers.IntegerField(min_value=0)
    warning_count = serializers.IntegerField(min_value=0)
    started_at = serializers.CharField(allow_null=True, allow_blank=True)
    finished_at = serializers.CharField(allow_null=True, allow_blank=True)
    cleaned_at = serializers.CharField(allow_null=True, allow_blank=True)
    host = SandboxLogHostSerializer(allow_null=True)
    span = SandboxLogSpanSerializer(allow_null=True)
    trial_spans = serializers.DictField(child=SandboxLogSpanSerializer())
    turn_error_markers = serializers.DictField(child=serializers.CharField())
    truncated = serializers.BooleanField()
    total_entries = serializers.IntegerField(min_value=0)
    returned_entries = serializers.IntegerField(min_value=0)
    next_cursor = serializers.IntegerField(allow_null=True, min_value=0)
    steps = SandboxLogStepSerializer(many=True)

    class Meta:
        ref_name = "SimulateSandboxLogResponse"
