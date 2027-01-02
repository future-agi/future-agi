import json
import math
import re
import typing
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core.validators import URLValidator
from pydantic import ValidationError as ContractValidationError
from rest_framework import serializers

from agentcc.contracts.gateway_admin import ProviderConfig
from agentcc.models.provider_credential import AgentccProviderCredential
from agentcc.serializers.contracts import MAX_PROVIDER_LIMIT
from agentcc.services.credential_manager import (
    LEGACY_CREDENTIAL_NAMES,
    NON_SECRET_CREDENTIAL_SETTINGS,
    SECRET_CREDENTIAL_FIELDS,
    SECRET_FIELD_SPELLINGS,
    STORED_CREDENTIAL_FIELDS,
    is_secret_name,
    mask_secret_keys,
    secret_keys_in,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from agentcc.services.provider_key_hint import strip_key_hint
from integrations.services.credentials import CredentialManager
from model_hub.utils.custom_model_credentials import (
    valid_google_service_account_endpoints,
)

# What a read shows in place of each saved credential value, and of a
# secret-named extra_config value: the org-config placeholder, which carries
# no part of the secret.
MASKED_PLACEHOLDER = ENCRYPTED_SENTINEL

# The credential settings a read shows as stored, since they are settings
# rather than secrets: the region update-provider stores with Bedrock keys
# (``region``, the contract's ``aws_region``) and the Google project and
# location. (The gateway edit dialog opens from the gateway config read, not
# this one: it reads the region and location from the saved base URL.) Every
# other credential value with something in it, whatever it is named, is shown
# as the placeholder.
SHOWN_CREDENTIAL_SETTINGS = NON_SECRET_CREDENTIAL_SETTINGS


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
        """The saved credentials, each value shown as the placeholder.

        No part of a value is shown, however short, except for the settings in
        ``SHOWN_CREDENTIAL_SETTINGS`` (a region, project or location), which
        read back as stored since the dialog prefills them. A field of any
        other name may be a key (subscription_key, sas_token, ...), so it is
        masked. An empty value stays empty, so a read tells a cleared field
        from a saved one.
        """
        try:
            data = CredentialManager.decrypt(bytes(obj.encrypted_credentials))
        except Exception:
            return {}
        masked = {}
        for key, value in data.items():
            setting = key in SHOWN_CREDENTIAL_SETTINGS and not is_secret_name(key)
            empty = value is None or (isinstance(value, str) and not value.strip())
            masked[key] = value if setting or empty else MASKED_PLACEHOLDER
        return masked

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # A row saved before secrets were refused there can hold one in
        # extra_config; it is never shown.
        data["extra_config"] = mask_secret_keys(
            strip_key_hint(data.get("extra_config")), MASKED_PLACEHOLDER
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
    if name.startswith(("typesafe", "perplexity", "openai", "openrouter")):
        return False
    return not any(
        host == vendor or host.endswith("." + vendor)
        for vendor in ("typesafe.ai", "perplexity.ai", "openai.com", "openrouter.ai")
    )


def _provider_text_fields_errors(attrs):
    """Field-keyed UTF-8 and NUL errors for provider text/model fields."""
    errors = {}
    for field in (
        "provider_name",
        "display_name",
        "base_url",
        "api_format",
        "models_list",
    ):
        if field not in attrs:
            continue
        value = attrs[field]
        reason = unencodable_text_error(value, field) or nul_character_error(
            value, field
        )
        if reason:
            errors[field] = reason
    return errors


def _assembled_provider_config_error(attrs, *, instance=None):
    """Validate the assembled gateway ProviderConfig shape up-front.

    Returns a secret-free validation error message (field names only) or None.
    """
    if attrs.get("is_active") is False:
        return None
    if instance is not None and not attrs.get(
        "is_active", getattr(instance, "is_active", True)
    ):
        return None
    extra = attrs.get("extra_config")
    raw: dict[str, object] = {}
    if isinstance(extra, Mapping):
        for key, value in extra.items():
            if key in _PROVIDER_SETTING_NAMES and key not in _PUSH_SET_SETTING_NAMES:
                raw[key] = value
    creds = attrs.get("credentials")
    if isinstance(creds, Mapping):
        for key, value in creds.items():
            if (
                isinstance(key, str)
                and key in STORED_CREDENTIAL_FIELDS
                and value not in (None, "")
            ):
                canonical = LEGACY_CREDENTIAL_NAMES.get(key, key)
                if key == canonical or canonical not in raw:
                    raw[canonical] = value
    for attr_name, contract_name in (
        ("base_url", "base_url"),
        ("api_format", "api_format"),
        ("models_list", "models"),
        ("default_timeout_seconds", "timeout"),
        ("max_concurrent", "max_concurrent"),
        ("conn_pool_size", "conn_pool_size"),
    ):
        if attr_name in attrs:
            raw[contract_name] = attrs[attr_name]
        elif instance is not None and hasattr(instance, attr_name):
            raw[contract_name] = getattr(instance, attr_name)
    if reason := unencodable_text_error(raw, "provider config"):
        return reason
    if reason := out_of_range_error(raw, "provider config"):
        return reason
    try:
        ProviderConfig.model_validate(raw)
    except ContractValidationError as e:
        fields = sorted({str(error["loc"][0]) for error in e.errors() if error["loc"]})
        return (
            "The gateway cannot accept this provider configuration for "
            f"{', '.join(fields) or 'its config'}."
        )
    return None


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
        min_value=0, max_value=MAX_PROVIDER_LIMIT, required=False, default=60
    )
    max_concurrent = serializers.IntegerField(
        min_value=0, max_value=MAX_PROVIDER_LIMIT, required=False, default=100
    )
    conn_pool_size = serializers.IntegerField(
        min_value=0, max_value=MAX_PROVIDER_LIMIT, required=False, default=100
    )
    extra_config = serializers.DictField(required=False, default=dict)

    def validate_extra_config(self, value):
        # Value checks first: they refuse text UTF-8 cannot hold before the
        # secret check names any key path.
        reason = extra_config_value_error(value) or extra_config_secret_error(value)
        if reason:
            raise serializers.ValidationError(reason)
        return value

    def validate(self, attrs):
        # Checked as sent: the field trims each value, and an older mask can
        # end in a space or line break that the trimmed value has lost.
        if text_errors := _provider_text_fields_errors(attrs):
            raise serializers.ValidationError(text_errors)
        if format_reason := cohere_compatibility_format_error(
            attrs.get("api_format"), attrs.get("base_url")
        ):
            raise serializers.ValidationError({"api_format": format_reason})
        reason = new_credentials_error(
            sent_credentials(self.initial_data, attrs),
            attrs["provider_name"],
            attrs["api_format"],
            attrs["base_url"],
        )
        if reason:
            raise serializers.ValidationError({"credentials": reason})
        if config_reason := _assembled_provider_config_error(attrs):
            raise serializers.ValidationError(config_reason)
        return attrs


def saved_credentials(instance):
    """The decrypted saved credentials, or ``None`` if they cannot be read."""
    try:
        data = CredentialManager.decrypt(bytes(instance.encrypted_credentials))
    except (TypeError, ValueError):
        # What decrypt raises for a missing or wrong key, a token it cannot
        # read, or text that is not JSON.
        return None
    return data if isinstance(data, dict) else None


def holds_saved_credentials(instance):
    """Whether the row has a saved key (or other secret) to carry over.

    A row whose credentials cannot be read counts as holding one, and so does
    one that holds a secret-named value in extra_config (saved before those
    were refused there). The key hint kept there is not a secret.
    """
    if secret_keys_in(strip_key_hint(instance.extra_config)):
        return True
    data = saved_credentials(instance)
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


def _contract_names(field_name, field):
    alias = field.validation_alias
    choices = getattr(alias, "choices", (alias,)) if alias is not None else ()
    return {field_name, *(c for c in choices if isinstance(c, str))}


# The extra_config keys a config push passes to the gateway as provider
# settings (every spelling the contract reads; secrets are refused there).
_PROVIDER_SETTING_NAMES = (
    frozenset(
        name
        for field_name, field in ProviderConfig.model_fields.items()
        for name in _contract_names(field_name, field)
    )
    - SECRET_FIELD_SPELLINGS
)


# The provider settings a config push takes from the row's own columns, over
# whatever extra_config holds under the same names (every spelling): such an
# extra_config value is never sent, so its type cannot fail a push.
_PUSH_SET_SETTING_NAMES = frozenset(
    name
    for field_name in (
        "base_url",
        "api_format",
        "models",
        "timeout",
        "enabled",
        "max_concurrent",
        "conn_pool_size",
    )
    for name in _contract_names(field_name, ProviderConfig.model_fields[field_name])
)


def _takes_a_number(field):
    args = typing.get_args(field.annotation) or (field.annotation,)
    return any(arg in (int, float) for arg in args)


# Every name a number is saved under for a provider: the contract's number
# settings in each spelling (timeout, weight, max_concurrent, conn_pool_size),
# and the timeout names update-provider reads for the row's own column.
NUMBER_SETTING_NAMES = frozenset(
    name
    for field_name, field in ProviderConfig.model_fields.items()
    if _takes_a_number(field)
    for name in _contract_names(field_name, field)
) | frozenset({"default_timeout", "default_timeout_seconds"})


def _is_not_finite(value):
    """Whether ``value`` is inf, -inf or nan, or text that reads as one."""
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, str):
        try:
            return not math.isfinite(float(value.strip()))
        except ValueError:
            return False
    return False


