"""
Credential manager for Agentcc — encrypts/decrypts sensitive values at rest.

Reuses the Fernet-based CredentialManager from integrations for the actual
crypto operations.  Adds helpers for single-value tokens (e.g. admin_token)
and for masking display values.
"""

import re

from agentcc.contracts.gateway_admin import ProviderConfig
from integrations.services.credentials import CredentialManager

ENCRYPTED_PREFIX = "enc::"

# Provider credential fields that are a key or other secret. A region alone is
# not one, so it can neither stand in for a key nor carry a move to a new
# destination.
SECRET_CREDENTIAL_FIELDS = (
    "api_key",
    "api_secret",
    "access_key",
    "secret_key",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    "service_account_json",
)

# The provider fields the gateway contract reads as credentials.
_CONTRACT_CREDENTIAL_FIELDS = (
    "api_key",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
    "aws_region",
    "service_account_json",
)

# Older AWS names a row's encrypted credentials can hold, and the contract
# field the push sends each as.
LEGACY_CREDENTIAL_NAMES = {
    "access_key": "aws_access_key_id",
    "secret_key": "aws_secret_access_key",
    "region": "aws_region",
}

# The names the encrypted credentials may hold: the contract's credential
# fields and the older AWS names. A config push sends nothing else from them,
# so any other name (a provider setting such as weight or api_path_prefix
# included) is refused when credentials are saved.
STORED_CREDENTIAL_FIELDS = frozenset(_CONTRACT_CREDENTIAL_FIELDS) | frozenset(
    LEGACY_CREDENTIAL_NAMES
)

# Settings, not secrets, that stored credentials can hold: the region saved
# with Bedrock keys and the Google project and location. A read shows them,
# and a config push leaves out the ones that are not credential fields while
# still sending the provider.
NON_SECRET_CREDENTIAL_SETTINGS = frozenset(
    {
        "region",
        "aws_region",
        "awsRegion",
        "gcp_project",
        "gcp_location",
        "project",
        "project_id",
        "location",
    }
)


def _contract_spellings(field_name):
    alias = ProviderConfig.model_fields[field_name].validation_alias
    choices = getattr(alias, "choices", (alias,)) if alias is not None else ()
    return (field_name, *(c for c in choices if isinstance(c, str)))


# Every spelling the gateway contract reads a credential field under (apiKey,
# awsAccessKeyID, ...), mapped to the field.
CREDENTIAL_FIELD_SPELLINGS = {
    spelling: field
    for field in _CONTRACT_CREDENTIAL_FIELDS
    for spelling in _contract_spellings(field)
}

# The spellings of the secret ones among them: a provider push never takes
# these from a row's plaintext extra_config.
SECRET_FIELD_SPELLINGS = frozenset(
    spelling
    for spelling, field in CREDENTIAL_FIELD_SPELLINGS.items()
    if field in SECRET_CREDENTIAL_FIELDS
)

# A key whose name, lowercased with separators dropped, contains one of these
# names a secret wherever it sits (clientSecret, x-api-key, db_password, ...).
_SECRET_NAME_PARTS = (
    "secret",
    "password",
    "passwd",
    "apikey",
    "accesskey",
    "privatekey",
    "serviceaccount",
    "credential",
    "authorization",
    "authtoken",
    "accesstoken",
    "sessiontoken",
    "refreshtoken",
    "bearertoken",
)
_SECRET_NAMES = frozenset({"token", "bearer", "auth", "key"})


def is_secret_name(key) -> bool:
    """Whether a config key names a key, password or other secret."""
    if not isinstance(key, str):
        return False
    name = re.sub(r"[^a-z0-9]", "", key.lower())
    return (
        key in SECRET_FIELD_SPELLINGS
        or name in _SECRET_NAMES
        or any(part in name for part in _SECRET_NAME_PARTS)
    )


def _has_value(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    return value not in (None, [], {})


def secret_keys_in(value, path="") -> list[str]:
    """The dotted paths of secret-named keys holding a value, at any depth."""
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if is_secret_name(key) and _has_value(item):
                found.append(where)
            else:
                found.extend(secret_keys_in(item, where))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(secret_keys_in(item, f"{path}[{index}]"))
    return found


def without_secret_keys(value):
    """``value`` with every secret-named key that holds a value removed."""
    if isinstance(value, dict):
        return {
            key: without_secret_keys(item)
            for key, item in value.items()
            if not (is_secret_name(key) and _has_value(item))
        }
    if isinstance(value, list):
        return [without_secret_keys(item) for item in value]
    return value


def mask_secret_keys(value, placeholder):
    """``value`` with every secret-named key's value replaced by ``placeholder``."""
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            if is_secret_name(key) and _has_value(item):
                masked[key] = placeholder
            else:
                masked[key] = mask_secret_keys(item, placeholder)
        return masked
    if isinstance(value, list):
        return [mask_secret_keys(item, placeholder) for item in value]
    return value


def encrypt_token(token: str) -> str:
    """Encrypt a single string token. Returns ``enc::``-prefixed ciphertext."""
    if not token or token.startswith(ENCRYPTED_PREFIX):
        return token
    blob = CredentialManager.encrypt({"v": token})
    return ENCRYPTED_PREFIX + (
        blob.decode("utf-8") if isinstance(blob, bytes) else blob
    )


def decrypt_token(token: str) -> str:
    """Decrypt an ``enc::``-prefixed ciphertext back to plaintext."""
    if not token or not token.startswith(ENCRYPTED_PREFIX):
        return token
    raw = token[len(ENCRYPTED_PREFIX) :]
    blob = raw.encode("utf-8") if isinstance(raw, str) else raw
    data = CredentialManager.decrypt(blob)
    return data.get("v", "")


def mask_key(key_str: str) -> str:
    """Mask a key string, showing only the first 4 and last 4 characters."""
    if not key_str:
        return ""
    if len(key_str) > 8:
        return f"{key_str[:4]}...{key_str[-4:]}"
    return "****"
