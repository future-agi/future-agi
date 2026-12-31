"""Credential checks for custom models, applied before any LiteLLM call.

LiteLLM fills a missing or empty credential from the process environment
(for example OPENAI_API_KEY, AZURE_API_KEY, the AWS chain or Google
application default credentials). A custom model must always run on the
credentials saved with it, so an incomplete config is refused up front.

Three layers use the helpers here:

* ``custom_model_credential_error`` checks a saved or submitted config has
  the credentials its provider needs. It runs at create, edit, validation
  and every run-time read of a custom model.
* ``disallowed_credential_fields`` names settings that would route a call
  away from the caller's own credentials (an AWS profile, role, web identity
  or STS endpoint, a value read from the environment, or a provider or
  routing override). Saving such a config is refused; at run time those
  settings are dropped by the copy helpers and only their names are logged.
* ``check_litellm_payload_credentials`` is the last check on the payload a
  builder is about to hand LiteLLM, keyed on the provider LiteLLM will use.
"""

import json
import os
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import structlog

from model_hub.utils.azure_endpoints import (
    is_valid_azure_api_base,
    is_valid_saved_azure_base,
)
from tfc.utils.api_call_policy import is_managed_cloud_deployment
from tfc.utils.ssrf_guard import (
    DENY_PRIVATE_MODEL_ENDPOINTS_ENV,
    SsrfBlocked,
    _env_proxy_for,
)
from tfc.utils.ssrf_httpx import check_outbound_url

logger = structlog.get_logger(__name__)

API_KEY_REQUIRED = "An API key is required for this model and cannot be blank."
AZURE_CREDENTIALS_REQUIRED = "Azure models need a non-blank API key and API base URL."
AWS_CREDENTIALS_REQUIRED = (
    "AWS models need a non-blank access key ID, secret access key and region."
)
VERTEX_CREDENTIALS_REQUIRED = (
    "Vertex AI models need a service account JSON key with type, project_id, "
    "private_key and client_email."
)
CREDENTIALS_NOT_AN_OBJECT = "Model credentials must be a JSON object."
API_KEY_IS_JSON_TEXT = (
    "The API key looks like JSON, not like a key. Enter the key on its own, or "
    "correct the JSON (commas, quotes and brackets) and send it as the credentials."
)
OPENAI_BASE_URL_MISSPELLED = "Write the base URL as api_base, not apiBase."
DISALLOWED_CREDENTIAL_FIELDS = (
    "These credentials contain settings that are not supported: an AWS "
    "profile, role, web identity, STS or runtime endpoint, a value read from "
    "the environment, or a provider or routing override. Remove them and save "
    "again."
)
CUSTOM_ENDPOINT_NOT_SUPPORTED = (
    "Custom endpoint models can only be called through their own endpoint."
)
CUSTOM_BASE_URL_NOT_SUPPORTED = (
    "This provider's key is saved with a custom base URL, which this feature "
    "can't use. Add a key for the provider's own address in Settings > AI Providers."
)
BEDROCK_API_KEY_REQUIRED = (
    "Bedrock API keys need a non-blank key and region, or use AWS access keys."
)
BEDROCK_API_KEYS_CONFLICT = (
    "These Bedrock credentials hold two different API keys (in the key and "
    "api_key fields). Keep the one to use and clear the other."
)
MODEL_PROVIDER_MISMATCH = (
    "This model's name points to a different provider than its saved "
    "credentials. Use a model name for the credentials' own provider."
)
PROVIDER_UNKNOWN = (
    "The provider for this model's saved credentials could not be determined."
)
VERTEX_AUDIO_NOT_SUPPORTED = (
    "Vertex AI speech and transcription can't use saved Vertex AI credentials yet."
)
API_BASE_NOT_ALLOWED = "API base URL must be a valid public http(s) address."
# Host names only Microsoft can point at an address.
AZURE_IMAGE_HOST_SUFFIXES = (
    ".openai.azure.com",
    ".cognitiveservices.azure.com",
    ".services.ai.azure.com",
    ".openai.azure.us",
    ".cognitiveservices.azure.us",
    ".openai.azure.cn",
    ".cognitiveservices.azure.cn",
)
AZURE_IMAGE_API_BASE_NOT_ALLOWED = (
    "Azure image generation needs an https API base URL on the default port "
    "with a host that ends with one of: "
    f"{', '.join(AZURE_IMAGE_HOST_SUFFIXES)}."
)
MODEL_VALIDATION_FAILED = (
    "Model validation failed. Please verify your model configuration and credentials."
)
VERTEX_SIGN_IN_FAILED = (
    "Vertex AI service account token exchange failed. "
    "Check the saved service account credentials."
)
VERTEX_LOCATION_INVALID = (
    "The saved Vertex AI location is not valid. Enter a Google Cloud region "
    "such as us-central1, or global."
)