def _not_finite_paths(value, path=""):
    """The dotted paths in ``value`` holding a number that is not finite.

    A float counts wherever it is; text counts under a name in
    ``NUMBER_SETTING_NAMES``, since the contract reads "NaN" there as a
    number.
    """
    if isinstance(value, Mapping):
        items = [
            (f"{path}.{key}" if path else str(key), key, item)
            for key, item in value.items()
        ]
    elif isinstance(value, list):
        items = [(f"{path}[{i}]", None, item) for i, item in enumerate(value)]
    else:
        return []
    found = []
    for where, key, item in items:
        if isinstance(item, (Mapping, list)):
            found.extend(_not_finite_paths(item, where))
        elif _is_not_finite(item) and (
            isinstance(item, float) or key in NUMBER_SETTING_NAMES
        ):
            found.append(where)
    return found


def not_finite_error(config, what):
    """Why ``config`` cannot be saved for a number in it, or ``None``.

    JSON has no inf or nan. The push would hold one the gateway's bulk sync
    cannot render, which fails that sync, so one is refused when it is saved.
    Only the names are repeated, not the values.
    """
    paths = _not_finite_paths(config)
    if not paths:
        return None
    return f"{what} has a number that is not finite for {', '.join(paths)}."


def _nul_paths(value, path=""):
    """The dotted paths in ``value`` whose key or text holds a NUL character."""
    if isinstance(value, str):
        return [path or "value"] if "\x00" in value else []
    if isinstance(value, Mapping):
        found = []
        for key, item in value.items():
            name = str(key)
            where = f"{path}.{name}" if path else name
            if "\x00" in name:
                found.append(where)
            else:
                found.extend(_nul_paths(item, where))
        return found
    if isinstance(value, list):
        found = []
        for i, item in enumerate(value):
            found.extend(_nul_paths(item, f"{path}[{i}]"))
        return found
    return []


