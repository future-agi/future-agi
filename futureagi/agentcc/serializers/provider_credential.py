import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

from django.core.validators import URLValidator
from rest_framework import serializers

from integrations.services.credentials import CredentialManager
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.credential_manager import mask_key


class AgentccProviderCredentialSerializer(serializers.ModelSerializer):
    """Read serializer — decrypts credentials and masks sensitive values."""

    credentials = serializers.SerializerMethodField()

    class Meta:
        model = AgentccProviderCredential
        fields = [
            "id",
            "organization",
            "workspace",
            "provider_name",
            "display_name",
            "credentials",
            "base_url",
            "api_format",
            "models_list",
            "default_timeout_seconds",
            "max_concurrent",
            "conn_pool_size",
            "extra_config",
            "is_active",
            "last_rotated_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "workspace",
            "created_at",
            "updated_at",
        ]

    def get_credentials(self, obj):
        """Decrypt and mask credentials for display."""
        try:
            data = CredentialManager.decrypt(bytes(obj.encrypted_credentials))
        except Exception:
            return {}
        masked = {}
        for key, value in data.items():
            if isinstance(value, str) and len(value) > 4:
                masked[key] = mask_key(value)
            else:
                masked[key] = value
        return masked


class ProviderBaseURLField(serializers.URLField):
    """An http(s) URL with a host, which may be a single label.

    Django's URLValidator wants a dotted domain, so it refused a provider on
    the Docker network or in the cluster (http://ollama:11434, a Kubernetes
    Service short name) that the gateway UI saves. Whether the host may be
    called is ``ensure_provider_base_url_allowed``'s decision, in the view.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.validators = [
            v for v in self.validators if not isinstance(v, URLValidator)
        ]

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            parts = urlsplit(value)
            _ = parts.port  # raises unless the port is a number in 0-65535
        except ValueError:
            self.fail("invalid")
        if (
            parts.scheme.lower() not in ("http", "https")
            or not parts.hostname
            # The gateway's url.Parse refuses control characters.
            or any(ch.isspace() or not ch.isprintable() for ch in value)
        ):
            self.fail("invalid")
        return value


def allows_keyless_system_one(provider_name, api_format, base_url):
    """Only an explicit Generic System One endpoint may omit its API key.

    Match the gateway's vendor IDs and host suffixes, not the display name.
    URL safety (including private-network policy) is still checked by the view.
    """
    if api_format not in ("systemone", "typesafe") or not base_url:
        return False
    try:
        url = ProviderBaseURLField().run_validation(base_url)
    except serializers.ValidationError:
        return False
    host = urlsplit(url).hostname.lower().rstrip(".")
    name = provider_name.lower()
    if name.startswith(("typesafe", "perplexity", "openai")):
        return False
    return not any(
        host == vendor or host.endswith("." + vendor)
        for vendor in ("typesafe.ai", "perplexity.ai", "openai.com")
    )


class AgentccProviderCredentialCreateSerializer(serializers.Serializer):
    provider_name = serializers.CharField(max_length=100)
    display_name = serializers.CharField(max_length=255, required=False, default="")
    credentials = serializers.DictField(child=serializers.CharField(allow_blank=True))
    base_url = ProviderBaseURLField(max_length=500, required=False, default="")
    api_format = serializers.CharField(max_length=50, required=False, default="openai")
    models_list = serializers.ListField(
        child=serializers.CharField(), required=False, default=list
    )
    default_timeout_seconds = serializers.IntegerField(
        min_value=0, required=False, default=60
    )
    max_concurrent = serializers.IntegerField(min_value=0, required=False, default=100)
    conn_pool_size = serializers.IntegerField(min_value=0, required=False, default=100)
    extra_config = serializers.DictField(required=False, default=dict)

    def validate(self, attrs):
        if allows_keyless_system_one(
            attrs["provider_name"], attrs["api_format"], attrs["base_url"]
        ):
            return attrs
        if not attrs["credentials"].get("api_key", "").strip():
            raise serializers.ValidationError(
                {"credentials": "credentials must contain a non-empty 'api_key' field"}
            )
        return attrs


def _saved_credentials(instance):
    """The decrypted saved credentials, or ``None`` if they cannot be read."""
    try:
        data = CredentialManager.decrypt(bytes(instance.encrypted_credentials))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def holds_saved_credentials(instance):
    """Whether the row has a saved key (or other secret) to carry over.

    A row whose credentials cannot be read counts as holding one.
    """
    data = _saved_credentials(instance)
    if data is None:
        return True
    return any(v.strip() if isinstance(v, str) else v for v in data.values())


REENTER_KEY_FOR_DESTINATION = (
    "Re-enter the API key to change the base URL or API format. "
    "Send it in the same request."
)


def normalized_base_url(url):
    """``url`` as compared for a destination change.

    Surrounding whitespace and trailing slashes are dropped and the scheme and
    host are lowercased; the path keeps its case. Empty and ``None`` are both
    the provider's default endpoint.
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    userinfo, at, hostport = parts.netloc.rpartition("@")
    return urlunsplit(
        (
            parts.scheme.lower(),
            userinfo + at + hostport.lower(),
            parts.path,
            parts.query,
            parts.fragment,
        )
    )


