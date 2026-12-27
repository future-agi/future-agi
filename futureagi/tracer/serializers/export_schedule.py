import ipaddress
import json
from datetime import datetime
from urllib.parse import urlsplit

from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from integrations.services.credentials import CredentialManager
from tracer.models.bulk_export import BulkExportJob
from tracer.models.export_schedule import ExportSchedule
from tracer.serializers.bulk_export import (
    ExportOptionsSerializer,
    validate_export_fields,
    validate_export_query,
)
from tracer.serializers.filters import FILTER_LIST_MAX_ITEMS, StrictInputSerializer


class S3DestinationSerializer(StrictInputSerializer):
    bucket = serializers.RegexField(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    prefix = serializers.CharField(
        required=False, default="", allow_blank=True, max_length=512
    )
    region = serializers.RegexField(r"^[a-zA-Z0-9-]{1,64}$")
    endpoint_url = serializers.URLField(required=False, max_length=1024)

    def validate_prefix(self, value):
        if any(part in (".", "..") for part in value.split("/")) or any(
            ord(char) < 32 for char in value
        ):
            raise serializers.ValidationError("Invalid object prefix.")
        # Keep a trailing "/" as entered; object keys join it with one "/".
        return value.lstrip("/")

    def validate_endpoint_url(self, value):
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or parsed.path not in ("", "/")
                or "\\" in value
                or any(ord(char) <= 32 or ord(char) == 127 for char in value)
                or parsed.port == 0
            ):
                raise ValueError
            host = parsed.hostname.rstrip(".").lower()
            if "." not in host or host.endswith((".localhost", ".local", ".internal")):
                raise ValueError
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                address = None
            if address is not None and not address.is_global:
                raise ValueError
        except ValueError:
            raise serializers.ValidationError(
                "Use a public HTTPS S3 endpoint without credentials or query parameters."
            ) from None
        return value.rstrip("/")

    def validate(self, attrs):
        from tracer.services.export_destination import validate_s3_endpoint

        if "endpoint_url" in attrs:
            try:
                attrs["endpoint_url"] = validate_s3_endpoint(
                    attrs["endpoint_url"], attrs.get("region", "")
                )
            except ValueError as exc:
                raise serializers.ValidationError({"endpoint_url": str(exc)}) from None
        return attrs


class S3CredentialsSerializer(StrictInputSerializer):
    aws_access_key_id = serializers.CharField(max_length=256, trim_whitespace=False)
    aws_secret_access_key = serializers.CharField(
        max_length=1024, trim_whitespace=False
    )
    aws_session_token = serializers.CharField(
        required=False, max_length=16384, trim_whitespace=False
    )


SNOWFLAKE_IDENTIFIER = r"^[A-Za-z_][A-Za-z0-9_$]{0,254}$"
WAREHOUSE_FORMAT_ERROR = "BigQuery and Snowflake destinations load uncompressed Parquet. Choose Parquet without compression."


class BigQueryDestinationSerializer(StrictInputSerializer):
    type = serializers.ChoiceField(choices=["bigquery"])
    # A domain-scoped project is "example.com:project-id".
    project_id = serializers.RegexField(
        r"^([a-z][a-z0-9-]*(\.[a-z0-9-]+)+:)?[a-z][a-z0-9-]{4,28}[a-z0-9]$",
        max_length=120,
    )
    dataset = serializers.RegexField(r"^[A-Za-z0-9_]{1,1024}$")
    table = serializers.RegexField(r"^[A-Za-z0-9_]{1,1024}$")
    location = serializers.RegexField(r"^[A-Za-z0-9-]{1,64}$", required=False)