def nul_character_error(value, what):
    """Why ``value`` cannot be saved for a NUL character in it, or ``None``.

    The database refuses one in a JSON value, and its error quotes the text
    stored around it. Only the paths are named, a NUL written as \\u0000.
    """
    paths = _nul_paths(value)
    if not paths:
        return None
    shown = ", ".join(p.replace("\x00", "\\u0000") for p in paths)
    return f"{what} cannot hold a NUL character (\\u0000), found at {shown}."


def _encodes(text):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _shown(path):
    """``path`` with any character UTF-8 cannot hold written as an escape."""
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


def _unencodable_paths(value):
    """The dotted paths in ``value`` whose key or text is not valid UTF-8
    (a lone surrogate such as \\ud800). Walked without recursion."""
    found = []
    pending = [(value, "")]
    while pending:
        item, path = pending.pop()
        if isinstance(item, str):
            if not _encodes(item):
                found.append(path or "value")
        elif isinstance(item, Mapping):
            for key, child in item.items():
                name = str(key)
                where = f"{path}.{name}" if path else name
                if not _encodes(name):
                    found.append(where)
                else:
                    pending.append((child, where))
        elif isinstance(item, (list, tuple)):
            pending.extend((child, f"{path}[{i}]") for i, child in enumerate(item))
    return sorted(found)


def unencodable_text_error(value, what):
    """Why ``value`` cannot be saved for text that is not valid UTF-8, or
    ``None``.

    The gateway reads its config as UTF-8 JSON, and a push holding such
    text cannot be sent at all. Only the paths are named, never a value.
    """
    paths = _unencodable_paths(value)
    if not paths:
        return None
    shown = ", ".join(_shown(p) for p in paths[:5])
    return f"{what} holds text that is not valid UTF-8, found at {shown}."


# The range of Go's int, which the gateway decodes an integer setting into.
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _int_setting_names():
    names = set()
    for field_name, field in ProviderConfig.model_fields.items():
        args = typing.get_args(field.annotation) or (field.annotation,)
        if int in args:
            names |= _contract_names(field_name, field)
    return frozenset(names)


def _out_of_range_paths(value):
    """The dotted paths in ``value`` holding an integer the gateway cannot
    decode: outside float64's range anywhere (a value of any type decodes as
    float64), or outside int64 under an integer provider setting's name."""
    found = []
    pending = [(value, "", None)]
    while pending:
        item, path, key = pending.pop()
        if isinstance(item, Mapping):
            for name, child in item.items():
                where = f"{path}.{name}" if path else str(name)
                pending.append((child, where, name))
        elif isinstance(item, (list, tuple)):
            pending.extend(
                (child, f"{path}[{i}]", None) for i, child in enumerate(item)
            )
        elif isinstance(item, int) and not isinstance(item, bool):
            try:
                float(item)
            except OverflowError:
                found.append(path or "value")
                continue
            if key in _INT_SETTING_NAMES and not _INT64_MIN <= item <= _INT64_MAX:
                found.append(path or "value")
    return sorted(found)


_INT_SETTING_NAMES = _int_setting_names()