# Google's own sign-in addresses. A saved service account always signs in
# here, whatever addresses the saved key gives.
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_UNIVERSE_DOMAIN = "googleapis.com"

_AWS_PROVIDERS = ("bedrock", "sagemaker")
_AWS_FIELDS = ("aws_access_key_id", "aws_secret_access_key", "aws_region_name")
_AWS_STATIC_FIELDS = (*_AWS_FIELDS, "aws_session_token")
# Assumed with the caller's own access keys, so kept only next to them.
_AWS_ROLE_FIELDS = ("aws_role_name", "aws_session_name", "aws_external_id")
_SERVICE_ACCOUNT_FIELDS = (
    "type",
    "project_id",
    "private_key_id",
    "private_key",
    "client_email",
    "client_id",
    "auth_uri",
    "token_uri",
    "auth_provider_x509_cert_url",
    "client_x509_cert_url",
    "universe_domain",
)
_SERVICE_ACCOUNT_REQUIRED = ("private_key", "client_email", "project_id")
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
_GOOGLE_TOKEN_URIS = frozenset(
    (
        GOOGLE_TOKEN_URI,
        "https://accounts.google.com/o/oauth2/token",
    )
)
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
_GOOGLE_AUTH_PROVIDER_CERT_URL = "https://www.googleapis.com/oauth2/v1/certs"
_GOOGLE_CLIENT_CERT_URL_PREFIX = "https://www.googleapis.com/robot/v1/metadata/x509/"
GOOGLE_UNIVERSE_DOMAIN = "googleapis.com"
VERTEX_TOKEN_EXCHANGE_FAILED = (
    "Vertex AI service account token exchange failed. "
    "Check the saved service account credentials."
)


def vertex_token_exchange_error(exc: BaseException | None) -> str | None:
    """VERTEX_TOKEN_EXCHANGE_FAILED when a Google auth error is on ``exc``'s chain.

    LiteLLM wraps a failed service account token exchange (for example
    APIConnectionError around google.auth's RefreshError) and quotes the
    token endpoint's response body. Callers show this fixed message
    instead of that text; any other failure returns None.
    """
    from google.auth.exceptions import GoogleAuthError

    cur = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, GoogleAuthError):
            return VERTEX_TOKEN_EXCHANGE_FAILED
        cur = cur.__cause__ or cur.__context__
    return None


def _is_valid_google_client_cert_url(value) -> bool:
    if not isinstance(value, str) or not value.startswith(
        _GOOGLE_CLIENT_CERT_URL_PREFIX
    ):
        return False
    if any(ch.isspace() or ch == "\\" for ch in value):
        return False
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www.googleapis.com"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return False
    suffix = value[len(_GOOGLE_CLIENT_CERT_URL_PREFIX) :]
    if not suffix:
        return False
    segments = [seg for seg in parsed.path.split("/") if seg]
    return ".." not in segments and "." not in segments


def valid_google_service_account_endpoints(info: Mapping) -> bool:
    """True when every OAuth/endpoint field on ``info`` targets Google."""
    token_uri = info.get("token_uri")
    if token_uri is not None and (
        not isinstance(token_uri, str) or token_uri not in _GOOGLE_TOKEN_URIS
    ):
        return False
    universe_domain = info.get("universe_domain")
    if universe_domain is not None and universe_domain != GOOGLE_UNIVERSE_DOMAIN:
        return False
    auth_uri = info.get("auth_uri")
    if auth_uri is not None and auth_uri != GOOGLE_AUTH_URI:
        return False
    auth_cert_url = info.get("auth_provider_x509_cert_url")
    if auth_cert_url is not None and auth_cert_url != _GOOGLE_AUTH_PROVIDER_CERT_URL:
        return False
    client_cert_url = info.get("client_x509_cert_url")
    if client_cert_url is not None and not _is_valid_google_client_cert_url(
        client_cert_url
    ):
        return False
    return True


def _raw_service_account_mapping(config):
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            return None
    if not isinstance(config, Mapping):
        return None
    info = config.get("config_json")
    if not isinstance(info, Mapping):
        info = config
    return info