def _normalized_api_format(api_format):
    # "typesafe" is the gateway's alias for System One, not another protocol.
    return "systemone" if api_format == "typesafe" else api_format or ""


def changes_destination(instance, data):
    """Whether saving ``data`` moves ``instance`` to another URL or API format.

    Only the keys ``data`` carries are compared, so a partial update that
    leaves ``base_url`` or ``api_format`` out does not move the provider.
    """
    if "base_url" in data:
        new_url = normalized_base_url(data["base_url"])
        if new_url != normalized_base_url(instance.base_url):
            return True
    if "api_format" not in data:
        return False
    new_format = _normalized_api_format(data["api_format"])
    return new_format != _normalized_api_format(instance.api_format)


def _shown_credentials(instance):
    """The masked ``credentials`` a read of ``instance`` returns."""
    return AgentccProviderCredentialSerializer().get_credentials(instance)


# The shapes ``mask_key`` gives a key in a read.
_MASKED_KEY = re.compile(r"\*{4}|.{4}\.\.\..{4}")


class AgentccProviderCredentialUpdateSerializer(serializers.Serializer):
    """Partial update serializer.

    ``credentials`` is optional and write-only. When sent, it replaces the
    saved credentials the way create stores them, so a key can be rotated
    here as well as through the rotate action. The view requires it whenever
    ``base_url`` or ``api_format`` changes on a row with saved credentials.
    """

    credentials = serializers.DictField(
        child=serializers.CharField(allow_blank=True),
        required=False,
        write_only=True,
    )
    display_name = serializers.CharField(max_length=255, required=False)
    base_url = ProviderBaseURLField(max_length=500, required=False, allow_blank=True)
    api_format = serializers.CharField(max_length=50, required=False)
    models_list = serializers.ListField(child=serializers.CharField(), required=False)

    class LimitField(serializers.IntegerField):
        def to_internal_value(self, data):
            value = super().to_internal_value(data)
            if value < 0 and (
                not self.field_name
                or value != getattr(self.parent.instance, self.field_name, None)
            ):
                self.fail("min_value", min_value=0)
            return value

    default_timeout_seconds = LimitField(required=False)
    max_concurrent = LimitField(required=False)
    conn_pool_size = LimitField(required=False)
    extra_config = serializers.DictField(required=False)
    is_active = serializers.BooleanField(required=False)

    def to_internal_value(self, data):
        # A client that reads a credential and sends the whole object back
        # carries the masked ``credentials`` the read returned (``{}`` for a
        # keyless row). That is not a new key, so it is treated as absent
        # before the field is validated.
        if (
            self.instance is not None
            and isinstance(data, Mapping)
            and "credentials" in data
            and data["credentials"] == _shown_credentials(self.instance)
        ):
            data = {k: v for k, v in data.items() if k != "credentials"}
        return super().to_internal_value(data)

    def validate_credentials(self, value):
        api_key = value.get("api_key")
        if not isinstance(api_key, str) or not api_key.strip():
            raise serializers.ValidationError(
                "credentials must contain a non-empty 'api_key' field"
            )
        # A masked key a read returned (this one or an older one) is not saved
        # as a key, whatever else the dict carries.
        if _MASKED_KEY.fullmatch(api_key):
            raise serializers.ValidationError(
                "Send the full API key, not the masked value."
            )
        return value

    def validate(self, attrs):
        # A new key in this request ends the keyless case, so only a request
        # without one has to keep the keyless endpoint's requirements.
        if (
            self.instance is not None
            and "credentials" not in attrs
            and self.instance.api_format in ("systemone", "typesafe")
        ):
            credentials = CredentialManager.decrypt(
                bytes(self.instance.encrypted_credentials)
            )
            api_key = credentials.get("api_key")
            if not isinstance(api_key, str) or not api_key.strip():
                if not allows_keyless_system_one(
                    self.instance.provider_name,
                    attrs.get("api_format", self.instance.api_format),
                    attrs.get("base_url", self.instance.base_url),
                ):
                    raise serializers.ValidationError(
                        "A keyless provider must remain a Generic System One endpoint "
                        "with a valid explicit base URL. Add an API key before changing it."
                    )
        return attrs
