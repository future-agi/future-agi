"""At-rest Fernet encryption helpers for Model Hub stored credentials."""

from __future__ import annotations

import base64
import binascii
import copy
import json
import os
from typing import Any

import structlog
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Q

logger = structlog.get_logger(__name__)
ENCRYPTED_PREFIX = "enc::"


def has_encrypted_prefix(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def _decode_legacy_salted(
    value: str, *, allow_unsalted_fallback: bool = False
) -> tuple[bool, str | None]:
    if not value:
        return False, None
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return False, None
    salt = str(getattr(settings, "SECRET_KEY", "") or "")[:16].encode("utf-8")
    if salt and decoded.startswith(salt):
        try:
            return True, decoded[len(salt) :].decode("utf-8")
        except UnicodeDecodeError:
            logger.warning("model_hub_legacy_credential_decode_failed")
            return True, None
    if not allow_unsalted_fallback:
        return False, None
    # Fallback matching dev's legacy reader for rows salted under an earlier
    # SECRET_KEY: base64-decode, drop the 16-byte salt prefix, and decode UTF-8.
    if len(decoded) <= 16:
        return False, None
    try:
        decoded[:16].decode("utf-8")
        return True, decoded[16:].decode("utf-8")
    except UnicodeDecodeError:
        return False, None


def _log_fail(model_label: str, exc_or_code: Exception | str) -> None:
    err = exc_or_code if isinstance(exc_or_code, str) else type(exc_or_code).__name__
    logger.warning(
        "model_hub_credential_decrypt_failed", model=model_label, error_type=err
    )


def log_credential_write_refused(exc: Exception, *, endpoint: str) -> str:
    """Log a credential write refusal with its static reason (never secret values)."""
    reason = str(exc)
    logger.warning(
        "model_hub_credential_write_refused",
        endpoint=endpoint,
        error_type=type(exc).__name__,
        reason=reason,
    )
    return reason


def _decrypt_fernet(
    value: str, model_label: str = "", log: bool = True
) -> tuple[bool, str | None]:
    if not has_encrypted_prefix(value):
        return False, None
    token = value[len(ENCRYPTED_PREFIX) :]
    if not token:
        if log:
            _log_fail(model_label, "EmptyCiphertextToken")
        return False, None
    from cryptography.fernet import InvalidToken

    from integrations.services.credentials import (
        CredentialManager,
        EncryptionKeyNotConfigured,
        UnreadableCredentials,
    )

    try:
        payload = CredentialManager.decrypt(token.encode("utf-8"))
    except (
        UnreadableCredentials,
        EncryptionKeyNotConfigured,
        InvalidToken,
        ValueError,
        TypeError,
        UnicodeEncodeError,
        json.JSONDecodeError,
    ) as exc:
        if log:
            _log_fail(model_label, exc)
        return False, None
    if not isinstance(payload, dict) or not isinstance(payload.get("v"), str):
        if log:
            _log_fail(model_label, "MalformedCredentialEnvelope")
        return False, None
    return True, payload["v"]


def _is_ephemeral_key_active() -> bool:
    from integrations.services.credentials import (
        _parse_key_entries,
        _read_optional_setting_or_env,
    )

    if _parse_key_entries(_read_optional_setting_or_env("INTEGRATION_ENCRYPTION_KEYS")):
        return False
    explicit = getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", None)
    if explicit is not None:
        return bool(explicit)
    if getattr(settings, "TESTING", False):
        return False
    env_type = (
        str(getattr(settings, "ENV_TYPE", os.environ.get("ENV_TYPE", "local")))
        .strip()
        .lower()
    )
    return (
        env_type == "local"
        and not os.environ.get("INTEGRATION_ENCRYPTION_KEY", "").strip()
    )


def _require_persistent_encryption_key() -> None:
    from integrations.services.credentials import (
        CredentialManager,
        EncryptionKeyNotConfigured,
    )

    if _is_ephemeral_key_active():
        raise EncryptionKeyNotConfigured(
            "Refusing to encrypt Model Hub credentials with an ephemeral "
            "INTEGRATION_ENCRYPTION_KEY."
        )
    CredentialManager._get_fernet()


def has_persistent_encryption_key() -> bool:
    from integrations.services.credentials import EncryptionKeyNotConfigured

    try:
        _require_persistent_encryption_key()
        return True
    except EncryptionKeyNotConfigured:
        return False


def _encrypt_raw(plaintext: str) -> str:
    from integrations.services.credentials import CredentialManager

    _require_persistent_encryption_key()
    blob = CredentialManager.encrypt({"v": plaintext})
    token = blob.decode("ascii") if isinstance(blob, bytes) else str(blob)
    return f"{ENCRYPTED_PREFIX}{token}"


def is_encrypted_credential(value: Any) -> bool:
    return _decrypt_fernet(value, log=False)[0]


def decrypt_credential_value(value: Any, *, model_label: str = "") -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if has_encrypted_prefix(value):
        ok, plain = _decrypt_fernet(value, model_label, log=True)
        return plain if ok else None
    matched, plain = _decode_legacy_salted(value, allow_unsalted_fallback=True)
    return plain if matched else value


def encrypt_credential_value(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    ct, _ = seal_credential_value(value)
    return ct if isinstance(ct, str) else None


def seal_credential_value(
    value: Any, *, loaded_value: Any = None, model_label: str = ""
) -> tuple[Any, Any]:
    if value is None or value == "":
        return value, None
    if not isinstance(value, str):
        return value, value
    unchanged = isinstance(loaded_value, str) and value == loaded_value
    if has_encrypted_prefix(value):
        if unchanged:
            ok, plain = _decrypt_fernet(value, model_label, log=False)
            if ok:
                return value, plain
            _log_fail(model_label, "UnreadableStoredCiphertext")
            return value, None
        # Only ciphertext already loaded on this row is preserved as-is; any
        # caller-supplied enc:: string is treated as opaque literal plaintext.
        return _encrypt_raw(value), value
    if unchanged and not has_persistent_encryption_key():
        # Preserve readable legacy rows on metadata-only saves when no persistent
        # key is configured so restarts never strand existing credentials.
        return value, decrypt_credential_value(value, model_label=model_label)
    matched, plain = _decode_legacy_salted(value, allow_unsalted_fallback=unchanged)
    if matched:
        if plain is None:
            return value, None
        return (_encrypt_raw(plain), plain) if plain else ("", "")
    return _encrypt_raw(value), value


def _walk_json(val: Any, loaded: Any = None, lbl: str = "", *, seal: bool) -> Any:
    if isinstance(val, dict):
        ld = loaded if isinstance(loaded, dict) else {}
        if not seal:
            return {k: _walk_json(v, lbl=lbl, seal=False) for k, v in val.items()}
        enc_d, dec_d = {}, {}
        for k, v in val.items():
            enc_d[k], dec_d[k] = _walk_json(v, ld.get(k), lbl, seal=True)
        return enc_d, dec_d
    if isinstance(val, list):
        ll = loaded if isinstance(loaded, list) else []
        if not seal:
            return [_walk_json(item, lbl=lbl, seal=False) for item in val]
        pairs = [
            _walk_json(v, ll[i] if i < len(ll) else None, lbl, seal=True)
            for i, v in enumerate(val)
        ]
        return [p[0] for p in pairs], [p[1] for p in pairs]
    if isinstance(val, str):
        if val == "":
            return ("", "") if seal else ""
        return (
            seal_credential_value(val, loaded_value=loaded, model_label=lbl)
            if seal
            else decrypt_credential_value(val, model_label=lbl)
        )
    return (copy.deepcopy(val), copy.deepcopy(val)) if seal else val


def decrypt_credential_json(data: Any, *, model_label: str = "") -> dict[str, Any]:
    if not isinstance(data, dict) or not data:
        return {}
    res = _walk_json(data, lbl=model_label, seal=False)
    return res if isinstance(res, dict) else {}


def seal_credential_json(
    data: Any, *, loaded_raw: Any = None, model_label: str = ""
) -> tuple[Any, Any]:
    if data is None:
        return None, {}
    return _walk_json(data, loaded_raw, model_label, seal=True)  # type: ignore[no-any-return]


def encrypt_credential_json(
    data: Any, *, loaded_raw: Any = None, model_label: str = ""
) -> Any:
    return seal_credential_json(data, loaded_raw=loaded_raw, model_label=model_label)[0]


def _needs_enc(val: Any) -> bool:
    return isinstance(val, str) and bool(val) and not has_encrypted_prefix(val)


def json_needs_encryption(val: Any) -> bool:
    if isinstance(val, dict):
        return any(json_needs_encryption(v) for v in val.values())
    if isinstance(val, list):
        return any(json_needs_encryption(i) for i in val)
    return _needs_enc(val)


def _iter_pending(using: str, batch_size: int):
    from model_hub.models.api_key import ApiKey, SecretModel
    from model_hub.models.custom_models import CustomAIModel

    specs = (
        ("api_keys", "ApiKey", ApiKey, "key", "config_json"),
        ("secrets", "SecretModel", SecretModel, "key", None),
        ("custom_models", "CustomAIModel", CustomAIModel, None, "key_config"),
    )
    for key, label, cls, tf, jf in specs:
        cond, fields = Q(), ["pk"]
        if tf:
            fields.append(tf)
            cond |= (
                Q(**{f"{tf}__isnull": False})
                & ~Q(**{tf: ""})
                & ~Q(**{f"{tf}__startswith": ENCRYPTED_PREFIX})
            )
        if jf:
            fields.append(jf)
            cond |= Q(**{f"{jf}__isnull": False}) & ~Q(**{jf: {}})
        for row in (
            cls._base_manager.using(using)
            .filter(cond)
            .order_by("pk")
            .values(*fields)
            .iterator(chunk_size=batch_size)
        ):
            if (tf and _needs_enc(row.get(tf))) or (
                jf and json_needs_encryption(row.get(jf))
            ):
                yield key, label, cls, tf, jf, row


def count_pending_provider_credentials(
    *, using: str = DEFAULT_DB_ALIAS
) -> dict[str, int]:
    counts = {"api_keys": 0, "secrets": 0, "custom_models": 0, "total": 0}
    for key, *_ in _iter_pending(using, 500):
        counts[key] += 1
        counts["total"] += 1
    return counts


def backfill_provider_credentials(
    *, batch_size: int = 500, dry_run: bool = False, using: str = DEFAULT_DB_ALIAS
) -> dict[str, int]:
    """Idempotently encrypt legacy salted-base64 or plaintext credential rows."""
    if not dry_run:
        _require_persistent_encryption_key()
    counts = {
        "found": 0,
        "encrypted": 0,
        "changed_since_read": 0,
        "api_keys_encrypted": 0,
        "secrets_encrypted": 0,
        "custom_models_encrypted": 0,
    }
    for key, label, cls, tf, jf, row in _iter_pending(using, batch_size):
        counts["found"] += 1
        if dry_run:
            continue
        pk, lock_fields = row["pk"], [f for f in (tf, jf) if f]
        with transaction.atomic(using=using):
            cur = (
                cls._base_manager.using(using)
                .select_for_update()
                .filter(pk=pk)
                .values(*lock_fields)
                .first()
            )
            updates: dict[str, Any] = {}
            if cur and tf and _needs_enc(cur.get(tf)):
                ct, plain = seal_credential_value(
                    cur[tf], loaded_value=cur[tf], model_label=label
                )
                if isinstance(ct, str) and has_encrypted_prefix(ct):
                    ok, rt = _decrypt_fernet(ct, label, log=False)
                    if not ok or rt != plain:
                        raise ValueError(f"{label} {pk}: roundtrip verify failed")
                    updates[tf] = ct
            if cur and jf and json_needs_encryption(cur.get(jf)):
                enc_c, plain_c = seal_credential_json(
                    cur[jf], loaded_raw=cur[jf], model_label=label
                )
                if (
                    isinstance(enc_c, dict)
                    and decrypt_credential_json(enc_c, model_label=label) != plain_c
                ):
                    raise ValueError(f"{label} {pk}: JSON roundtrip verify failed")
                updates[jf] = enc_c
            if not updates:
                counts["changed_since_read"] += 1
                continue
            cls._base_manager.using(using).filter(pk=pk).update(**updates)
            counts["encrypted"] += 1
            counts[f"{key}_encrypted"] += 1
    return counts
