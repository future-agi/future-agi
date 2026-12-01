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
  away from the caller's own credentials (an AWS profile, web identity or
  STS endpoint, a role without access keys, or a provider or routing
  override). Saving such a config is refused; at run time those settings
  are dropped by the copy helpers and only their names are logged.
* ``check_litellm_payload_credentials`` is the last check on the payload a
  builder is about to hand LiteLLM, keyed on the provider LiteLLM will use.
"""

import json
from collections.abc import Mapping

import structlog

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
DISALLOWED_CREDENTIAL_FIELDS = (
    "These credentials contain settings that are not supported: an AWS "
    "profile, web identity, STS or runtime endpoint, a role without access "
    "keys, or a provider or routing override. Remove them and save again."
)
CUSTOM_ENDPOINT_NOT_SUPPORTED = (
    "Custom endpoint models can only be called through their own endpoint."
)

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
_SAVED_CONFIG_DENIED = (
    "custom_llm_provider",
    "model",
    *_ROUTING_FIELDS,
    *_AMBIENT_AWS_FIELDS,
)
_PAYLOAD_DENIED = (*_ROUTING_FIELDS, *_AMBIENT_AWS_FIELDS)
_ENDPOINT_FIELDS = ("api_base", "azure_endpoint")
_VERTEX_NON_CREDENTIAL_KEYS = ("key", "api_key", "api_base")


class CustomModelCredentialError(ValueError):
    """A custom model's credentials are missing, blank or not a string."""


def is_filled_secret(value):
    """True for a string with at least one non-whitespace character."""
    return isinstance(value, str) and bool(value.strip())


def has_aws_credentials(config):
    """True when the AWS access key ID, secret key and region are all filled."""
    return all(is_filled_secret(config.get(field)) for field in _AWS_FIELDS)


def _has_aws_access_keys(config):
    return is_filled_secret(config.get("aws_access_key_id")) and is_filled_secret(
        config.get("aws_secret_access_key")
    )


def _normalized_provider(provider):
    return str(provider or "").strip().lower()


def _is_custom_http_provider(provider):
    return provider == "custom" or provider.startswith("custom_")


def _credential_layers(config):
    """The config itself and, when present, its ``config_json`` object."""
    layers = [config]
    wrapped = config.get("config_json")
    if isinstance(wrapped, Mapping):
        layers.append(wrapped)
    return layers