# Settings that pick the AWS identity from the platform's environment or
# send the call somewhere other than the caller's own provider.
_AMBIENT_AWS_FIELDS = (
    "aws_profile_name",
    "aws_web_identity_token",
    "aws_sts_endpoint",
    "aws_bedrock_runtime_endpoint",
)
_ROUTING_FIELDS = ("model_list", "fallbacks", "deployment_id", "base_url", "azure")
# The builders set "custom_llm_provider" and "model" themselves; a saved
# config may not.
# A role to assume can resolve to the platform's own AWS identity when the
# platform runs as that role, whatever access keys sit next to it.
_SAVED_CONFIG_DENIED = (
    "custom_llm_provider",
    "model",
    *_ROUTING_FIELDS,
    *_AMBIENT_AWS_FIELDS,
    *_AWS_ROLE_FIELDS,
)
_PAYLOAD_DENIED = (*_ROUTING_FIELDS, *_AMBIENT_AWS_FIELDS, *_AWS_ROLE_FIELDS)
_ENDPOINT_FIELDS = ("api_base", "apiBase", "azure_endpoint")
_CONFIG_ENDPOINT_FIELDS = ("api_base", "apiBase", "azure_endpoint")
_VERTEX_NON_CREDENTIAL_KEYS = ("key", "api_key", "api_base")
_SECRET_REFERENCES = ("os.environ/", "oidc/")
# Payload fields that carry a credential or where to send it.
_PAYLOAD_CREDENTIAL_FIELDS = (
    "api_key",
    "api_base",
    "apiBase",
    "api_version",
    "azure_ad_token",
    "azure_endpoint",
    "vertex_credentials",
    "vertex_project",
    "vertex_location",
    *_AWS_STATIC_FIELDS,
    *_AWS_ROLE_FIELDS,
)


class CustomModelCredentialError(ValueError):
    """A custom model's credentials are missing, blank or not a string."""


def is_filled_secret(value):
    """True for a string with at least one non-whitespace character."""
    return isinstance(value, str) and bool(value.strip())


def private_model_endpoints_allowed() -> bool:
    """True when a custom model's API base may be on a private network.

    Always False on a managed cloud deployment. A self-hosted install often
    runs its model server on its own network, so private addresses are
    allowed there unless ``CUSTOM_MODEL_DENY_PRIVATE_ENDPOINTS`` is set to a
    true value. Loopback, metadata and link-local addresses stay refused
    either way. ``ssrf_guard.model_endpoint_policy`` is not used here: MCP
    connectors share it and stay public-only until their operator opts in.
    """
    if is_managed_cloud_deployment():
        return False
    denied = os.environ.get(DENY_PRIVATE_MODEL_ENDPOINTS_ENV, "")
    return denied.strip().lower() not in ("1", "t", "true", "y", "yes", "on")


def model_endpoint_proxy(url: str) -> str | None:
    """The proxy a self-hosted install's operator set for calls to ``url``
    (``HTTP_PROXY``, ``HTTPS_PROXY`` or ``ALL_PROXY``, less ``NO_PROXY``), else
    None. Always None on a managed cloud deployment."""
    if is_managed_cloud_deployment():
        return None
    return _env_proxy_for(url)


def api_base_url_error(url: object, *, allow_unresolvable: bool = True) -> str | None:
    """The message when ``url`` is not a permitted http(s) base URL.

    Checks scheme, host, port, credentials, fragments, control/whitespace
    characters, internal names, non-public IP literals, and DNS answers via
    ``check_outbound_url``. Private names and addresses pass only when
    ``private_model_endpoints_allowed``. Then a name that does not resolve here
    also passes when calls to it go through the operator's proxy
    (``model_endpoint_proxy``), which looks the name up itself.
    """
    if not isinstance(url, str):
        return API_BASE_NOT_ALLOWED
    stripped = url.strip()
    if not stripped or any(ord(char) < 33 or ord(char) == 127 for char in stripped):
        return API_BASE_NOT_ALLOWED
    try:
        parsed = urlsplit(stripped)
    except ValueError:
        return API_BASE_NOT_ALLOWED
    if parsed.fragment:
        return API_BASE_NOT_ALLOWED
    allow_private = private_model_endpoints_allowed()
    try:
        check_outbound_url(
            stripped,
            allow_private=allow_private,
            allow_unresolvable=allow_unresolvable
            or (allow_private and model_endpoint_proxy(stripped) is not None),
        )
    except SsrfBlocked:
        return API_BASE_NOT_ALLOWED
    return None


def _config_endpoint_url_error(config) -> str | None:
    for layer in _credential_layers(config):
        for field in _CONFIG_ENDPOINT_FIELDS:
            endpoint = layer.get(field)
            if endpoint in (None, ""):
                continue
            if is_secret_reference(endpoint):
                continue
            error = api_base_url_error(endpoint, allow_unresolvable=True)
            if error:
                return error
    return None


def _payload_endpoint_url_error(payload) -> str | None:
    for field in _ENDPOINT_FIELDS:
        endpoint = payload.get(field)
        if endpoint in (None, ""):
            continue
        error = api_base_url_error(endpoint, allow_unresolvable=False)
        if error:
            return error
    return None


def has_aws_credentials(config):
    """True when the AWS access key ID, secret key and region are all filled."""
    return all(is_filled_secret(config.get(field)) for field in _AWS_FIELDS)


def _saved_api_key(config):
    api_key = config.get("api_key")
    return api_key if is_filled_secret(api_key) else config.get("key")


