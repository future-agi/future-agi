"""Public filters for gateway request logs and overview analytics."""

import re
from datetime import timedelta

from django.utils import timezone
from rest_framework import serializers

from agentcc.models.request_log import AgentccRequestLog
from agentcc.services.request_log_facts import AGENT_STEPS

# `AgentccRequestLog.api_key_id` holds the gateway's own key id — the value the
# proxy stamps on each log and the one log ingestion matches against
# `AgentccAPIKey.gateway_key_id`. Both are CharFields of opaque gateway ids
# (`gw-key-7f3a`), never the DB's UUID primary key, so a filter on this column
# is a string filter. Typing it as a UUID rejected every real key id while
# accepting none, and bounding it by the column's own width keeps a reference
# the column could not possibly hold an error rather than a silent empty result.
API_KEY_ID_MAX_LENGTH = AgentccRequestLog._meta.get_field("api_key_id").max_length


def _api_key_id_field():
    # Blank means "no key filter" to both consumers, exactly as for the
    # user_id/session_id filters alongside it.
    return serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=API_KEY_ID_MAX_LENGTH,
        help_text="Gateway key id (not the API key's UUID primary key).",
    )


class GatewayOverviewQuerySerializer(serializers.Serializer):
    start = serializers.DateTimeField(required=False)
    end = serializers.DateTimeField(required=False)
    granularity = serializers.CharField(required=False)
    api_key_id = _api_key_id_field()
    cache_savings = serializers.BooleanField(
        required=False,
        help_text="Answer only what the answers served from the cache had cost, without the other figures.",
    )


class GatewayGuardrailRulesQuerySerializer(serializers.Serializer):
    start = serializers.DateTimeField(
        required=False, help_text="Window start; 24 hours before end by default."
    )
    end = serializers.DateTimeField(
        required=False, help_text="Window end; now by default."
    )
    granularity = serializers.CharField(required=False)
    api_key_id = _api_key_id_field()


class _StatusCodeListField(serializers.CharField):
    def get_value(self, dictionary):
        # An explicit ?status_code= is invalid, not an omitted optional filter.
        return dictionary.get(self.field_name, serializers.empty)


class GatewayRequestLogStatusQuerySerializer(serializers.Serializer):
    status_code = _StatusCodeListField(
        required=False, help_text="Comma-separated HTTP status codes from 100 to 599."
    )

    def validate_status_code(self, value):
        codes = [token.strip() for token in value.split(",")]
        if not all(re.fullmatch(r"[1-5][0-9]{2}", code) for code in codes):
            raise serializers.ValidationError(
                "Enter comma-separated HTTP status codes from 100 to 599."
            )
        return [int(code) for code in codes]


