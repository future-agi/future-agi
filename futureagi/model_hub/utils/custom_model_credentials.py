"""Credential checks for custom models, applied before any LiteLLM call.

LiteLLM fills a missing or empty credential from the process environment
(for example OPENAI_API_KEY, AZURE_API_KEY, the AWS chain or Google
application default credentials). A custom model must always run on the
credentials saved with it, so an incomplete config is refused up front.
"""

from collections.abc import Mapping

API_KEY_REQUIRED = "An API key is required for this model and cannot be blank."
AZURE_CREDENTIALS_REQUIRED = "Azure models need a non-blank API key and API base URL."
AWS_CREDENTIALS_REQUIRED = (
    "AWS models need a non-blank access key ID, secret access key and region."
)
VERTEX_CREDENTIALS_REQUIRED = (
    "Vertex AI models need the service account JSON credentials."
)
CREDENTIALS_NOT_AN_OBJECT = "Model credentials must be a JSON object."

_AWS_PROVIDERS = ("bedrock", "sagemaker")
_AWS_FIELDS = ("aws_access_key_id", "aws_secret_access_key", "aws_region_name")


class CustomModelCredentialError(ValueError):
    """A custom model's credentials are missing, blank or not a string."""


def is_filled_secret(value):
    """True for a string with at least one non-whitespace character."""
    return isinstance(value, str) and bool(value.strip())


def has_aws_credentials(config):
    """True when the AWS access key ID, secret key and region are all filled."""
    return all(is_filled_secret(config.get(field)) for field in _AWS_FIELDS)


def _is_custom_http_provider(provider):
    # Custom HTTP endpoints are called with requests, never through LiteLLM.
    return provider == "custom" or provider.startswith("custom_")


def custom_model_credential_error(provider, config):
    """The message to show when ``config`` cannot be sent to LiteLLM, else None.

    ``config`` is the stored ``key_config`` or the dict a create or edit
    request validates: ``{"key": ...}``, ``{"api_key", "api_base"}``, the
    Azure or AWS fields, or Vertex AI credentials, optionally wrapped as
    ``{"config_json": ...}``.
    """
    provider = str(provider or "").strip().lower()
    if _is_custom_http_provider(provider):
        return None
    if not isinstance(config, Mapping):
        return CREDENTIALS_NOT_AN_OBJECT

    # SageMaker signs every call with AWS keys and takes no API key, so a lone
    # "key" would leave LiteLLM on the environment's AWS credentials.
    if "key" in config and provider != "sagemaker":
        return None if is_filled_secret(config["key"]) else API_KEY_REQUIRED

    if provider in _AWS_PROVIDERS:
        return None if has_aws_credentials(config) else AWS_CREDENTIALS_REQUIRED

    if provider == "azure":
        api_key = config.get("api_key") or config.get("apiKey")
        api_base = config.get("api_base") or config.get("apiBase")
        if is_filled_secret(api_key) and is_filled_secret(api_base):
            return None
        return AZURE_CREDENTIALS_REQUIRED

    if provider.startswith("vertex_ai"):
        wrapped = config.get("config_json")
        credentials = wrapped if isinstance(wrapped, Mapping) else config
        values = [value for name, value in credentials.items() if name != "location"]
        return None if any(values) else VERTEX_CREDENTIALS_REQUIRED

    # OpenAI, OpenAI-compatible servers and every other LiteLLM provider.
    return None if is_filled_secret(config.get("api_key")) else API_KEY_REQUIRED


def require_api_key_with_api_base(payload):
    """A LiteLLM payload that names an API base must carry its own API key.

    Without one LiteLLM sends the environment's key to that base URL. AWS
    providers sign with their own access keys, which count as that key.
    """
    if not payload.get("api_base") or is_filled_secret(payload.get("api_key")):
        return
    if has_aws_credentials(payload):
        return
    raise CustomModelCredentialError(API_KEY_REQUIRED)
