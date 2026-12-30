from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from drf_yasg.utils import swagger_serializer_method
from rest_framework import serializers

from integrations.models import IntegrationConnection, IntegrationPlatform
from integrations.services import credentials as _credentials_mod
from integrations.services.credentials import CredentialManager
from integrations.services.diagnostic_projection import (
    public_host,
    public_status_message,
)
from integrations.services.outbound import check_host_url

UNREADABLE_CREDENTIALS = getattr(
    _credentials_mod,
    "UNREADABLE_CREDENTIALS",
    "This connection's saved credentials can't be read. Reconnect it to use it again.",
)


def _credentials_are_unreadable(encrypted_blob) -> bool:
    checker = getattr(CredentialManager, "unreadable", None)
    if callable(checker):
        return bool(checker(encrypted_blob))
    if not encrypted_blob:
        return False
    try:
        CredentialManager.decrypt(encrypted_blob)
    except (ValueError, TypeError, InvalidToken):
        return True
    return False


def _checked_host_url(value):
    """The host URL, if every request may go to it (see services.outbound)."""
    if not value:
        return value
    try:
        check_host_url(value)
    except ValueError as exc:
        raise serializers.ValidationError(str(exc)) from None
    return value


class HostInputMixin:
    def validate_host_url(self, value):
        try:
            parts = urlsplit(value)
            parts.port  # noqa: B018
            invalid = (
                parts.scheme not in ("http", "https")
                or not parts.hostname
                or "@" in parts.netloc
                or "?" in value
                or "#" in value
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
            )
        except ValueError:
            invalid = True
        if value and invalid:
            raise serializers.ValidationError(
                "Use an HTTP(S) host URL without credentials, query, fragment or whitespace."
            )
        return value


# Left out of the answer: who still gets the error email is internal to its retry,
# and the page an import goes on from and the traces it tries again to the import
# (temporal/activities.py PENDING_ERROR_ALERT_RECIPIENTS_KEY, IMPORT_RESUME_KEY,
# IMPORT_FAILED_TRACES_KEY).
_INTERNAL_CURSOR_KEYS = (
    "pending_error_alert_recipients",
    "import_resume",
    "import_failed_traces",
)


class PublicConnectionMixin:
    def to_representation(self, instance):
        data = super().to_representation(instance)  # type: ignore[misc]
        data["host_url"] = public_host(instance.host_url)
        data["status_message"] = public_status_message(instance)
        if isinstance(data.get("sync_cursor"), dict):
            data["sync_cursor"] = {
                key: value
                for key, value in data["sync_cursor"].items()
                if key not in _INTERNAL_CURSOR_KEYS
            }
        # Saved credentials that cannot be read: the connection says so, and
        # how to use it again, in place of any earlier diagnostic. Reading it
        # changes nothing stored.
        if data.get("credentials_unreadable"):
            data["status_message"] = UNREADABLE_CREDENTIALS
        return data

    @swagger_serializer_method(serializer_or_field=serializers.BooleanField())
    def get_credentials_unreadable(self, obj) -> bool:
        return _credentials_are_unreadable(obj.encrypted_credentials)


class ValidateCredentialsSerializer(HostInputMixin, serializers.Serializer):
    """Serializer for the credential validation endpoint.

    Supports two credential modes:
    - Legacy: public_key + secret_key (backwards compat)
    - Generic: credentials JSON dict
    """

    platform = serializers.ChoiceField(choices=IntegrationPlatform.choices)
    host_url = serializers.URLField(max_length=500, required=False, default="")
    public_key = serializers.CharField(max_length=500, required=False, default="")
    secret_key = serializers.CharField(max_length=500, required=False, default="")
    ca_certificate = serializers.CharField(required=False, allow_blank=True, default="")
    credentials = serializers.JSONField(required=False, default=dict)

    def validate_platform(self, value):
        if value == IntegrationPlatform.SLACK:
            raise serializers.ValidationError("Connect Slack through OAuth.")
        if value == IntegrationPlatform.GITHUB:
            raise serializers.ValidationError(
                "Connect GitHub by installing the GitHub App."
            )
        return value

    def validate_host_url(self, value):
        return _checked_host_url(value)