def out_of_range_error(value, what):
    """Why ``value`` cannot be saved for a number the gateway cannot read,
    or ``None``. Only the paths are named, never a value."""
    paths = _out_of_range_paths(value)
    if not paths:
        return None
    shown = ", ".join(_shown(p) for p in paths[:5])
    return f"{what} has a number too large for the gateway to read at {shown}."


def extra_config_value_error(extra_config):
    """Why ``extra_config``'s values cannot be saved, or ``None``.

    Text that is not valid UTF-8 is checked first: the other messages name
    paths, and a path holding such text could not be sent back.
    """
    reason = unencodable_text_error(extra_config, "extra_config")
    reason = reason or nul_character_error(extra_config, "extra_config")
    reason = reason or not_finite_error(extra_config, "extra_config")
    reason = reason or out_of_range_error(extra_config, "extra_config")
    return reason or extra_config_type_error(extra_config)


def extra_config_type_error(extra_config):
    """Why the gateway contract would refuse ``extra_config``, or ``None``.

    The push passes each provider setting in extra_config to the gateway, and
    one of the wrong type (an ``api_path_prefix`` of 5, say) fails the push
    of the whole organization, so it is refused when it is saved. A setting
    the push takes from the row's own column instead is not checked: a read
    sent back carries it as stored (a "30s" timeout, say), and it is never
    sent.
    """
    if not isinstance(extra_config, Mapping):
        return None
    settings = {
        key: value
        for key, value in extra_config.items()
        if key in _PROVIDER_SETTING_NAMES and key not in _PUSH_SET_SETTING_NAMES
    }
    try:
        ProviderConfig.model_validate(settings)
    except ContractValidationError as e:
        # The field names only: a value is not repeated back.
        fields = sorted({str(error["loc"][0]) for error in e.errors() if error["loc"]})
        return (
            "extra_config has a value of the wrong type for "
            f"{', '.join(fields) or 'a provider setting'}."
        )
    return None


def credential_type_error(credentials):
    """Why ``credentials`` cannot be stored, as to their types, or ``None``.

    Each value must be a string (or null, which the push leaves out): the
    push sends them to the gateway, which refuses any other type, and that
    fails the whole organization's push.
    """
    if not isinstance(credentials, Mapping):
        return "credentials must be a JSON object."
    if any(
        value is not None and not isinstance(value, str)
        for value in credentials.values()
    ):
        return "Each credential value must be a string."
    return None


def validated_service_account_json(raw_key):
    """``raw_key`` as compact JSON, if it is a Google service-account key.

    Raises ``ValueError`` with a message that repeats no part of it.
    """
    if not isinstance(raw_key, str) or len(raw_key) > 65536:
        raise ValueError("Paste valid Google service-account JSON (64 KB maximum).")
    try:
        key = json.loads(raw_key)
    except (TypeError, ValueError) as exc:
        raise ValueError("Paste valid Google service-account JSON.") from exc
    if (
        not isinstance(key, dict)
        or key.get("type") != "service_account"
        or not all(
            isinstance(key.get(field), str) and key[field]
            for field in ("client_email", "private_key", "project_id")
        )
        or key.get("token_uri") != "https://oauth2.googleapis.com/token"
        or not valid_google_service_account_endpoints(key)
    ):
        raise ValueError(
            "The JSON must be a Google service-account key with a project ID."
        )
    try:
        private_key = serialization.load_pem_private_key(
            key["private_key"].encode(), password=None
        )
    except (TypeError, ValueError, UnsupportedAlgorithm) as exc:
        raise ValueError("The service-account private key is invalid.") from exc
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise ValueError("The service-account private key must be RSA.")
    return json.dumps(key, separators=(",", ":"))


def uses_provider_secrets(provider_name, api_format):
    """Whether the provider signs in with its own secret fields.

    Bedrock takes AWS keys and Vertex a service-account JSON, so either may be
    saved without an ``api_key``.
    """
    return provider_name in ("bedrock", "vertex") or api_format == "bedrock"


# The names the encrypted credentials hold each AWS key under: the
# contract's field first, then the older name the push also reads.
AWS_ACCESS_KEY_ID_NAMES = ("aws_access_key_id", "access_key")
AWS_SECRET_ACCESS_KEY_NAMES = ("aws_secret_access_key", "secret_key")
AWS_SESSION_TOKEN_NAMES = ("aws_session_token",)
AWS_KEY_NAMES = (
    *AWS_ACCESS_KEY_ID_NAMES,
    *AWS_SECRET_ACCESS_KEY_NAMES,
    *AWS_SESSION_TOKEN_NAMES,
)


def _filled(value):
    return isinstance(value, str) and bool(value.strip())


def holds_aws_key_pair(credentials):
    """Whether ``credentials`` hold both an AWS access key id and its secret.

    The gateway signs Bedrock calls with the pair; a region, or either key
    alone, signs nothing.
    """
    has_id = any(_filled(credentials.get(n)) for n in AWS_ACCESS_KEY_ID_NAMES)
    has_secret = any(_filled(credentials.get(n)) for n in AWS_SECRET_ACCESS_KEY_NAMES)
    return has_id and has_secret


