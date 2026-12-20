"""At-rest Fernet encryption helpers for Model Hub stored credentials."""

from __future__ import annotations

import base64
import binascii
import copy
import json
import os
from collections.abc import Callable
from typing import Any

import structlog
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Q

logger = structlog.get_logger(__name__)
ENCRYPTED_PREFIX = "enc::"
WRITE_FERNET_SETTING = "FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET"


def has_encrypted_prefix(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def _parse_bool_flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


_default_write_unavailable_warned = False


def explicit_write_fernet_choice() -> bool | None:
    """Return the operator's explicit Fernet-write choice, or None when unset.

    A runtime settings override (``override_settings`` or the pytest
    ``settings`` fixture) wins; otherwise a non-empty environment value. The
    startup settings default is not a choice: it only mirrors the unset env.
    """
    from integrations.services.credentials import _is_explicitly_overridden

    if _is_explicitly_overridden(WRITE_FERNET_SETTING):
        return _parse_bool_flag(getattr(settings, WRITE_FERNET_SETTING, False))
    env_val = os.environ.get(WRITE_FERNET_SETTING)
    if env_val is not None and env_val.strip() != "":
        return _parse_bool_flag(env_val)
    return None


def fernet_writes_opted_out() -> bool:
    """Return True only when the operator explicitly turned Fernet writes off."""
    return explicit_write_fernet_choice() is False


def _warn_default_write_unavailable() -> None:
    global _default_write_unavailable_warned
    if _default_write_unavailable_warned:
        return
    _default_write_unavailable_warned = True
    logger.warning(
        "model_hub_credential_fernet_default_unavailable",
        setting="INTEGRATION_ENCRYPTION_KEY",
        detail=(
            "No persistent, valid INTEGRATION_ENCRYPTION_KEY is configured, so "
            "Model Hub credentials are still written in the legacy encoding. "
            "Set a persistent key to encrypt them at rest."
        ),
    )


def should_write_fernet_credentials() -> bool:
    """Return True when Model Hub credential writes use Fernet ``enc::`` ciphertext.

    Fernet writes are the default. ``FI_MODEL_HUB_CREDENTIAL_WRITE_FERNET=false``
    is an explicit opt-out (for a rolling upgrade from a release older than the
    ``enc::`` reader); ``=true`` forces Fernet and fails closed without a key.
    With the flag unset and no persistent, valid encryption key, writes fall
    back to the legacy encoding (so saving a key never breaks) and a warning
    names the missing setting once per process.
    """
    explicit = explicit_write_fernet_choice()
    if explicit is not None:
        return explicit
    try:
        key_ok = has_persistent_encryption_key()
    except ValueError:
        key_ok = False
    if key_ok:
        return True
    _warn_default_write_unavailable()
    return False


def _encode_legacy_salted(plaintext: str) -> str:
    """Encode plaintext in dev's legacy SECRET_KEY[:16]-salted base64 format."""
    salt = str(getattr(settings, "SECRET_KEY", "") or "")[:16].encode("utf-8")
    return base64.b64encode(salt + plaintext.encode("utf-8")).decode("ascii")


def _decode_legacy_salted(
    value: str,
    *,
    allow_unsalted_fallback: bool = False,
    unwrap_fernet: bool = False,
    model_label: str = "",
) -> tuple[bool, str | None]:
    if not value:
        return False, None
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return False, None
    salt = str(getattr(settings, "SECRET_KEY", "") or "")[:16].encode("utf-8")
    inner: str | None = None
    if salt and decoded.startswith(salt):
        try:
            inner = decoded[len(salt) :].decode("utf-8")
        except UnicodeDecodeError:
            logger.warning("model_hub_legacy_credential_decode_failed")
            return True, None
    elif allow_unsalted_fallback:
        # Fallback matching dev's legacy reader for rows salted under an earlier
        # SECRET_KEY: base64-decode, drop the 16-byte salt prefix, and decode UTF-8.
        if len(decoded) <= 16:
            return False, None
        try:
            decoded[:16].decode("utf-8")
            inner = decoded[16:].decode("utf-8")
        except UnicodeDecodeError:
            return False, None
    else:
        return False, None

    if unwrap_fernet and inner is not None and has_encrypted_prefix(inner):
        # Defensive unwrap: an old dev pod saving an enc:: row salt-wraps the
        # enc:: string. Recover the true plaintext when the inner token is valid
        # Fernet ciphertext; leave literal user values starting with enc:: intact.
        ok, fernet_plain = _decrypt_fernet(inner, model_label, log=False)
        if ok:
            return True, fernet_plain
    return True, inner


def _is_legacy_wrapped_fernet(value: Any, *, model_label: str = "") -> bool:
    """Return True if value is legacy salted-base64 wrapping a valid enc:: token."""
    if not isinstance(value, str) or not value or has_encrypted_prefix(value):
        return False
    matched, inner = _decode_legacy_salted(
        value,
        allow_unsalted_fallback=True,
        unwrap_fernet=False,
        model_label=model_label,
    )
    if not matched or not isinstance(inner, str) or not has_encrypted_prefix(inner):
        return False
    return _decrypt_fernet(inner, model_label, log=False)[0]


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
    matched, plain = _decode_legacy_salted(
        value,
        allow_unsalted_fallback=True,
        unwrap_fernet=True,
        model_label=model_label,
    )
    return plain if matched else value


def encrypt_credential_value(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    ct, _ = seal_credential_value(value)
    return ct if isinstance(ct, str) else None


def seal_credential_value(
    value: Any,
    *,
    loaded_value: Any = None,
    model_label: str = "",
    force_fernet: bool = False,
) -> tuple[Any, Any]:
    if value is None or value == "":
        return value, None
    if not isinstance(value, str):
        return value, value
    write_fernet = force_fernet or should_write_fernet_credentials()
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
        if write_fernet:
            return _encrypt_raw(value), value
        # In Phase 1, seal caller-submitted valid Fernet ciphertext with Fernet
        # rather than legacy salt so defensive unwrapping never leaks it.
        if _decrypt_fernet(value, model_label, log=False)[0]:
            return _encrypt_raw(value), value
        return _encode_legacy_salted(value), value

    if unchanged:
        matched, plain = _decode_legacy_salted(
            value,
            allow_unsalted_fallback=True,
            unwrap_fernet=True,
            model_label=model_label,
        )
        resolved = plain if matched else value
        if not write_fernet or not has_persistent_encryption_key():
            # Preserve readable legacy rows in Phase 1 (or when no persistent key
            # is configured on metadata-only saves) so old pods and restarts stay safe.
            return value, resolved
        if matched:
            if plain is None:
                return value, None
            return (_encrypt_raw(plain), plain) if plain else ("", "")
        return _encrypt_raw(value), value

    matched, plain = _decode_legacy_salted(
        value,
        allow_unsalted_fallback=False,
        unwrap_fernet=False,
        model_label=model_label,
    )
    if matched:
        if plain is None:
            return value, None
        if not plain:
            return "", ""
        if write_fernet:
            return _encrypt_raw(plain), plain
        if (
            has_encrypted_prefix(plain)
            and _decrypt_fernet(plain, model_label, log=False)[0]
        ):
            return _encrypt_raw(plain), plain
        return _encode_legacy_salted(plain), plain

    if write_fernet:
        return _encrypt_raw(value), value
    return _encode_legacy_salted(value), value


def _walk_json(
    val: Any,
    loaded: Any = None,
    lbl: str = "",
    *,
    seal: bool,
    force_fernet: bool = False,
) -> Any:
    if isinstance(val, dict):
        ld = loaded if isinstance(loaded, dict) else {}
        if not seal:
            return {k: _walk_json(v, lbl=lbl, seal=False) for k, v in val.items()}
        enc_d, dec_d = {}, {}
        for k, v in val.items():
            enc_d[k], dec_d[k] = _walk_json(
                v, ld.get(k), lbl, seal=True, force_fernet=force_fernet
            )
        return enc_d, dec_d
    if isinstance(val, list):
        ll = loaded if isinstance(loaded, list) else []
        if not seal:
            return [_walk_json(item, lbl=lbl, seal=False) for item in val]
        pairs = [
            _walk_json(
                v,
                ll[i] if i < len(ll) else None,
                lbl,
                seal=True,
                force_fernet=force_fernet,
            )
            for i, v in enumerate(val)
        ]
        return [p[0] for p in pairs], [p[1] for p in pairs]
    if isinstance(val, str):
        if val == "":
            return ("", "") if seal else ""
        return (
            seal_credential_value(
                val, loaded_value=loaded, model_label=lbl, force_fernet=force_fernet
            )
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
    data: Any,
    *,
    loaded_raw: Any = None,
    model_label: str = "",
    force_fernet: bool = False,
) -> tuple[Any, Any]:
    if data is None:
        return None, {}
    sealed, plain = _walk_json(
        data, loaded_raw, model_label, seal=True, force_fernet=force_fernet
    )
    return sealed, plain


def encrypt_credential_json(
    data: Any, *, loaded_raw: Any = None, model_label: str = ""
) -> Any:
    return seal_credential_json(data, loaded_raw=loaded_raw, model_label=model_label)[0]


def _needs_enc(val: Any) -> bool:
    return isinstance(val, str) and bool(val) and not has_encrypted_prefix(val)


def _needs_reverse(val: Any) -> bool:
    return has_encrypted_prefix(val) or _is_legacy_wrapped_fernet(val)


def _json_matches(val: Any, predicate: Callable[[Any], bool]) -> bool:
    if isinstance(val, dict):
        return any(_json_matches(v, predicate) for v in val.values())
    if isinstance(val, list):
        return any(_json_matches(i, predicate) for i in val)
    return predicate(val)


def json_needs_encryption(val: Any) -> bool:
    return _json_matches(val, _needs_enc)


def _model_specs():
    from model_hub.models.api_key import ApiKey, SecretModel
    from model_hub.models.custom_models import CustomAIModel

    return (
        ("api_keys", "ApiKey", ApiKey, "key", "config_json"),
        ("secrets", "SecretModel", SecretModel, "key", None),
        ("custom_models", "CustomAIModel", CustomAIModel, None, "key_config"),
    )


def _iter_matching_rows(
    using: str,
    batch_size: int,
    predicate: Callable[[Any], bool],
    *,
    exclude_encrypted_text_prefix: bool,
):
    for key, label, cls, tf, jf in _model_specs():
        cond, fields = Q(), ["pk"]
        if tf:
            fields.append(tf)
            tf_cond = Q(**{f"{tf}__isnull": False}) & ~Q(**{tf: ""})
            if exclude_encrypted_text_prefix:
                tf_cond &= ~Q(**{f"{tf}__startswith": ENCRYPTED_PREFIX})
            cond |= tf_cond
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
            if (tf and predicate(row.get(tf))) or (
                jf and _json_matches(row.get(jf), predicate)
            ):
                yield key, label, cls, tf, jf, row


def _iter_pending(using: str, batch_size: int):
    return _iter_matching_rows(
        using, batch_size, _needs_enc, exclude_encrypted_text_prefix=True
    )


def count_pending_provider_credentials(
    *, using: str = DEFAULT_DB_ALIAS
) -> dict[str, int]:
    counts = {"api_keys": 0, "secrets": 0, "custom_models": 0, "total": 0}
    for key, *_ in _iter_pending(using, 500):
        counts[key] += 1
        counts["total"] += 1
    return counts


def _seal_text_field(val: str, label: str, pk: Any) -> str:
    ct, plain = seal_credential_value(
        val, loaded_value=val, model_label=label, force_fernet=True
    )
    if not isinstance(ct, str) or not has_encrypted_prefix(ct):
        raise ValueError(f"{label} {pk}: sealing did not produce enc:: ciphertext")
    ok, rt = _decrypt_fernet(ct, label, log=False)
    if not ok or rt != plain:
        raise ValueError(f"{label} {pk}: roundtrip verify failed")
    return ct


def _seal_json_field(val: dict[str, Any], label: str, pk: Any) -> dict[str, Any]:
    enc_c, plain_c = seal_credential_json(
        val, loaded_raw=val, model_label=label, force_fernet=True
    )
    if (
        not isinstance(enc_c, dict)
        or decrypt_credential_json(enc_c, model_label=label) != plain_c
    ):
        raise ValueError(f"{label} {pk}: JSON roundtrip verify failed")
    return enc_c


def _repair_json_tree(val: Any, label: str, pk: Any) -> tuple[bool, Any]:
    if isinstance(val, dict):
        changed = False
        out = {}
        for k, v in val.items():
            c, new_v = _repair_json_tree(v, label, pk)
            changed = changed or c
            out[k] = new_v
        return changed, out
    if isinstance(val, list):
        changed = False
        out_list = []
        for item in val:
            c, new_item = _repair_json_tree(item, label, pk)
            changed = changed or c
            out_list.append(new_item)
        return changed, out_list
    if _is_legacy_wrapped_fernet(val, model_label=label):
        return True, _seal_text_field(val, label, pk)
    return False, copy.deepcopy(val)


def _reverse_leaf_value(val: str, label: str, pk: Any) -> tuple[bool, str, str | None]:
    """Return (changed, new_value, skip_reason) for a credential string."""
    if has_encrypted_prefix(val):
        ok, plain = _decrypt_fernet(val, label, log=True)
        if not ok or plain is None:
            return False, val, "undecryptable"
    elif _is_legacy_wrapped_fernet(val, model_label=label):
        _, plain = _decode_legacy_salted(
            val, allow_unsalted_fallback=True, unwrap_fernet=True, model_label=label
        )
        if plain is None:
            return False, val, "undecryptable"
    else:
        return False, val, None

    if has_encrypted_prefix(plain) and _decrypt_fernet(plain, label, log=False)[0]:
        # Never unwrap an outer Fernet wrapper into legacy-salted when the inner
        # literal is itself a valid Fernet token (preserves cross-row oracle guard).
        return False, val, "oracle_guarded"

    legacy = _encode_legacy_salted(plain)
    matched, rt = _decode_legacy_salted(
        legacy, allow_unsalted_fallback=False, unwrap_fernet=False, model_label=label
    )
    if not matched or rt != plain:
        raise ValueError(f"{label} {pk}: reverse roundtrip verify failed")
    return True, legacy, None


def _reverse_json_tree(
    val: Any, label: str, pk: Any
) -> tuple[bool, Any, dict[str, int]]:
    skips = {"undecryptable": 0, "oracle_guarded": 0}
    if isinstance(val, dict):
        changed, out = False, {}
        for k, v in val.items():
            c, new_v, s = _reverse_json_tree(v, label, pk)
            changed = changed or c
            skips["undecryptable"] += s["undecryptable"]
            skips["oracle_guarded"] += s["oracle_guarded"]
            out[k] = new_v
        return changed, out, skips
    if isinstance(val, list):
        changed, out_list = False, []
        for item in val:
            c, new_item, s = _reverse_json_tree(item, label, pk)
            changed = changed or c
            skips["undecryptable"] += s["undecryptable"]
            skips["oracle_guarded"] += s["oracle_guarded"]
            out_list.append(new_item)
        return changed, out_list, skips
    if isinstance(val, str) and _needs_reverse(val):
        c, new_val, skip_reason = _reverse_leaf_value(val, label, pk)
        if skip_reason:
            skips[skip_reason] += 1
        return c, new_val, skips
    return False, copy.deepcopy(val), skips


def _run_credential_batch(
    *,
    batch_size: int,
    dry_run: bool,
    using: str,
    predicate: Callable[[Any], bool],
    exclude_encrypted_text_prefix: bool,
    transform_row: Callable[
        [dict[str, Any], str, str | None, str | None, Any],
        tuple[dict[str, Any], dict[str, int]],
    ],
    count_verb: str,
    include_skipped: bool = False,
    continue_on_error: bool = False,
) -> dict[str, int]:
    if not dry_run:
        _require_persistent_encryption_key()
    counts: dict[str, int] = {
        "found": 0,
        count_verb: 0,
        "changed_since_read": 0,
        f"api_keys_{count_verb}": 0,
        f"secrets_{count_verb}": 0,
        f"custom_models_{count_verb}": 0,
    }
    if include_skipped:
        counts["skipped_undecryptable"] = 0
        counts["skipped_oracle_guarded"] = 0
    if continue_on_error:
        counts["failed"] = 0

    for key, label, cls, tf, jf, row in _iter_matching_rows(
        using,
        batch_size,
        predicate,
        exclude_encrypted_text_prefix=exclude_encrypted_text_prefix,
    ):
        counts["found"] += 1
        if dry_run:
            continue
        pk, lock_fields = row["pk"], [f for f in (tf, jf) if f]
        try:
            outcome = _process_locked_row(
                cls,
                pk,
                lock_fields,
                label,
                tf,
                jf,
                using=using,
                transform_row=transform_row,
            )
        except ValueError as exc:
            # ValueError covers a failed roundtrip check, an unreadable stored
            # value and EncryptionKeyNotConfigured. The row's transaction has
            # rolled back, so the row keeps its readable stored value.
            if not continue_on_error:
                raise
            counts["failed"] += 1
            logger.warning(
                "model_hub_credential_reencrypt_row_failed",
                model=label,
                pk=str(pk),
                error_type=type(exc).__name__,
            )
            continue
        if outcome is None:
            counts["changed_since_read"] += 1
            continue
        changed, skipped = outcome
        skipped_total = sum(skipped.values())
        if include_skipped and skipped_total:
            counts["skipped_undecryptable"] += skipped.get("undecryptable", 0)
            counts["skipped_oracle_guarded"] += skipped.get("oracle_guarded", 0)
        if not changed:
            if not skipped_total:
                counts["changed_since_read"] += 1
            continue
        counts[count_verb] += 1
        counts[f"{key}_{count_verb}"] += 1
    return counts


def _process_locked_row(
    cls: Any,
    pk: Any,
    lock_fields: list[str],
    label: str,
    tf: str | None,
    jf: str | None,
    *,
    using: str,
    transform_row: Callable[
        [dict[str, Any], str, str | None, str | None, Any],
        tuple[dict[str, Any], dict[str, int]],
    ],
) -> tuple[bool, dict[str, int]] | None:
    """Lock one row, transform it and write it in its own transaction.

    Returns None when the row is gone, else (written, skip counts).
    """
    with transaction.atomic(using=using):
        cur = (
            cls._base_manager.using(using)
            .select_for_update()
            .filter(pk=pk)
            .values(*lock_fields)
            .first()
        )
        if cur is None:
            return None
        updates, skipped = transform_row(cur, label, tf, jf, pk)
        if not updates:
            return False, skipped
        cls._base_manager.using(using).filter(pk=pk).update(**updates)
        return True, skipped


def backfill_provider_credentials(
    *,
    batch_size: int = 500,
    dry_run: bool = False,
    using: str = DEFAULT_DB_ALIAS,
    continue_on_error: bool = False,
) -> dict[str, int]:
    """Idempotently encrypt legacy salted-base64 or plaintext credential rows.

    Each row is locked, converted, roundtrip-checked and written in its own
    transaction, so an interrupted run resumes where it stopped and a rerun
    finds only rows still pending. With ``continue_on_error`` a row that cannot
    be converted keeps its stored value, is counted in ``failed`` and logged
    (model, pk, error type; never a value), and the run continues.
    """

    def _transform(cur, label, tf, jf, pk):
        updates: dict[str, Any] = {}
        if tf and _needs_enc(cur.get(tf)):
            updates[tf] = _seal_text_field(cur[tf], label, pk)
        if jf and json_needs_encryption(cur.get(jf)):
            updates[jf] = _seal_json_field(cur[jf], label, pk)
        return updates, {}

    return _run_credential_batch(
        batch_size=batch_size,
        dry_run=dry_run,
        using=using,
        predicate=_needs_enc,
        exclude_encrypted_text_prefix=True,
        transform_row=_transform,
        count_verb="encrypted",
        continue_on_error=continue_on_error,
    )


def repair_provider_credentials(
    *, batch_size: int = 500, dry_run: bool = False, using: str = DEFAULT_DB_ALIAS
) -> dict[str, int]:
    """Normalize legacy-salted-around-enc:: rows into single enc:: ciphertext."""

    def _transform(cur, label, tf, jf, pk):
        updates: dict[str, Any] = {}
        if tf and _is_legacy_wrapped_fernet(cur.get(tf), model_label=label):
            updates[tf] = _seal_text_field(cur[tf], label, pk)
        if jf and _json_matches(cur.get(jf), _is_legacy_wrapped_fernet):
            changed, repaired_cfg = _repair_json_tree(cur[jf], label, pk)
            if changed:
                updates[jf] = repaired_cfg
        return updates, {}

    counts = _run_credential_batch(
        batch_size=batch_size,
        dry_run=dry_run,
        using=using,
        predicate=_is_legacy_wrapped_fernet,
        exclude_encrypted_text_prefix=True,
        transform_row=_transform,
        count_verb="repaired",
    )
    counts["encrypted"] = counts["repaired"]
    return counts


def reverse_provider_credentials(
    *, batch_size: int = 500, dry_run: bool = False, using: str = DEFAULT_DB_ALIAS
) -> dict[str, int]:
    """Convert enc:: Fernet rows back to legacy salted-base64 for rollback safety."""

    def _transform(cur, label, tf, jf, pk):
        updates: dict[str, Any] = {}
        skipped = {"undecryptable": 0, "oracle_guarded": 0}
        if tf and _needs_reverse(cur.get(tf)):
            changed, legacy, skip_reason = _reverse_leaf_value(cur[tf], label, pk)
            if skip_reason:
                skipped[skip_reason] += 1
            elif changed:
                updates[tf] = legacy
        if jf and _json_matches(cur.get(jf), _needs_reverse):
            changed, legacy_cfg, json_skipped = _reverse_json_tree(cur[jf], label, pk)
            skipped["undecryptable"] += json_skipped["undecryptable"]
            skipped["oracle_guarded"] += json_skipped["oracle_guarded"]
            if changed:
                updates[jf] = legacy_cfg
        return updates, skipped

    return _run_credential_batch(
        batch_size=batch_size,
        dry_run=dry_run,
        using=using,
        predicate=_needs_reverse,
        exclude_encrypted_text_prefix=False,
        transform_row=_transform,
        count_verb="reversed",
        include_skipped=True,
    )
