"""Public filters for gateway request logs and overview analytics."""

import re

from rest_framework import serializers

from agentcc.models.request_log import AgentccRequestLog

# `AgentccRequestLog.api_key_id` holds the gateway's own key id — the value the
# proxy stamps on each log and the one log ingestion matches against
# `AgentccAPIKey.gateway_key_id`. Both are CharFields of opaque gateway ids
# (`gw-key-7f3a`), never the DB's UUID primary key, so a filter on this column
# is a string filter. Typing it as a UUID rejected every real key id while
# accepting none, and bounding it by the column's own width keeps a reference
# the column could not possibly hold an error rather than a silent empty result.
API_KEY_ID_MAX_LENGTH = AgentccRequestLog._meta.get_field("api_key_id").max_length


# How the request-log date filters read a time. The console sends an ISO 8601
# value with an offset (what Date.toISOString() gives, e.g.
# 2026-10-19T17:30:00.000Z); a value with no offset has always meant UTC to
# API callers, and still does (it is never refused for having none).
_STARTED_AT_HELP = (
    "Requests that started {bound} this time, as ISO 8601. A value with an "
    "offset (Z or +05:30; send + as %2B in a query string) is read in that "
    "offset; a value with no offset is read as UTC."
)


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
    page = serializers.IntegerField(required=False, min_value=1)
    # The list never capped `limit`; documenting it must not start rejecting
    # callers that already passed values above 100.
    limit = serializers.IntegerField(required=False, min_value=1)
    user_id = serializers.CharField(required=False, allow_blank=True)
    session_id = serializers.CharField(required=False, allow_blank=True)
    api_key_id = _api_key_id_field()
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
    cache_hit = serializers.BooleanField(required=False)
    fallback_used = serializers.BooleanField(required=False)
    guardrail_triggered = serializers.BooleanField(required=False)
    is_stream = serializers.BooleanField(required=False)
    started_after = serializers.DateTimeField(
        required=False, help_text=_STARTED_AT_HELP.format(bound="at or after")
    )
    started_before = serializers.DateTimeField(
        required=False, help_text=_STARTED_AT_HELP.format(bound="at or before")
    )
    min_latency = serializers.IntegerField(required=False)
    max_latency = serializers.IntegerField(required=False)
    min_cost = serializers.FloatField(required=False)
    max_cost = serializers.FloatField(required=False)
    min_tokens = serializers.IntegerField(required=False)
    max_tokens = serializers.IntegerField(required=False)
    q = serializers.CharField(required=False, allow_blank=True)
    search = serializers.CharField(required=False, allow_blank=True)
    ordering = serializers.CharField(required=False)