def sends_new_aws_key_id(credentials):
    """Whether ``credentials`` carry an AWS access key id with a value."""
    return any(_filled(credentials.get(n)) for n in AWS_ACCESS_KEY_ID_NAMES)


AWS_KEY_ID_WITHOUT_SECRET = (
    "A new aws_access_key_id needs its aws_secret_access_key: send both. "
    "aws_secret_access_key is missing."
)


def aws_key_id_error(credentials):
    """``AWS_KEY_ID_WITHOUT_SECRET`` for a new key id sent alone, or ``None``.

    A new access key id never pairs with the saved secret, so a request that
    sends one must send its secret too.
    """
    if sends_new_aws_key_id(credentials) and not holds_aws_key_pair(credentials):
        return AWS_KEY_ID_WITHOUT_SECRET
    return None


def aws_key_pair_error(credentials):
    """Why ``credentials`` cannot replace saved AWS keys, or ``None``.

    For a save that replaces the stored credentials whole (create, PATCH,
    rotate): any AWS key it sends must come with the pair, or the provider
    would be left with a key it cannot sign with. A session token goes only
    beside both. Only the missing field names are repeated.
    """
    if not any(name in credentials for name in AWS_KEY_NAMES):
        return None
    missing = [
        names[0]
        for names in (AWS_ACCESS_KEY_ID_NAMES, AWS_SECRET_ACCESS_KEY_NAMES)
        if not any(_filled(credentials.get(name)) for name in names)
    ]
    if not missing:
        return None
    return (
        "These credentials replace the saved ones, so AWS keys are sent as a "
        "pair: aws_access_key_id and aws_secret_access_key. Missing: "
        f"{', '.join(missing)}."
    )


def normalized_base_url(url):
    """``url`` as compared for a destination change.

    Surrounding whitespace and trailing slashes are dropped and the scheme and
    host are lowercased; the path keeps its case. Empty and ``None`` are both
    the provider's default endpoint. A "?" or "#" is kept even with nothing
    after it: the gateway appends each path to base_url as text, so
    "https://host?" sends the path in the query, not to the same URL as
    "https://host".
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    userinfo, at, hostport = parts.netloc.rpartition("@")
    base = urlunsplit(
        (
            parts.scheme.lower(),
            userinfo + at + hostport.lower(),
            parts.path,
            "",
            "",
        )
    )
    if "?" in url.partition("#")[0]:
        base += "?" + parts.query
    if "#" in url:
        base += "#" + parts.fragment
    return base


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


def passes_unknown_options(extra_config):
    """Whether the gateway passes every picture and sound option on for this row."""
    if not isinstance(extra_config, Mapping):
        return False
    try:
        settings = ProviderConfig.model_validate(
            {
                key: extra_config[key]
                for key in ("pass_unknown_options", "passUnknownOptions")
                if key in extra_config
            }
        )
    except ContractValidationError:
        return False
    return bool(settings.pass_unknown_options)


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


# The API formats whose requests the gateway builds with the API path prefix:
# openai (openai.go) and System One (systemone.go). Every other format ignores
# it: anthropic always uses "/v1" (anthropic.go endpoint), and the gemini,
# cohere, azure, bedrock and speech providers never read it.
PATH_PREFIX_FORMATS = frozenset({"openai", "systemone"})


def applies_api_path_prefix(api_format):
    """Whether the gateway puts the API path prefix in ``api_format``'s URLs."""
    return _normalized_api_format(api_format) in PATH_PREFIX_FORMATS


# The System One vendors the gateway tells apart (systemone/dialects.go), in
# its order, each with the host suffix and provider-ID prefix that name it
# and the path prefix it uses when the provider states none. Any other
# System One endpoint is the generic one, whose default is "/v1".
_SYSTEM_ONE_VENDOR_PREFIXES = (
    ("typesafe.ai", "typesafe", "/v1"),
    ("perplexity.ai", "perplexity", "/v1"),
    ("openrouter.ai", "openrouter", "/api/alpha"),
)
_SYSTEM_ONE_GENERIC_PREFIX = "/v1"


def _system_one_default_prefix(provider_name, base_url):
    """The prefix the gateway uses for a System One provider stating none.

    As its DialectFor picks the vendor: by base_url host suffix first, then
    by provider-ID prefix; otherwise the generic endpoint.
    """
    try:
        host = (urlsplit((base_url or "").strip()).hostname or "").rstrip(".")
    except ValueError:
        host = ""
    for suffix, _, prefix in _SYSTEM_ONE_VENDOR_PREFIXES:
        if host == suffix or host.endswith("." + suffix):
            return prefix
    name = (provider_name or "").lower().partition("_org_")[0]
    for _, id_prefix, prefix in _SYSTEM_ONE_VENDOR_PREFIXES:
        if name.startswith(id_prefix):
            return prefix
    return _SYSTEM_ONE_GENERIC_PREFIX