def bedrock_api_keys(config, *extra_keys):
    """The distinct filled Bedrock API keys: any ``extra_keys`` (a request's
    top-level key), then the config's ``api_key`` and ``key``.

    A filled key is used as the bearer token and wins over AWS access keys,
    so a create or edit validates exactly the key that will run, and refuses
    two different keys.
    """
    values = list(extra_keys)
    if isinstance(config, Mapping):
        values += [config.get("api_key"), config.get("key")]
    return list(dict.fromkeys(value for value in values if is_filled_secret(value)))


def has_bedrock_api_key(config):
    """True for a Bedrock API key with its region, both filled.

    LiteLLM sends a Bedrock API key as a bearer token instead of signing
    with AWS keys; without a region it falls back on the environment's.
    """
    return is_filled_secret(_saved_api_key(config)) and is_filled_secret(
        config.get("aws_region_name")
    )


def normalize_saved_key_config(api_key):
    """A saved ``{"key": ...}`` credential in the shape the builders read.

    A lone key becomes the key string. Next to other fields (an API base or
    a Bedrock region) the key is kept as ``api_key`` in the dict, so no field
    is lost. The old custom-endpoint marker ``custom_provider`` is dropped.
    """
    if not isinstance(api_key, Mapping) or "key" not in api_key:
        return api_key
    config = {
        name: value for name, value in api_key.items() if name != "custom_provider"
    }
    if set(config) == {"key"}:
        return config["key"]
    key = config.pop("key")
    if not is_filled_secret(config.get("api_key")):
        config["api_key"] = key
    return config


def _provider_family(provider):
    provider = _normalized_provider(provider)
    for family in ("azure", "vertex_ai", "bedrock", "sagemaker", "fireworks_ai"):
        if provider.startswith(family):
            return family
    if provider == "text-completion-openai":
        return "openai"
    return provider


def _known_litellm_providers():
    try:
        import litellm

        return {str(getattr(p, "value", p)) for p in litellm.provider_list}
    except (ImportError, AttributeError):  # Fall back to the main providers.
        return {"openai", "azure", "azure_ai", "vertex_ai", "bedrock", "sagemaker"}


def model_name_provider(model):
    """The LiteLLM provider a ``<provider>/<model>`` name routes to, else None."""
    if not isinstance(model, str) or "/" not in model:
        return None
    prefix = model.split("/", 1)[0].strip().lower()
    return prefix if prefix in _known_litellm_providers() else None


def model_name_provider_mismatch(model, provider):
    """True when ``model`` names a LiteLLM provider other than ``provider``.

    LiteLLM routes a ``<provider>/<model>`` name to that provider unless the
    call pins another one, so a saved credential must not be sent under a
    model name for a different provider.
    """
    if not isinstance(model, str) or "/" not in model:
        return False
    prefix = model.split("/", 1)[0].strip().lower()
    if not prefix or not _normalized_provider(provider):
        return False
    # An OpenAI-compatible endpoint's model id is opaque (it may well read
    # "anthropic/..." or "deepseek/..."); every OpenAI call sends it under an
    # "openai/" prefix or with the provider pinned, so it cannot be rerouted.
    if _provider_family(provider) == "openai":
        return False
    if prefix not in _known_litellm_providers():
        return False
    return _provider_family(prefix) != _provider_family(provider)


def is_secret_reference(value):
    """True for a value LiteLLM may resolve from the platform's environment
    or identity (``os.environ/NAME`` or ``oidc/...``) instead of using it."""
    if not isinstance(value, str):
        return False
    return value.strip().lower().startswith(_SECRET_REFERENCES)


def api_key_is_json_text(config):
    """True when a config's API key is JSON text, such as pasted credentials
    with a typing mistake.

    Its ``api_base`` is then only text inside the key, so the key of a private
    server would go to the provider's own address. Checked when a config is
    saved, never at run time.
    """
    return any(
        isinstance(key, str) and key.lstrip().startswith(("{", "["))
        for key in (config.get("key"), config.get("api_key"))
    )


def openai_base_url_is_misspelled(provider, config):
    """True when an OpenAI config names its address ``apiBase``.

    Only Azure credentials accept that spelling. An OpenAI call reads
    ``api_base``, so a private server's key would go to OpenAI's own address.
    Checked when a config is saved, before its address is, never at run time.
    """
    return bool(
        isinstance(config, Mapping)
        and _provider_family(provider) == "openai"
        and config.get("apiBase")
        and not config.get("api_base")
    )