class IntegrationConnectionCreateSerializer(HostInputMixin, serializers.Serializer):
    """Serializer for creating a new integration connection.

    Supports two credential modes:
    - Legacy: public_key + secret_key (backwards compat)
    - Generic: credentials JSON dict
    """

    platform = serializers.ChoiceField(choices=IntegrationPlatform.choices)
    host_url = serializers.URLField(max_length=500, required=False, default="")
    public_key = serializers.CharField(
        max_length=500, write_only=True, required=False, default=""
    )
    secret_key = serializers.CharField(
        max_length=500, write_only=True, required=False, default=""
    )
    ca_certificate = serializers.CharField(required=False, allow_blank=True, default="")
    credentials = serializers.JSONField(required=False, default=dict)

    # Project mapping
    project_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Existing FutureAGI project ID. If null, a new project is created.",
    )
    new_project_name = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        help_text="Name for the new project (used when project_id is null).",
    )

    # Sync settings
    backfill_option = serializers.ChoiceField(
        choices=[("all", "All"), ("from_date", "From Date"), ("new_only", "New Only")],
        default="new_only",
    )
    backfill_from_date = serializers.DateTimeField(required=False, allow_null=True)
    backfill_to_date = serializers.DateTimeField(required=False, allow_null=True)
    sync_interval_seconds = serializers.IntegerField(
        default=300, min_value=60, max_value=1800
    )

    # Display name
    display_name = serializers.CharField(required=False, allow_blank=True, default="")

    # External project name (Langfuse project or sub-platform identifier)
    external_project_name = serializers.CharField(
        required=False, allow_blank=True, default=""
    )

    # Platform-specific export configuration
    export_config = serializers.JSONField(required=False, default=dict)

    def validate_platform(self, value):
        if value == IntegrationPlatform.SLACK:
            raise serializers.ValidationError("Connect Slack through OAuth.")
        if value == IntegrationPlatform.GITHUB:
            raise serializers.ValidationError(
                "Connect GitHub by installing the GitHub App."
            )
        return value

    def validate_host_url(self, value):
        return _checked_host_url(value)


class IntegrationConnectionUpdateSerializer(HostInputMixin, serializers.Serializer):
    """Serializer for updating an existing integration connection."""

    display_name = serializers.CharField(max_length=255, required=False)
    public_key = serializers.CharField(max_length=500, required=False, write_only=True)
    secret_key = serializers.CharField(max_length=500, required=False, write_only=True)
    host_url = serializers.URLField(max_length=500, required=False)
    ca_certificate = serializers.CharField(required=False, allow_blank=True)
    sync_interval_seconds = serializers.IntegerField(
        required=False, min_value=60, max_value=3600
    )
    # An export's new credentials, by the key its wizard step stores them
    # under; only the keys the platform lets Edit replace
    # (views/integration_connection.py EDITABLE_CREDENTIALS).
    credentials = serializers.DictField(
        child=serializers.CharField(max_length=500, trim_whitespace=True),
        required=False,
        write_only=True,
    )

    def validate_host_url(self, value):
        return _checked_host_url(value)


class IntegrationConnectionListSerializer(
    PublicConnectionMixin, serializers.ModelSerializer
):
    """Serializer for listing connections (summary view)."""

    credentials_unreadable = serializers.SerializerMethodField()

    class Meta:
        model = IntegrationConnection
        fields = [
            "id",
            "platform",
            "display_name",
            "host_url",
            "status",
            "status_message",
            "credentials_unreadable",
            "external_project_name",
            "last_synced_at",
            "total_traces_synced",
            "total_spans_synced",
            "total_scores_synced",
            "backfill_completed",
            "backfill_progress",
            "sync_interval_seconds",
            "created_at",
        ]


class IntegrationConnectionDetailSerializer(
    PublicConnectionMixin, serializers.ModelSerializer
):
    """Serializer for connection detail (includes masked credentials)."""

    credentials_unreadable = serializers.SerializerMethodField()
    public_key_display = serializers.SerializerMethodField()
    secret_key_display = serializers.SerializerMethodField()
    project_name = serializers.SerializerMethodField()

    class Meta:
        model = IntegrationConnection
        fields = [
            "id",
            "platform",
            "display_name",
            "host_url",
            "status",
            "status_message",
            "credentials_unreadable",
            "external_project_name",
            "project",
            "project_name",
            "public_key_display",
            "secret_key_display",
            "last_synced_at",
            "sync_cursor",
            "sync_interval_seconds",
            "last_error_notified_at",
            "backfill_from",
            "backfill_completed",
            "backfill_progress",
            "total_traces_synced",
            "total_spans_synced",
            "total_scores_synced",
            "created_at",
            "updated_at",
            "created_by",
        ]

    def get_public_key_display(self, obj):
        try:
            creds = self._get_decrypted_credentials(obj)
            return CredentialManager.mask_key(creds.get("public_key", ""))
        except Exception:
            return "****"

    def get_secret_key_display(self, obj):
        try:
            creds = self._get_decrypted_credentials(obj)
            return CredentialManager.mask_key(creds.get("secret_key", ""))
        except Exception:
            return "****"

    def get_project_name(self, obj):
        if obj.project:
            return obj.project.name
        return None

    def _get_decrypted_credentials(self, obj):
        """Decrypt credentials once and cache on the instance."""
        cache_attr = "_decrypted_credentials"
        if not hasattr(obj, cache_attr):
            setattr(
                obj,
                cache_attr,
                CredentialManager.decrypt(bytes(obj.encrypted_credentials)),
            )
        return getattr(obj, cache_attr)