class SnowflakeDestinationSerializer(StrictInputSerializer):
    type = serializers.ChoiceField(choices=["snowflake"])
    # An account identifier (org-account or locator[.region[.cloud]]) only:
    # the API host is always <account>.snowflakecomputing.com.
    account = serializers.RegexField(
        r"^[A-Za-z0-9][A-Za-z0-9_-]{0,254}(\.[A-Za-z0-9-]{1,64}){0,2}$"
    )
    user = serializers.RegexField(r"^[A-Za-z0-9_][A-Za-z0-9_.@$-]{0,254}$")
    warehouse = serializers.RegexField(SNOWFLAKE_IDENTIFIER)
    database = serializers.RegexField(SNOWFLAKE_IDENTIFIER)
    schema = serializers.RegexField(SNOWFLAKE_IDENTIFIER)
    table = serializers.RegexField(r"^[A-Za-z_][A-Za-z0-9_$]{0,200}$")
    role = serializers.RegexField(SNOWFLAKE_IDENTIFIER, required=False)


class BigQueryCredentialsSerializer(StrictInputSerializer):
    service_account_json = serializers.CharField(
        max_length=16384, trim_whitespace=False
    )

    def validate(self, attrs):
        from tracer.services.export_destination import GOOGLE_TOKEN_URI

        error = serializers.ValidationError(
            {"service_account_json": "Paste a Google service account key (JSON)."}
        )
        try:
            info = json.loads(attrs["service_account_json"])
        except ValueError:
            raise error from None
        if (
            not isinstance(info, dict)
            or info.get("type") != "service_account"
            or not all(
                isinstance(info.get(key), str) and info[key]
                for key in ("client_email", "private_key")
            )
        ):
            raise error
        # The signed assertion only ever goes to Google's token endpoint.
        if (
            info.get("token_uri", GOOGLE_TOKEN_URI) != GOOGLE_TOKEN_URI
            or info.get("universe_domain", "googleapis.com") != "googleapis.com"
        ):
            raise serializers.ValidationError(
                {
                    "service_account_json": "Use a key for Google's public token endpoint."
                }
            )
        return {"service_account": info}


class SnowflakeCredentialsSerializer(StrictInputSerializer):
    private_key = serializers.CharField(max_length=16384, trim_whitespace=False)
    private_key_passphrase = serializers.CharField(
        required=False, max_length=1024, trim_whitespace=False
    )

    def validate(self, attrs):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        passphrase = attrs.get("private_key_passphrase")
        try:
            key = serialization.load_pem_private_key(
                attrs["private_key"].encode(),
                password=passphrase.encode() if passphrase else None,
            )
        except (ValueError, TypeError):
            key = None
        if not isinstance(key, rsa.RSAPrivateKey):
            raise serializers.ValidationError(
                {
                    "private_key": "Paste the RSA private key (PEM) registered for the Snowflake user."
                }
            )
        return attrs


DESTINATION_SERIALIZERS = {
    "s3": (S3DestinationSerializer, S3CredentialsSerializer),
    "bigquery": (BigQueryDestinationSerializer, BigQueryCredentialsSerializer),
    "snowflake": (SnowflakeDestinationSerializer, SnowflakeCredentialsSerializer),
}


def destination_type(destination):
    return (destination or {}).get("type", "s3")


def validate_destination(data):
    """Validate one complete destination; S3 keeps its legacy untyped shape."""
    kind = data.get("type", "s3") if isinstance(data, dict) else None
    if kind not in DESTINATION_SERIALIZERS:
        raise serializers.ValidationError({"type": "Choose s3, bigquery or snowflake."})
    payload = {
        key: value
        for key, value in data.items()
        if not (kind == "s3" and key == "type")
    }
    serializer = DESTINATION_SERIALIZERS[kind][0](data=payload)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


def validate_credentials(kind, data):
    serializer = DESTINATION_SERIALIZERS[kind][1](data=data)
    serializer.is_valid(raise_exception=True)
    return dict(serializer.validated_data)