def plain_key_credential_error(provider, key):
    """The message when a plain string key can't serve ``provider``, else None.

    Vertex AI, AWS and Azure take JSON credentials, so a plain string is never
    a usable credential for them.
    """
    family = _provider_family(provider)
    if family == "vertex_ai":
        return VERTEX_CREDENTIALS_REQUIRED
    if family == "bedrock":
        return BEDROCK_API_KEY_REQUIRED
    if family == "sagemaker":
        return AWS_CREDENTIALS_REQUIRED
    if family == "azure":
        return AZURE_CREDENTIALS_REQUIRED
    if is_secret_reference(key):
        return DISALLOWED_CREDENTIAL_FIELDS
    return None if is_filled_secret(key) else API_KEY_REQUIRED


def _normalized_provider(provider):
    return str(provider or "").strip().lower()


def _is_custom_http_provider(provider):
    return provider == "custom" or provider.startswith("custom_")


def _normalized_field_name(field):
    return str(field).strip().lower()


def _credential_layers(config):
    """The config itself and, when present, its ``config_json`` object."""
    layers = [config]
    for key, wrapped in config.items():
        if not isinstance(wrapped, Mapping):
            continue
        if _normalized_field_name(key) == "config_json":
            layers.append(wrapped)
    return layers


def service_account_info(config):
    """The service account fields of ``config``, or None if it is not one.

    ``config`` is the saved Vertex AI config, flat or wrapped as
    ``{"config_json": ...}``, or the JSON string LiteLLM receives as
    ``vertex_credentials``. Only a ``service_account`` key with its private
    key, client email and project ID counts: any other credential type can
    make Google's client fall back on the platform's own identity.

    The token URI, auth URI and universe domain are always Google's own,
    whatever the saved key gives.
    """
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except ValueError:
            return None
    if not isinstance(config, Mapping):
        return None
    info = config.get("config_json")
    if not isinstance(info, Mapping):
        info = config
    if info.get("type") != "service_account":
        return None
    if not all(
        is_filled_secret(info.get(field)) for field in _SERVICE_ACCOUNT_REQUIRED
    ):
        return None
    service_account = {
        field: info[field]
        for field in _SERVICE_ACCOUNT_FIELDS
        if info.get(field) is not None
    }
    # The platform signs in only at Google's own addresses: Google's client
    # sends the signed sign-in request to the token URI, so a saved value is
    # never used for these three fields.
    service_account["token_uri"] = GOOGLE_TOKEN_URI
    service_account["auth_uri"] = GOOGLE_AUTH_URI
    service_account["universe_domain"] = GOOGLE_UNIVERSE_DOMAIN
    if "auth_provider_x509_cert_url" in service_account:
        service_account["auth_provider_x509_cert_url"] = _GOOGLE_AUTH_PROVIDER_CERT_URL
    if (
        "client_x509_cert_url" in service_account
        and not _is_valid_google_client_cert_url(
            service_account["client_x509_cert_url"]
        )
    ):
        del service_account["client_x509_cert_url"]
    return service_account


def _google_sign_in_error_types():
    try:
        from google.auth.exceptions import RefreshError, TransportError
    except ImportError:  # google-auth is a base dependency; be safe anyway.
        return ()
    return (RefreshError, TransportError)


def vertex_sign_in_failed(exc):
    """True when Google's token exchange for a service account failed.

    LiteLLM wraps google-auth's ``RefreshError`` (Google answered the token
    request with an error) or ``TransportError`` (the token request did not
    complete) in one of its own exceptions, chosen from the error text, and
    keeps the original in the exception chain. Both ``__cause__`` and
    ``__context__`` are followed, since the wrapper is raised while the
    google-auth error is being handled.
    """
    error_types = _google_sign_in_error_types()
    if not error_types:
        return False
    seen: set[int] = set()
    stack = [exc]
    while stack and len(seen) < 20:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, error_types):
            return True
        stack.append(getattr(current, "__cause__", None))
        stack.append(getattr(current, "__context__", None))
    return False


def _is_vertex_location(location):
    """True for "global" or a Google Cloud region name such as us-central1."""
    import re

    return isinstance(location, str) and bool(
        re.fullmatch(r"[a-z][a-z0-9-]{1,62}", location)
    )


def vertex_location(config):
    """The saved Vertex AI location, from the config or its ``config_json``.

    The location becomes part of the address Vertex AI is called at, so only
    "global" or a region name is used. Any other saved value raises
    ``CustomModelCredentialError`` with ``VERTEX_LOCATION_INVALID`` rather than
    falling back on a default region.
    """
    parsed = config
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except ValueError:
            return None
    if not isinstance(parsed, Mapping):
        return None
    for layer in _credential_layers(parsed):
        for field in ("location", "vertex_location"):
            location = layer.get(field)
            if is_filled_secret(location):
                if is_secret_reference(location):
                    raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)
                if not _is_vertex_location(location):
                    raise CustomModelCredentialError(VERTEX_LOCATION_INVALID)
                return location
    return None


