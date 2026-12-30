from rest_framework import serializers

from tfc.utils.api_serializers import ApiTextErrorResponseSerializer

_TRAJECTDB_STATUSES = ("healthy", "degraded", "unhealthy")


class PgMirrorHealthSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=(*_TRAJECTDB_STATUSES, "disabled"),
        help_text=(
            "degraded: the mirror answers but is still copying or lags. "
            "disabled: no mirror is configured."
        ),
    )
    ready = serializers.BooleanField()
    snapshot_complete = serializers.BooleanField()
    lag_alert_active = serializers.BooleanField()
    wal_lag_bytes = serializers.IntegerField(allow_null=True)
    replication_lag_ms = serializers.IntegerField(allow_null=True)
    error_type = serializers.CharField(allow_null=True)


class TrajectDbHealthResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=_TRAJECTDB_STATUSES,
        help_text=(
            "The worse of TrajectDB and its PostgreSQL mirror; a mirror problem "
            "alone is degraded. Only this field is returned without the "
            "internal monitoring credential."
        ),
    )
    alive = serializers.BooleanField(required=False)
    ready = serializers.BooleanField(required=False)
    query_ok = serializers.BooleanField(
        required=False,
        help_text="A query ran with the application's credential.",
    )
    latency_ms = serializers.FloatField(required=False, allow_null=True)
    error_type = serializers.CharField(required=False, allow_null=True)
    pg_mirror = PgMirrorHealthSerializer(required=False)


class TrajectDbHealthErrorResponseSerializer(ApiTextErrorResponseSerializer):
    health_status = serializers.ChoiceField(choices=_TRAJECTDB_STATUSES)
    alive = serializers.BooleanField(required=False)
    ready = serializers.BooleanField(required=False)
    query_ok = serializers.BooleanField(required=False)
    error_type = serializers.CharField(required=False, allow_null=True)
    pg_mirror = PgMirrorHealthSerializer(required=False)


class ClickHouseHealthResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=("healthy", "degraded", "unhealthy", "disabled")
    )
    clickhouse_connected = serializers.BooleanField()
    cdc_lag = serializers.DictField(
        child=serializers.FloatField(),
        help_text=(
            "Per-table lag in seconds. In outbox mode with an empty outbox, every "
            "ready mirror reports 0 without a ClickHouse sample, even if the mirror "
            "is empty. Otherwise -1 means unverified, including empty mirrors."
        ),
    )
    cdc_lag_verified = serializers.DictField(
        child=serializers.BooleanField(),
        required=False,
        help_text=(
            "In outbox mode with an empty outbox, true for every ready mirror, "
            "including empty mirrors; metadata coverage is not evaluated. Otherwise "
            "true only for complete relevant coverage on every destination with an "
            "observed sync timestamp. Incomplete coverage alone does not degrade health."
        ),
    )
    routing = serializers.DictField(child=serializers.JSONField())
    error = serializers.CharField(required=False)


class ClickHouseHealthErrorResponseSerializer(ApiTextErrorResponseSerializer):
    health_status = serializers.ChoiceField(
        choices=("healthy", "degraded", "unhealthy", "disabled"),
        required=False,
    )
    clickhouse_connected = serializers.BooleanField(required=False)
    cdc_lag = serializers.DictField(child=serializers.FloatField(), required=False)
    cdc_lag_verified = serializers.DictField(
        child=serializers.BooleanField(), required=False
    )
    routing = serializers.DictField(child=serializers.JSONField(), required=False)