# The API formats the gateway infers when a row with its own base_url leaves
# api_format blank (override.go inferAPIFormat); any other provider ID defaults
# to "openai".
_INFERRED_API_FORMATS = {
    "anthropic": "anthropic",
    "google": "gemini",
    "gemini": "gemini",
    "cohere": "cohere",
    "deepgram": "deepgram",
    "cartesia": "cartesia",
    "typesafe": "systemone",
}

# Providers whose model listing ignores api_path_prefix even when api_format is
# blank (fetch_models matches these by provider_name before falling back to
# "openai").
_FIXED_PREFIX_LISTING_PROVIDERS = frozenset(
    {"anthropic", "google", "gemini", "google_gemini", "cohere"}
)


COHERE_COMPATIBILITY_FORMAT_ERROR = (
    "Cohere's /compatibility/v1 endpoint uses the OpenAI-compatible API; "
    "set api_format to 'openai' or use Cohere's native base URL."
)


def _is_cohere_compatibility_url(base_url):
    """Whether ``base_url`` targets Cohere's OpenAI-compatible endpoint.

    Host-agnostic matching is intentional so proxies fronting Cohere's
    ``/compatibility/v1`` path are validated the same way.
    """
    if not base_url:
        return False
    try:
        path = (urlsplit(str(base_url).strip()).path or "").rstrip("/").lower()
    except ValueError:
        return False
    return path == "/compatibility/v1" or path.endswith("/compatibility/v1")


def cohere_compatibility_format_error(api_format, base_url):
    """Refuse pairing native ``cohere`` format with ``/compatibility/v1``."""
    if _normalized_api_format(api_format) == "cohere" and _is_cohere_compatibility_url(
        base_url
    ):
        return COHERE_COMPATIBILITY_FORMAT_ERROR
    return None


def _gateway_api_format(instance):
    """The API format the gateway uses for ``instance`` (override.go).

    When ``api_format`` is blank, the gateway infers it from ``provider_name``
    and ``base_url`` via ``EffectiveAPIFormat``, defaulting to ``"openai"``.
    A Cohere ``/compatibility/v1`` URL always resolves to ``"openai"``.
    """
    api_format = _normalized_api_format(instance.api_format)
    base_url = getattr(instance, "base_url", None) or ""
    if _is_cohere_compatibility_url(base_url) and api_format.lower() in ("", "cohere"):
        return "openai"
    if api_format:
        return api_format
    provider_name = getattr(instance, "provider_name", None) or ""
    return _INFERRED_API_FORMATS.get(provider_name, "openai")


def _gateway_api_path_prefix(instance, extra_config):
    """The path prefix the gateway builds ``instance``'s URLs with when its
    extra_config is ``extra_config``, as compared for a destination change.

    A row with no base_url may be built from the operator's config.yaml
    entry for its provider ID, in that entry's format, and the gateway still
    applies the row's stated prefix there; one stating none inherits the
    entry's. So for it any stated prefix counts whatever the row's format.
    Otherwise the prefix counts only for a format the gateway applies it
    to (including the format inferred for a blank ``api_format``). An
    unstated one is the default the format uses: per vendor for System One,
    "/v1" for any other (what the config read shows for it, and the dialog
    sends back).
    """
    prefix = stated_api_path_prefix(extra_config)
    api_format = _gateway_api_format(instance)
    if normalized_base_url(instance.base_url) and api_format not in PATH_PREFIX_FORMATS:
        return None
    if prefix is None and api_format == "systemone":
        return _system_one_default_prefix(instance.provider_name, instance.base_url)
    return normalized_api_path_prefix(prefix)


def _listing_api_path_prefix(instance, extra_config):
    """The path prefix model listing uses when ``instance.api_format`` is blank.

    ``fetch_models`` treats a blank ``api_format`` as ``"openai"``, so any
    provider outside the fixed-path ``provider_name`` branches sends the saved
    key to ``extra_config``'s path prefix (default ``"/v1"``).
    """
    if _normalized_api_format(instance.api_format):
        return None
    provider_name = (getattr(instance, "provider_name", None) or "").lower()
    if provider_name in _FIXED_PREFIX_LISTING_PROVIDERS:
        return None
    return normalized_api_path_prefix(stated_api_path_prefix(extra_config))