def vertex_credential_kwargs(config):
    """The caller's Vertex AI service account credentials as LiteLLM kwargs.

    Only a ``service_account`` key with its private key, client email and
    project ID is accepted. ``vertex_project`` comes from the validated
    service account, and ``vertex_location`` from the saved config when set.
    """
    creds = service_account_info(config)
    if creds is None:
        raise CustomModelCredentialError(VERTEX_CREDENTIALS_REQUIRED)
    if any(is_secret_reference(value) for value in creds.values()):
        raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)
    kwargs: dict[str, Any] = {
        "vertex_credentials": json.dumps(creds),
        "vertex_project": creds["project_id"],
    }
    location = vertex_location(config)
    if location is not None:
        if is_secret_reference(location):
            raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)
        kwargs["vertex_location"] = location
    return kwargs


def _validated_aws_region(region):
    import re

    if not isinstance(region, str):
        return None
    cleaned = region.strip()
    if not re.fullmatch(r"[a-z]{2,4}(?:-gov|-iso[a-z]*)?-[a-z]+-\d+", cleaned):
        raise ValueError("Invalid AWS region name.")
    return cleaned


def aws_credential_kwargs(config, provider):
    """The caller's own AWS credentials from a saved config, as LiteLLM kwargs.

    Only access keys, region and session token are copied. For Bedrock a
    saved API key is the bearer token and wins: then only the key and its
    region are sent, the credential a create or edit validated. Role,
    profile, web identity, STS and endpoint settings are never copied.
    """
    if _normalized_provider(provider) == "bedrock":
        api_key = _saved_api_key(config)
        if is_filled_secret(api_key):
            from model_hub.utils.bedrock_auth_guard import (
                install_bedrock_bearer_auth_guard,
            )

            install_bedrock_bearer_auth_guard()
            kwargs = {"api_key": api_key}
            if is_filled_secret(config.get("aws_region_name")):
                kwargs["aws_region_name"] = _validated_aws_region(
                    config["aws_region_name"]
                )
            return kwargs
    kwargs = {
        field: config[field]
        for field in _AWS_STATIC_FIELDS
        if is_filled_secret(config.get(field))
    }
    if "aws_region_name" in kwargs:
        kwargs["aws_region_name"] = _validated_aws_region(kwargs["aws_region_name"])
    return kwargs


def literal_azure_ad_token(config):
    """A saved Azure AD token, unless it is a reference LiteLLM resolves.

    LiteLLM resolves ``oidc/...`` and ``os.environ/...`` values from the
    platform's own identity and environment, so only a literal token is used.
    """
    token = config.get("azure_ad_token")
    if not is_filled_secret(token) or is_secret_reference(token):
        return None
    return token


def api_key_kwargs(config):
    """A saved ``{"key"|"api_key", "api_base"}`` config as LiteLLM kwargs.

    A blank key is left out rather than passed, so the payload check refuses
    it instead of LiteLLM filling it in from the environment.
    """
    api_key = config.get("api_key")
    if not is_filled_secret(api_key):
        api_key = config.get("key")
    kwargs = {}
    if is_filled_secret(api_key):
        kwargs["api_key"] = api_key
    if config.get("api_base"):
        kwargs["api_base"] = config["api_base"]
    return kwargs


def disallowed_credential_fields(config):
    """Names of settings a saved credential config must not carry."""
    if not isinstance(config, Mapping):
        return []
    found: set[str] = set()
    for layer in _credential_layers(config):
        for field, value in layer.items():
            normalized = _normalized_field_name(field)
            if normalized in _SAVED_CONFIG_DENIED:
                found.add(normalized)
            elif is_secret_reference(value):
                found.add(str(field))
    return sorted(found)


def log_dropped_credential_fields(config, provider, site):
    """Log, by name only, the settings the copy helpers drop at run time."""
    fields = disallowed_credential_fields(config)
    if fields:
        logger.warning(
            "credential_fields_dropped",
            provider=_normalized_provider(provider),
            site=site,
            fields=fields,
        )


