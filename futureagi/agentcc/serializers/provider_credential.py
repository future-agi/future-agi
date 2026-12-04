import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

from django.core.validators import URLValidator
from rest_framework import serializers

from integrations.services.credentials import CredentialManager
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.services.credential_manager import (
    SECRET_CREDENTIAL_FIELDS,
    is_secret_name,
    mask_secret_keys,
    secret_keys_in,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL

# What a read shows in place of each saved credential value, and of a
# secret-named extra_config value: the org-config placeholder, which carries
# no part of the secret.
MASKED_PLACEHOLDER = ENCRYPTED_SENTINEL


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
        """The saved credentials, each secret shown as the placeholder.

        No part of a secret is shown, however short. A region, project or
        other setting reads back as stored, since the dialog prefills it. An
        empty value stays empty, so a read tells a cleared field from a saved
        one.
        """
        try:
            data = CredentialManager.decrypt(bytes(obj.encrypted_credentials))
        except Exception:
            return {}
        masked = {}
        for key, value in data.items():
            secret = key in SECRET_CREDENTIAL_FIELDS or is_secret_name(key)
            empty = value is None or (isinstance(value, str) and not value.strip())
            masked[key] = MASKED_PLACEHOLDER if secret and not empty else value
        return masked

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # A row saved before secrets were refused there can hold one in
        # extra_config; it is never shown.
        data["extra_config"] = mask_secret_keys(
            data.get("extra_config"), MASKED_PLACEHOLDER
        )
        return data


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

    def validate_extra_config(self, value):
        if reason := extra_config_secret_error(value):
            raise serializers.ValidationError(reason)
        return value

    def validate(self, attrs):
        if masked_value_error(attrs["credentials"]):
            raise serializers.ValidationError({"credentials": MASKED_VALUE_ERROR})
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

    A row whose credentials cannot be read counts as holding one, and so does
    one that holds a secret-named value in extra_config (saved before those
    were refused there).
    """
    if secret_keys_in(instance.extra_config):
        return True
    data = _saved_credentials(instance)
    if data is None:
        return True
    return any(v.strip() if isinstance(v, str) else v for v in data.values())


REENTER_KEY_FOR_DESTINATION = (
    "Re-enter the API key to change the base URL, API path prefix or API "
    "format. Send it in the same request."
)


def extra_config_secret_error(extra_config):
    """Why ``extra_config`` cannot be saved, or ``None``.

    It is stored and shown in plain text, so it may not hold a key.
    """
    keys = secret_keys_in(extra_config)
    if not keys:
        return None
    return (
        f"extra_config cannot hold a key or other secret ({', '.join(keys)}). "
        "Send it in the provider's credentials, which are stored encrypted."
    )


def uses_provider_secrets(provider_name, api_format):
    """Whether the provider signs in with its own secret fields.

    Bedrock takes AWS keys and Vertex a service-account JSON, so either may be
    saved without an ``api_key``.
    """
    return provider_name in ("bedrock", "vertex") or api_format == "bedrock"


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


# The version segment the gateway puts between base_url and each path for a
# provider that states none (config.DefaultAPIPathPrefix). The gateway config
# read shows it for such a row, and the UI sends it back on save.
DEFAULT_API_PATH_PREFIX = "/v1"

# The spellings the gateway contract reads the prefix under, in its order: the
# first one present wins (ProviderConfig.api_path_prefix's AliasChoices).
_API_PATH_PREFIX_KEYS = ("api_path_prefix", "apiPathPrefix")


def stated_api_path_prefix(extra_config):
    """The API path prefix ``extra_config`` gives the gateway, or ``None``."""
    if not isinstance(extra_config, Mapping):
        return None
    for key in _API_PATH_PREFIX_KEYS:
        if key in extra_config:
            return extra_config[key]
    return None


def normalized_api_path_prefix(prefix):
    """``prefix`` as the gateway applies it (EffectiveAPIPathPrefix).

    ``None`` is the default segment. Otherwise surrounding whitespace and
    trailing slashes are dropped and a leading slash is added; ``""`` stays
    ``""``, which the gateway reads as no version segment at all.
    """
    if prefix is None:
        return DEFAULT_API_PATH_PREFIX
    prefix = str(prefix).strip().rstrip("/")
    if prefix and not prefix.startswith("/"):
        prefix = "/" + prefix
    return prefix


def changes_destination(instance, data):
    """Whether saving ``data`` moves ``instance`` to another endpoint.

    The gateway calls base_url + api_path_prefix + path in the API format, so
    a change to any of the three moves the provider. Only the keys ``data``
    carries are compared, so a partial update that leaves one out does not
    move it. ``extra_config`` replaces the saved one whole, so a prefix it
    leaves out goes back to the default.
    """
    if "base_url" in data:
        new_url = normalized_base_url(data["base_url"])
        if new_url != normalized_base_url(instance.base_url):
            return True
    if "extra_config" in data:
        new_prefix = stated_api_path_prefix(data["extra_config"])
        saved_prefix = stated_api_path_prefix(instance.extra_config)
        if normalized_api_path_prefix(new_prefix) != normalized_api_path_prefix(
            saved_prefix
        ):
            return True
    if "api_format" not in data:
        return False
    new_format = _normalized_api_format(data["api_format"])
    return new_format != _normalized_api_format(instance.api_format)


def _shown_credentials(instance):
    """The masked ``credentials`` a read of ``instance`` returns."""
    return AgentccProviderCredentialSerializer().get_credentials(instance)


# The shapes a read has shown a saved value in: the placeholder, and the
# "abcd...wxyz" and "****" an older read gave, which a client may still hold.
_MASKED_KEY = re.compile(r"\*{4}|.{4}\.\.\..{4}|" + re.escape(MASKED_PLACEHOLDER))

MASKED_VALUE_ERROR = "Send the full API key, not the masked value."


def masked_value_error(credentials):
    """``MASKED_VALUE_ERROR`` if any value has a shape a read shows, or ``None``.

    Such a value is a read sent back, not a key, whatever field it is in.
    """
    for value in credentials.values():
        if isinstance(value, str) and _MASKED_KEY.fullmatch(value.strip()):
            return MASKED_VALUE_ERROR
    return None


def new_credentials_error(credentials, provider_name, api_format):
    """Why ``credentials`` cannot be saved as new ones, or ``None``.

    No value may have a masked shape. Bedrock and Vertex need one of their own
    secret fields (or an api_key); every other provider needs a non-empty
    api_key, so an empty one is refused too.
    """
    if reason := masked_value_error(credentials):
        return reason
    if uses_provider_secrets(provider_name, api_format):
        if any(
            isinstance(credentials.get(field), str) and credentials[field].strip()
            for field in SECRET_CREDENTIAL_FIELDS
        ):
            return None
        return (
            "credentials must contain the provider's keys: a non-empty "
            "'api_key', AWS access key ID and secret, or service-account JSON"
        )
    api_key = credentials.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        return "credentials must contain a non-empty 'api_key' field"
    return None


class AgentccProviderCredentialUpdateSerializer(serializers.Serializer):
    """Partial update serializer.

    ``credentials`` is optional and write-only. When sent, it replaces the
    saved credentials the way create stores them, so a key can be rotated
    here as well as through the rotate action. The view requires it whenever
    ``base_url``, the ``extra_config`` API path prefix or ``api_format``
    changes on a row with saved credentials.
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

    def validate_extra_config(self, value):
        # A whole read sent back carries the placeholder under a secret-named
        # key a row saved earlier; that is refused here too, not stored.
        if reason := extra_config_secret_error(value):
            raise serializers.ValidationError(reason)
        return value

    def validate(self, attrs):
        # A masked value a read returned (this one or an older one) is not
        # saved as a key, whatever else the dict carries. Bedrock and Vertex
        # keys count as a new key, as they do in update-provider.
        if "credentials" in attrs:
            api_format = attrs.get("api_format")
            provider_name = None
            if self.instance is not None:
                provider_name = self.instance.provider_name
                api_format = attrs.get("api_format", self.instance.api_format)
            reason = new_credentials_error(
                attrs["credentials"], provider_name, api_format
            )
            if reason:
                raise serializers.ValidationError({"credentials": reason})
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