class ExportDestinationSerializer(StrictInputSerializer):
    """The union of every destination's fields; validate_destination checks one type."""

    type = serializers.ChoiceField(
        choices=list(DESTINATION_SERIALIZERS), required=False
    )
    bucket = serializers.CharField(required=False)
    prefix = serializers.CharField(required=False, allow_blank=True)
    region = serializers.CharField(required=False)
    endpoint_url = serializers.CharField(required=False)
    project_id = serializers.CharField(required=False)
    dataset = serializers.CharField(required=False)
    table = serializers.CharField(required=False)
    location = serializers.CharField(required=False)
    account = serializers.CharField(required=False)
    user = serializers.CharField(required=False)
    warehouse = serializers.CharField(required=False)
    database = serializers.CharField(required=False)
    schema = serializers.CharField(required=False)
    role = serializers.CharField(required=False)

    def to_internal_value(self, data):
        super().to_internal_value(data)
        return validate_destination(data)


class ExportCredentialsSerializer(StrictInputSerializer):
    """Write-only secrets; the matching destination type decides which apply."""

    aws_access_key_id = serializers.CharField(
        required=False, max_length=256, trim_whitespace=False
    )
    aws_secret_access_key = serializers.CharField(
        required=False, max_length=1024, trim_whitespace=False
    )
    aws_session_token = serializers.CharField(
        required=False, max_length=16384, trim_whitespace=False
    )
    service_account_json = serializers.CharField(
        required=False, max_length=16384, trim_whitespace=False
    )
    private_key = serializers.CharField(
        required=False, max_length=16384, trim_whitespace=False
    )
    private_key_passphrase = serializers.CharField(
        required=False, max_length=1024, trim_whitespace=False
    )

    def to_internal_value(self, data):
        super().to_internal_value(data)
        return dict(data)


class ExportScheduleWriteSerializer(ExportOptionsSerializer):
    project_id = serializers.UUIDField()
    row_type = serializers.ChoiceField(choices=BulkExportJob.ROW_TYPES)
    filters = serializers.JSONField(required=False, default=dict)
    format = serializers.ChoiceField(choices=BulkExportJob.FORMATS, default="csv")
    destination = ExportDestinationSerializer()
    credentials = ExportCredentialsSerializer(write_only=True)
    interval = serializers.ChoiceField(choices=ExportSchedule.INTERVALS)
    enabled = serializers.BooleanField(required=False, default=True)

    def validate(self, attrs):
        from tracer.services.export_schedule import (
            relativize_schedule_filters,
            split_relative_window,
        )

        instance = self.instance
        if (
            instance
            and "project_id" in attrs
            and attrs["project_id"] != instance.project_id
        ):
            raise serializers.ValidationError(
                {"project_id": "A schedule cannot change projects."}
            )
        row_type = attrs.get("row_type", instance.row_type if instance else None)
        if "filters" in attrs:
            # Submitted view filters carry the view's resolved dates; store the
            # lookback instead so each run exports a fresh window. Saved legacy
            # schedules keep their stored filters until replaced.
            attrs["filters"] = relativize_schedule_filters(attrs["filters"])
        options = attrs.get("filters", instance.filters if instance else {})
        project_id = attrs.get("project_id", instance.project_id if instance else None)
        try:
            options, _ = split_relative_window(options)
        except ValueError as exc:
            raise serializers.ValidationError({"filters": str(exc)}) from None
        validated = validate_export_query(row_type, options, project_id)
        if instance is None or {"fields", "filters", "row_type"} & attrs.keys():
            validate_export_fields(
                attrs.get("fields", instance.fields if instance else []),
                row_type,
                project_id,
                validated,
            )
        # Reserve one canonical filter for the immutable job time window.
        if len(validated["filters"]) >= FILTER_LIST_MAX_ITEMS:
            raise serializers.ValidationError(
                {"filters": "Leave room for the schedule time-window filter."}
            )
        if "destination" in attrs:
            # Nested serializers inherit PATCH's partial flag. A destination
            # replacement is nevertheless complete, not an accidental merge.
            attrs["destination"] = validate_destination(attrs["destination"])
        kind = destination_type(
            attrs.get("destination", instance.destination if instance else None)
        )
        if (
            instance
            and "credentials" not in attrs
            and kind != destination_type(instance.destination)
        ):
            raise serializers.ValidationError(
                {"credentials": "Enter credentials for the new destination type."}
            )
        if kind != "s3" and (
            attrs.get("format", instance.format if instance else "csv") != "parquet"
            or attrs.get("compression", instance.compression if instance else "none")
            != "none"
        ):
            raise serializers.ValidationError({"format": WAREHOUSE_FORMAT_ERROR})
        if "credentials" in attrs:
            credentials = validate_credentials(kind, attrs.pop("credentials"))
            try:
                attrs["encrypted_credentials"] = CredentialManager.encrypt(credentials)
            except ValueError:
                raise serializers.ValidationError(
                    "Export credential encryption is not configured."
                ) from None
        return attrs

    def create(self, validated_data):
        return ExportSchedule.objects.create(**validated_data)

    def update(self, instance, validated_data):
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save()
        return instance