def custom_model_credential_error(provider, config):
    """The message to show when ``config`` cannot be sent to LiteLLM, else None.

    ``config`` is the stored ``key_config`` or the dict a create or edit
    request validates: ``{"key": ...}``, ``{"api_key", "api_base"}``, the
    Azure or AWS fields, or Vertex AI credentials, optionally wrapped as
    ``{"config_json": ...}``.
    """
    provider = _normalized_provider(provider)
    if not isinstance(config, Mapping):
        return CREDENTIALS_NOT_AN_OBJECT
    if _is_custom_http_provider(provider):
        # Plain-HTTP endpoints; the payload check refuses them on every
        # LiteLLM path.
        return None

    # Vertex AI is checked before the "key" shortcut: an API key or base URL
    # is not a Vertex credential, and LiteLLM would fall back on the
    # platform's Google identity for it.
    if provider.startswith("vertex_ai"):
        for layer in _credential_layers(config):
            for field in layer:
                if _normalized_field_name(field) in _VERTEX_NON_CREDENTIAL_KEYS:
                    return VERTEX_CREDENTIALS_REQUIRED
        raw_sa = _raw_service_account_mapping(config)
        if not service_account_info(config) or (
            raw_sa is not None and not valid_google_service_account_endpoints(raw_sa)
        ):
            return VERTEX_CREDENTIALS_REQUIRED
        try:
            vertex_location(config)
        except CustomModelCredentialError as error:
            return str(error)
        return None

    if provider in _AWS_PROVIDERS:
        # Bedrock takes a saved API key as its bearer token, with its region
        # (exactly key or api_key, plus aws_region_name). SageMaker always
        # signs with AWS keys.
        if provider == "bedrock" and set(config) <= {
            "key",
            "api_key",
            "aws_region_name",
        }:
            return None if has_bedrock_api_key(config) else BEDROCK_API_KEY_REQUIRED
        return None if has_aws_credentials(config) else AWS_CREDENTIALS_REQUIRED

    if provider.startswith("azure"):
        api_key = config.get("api_key") or config.get("apiKey") or config.get("key")
        api_base = config.get("api_base") or config.get("apiBase")
        if is_filled_secret(api_key) and is_filled_secret(api_base):
            if not is_valid_saved_azure_base(api_base):
                return AZURE_CREDENTIALS_REQUIRED
            normalized_config = dict(config)
            if isinstance(api_base, str) and "://" not in api_base.strip():
                for field in ("api_base", "apiBase"):
                    raw_value = normalized_config.get(field)
                    if isinstance(raw_value, str) and raw_value.strip():
                        normalized_config[field] = f"https://{raw_value.strip()}"
            return _config_endpoint_url_error(normalized_config)
        return AZURE_CREDENTIALS_REQUIRED

    if "key" in config:
        if not is_filled_secret(config["key"]):
            return API_KEY_REQUIRED
        return _config_endpoint_url_error(config)

    # OpenAI, OpenAI-compatible servers and every other LiteLLM provider.
    if not is_filled_secret(config.get("api_key")):
        return API_KEY_REQUIRED
    return _config_endpoint_url_error(config)


def _payload_credential_error(payload, effective):
    """The message when ``payload`` carries no credential for ``effective``."""
    if effective.startswith("vertex_ai"):
        raw_vc = _raw_service_account_mapping(payload.get("vertex_credentials"))
        if service_account_info(payload.get("vertex_credentials")) and (
            raw_vc is None or valid_google_service_account_endpoints(raw_vc)
        ):
            return None
        return VERTEX_CREDENTIALS_REQUIRED
    if effective == "bedrock":
        if has_bedrock_api_key(payload) or has_aws_credentials(payload):
            return None
        return AWS_CREDENTIALS_REQUIRED
    if effective == "sagemaker":
        return None if has_aws_credentials(payload) else AWS_CREDENTIALS_REQUIRED
    if effective.startswith("azure") and not is_valid_azure_api_base(
        payload.get("api_base")
    ):
        return AZURE_CREDENTIALS_REQUIRED
    return None if is_filled_secret(payload.get("api_key")) else API_KEY_REQUIRED


def check_litellm_payload_credentials(
    payload, provider, *, custom_goes_to_http=False, org_credential=False
):
    """Refuse a LiteLLM payload that could run on the platform's credentials.

    ``provider`` is the provider the builder resolved; LiteLLM uses the
    payload's ``custom_llm_provider`` when set, so that wins.
    ``custom_goes_to_http`` is set only by the builders whose callers hand a
    ``custom`` payload to the plain-HTTP handler instead of LiteLLM.
    ``org_credential`` is set when the payload was built from an
    organization's saved credential (a custom model or a provider key). Such
    a payload must then carry that provider's own credential: "no credential"
    means the platform's managed call only when no saved credential was used.
    """
    effective = _normalized_provider(payload.get("custom_llm_provider") or provider)

    for field, value in payload.items():
        normalized = _normalized_field_name(field)
        if normalized in _PAYLOAD_DENIED and value not in (None, "", False):
            raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)
        if normalized in _PAYLOAD_CREDENTIAL_FIELDS and is_secret_reference(value):
            raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)

    if _is_custom_http_provider(effective):
        if effective == "custom" and custom_goes_to_http:
            return
        raise CustomModelCredentialError(CUSTOM_ENDPOINT_NOT_SUPPORTED)

    if org_credential:
        if model_name_provider_mismatch(payload.get("model"), effective):
            raise CustomModelCredentialError(MODEL_PROVIDER_MISMATCH)
        error = _payload_credential_error(payload, effective)
        if error:
            raise CustomModelCredentialError(error)

    # Without service account credentials LiteLLM's Vertex AI client uses the
    # platform's Google identity, whatever API key is passed. A payload that
    # carries no credential at all is the platform's own managed call.
    if effective.startswith("vertex_ai"):
        credentials = payload.get("vertex_credentials")
        if credentials is not None:
            raw_vc = _raw_service_account_mapping(credentials)
            if not service_account_info(credentials) or (
                raw_vc is not None
                and not valid_google_service_account_endpoints(raw_vc)
            ):
                raise CustomModelCredentialError(VERTEX_CREDENTIALS_REQUIRED)
        elif payload.get("api_key") not in (None, ""):
            raise CustomModelCredentialError(VERTEX_CREDENTIALS_REQUIRED)

    if effective.startswith("azure"):
        for field in _ENDPOINT_FIELDS:
            endpoint = payload.get(field)
            if endpoint not in (None, "") and not is_valid_azure_api_base(endpoint):
                raise CustomModelCredentialError(AZURE_CREDENTIALS_REQUIRED)

    # A user-supplied endpoint never goes out without its own API key; AWS
    # providers sign with their own access keys, which count as that key.
    # Re-validate the endpoint URL (including DNS answers) before each call.
    if any(payload.get(field) for field in _ENDPOINT_FIELDS):
        if not (
            is_filled_secret(payload.get("api_key"))
            or (effective in _AWS_PROVIDERS and has_aws_credentials(payload))
        ):
            raise CustomModelCredentialError(API_KEY_REQUIRED)
        endpoint_error = _payload_endpoint_url_error(payload)
        if endpoint_error:
            raise CustomModelCredentialError(endpoint_error)