class GatewayRequestLogQuerySerializer(GatewayRequestLogStatusQuerySerializer):
    metadata_error = serializers.BooleanField(
        required=False,
        help_text="Filter requests with (true) or without (false) a metadata validation warning or rejection.",
    )
    page = serializers.IntegerField(required=False, min_value=1)
    # The list never capped `limit`; documenting it must not start rejecting
    # callers that already passed values above 100.
    limit = serializers.IntegerField(required=False, min_value=1)
    user_id = serializers.CharField(required=False, allow_blank=True)
    session_id = serializers.CharField(required=False, allow_blank=True)
    api_key_id = _api_key_id_field()
    account_pool_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Comma-separated connected account pool IDs.",
    )
    VALID_BILLING_MODES = frozenset({"managed", "byok"})

    billing_mode = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Comma-separated billing modes (managed, byok).",
    )

    def validate_billing_mode(self, value):
        if not value:
            return value
        modes = [token.strip() for token in value.split(",")]
        if any(mode not in self.VALID_BILLING_MODES for mode in modes):
            raise serializers.ValidationError(
                "Enter comma-separated billing modes from: managed, byok."
            )
        return value

    error_category = serializers.CharField(
        required=False,
        help_text=(
            "Comma-separated error categories (denied, budget, rate_limit, provider)."
        ),
    )
    credential_type = serializers.CharField(
        required=False, help_text="Comma-separated credential types (managed, byok)."
    )
    agent_id = serializers.CharField(
        required=False, help_text="Comma-separated agent ids."
    )
    run_id = serializers.CharField(
        required=False, help_text="Comma-separated agent run ids."
    )
    step = serializers.CharField(
        required=False, help_text="Comma-separated agent steps."
    )
    policy_variant = serializers.CharField(
        required=False,
        help_text="Comma-separated routing policy variants (stable, candidate).",
    )
    env = serializers.CharField(
        required=False, help_text="Comma-separated agent environments."
    )
    request_id = serializers.CharField(required=False, allow_blank=True)
    model = serializers.CharField(
        required=False, help_text="Comma-separated model names."
    )
    provider = serializers.CharField(
        required=False, help_text="Comma-separated provider names."
    )
    min_status_code = serializers.IntegerField(required=False)
    max_status_code = serializers.IntegerField(required=False)
    is_error = serializers.BooleanField(required=False)
    error_category = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Comma-separated error categories: denied (an MCP tool call the "
            "gateway refused), budget, rate_limit or provider. Any other than "
            "denied alone needs started_after or run_id."
        ),
    )
    run_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Comma-separated agent run ids (x-agentcc-run-id).",
    )
    agent_id = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Comma-separated agent ids (x-agentcc-agent-id). Needs started_after "
            "or run_id."
        ),
    )
    step = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            f"Comma-separated agent steps ({', '.join(AGENT_STEPS)}). Needs "
            "started_after or run_id."
        ),
    )
    policy_variant = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Comma-separated routing policy variants (stable, candidate). Needs "
            "started_after or run_id."
        ),
    )
    error_class = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text=(
            "Comma-separated error classes: requests with at least one upstream "
            "attempt that failed in one of them. Needs started_after or run_id."
        ),
    )
    cache_hit = serializers.BooleanField(required=False)
    fallback_used = serializers.BooleanField(required=False)
    guardrail_triggered = serializers.BooleanField(required=False)
    is_stream = serializers.BooleanField(required=False)
    started_after = serializers.DateTimeField(required=False)
    started_before = serializers.DateTimeField(required=False)
    min_latency = serializers.IntegerField(required=False)
    max_latency = serializers.IntegerField(required=False)
    min_cost = serializers.FloatField(required=False)
    max_cost = serializers.FloatField(required=False)
    min_tokens = serializers.IntegerField(required=False)
    max_tokens = serializers.IntegerField(required=False)
    q = serializers.CharField(required=False, allow_blank=True)
    search = serializers.CharField(required=False, allow_blank=True)
    ordering = serializers.CharField(required=False)


class GatewayRunQuerySerializer(serializers.Serializer):
    """The window the runs list groups requests in; bounded, as it reads them all."""

    MAX_WINDOW = timedelta(days=31)
    DEFAULT_WINDOW = timedelta(hours=24)

    start = serializers.DateTimeField(
        required=False, help_text="Window start; 24 hours before end by default."
    )
    end = serializers.DateTimeField(
        required=False, help_text="Window end; now by default."
    )
    q = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=255,
        help_text="Runs with a request whose run, agent, workflow, step or model has it.",
    )
    page = serializers.IntegerField(required=False, min_value=1)
    limit = serializers.IntegerField(
        required=False, min_value=1, help_text="Runs per page, at most 100."
    )

    def validate(self, attrs):
        end = attrs.get("end") or timezone.now()
        start = attrs.get("start") or end - self.DEFAULT_WINDOW
        if start >= end:
            raise serializers.ValidationError("start must be before end.")
        if end - start > self.MAX_WINDOW:
            raise serializers.ValidationError(
                f"Choose a time range of at most {self.MAX_WINDOW.days} days."
            )
        return {**attrs, "start": start, "end": end}