class ExportSchedulePatchSerializer(ExportScheduleWriteSerializer):
    def validate(self, attrs):
        # The view validates the merged configuration against a locked,
        # project-scoped instance before saving a partial update.
        return attrs


class ExportDestinationReadSerializer(serializers.Serializer):
    """Non-secret destination settings; credentials are never returned."""

    type = serializers.SerializerMethodField()
    bucket = serializers.CharField(required=False)
    prefix = serializers.CharField(required=False)
    region = serializers.CharField(required=False)
    endpoint_url = serializers.CharField(required=False)
    project_id = serializers.CharField(required=False)
    dataset = serializers.CharField(required=False)
    table = serializers.CharField(required=False)
    location = serializers.CharField(required=False)
    account = serializers.CharField(required=False)
    user = serializers.CharField(required=False)
    warehouse = serializers.CharField(required=False)
    database = serializers.CharField(required=False)
    schema = serializers.CharField(required=False)
    role = serializers.CharField(required=False)

    def get_type(self, destination) -> str:
        return str(destination_type(destination))


class ExportConnectionTestSerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()
    destination = ExportDestinationSerializer()
    credentials = ExportCredentialsSerializer(write_only=True)

    def validate(self, attrs):
        attrs["credentials"] = validate_credentials(
            destination_type(attrs["destination"]), attrs["credentials"]
        )
        return attrs


class ExportConnectionResultSerializer(serializers.Serializer):
    ok = serializers.BooleanField()
    error = serializers.CharField(allow_null=True)


class ExportScheduleReadSerializer(serializers.ModelSerializer):
    """``last_run_at`` moves only when a window was exported. ``last_status`` and
    ``last_error`` are the newest attempt's, so a schedule that keeps failing is
    told apart from one that is not due; the views annotate them."""

    destination = ExportDestinationReadSerializer(read_only=True)
    last_status = serializers.SerializerMethodField()
    last_error = serializers.SerializerMethodField()
    next_run_at = serializers.SerializerMethodField()

    class Meta:
        model = ExportSchedule
        fields = [
            "id",
            "project_id",
            "row_type",
            "filters",
            "format",
            "fields",
            "compression",
            "destination",
            "interval",
            "last_run_at",
            "last_status",
            "last_error",
            "next_run_at",
            "enabled",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    @swagger_serializer_method(serializers.CharField(allow_null=True))
    def get_last_status(self, schedule) -> str | None:
        return getattr(schedule, "last_status", None) or None

    @swagger_serializer_method(serializers.CharField(allow_null=True))
    def get_last_error(self, schedule) -> str | None:
        return getattr(schedule, "last_error", None) or None

    @swagger_serializer_method(serializers.DateTimeField(allow_null=True))
    def get_next_run_at(self, schedule) -> datetime | None:
        from tracer.services.export_schedule import next_run_at

        return next_run_at(schedule)


class ExportScheduleListQuerySerializer(StrictInputSerializer):
    project_id = serializers.UUIDField()


class ExportScheduleListSerializer(serializers.Serializer):
    results = ExportScheduleReadSerializer(many=True)
