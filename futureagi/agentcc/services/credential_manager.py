"""
Credential manager for Agentcc — encrypts/decrypts sensitive values at rest.

Reuses the Fernet-based CredentialManager from integrations for the actual
crypto operations.  Adds helpers for single-value tokens (e.g. admin_token)
and for masking display values.
"""

import re
from collections.abc import Callable, Collection, Iterable
from typing import Any

from agentcc.contracts.gateway_admin import ProviderConfig
from integrations.services.credentials import CredentialManager

ENCRYPTED_PREFIX = "enc::"
STORED_PREFIX_ERROR = "Credential value cannot start with the reserved storage prefix."


class StoredCiphertext(str):
    """Ciphertext loaded from storage or saved by a model encryption hook."""


def has_encrypted_prefix(value: object) -> bool:
    """Whether ``value`` is a string starting with the stored ciphertext prefix."""
    return isinstance(value, str) and value.lstrip().startswith(ENCRYPTED_PREFIX)


def reject_encrypted_prefix(value: object) -> None:
    """Raise ``ValueError`` if ``value`` starts with the stored ciphertext prefix."""
    if has_encrypted_prefix(value):
        raise ValueError(STORED_PREFIX_ERROR)


def mark_loaded_ciphertexts(
    instance: object,
    field_names: Collection[str],
    encrypted_fields: tuple[str, ...],
) -> None:
    """Wrap loaded ``enc::`` columns so re-saves and copies skip re-encryption."""
    loaded = set(field_names)
    for field_name in encrypted_fields:
        if field_name not in loaded:
            continue
        value = getattr(instance, field_name, None)
        if (
            isinstance(value, str)
            and not isinstance(value, StoredCiphertext)
            and value.startswith(ENCRYPTED_PREFIX)
        ):
            setattr(instance, field_name, StoredCiphertext(value))


def prepare_encrypted_fields(
    instance: object,
    encrypted_fields: tuple[str, ...],
    deferred_fields: set[str],
    update_fields: Iterable[str] | None,
) -> tuple[dict[str, str], dict[str, StoredCiphertext], frozenset[str] | None]:
    """Encrypt unsaved string fields and coerce stored ciphertexts to ``str``."""
    selected = frozenset(update_fields) if update_fields is not None else None
    originals: dict[str, str] = {}
    saved: dict[str, StoredCiphertext] = {}
    for field_name in encrypted_fields:
        if field_name in deferred_fields:
            continue
        if selected is not None and field_name not in selected:
            continue
        value = getattr(instance, field_name, None)
        if not isinstance(value, str) or not value:
            continue
        originals[field_name] = value
        wrapped = (
            value
            if isinstance(value, StoredCiphertext)
            else StoredCiphertext(encrypt_token(value))
        )
        setattr(instance, field_name, str(wrapped))
        saved[field_name] = wrapped
    return originals, saved, selected


def save_with_encrypted_fields(
    instance: Any,
    encrypted_fields: tuple[str, ...],
    save_fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> None:
    """Encrypt raw fields, run ``save_fn``, and mark saved values as stored."""
    if "update_fields" in kwargs:
        raw_update_fields = kwargs["update_fields"]
    elif len(args) >= 4:
        raw_update_fields = args[3]
    else:
        raw_update_fields = None
    originals, saved, selected = prepare_encrypted_fields(
        instance,
        encrypted_fields,
        instance.get_deferred_fields(),
        raw_update_fields,
    )
    if selected is not None:
        if "update_fields" in kwargs:
            kwargs = {**kwargs, "update_fields": selected}
        elif len(args) >= 4:
            args = (*args[:3], selected, *args[4:])
    try:
        save_fn(*args, **kwargs)
    except Exception:
        for field_name, original in originals.items():
            setattr(instance, field_name, original)
        raise
    for field_name, wrapped in saved.items():
        setattr(instance, field_name, wrapped)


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
    if not token:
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