def audio_api_key(api_key, provider, model):
    """The credential to pass to a speech or transcription call.

    A custom endpoint model is refused, and a saved credential dict must
    carry its own API key, which is passed as the string. A single API key
    string cannot carry a Vertex AI service account, so saved Vertex AI
    credentials are refused here; callers that support Vertex AI audio use
    ``audio_credential_kwargs``.
    """
    provider = _normalized_provider(provider)
    if _is_custom_http_provider(provider):
        raise CustomModelCredentialError(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    routed = model_name_provider(model)
    is_vertex = _provider_family(provider) == "vertex_ai" or (
        routed is not None and _provider_family(routed) == "vertex_ai"
    )
    if is_vertex:
        if api_key not in (None, ""):
            raise CustomModelCredentialError(VERTEX_AUDIO_NOT_SUPPORTED)
        return api_key
    if isinstance(api_key, Mapping):
        return require_string_api_key(api_key)
    return api_key


def audio_credential_kwargs(api_key, provider, model):
    """The credential kwargs for a speech or transcription call.

    The platform's own call (no saved credential) is left as it is. With a
    saved credential the call is pinned to the provider it was saved for and
    checked like any other LiteLLM payload, so a model name LiteLLM would
    route elsewhere (for example a bare Gemini name to Vertex AI) can't pull
    it onto the platform's credentials. Vertex AI speech and transcription
    receive the saved service account as ``vertex_credentials``,
    ``vertex_project`` and ``vertex_location``.
    """
    provider = _normalized_provider(provider)
    if _is_custom_http_provider(provider):
        raise CustomModelCredentialError(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    if api_key in (None, ""):
        return {"api_key": api_key}
    if not provider:
        raise CustomModelCredentialError(PROVIDER_UNKNOWN)
    if isinstance(api_key, Mapping):
        log_dropped_credential_fields(api_key, provider, "audio_credential_kwargs")
    kwargs: dict[str, Any]
    if _provider_family(provider) == "vertex_ai":
        kwargs = {
            "custom_llm_provider": "vertex_ai",
            **vertex_credential_kwargs(api_key),
        }
    else:
        routed = model_name_provider(model)
        if routed is not None and _provider_family(routed) == "vertex_ai":
            raise CustomModelCredentialError(MODEL_PROVIDER_MISMATCH)
        kwargs = {"custom_llm_provider": provider}
        if isinstance(api_key, Mapping):
            kwargs["api_key"] = require_string_api_key(api_key)
            kwargs.update(
                {
                    field: api_key[field]
                    for field in ("api_base", "api_version")
                    if is_filled_secret(api_key.get(field))
                }
            )
        else:
            kwargs["api_key"] = api_key
    check_litellm_payload_credentials(
        {"model": model, **kwargs}, provider, org_credential=True
    )
    return kwargs


def require_string_api_key(credentials):
    """The filled API key in a saved credential dict, else raise.

    Image and speech calls pass only an API key, so a credential with no key
    of its own (AWS, Vertex AI or plain-HTTP configs) would leave LiteLLM on
    the environment's credentials.
    """
    api_key = api_key_kwargs(credentials).get("api_key")
    if not is_filled_secret(api_key):
        raise CustomModelCredentialError(API_KEY_REQUIRED)
    return api_key