def service_account_info(config):
    """The service account fields of ``config``, or None if it is not one.

    ``config`` is the saved Vertex AI config, flat or wrapped as
    ``{"config_json": ...}``, or the JSON string LiteLLM receives as
    ``vertex_credentials``. Only a ``service_account`` key with its private
    key, client email and project ID counts: any other credential type can
    make Google's client fall back on the platform's own identity.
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
    return {
        field: info[field]
        for field in _SERVICE_ACCOUNT_FIELDS
        if info.get(field) is not None
    }


def vertex_location(config):
    """The saved Vertex AI location, from the config or its ``config_json``."""
    if not isinstance(config, Mapping):
        return None
    for layer in _credential_layers(config):
        if layer.get("location"):
            return layer["location"]
    return None


def aws_credential_kwargs(config, provider):
    """The caller's own AWS credentials from a saved config, as LiteLLM kwargs.

    Only access keys, region and session token are copied, plus a role to
    assume when access keys are present and, for Bedrock, a saved API key.
    Profile, web identity, STS and endpoint settings are never copied.
    """
    kwargs = {
        field: config[field]
        for field in _AWS_STATIC_FIELDS
        if is_filled_secret(config.get(field))
    }
    if _has_aws_access_keys(config):
        kwargs.update(
            {
                field: config[field]
                for field in _AWS_ROLE_FIELDS
                if is_filled_secret(config.get(field))
            }
        )
    if _normalized_provider(provider) == "bedrock":
        api_key = config.get("api_key")
        if not is_filled_secret(api_key):
            api_key = config.get("key")
        if is_filled_secret(api_key):
            kwargs["api_key"] = api_key
    return kwargs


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
        found.update(field for field in _SAVED_CONFIG_DENIED if field in layer)
        if layer.get("aws_role_name") and not _has_aws_access_keys(layer):
            found.add("aws_role_name")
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
            if any(field in layer for field in _VERTEX_NON_CREDENTIAL_KEYS):
                return VERTEX_CREDENTIALS_REQUIRED
        return None if service_account_info(config) else VERTEX_CREDENTIALS_REQUIRED

    if provider in _AWS_PROVIDERS:
        # Bedrock takes a saved API key as its bearer token, but only on its
        # own: next to anything else it could leave LiteLLM on the
        # environment's AWS credentials. SageMaker always signs with AWS keys.
        if provider == "bedrock" and set(config) == {"key"}:
            return None if is_filled_secret(config["key"]) else API_KEY_REQUIRED
        return None if has_aws_credentials(config) else AWS_CREDENTIALS_REQUIRED

    if "key" in config:
        return None if is_filled_secret(config["key"]) else API_KEY_REQUIRED

    if provider.startswith("azure"):
        api_key = config.get("api_key") or config.get("apiKey")
        api_base = config.get("api_base") or config.get("apiBase")
        if is_filled_secret(api_key) and is_filled_secret(api_base):
            return None
        return AZURE_CREDENTIALS_REQUIRED

    # OpenAI, OpenAI-compatible servers and every other LiteLLM provider.
    return None if is_filled_secret(config.get("api_key")) else API_KEY_REQUIRED


def check_litellm_payload_credentials(payload, provider, *, custom_goes_to_http=False):
    """Refuse a LiteLLM payload that could run on the platform's credentials.

    ``provider`` is the provider the builder resolved; LiteLLM uses the
    payload's ``custom_llm_provider`` when set, so that wins.
    ``custom_goes_to_http`` is set only by the builders whose callers hand a
    ``custom`` payload to the plain-HTTP handler instead of LiteLLM.
    """
    effective = _normalized_provider(payload.get("custom_llm_provider") or provider)

    if any(payload.get(field) not in (None, "", False) for field in _PAYLOAD_DENIED):
        raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)
    if payload.get("aws_role_name") and not _has_aws_access_keys(payload):
        raise CustomModelCredentialError(DISALLOWED_CREDENTIAL_FIELDS)

    if _is_custom_http_provider(effective):
        if effective == "custom" and custom_goes_to_http:
            return
        raise CustomModelCredentialError(CUSTOM_ENDPOINT_NOT_SUPPORTED)

    # Without service account credentials LiteLLM's Vertex AI client uses the
    # platform's Google identity, whatever API key is passed. A payload that
    # carries no credential at all is the platform's own managed call.
    if effective.startswith("vertex_ai"):
        credentials = payload.get("vertex_credentials")
        if credentials is not None:
            if not service_account_info(credentials):
                raise CustomModelCredentialError(VERTEX_CREDENTIALS_REQUIRED)
        elif payload.get("api_key") not in (None, ""):
            raise CustomModelCredentialError(VERTEX_CREDENTIALS_REQUIRED)

    # A user-supplied endpoint never goes out without its own API key; AWS
    # providers sign with their own access keys, which count as that key.
    if any(payload.get(field) for field in _ENDPOINT_FIELDS):
        if is_filled_secret(payload.get("api_key")):
            return
        if effective in _AWS_PROVIDERS and has_aws_credentials(payload):
            return
        raise CustomModelCredentialError(API_KEY_REQUIRED)


def audio_api_key(api_key, provider, model):
    """The credential to pass to a speech or transcription call.

    A custom endpoint model is refused, and a saved credential dict must
    carry its own API key, which is passed as the string. Vertex AI speech
    reads no API key from the call at all, so its value is passed unchanged.
    """
    provider = _normalized_provider(provider)
    if _is_custom_http_provider(provider):
        raise CustomModelCredentialError(CUSTOM_ENDPOINT_NOT_SUPPORTED)
    if isinstance(api_key, Mapping):
        if provider.startswith("vertex_ai") or str(model or "").lower().startswith(
            "vertex_ai/"
        ):
            return api_key
        return require_string_api_key(api_key)
    return api_key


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