def changes_destination(instance, data):
    """Whether saving ``data`` moves ``instance`` to another endpoint.

    The gateway calls base_url + api_path_prefix + path in the API format, so
    a change to any of the three moves the provider. Only the keys ``data``
    carries are compared, so a partial update that leaves one out does not
    move it. ``extra_config`` replaces the saved one whole, so a prefix it
    leaves out goes back to the default. The prefix is compared as the
    gateway applies it (``_gateway_api_path_prefix``): for a format that
    ignores it, it moves nothing, unless the row has no base_url or model
    listing still applies the prefix for a blank ``api_format``.
    """
    if "base_url" in data:
        new_url = normalized_base_url(data["base_url"])
        if new_url != normalized_base_url(instance.base_url):
            return True
    if "api_format" in data:
        new_format = _normalized_api_format(data["api_format"])
        if new_format != _normalized_api_format(instance.api_format):
            return True
    if "extra_config" not in data:
        return False
    new_prefix = _gateway_api_path_prefix(instance, data["extra_config"])
    if new_prefix != _gateway_api_path_prefix(instance, instance.extra_config):
        return True
    new_listing_prefix = _listing_api_path_prefix(instance, data["extra_config"])
    saved_listing_prefix = _listing_api_path_prefix(instance, instance.extra_config)
    return new_listing_prefix != saved_listing_prefix


def _shown_credentials(instance):
    """The masked ``credentials`` a read of ``instance`` returns."""
    return AgentccProviderCredentialSerializer().get_credentials(instance)


# The shapes a read has shown a saved value in: the placeholder, and the
# "abcd...wxyz" and "****" an older read gave, which a client may still hold.
# The first and last four characters of a pretty-printed service-account JSON
# span line breaks, so "." matches them too.
_MASKED_KEY = re.compile(
    r"\*{4}|.{4}\.\.\..{4}|" + re.escape(MASKED_PLACEHOLDER), re.DOTALL
)

MASKED_VALUE_ERROR = "Send the full API key, not the masked value."


def masked_value_error(credentials):
    """``MASKED_VALUE_ERROR`` if any value has a shape a read shows, or ``None``.

    Such a value is a read sent back, not a key, whatever field it is in.
    Pass the values as sent, before any trimming: an older mask can end in a
    space or line break, and trimmed it no longer has a masked shape. Each is
    matched as sent and trimmed.
    """
    for value in credentials.values():
        if isinstance(value, str) and (
            _MASKED_KEY.fullmatch(value) or _MASKED_KEY.fullmatch(value.strip())
        ):
            return MASKED_VALUE_ERROR
    return None


def service_account_json_error(credentials):
    """Why the ``service_account_json`` in ``credentials`` is refused, or ``None``.

    It is checked as update-provider checks it; an empty one is not checked.
    """
    raw_key = credentials.get("service_account_json")
    if not isinstance(raw_key, str) or not raw_key.strip():
        return None
    try:
        validated_service_account_json(raw_key)
    except ValueError as e:
        return str(e)
    return None


CREDENTIAL_NAME_ERROR = (
    "credentials can only hold the provider's keys: "
    + ", ".join(sorted(STORED_CREDENTIAL_FIELDS))
    + ". Send provider settings in extra_config."
)


def credential_name_error(credentials):
    """``CREDENTIAL_NAME_ERROR`` if a name is not a credential field, or ``None``.

    The push sends only credential fields from the encrypted credentials and
    ignores any other name, so a setting such as weight or api_path_prefix
    stored there would never be sent, and would be out of sight of every read
    and of the move check.
    """
    if any(key not in STORED_CREDENTIAL_FIELDS for key in credentials):
        return CREDENTIAL_NAME_ERROR
    return None


def sent_credentials(initial_data, attrs):
    """The ``credentials`` a request sent, before the field trimmed them."""
    sent = None
    if isinstance(initial_data, Mapping):
        sent = initial_data.get("credentials")
    return sent if isinstance(sent, Mapping) else attrs["credentials"]


def api_key_text_error(credentials):
    """Why ``api_key`` cannot be sent in an HTTP header, or ``None``."""
    api_key = credentials.get("api_key")
    if isinstance(api_key, str) and not api_key.isascii():
        return (
            "The API key contains a character that cannot be sent to the provider, "
            "such as a curly quote or an accented letter. Copy the key from the "
            "provider again."
        )
    return None


def new_credentials_error(credentials, provider_name, api_format, base_url=None):
    """Why ``credentials`` cannot be saved as new ones, or ``None``.

    The one check create, PATCH/PUT and rotate make, on the credentials as
    sent. Each value must be a string of valid UTF-8 text (no lone
    surrogate) with no NUL character, no value may
    have a masked shape, each name must be a credential field, and a
    service-account JSON must be a valid key. These replace the saved
    credentials whole, so AWS keys come as a pair (``aws_key_pair_error``).
    Bedrock and Vertex need one of their own secret fields (or an api_key).
    A Generic System One endpoint
    may be keyless, as create allows (``allows_keyless_system_one`` on its
    name, format and base URL). Every other provider needs a non-empty
    api_key, so an empty one is refused.
    """
    if reason := credential_type_error(credentials):
        return reason
    # Before any check that names a path: such text cannot be sent back.
    if reason := unencodable_text_error(credentials, "credentials"):
        return reason
    if reason := nul_character_error(credentials, "credentials"):
        return reason
    if reason := masked_value_error(credentials):
        return reason
    if reason := api_key_text_error(credentials):
        return reason
    if reason := credential_name_error(credentials):
        return reason
    if reason := service_account_json_error(credentials):
        return reason
    if reason := aws_key_pair_error(credentials):
        return reason
    if allows_keyless_system_one(provider_name or "", api_format, base_url):
        return None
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


