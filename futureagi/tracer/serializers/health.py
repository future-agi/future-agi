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


class CdcHealthSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=(*_TRAJECTDB_STATUSES, "disabled"),
        help_text=(
            "unhealthy: PostgreSQL changes do not arrive. degraded: they arrive "
            "late, or some are missing. disabled: no mirror is configured."
        ),
    )
    problems = serializers.ListField(
        child=serializers.CharField(),
        help_text="Fixed codes for what is wrong; empty when healthy.",
    )
    missing_tables = serializers.ListField(child=serializers.CharField())
    blocked_tables = serializers.ListField(
        child=serializers.CharField(),
        help_text="Tables whose name is taken by something the mirror cannot write to.",
    )
    dead_lettered_rows = serializers.IntegerField(allow_null=True)


class TrajectDbHealthResponseSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=_TRAJECTDB_STATUSES,
        help_text=(
            "The worse of TrajectDB and its PostgreSQL mirror; a problem with the "
            "mirror or its tables alone is degraded. Only this field is returned without the "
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
    cdc = CdcHealthSerializer(required=False)


class TrajectDbHealthErrorResponseSerializer(ApiTextErrorResponseSerializer):
    health_status = serializers.ChoiceField(choices=_TRAJECTDB_STATUSES)
    alive = serializers.BooleanField(required=False)
    ready = serializers.BooleanField(required=False)
    query_ok = serializers.BooleanField(required=False)
    error_type = serializers.CharField(required=False, allow_null=True)
    pg_mirror = PgMirrorHealthSerializer(required=False)
    cdc = CdcHealthSerializer(required=False)