def _is_placeholder(key, value):
    # What a read shows in place of a secret-named extra_config value.
    return value == MASKED_PLACEHOLDER and is_secret_name(key)


def with_saved_secrets(sent, saved):
    """``sent`` extra_config with each placeholder put back as ``saved`` has it.

    A read shows each secret-named extra_config value as the placeholder, at
    any depth, so a read sent back means "keep" by it. Each one is replaced by
    the value ``saved`` holds at the same place; one with no saved secret
    there is left out. Pass ``saved=None`` to leave every placeholder out.
    """
    if isinstance(sent, Mapping):
        restored = {}
        for key, value in sent.items():
            prior = saved.get(key) if isinstance(saved, Mapping) else None
            if _is_placeholder(key, value):
                if secret_keys_in({key: prior}):
                    restored[key] = prior
                continue
            restored[key] = with_saved_secrets(value, prior)
        return restored
    if isinstance(sent, list):
        prior = saved if isinstance(saved, list) and len(saved) == len(sent) else None
        return [
            with_saved_secrets(item, prior[index] if prior else None)
            for index, item in enumerate(sent)
        ]
    return sent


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
        def __init__(self, **kwargs):
            super().__init__(min_value=0, **kwargs)

        def run_validators(self, value):
            if (
                isinstance(value, int)
                and value < 0
                and self.field_name
                and self.parent is not None
                and value == getattr(self.parent.instance, self.field_name, None)
            ):
                return
            super().run_validators(value)

    default_timeout_seconds = LimitField(max_value=MAX_PROVIDER_LIMIT, required=False)
    max_concurrent = LimitField(max_value=MAX_PROVIDER_LIMIT, required=False)
    conn_pool_size = LimitField(max_value=MAX_PROVIDER_LIMIT, required=False)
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
        # A whole read sent back carries the placeholder under each
        # secret-named key a row saved earlier. It means "keep" (the view puts
        # the saved value back), so only a secret sent in plain text is
        # refused.
        # Value checks run first so text UTF-8 cannot hold is refused before
        # the secret check names any key path.
        reason = extra_config_value_error(value)
        reason = reason or extra_config_secret_error(with_saved_secrets(value, None))
        if reason:
            raise serializers.ValidationError(reason)
        return value

    def validate(self, attrs):
        if text_errors := _provider_text_fields_errors(attrs):
            raise serializers.ValidationError(text_errors)
        if "api_format" in attrs or "base_url" in attrs:
            effective_format = attrs.get(
                "api_format",
                self.instance.api_format if self.instance is not None else "",
            )
            effective_base_url = attrs.get(
                "base_url",
                self.instance.base_url if self.instance is not None else "",
            )
            if format_reason := cohere_compatibility_format_error(
                effective_format, effective_base_url
            ):
                raise serializers.ValidationError({"api_format": format_reason})
        # A masked value a read returned (this one or an older one) is not
        # saved as a key, whatever else the dict carries. Bedrock and Vertex
        # keys count as a new key, as they do in update-provider. The check is
        # create's and rotate's, on the credentials as sent.
        if "credentials" in attrs:
            api_format = attrs.get("api_format")
            base_url = attrs.get("base_url")
            provider_name = None
            if self.instance is not None:
                provider_name = self.instance.provider_name
                api_format = attrs.get("api_format", self.instance.api_format)
                base_url = attrs.get("base_url", self.instance.base_url)
            reason = new_credentials_error(
                sent_credentials(self.initial_data, attrs),
                provider_name,
                api_format,
                base_url,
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
            credentials = saved_credentials(self.instance)
            if credentials is not None:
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
        if config_reason := _assembled_provider_config_error(
            attrs, instance=self.instance
        ):
            raise serializers.ValidationError(config_reason)
        return attrs


PROVIDER_CONNECTION_TEST_OUTCOMES = (
    "connected",
    "refused",
    "timeout",
    "error",
    "not_tested",
)


class ProviderConnectionTestResultSerializer(serializers.Serializer):
    """What a saved credential's connection test found; never a key or model."""

    outcome = serializers.ChoiceField(choices=PROVIDER_CONNECTION_TEST_OUTCOMES)
    message = serializers.CharField(allow_blank=True)
    code = serializers.CharField(allow_null=True)


class ProviderConnectionTestResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = ProviderConnectionTestResultSerializer()


class AgentccProviderCredentialListResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField()
    result = AgentccProviderCredentialSerializer(many=True)
