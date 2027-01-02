"""Canonical at-rest encryption core for Model Hub secrets and provider keys.

Model-hub provider keys (``ApiKey.key`` and the strings of ``ApiKey.config_json``),
custom-model credentials (``CustomAIModel.key_config``), dataset secrets
(``SecretModel.key``), and automation webhook secrets share one canonical wire
format and legacy decoder here:

- **Fernet envelope**: ``enc::`` plus a Fernet token of ``{"v": plaintext}``
  sealed via ``integrations.services.credentials.CredentialManager`` under
  ``INTEGRATION_ENCRYPTION_KEY`` / ``INTEGRATION_ENCRYPTION_KEYS`` /
  ``INTEGRATION_ENCRYPTION_PREVIOUS_KEYS``.
- **Legacy encoding**: ``base64(SECRET_KEY[:16] + plaintext)``, preserved for
  backward-compatible reads, rolling upgrades, and controlled rollbacks.

``model_hub.utils.credential_encryption`` builds the Django ORM sealing,
rollout-flag, and batch-backfill helpers directly on top of these primitives so
both modules share a single source of truth without duplicating cryptographic or
legacy-decoding logic.

Rules:

- **write:** a value a caller sets is a new key and is always encrypted, even
  when it looks like stored ciphertext, so nobody gets another row's key
  decrypted by pasting its stored value. Only a value that is unchanged from
  what the row loaded keeps its ciphertext (``encrypt_tree``);
- **read:** ``reveal`` decrypts where a key is used and to build its mask;
  a stored key this deployment cannot decrypt raises ``KeyUnreadable`` (a
  ``ValueError`` naming the key and ``INTEGRATION_ENCRYPTION_KEY``), so a
  caller never sends garbage or falls back to a FutureAGI key;
- **display:** ``mask`` shows the same mask as before (first and last four
  characters, computed in-process; the key and its ciphertext never leave),
  and a placeholder for a key that cannot be decrypted, so the list still
  loads and the key can be replaced;
- **old encoding:** a value in the old encoding (rows not yet migrated, or
  written by an old pod during a deploy) reads back as the old reader read it
  and is encrypted on the row's next save;
- **no stable key:** ``encrypt()`` fails closed outside explicit ``ENV_TYPE=local``
  or ``ENV_TYPE=test`` when ``INTEGRATION_ENCRYPTION_KEY`` is unset, ephemeral,
  or malformed.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
from typing import Any

import structlog
from cryptography.fernet import Fernet
from django.conf import settings

from integrations.services.credentials import (
    CredentialManager,
    EncryptionKeyNotConfigured,
)
from tfc.utils.compose_secrets import FORMER_COMPOSE_SECRET_KEY

logger = structlog.get_logger(__name__)

ENCRYPTED_PREFIX = "enc::"
UNREADABLE_MASK = "•••• cannot be decrypted, enter this key again"
# What ``mask(..., hide=...)`` shows for a value it must not show at all: no
# character of it, not even a masked form.
HIDDEN_MASK = "••••••••"

CIPHERTEXT = "ciphertext"  # enc:: plus a token this deployment decrypts
UNREADABLE = "unreadable"  # enc:: plus a well-formed token it cannot
LEGACY = "legacy"  # anything else: the old encoding, read as the old reader did

LEGACY_SALT_BYTES = 16
_LEGACY_SALT_BYTES = LEGACY_SALT_BYTES
_FERNET_VERSION = b"\x80"
_FERNET_OVERHEAD = 1 + 8 + 16 + 32  # version, timestamp, IV, HMAC
_AES_BLOCK = 16


class KeyUnreadable(ValueError):
    """A stored key this deployment cannot decrypt. Never replaced by another
    key: the caller fails with this message."""

    def __init__(self, what):
        self.what = what
        super().__init__(
            f"The stored {what} cannot be decrypted with this deployment's "
            "INTEGRATION_ENCRYPTION_KEY (it changed, is not a valid Fernet key, "
            "or this process started without it). Enter the key again in "
            "Settings; no other key is used in its place."
        )


# --- key configuration & health -----------------------------------------------


# Why this deployment cannot encrypt model-hub keys (``key_problem``).
NO_KEY = "is not set"
EPHEMERAL_KEY = "is made up for this process"
MALFORMED_KEY = "is not a valid Fernet key (32 url-safe base64-encoded bytes)"

# What an operator does about it. Names the variable, never its value.
KEY_FIX = (
    "set INTEGRATION_ENCRYPTION_KEY to a valid Fernet key (the one this "
    "deployment encrypted with, if it had one; otherwise a new one from "
    "`python -c 'from cryptography.fernet import Fernet; "
    "print(Fernet.generate_key().decode())'`), keep it with the database "
    "backups, and restart the service"
)


def key_problem() -> str | None:
    """Why this deployment cannot encrypt model-hub keys, or ``None`` when it
    can: ``NO_KEY`` (neither ``INTEGRATION_ENCRYPTION_KEYS`` nor
    ``INTEGRATION_ENCRYPTION_KEY`` is set), ``EPHEMERAL_KEY`` (made up for this
    process by ``settings.py`` on a local install, so another process or a
    restart could not read what it encrypted), or ``MALFORMED_KEY`` (any
    configured key is rejected by Fernet, such as a placeholder)."""
    from integrations.services.credentials import (
        _parse_key_entries,
        _read_optional_setting_or_env,
    )

    try:
        entries = _parse_key_entries(
            _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_KEYS")
        )
        if not entries:
            key = getattr(settings, "INTEGRATION_ENCRYPTION_KEY", "")
            if not key:
                return NO_KEY
            if getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", False):
                return EPHEMERAL_KEY
            entries = _parse_key_entries(key)
            if not entries:
                return NO_KEY
        prev_entries = _parse_key_entries(
            _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS")
        )
    except ValueError:
        return MALFORMED_KEY

    for entry in (*entries, *prev_entries):
        try:
            Fernet(entry)
        except (TypeError, ValueError):  # binascii.Error is a ValueError
            return MALFORMED_KEY
    return None


def stable_key() -> bool:
    """Whether this deployment has a valid encryption key every process shares."""
    return key_problem() is None


has_stable_encryption_key = stable_key


def allow_plaintext_legacy_fallback() -> bool:
    """Only allow unencrypted base64 legacy fallback in explicit local/test mode.

    In production, staging, dev, or when ENV_TYPE is unset, model-hub provider
    keys, custom-model credentials, and dataset secrets must never silently
    downgrade to base64 storage under fail-closed callers.
    """
    env_raw = os.environ.get("ENV_TYPE", "").strip().lower()
    settings_env = str(getattr(settings, "ENV_TYPE", "") or "").strip().lower()
    return env_raw in ("local", "test") and (
        not settings_env or settings_env in ("local", "test")
    )


_allow_plaintext_legacy_fallback = allow_plaintext_legacy_fallback


# --- canonical Fernet envelope & legacy salted-base64 codec -------------------


def has_encrypted_prefix(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def is_fernet_shaped_token(text: Any) -> bool:
    """Whether ``text`` is structurally a Fernet token (no key needed)."""
    if not isinstance(text, str) or not text:
        return False
    try:
        raw = base64.b64decode(text.encode("ascii"), altchars=b"-_", validate=True)
    except (UnicodeEncodeError, ValueError):  # binascii.Error is a ValueError
        return False
    body = len(raw) - _FERNET_OVERHEAD
    return raw[:1] == _FERNET_VERSION and body >= _AES_BLOCK and body % _AES_BLOCK == 0


_fernet_shaped = is_fernet_shaped_token


def is_encrypted_token_shape(text: Any) -> bool:
    """Whether ``text`` is ``enc::`` followed by a structurally valid Fernet token."""
    return has_encrypted_prefix(text) and is_fernet_shaped_token(
        text[len(ENCRYPTED_PREFIX) :]
    )


_is_token = is_encrypted_token_shape


def encrypt_fernet_envelope(plaintext: str) -> str:
    """Encrypt ``plaintext`` into the canonical ``enc::<fernet({"v": plaintext})>`` form."""
    blob = CredentialManager.encrypt({"v": plaintext})
    token = blob.decode("ascii") if isinstance(blob, bytes) else str(blob)
    return f"{ENCRYPTED_PREFIX}{token}"


def decrypt_fernet_envelope(
    value: str, *, model_label: str = "", log: bool = False
) -> tuple[bool, str | None]:
    """Decrypt an ``enc::`` Fernet ``{"v": str}`` envelope using ``CredentialManager``."""
    if not has_encrypted_prefix(value):
        return False, None
    token = value[len(ENCRYPTED_PREFIX) :]
    if not token:
        if log:
            logger.warning(
                "model_hub_credential_decrypt_failed",
                model=model_label,
                error_type="EmptyCiphertextToken",
            )
        return False, None
    from cryptography.fernet import InvalidToken

    from integrations.services.credentials import UnreadableCredentials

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
            logger.warning(
                "model_hub_credential_decrypt_failed",
                model=model_label,
                error_type=type(exc).__name__,
            )
        return False, None
    if not isinstance(payload, dict) or not isinstance(payload.get("v"), str):
        if log:
            logger.warning(
                "model_hub_credential_decrypt_failed",
                model=model_label,
                error_type="MalformedCredentialEnvelope",
            )
        return False, None
    return True, payload["v"]


def legacy_salt_bytes() -> bytes:
    """Return the 16-byte SECRET_KEY salt prefix used by the legacy base64 format."""
    secret = getattr(settings, "SECRET_KEY", None)
    if not secret:
        try:
            from tfc.settings import settings as tfc_settings

            secret = getattr(tfc_settings, "SECRET_KEY", "")
        except ImportError:
            secret = ""
    return str(secret or "")[:LEGACY_SALT_BYTES].encode("utf-8")


def legacy_candidate_salts() -> tuple[bytes, ...]:
    """Return distinct legacy 16-byte salt candidates from Django and tfc settings,
    then the one of Distributed installs that set no SECRET_KEY up to v1.68."""
    candidates: list[Any] = [getattr(settings, "SECRET_KEY", None)]
    try:
        from tfc.settings import settings as tfc_settings

        candidates.append(getattr(tfc_settings, "SECRET_KEY", None))
    except ImportError:
        pass
    candidates.append(FORMER_COMPOSE_SECRET_KEY)
    salts: list[bytes] = []
    for candidate in candidates:
        if candidate:
            encoded = str(candidate)[:LEGACY_SALT_BYTES].encode("utf-8")
            if encoded not in salts:
                salts.append(encoded)
    return tuple(salts)


def encode_legacy_salted(plaintext: str) -> str:
    """Encode ``plaintext`` in the legacy ``base64(SECRET_KEY[:16] + plaintext)`` format."""
    return base64.b64encode(legacy_salt_bytes() + plaintext.encode("utf-8")).decode(
        "ascii"
    )


def decode_legacy_lenient(stored: str) -> str:
    """What the legacy reader returned for ``stored``: base64 decoded
    leniently with the 16-byte salt dropped, or ``stored`` itself when that
    fails."""
    try:
        return base64.b64decode(stored)[LEGACY_SALT_BYTES:].decode("utf-8")
    except Exception:  # noqa: BLE001
        return stored


legacy_decode = decode_legacy_lenient


def decode_legacy_salted(
    value: str,
    *,
    allow_unsalted_fallback: bool = False,
    unwrap_fernet: bool = False,
    model_label: str = "",
) -> tuple[bool, str | None]:
    """Strictly decode a legacy salted-base64 value.

    Returns ``(matched, plaintext_or_none)``. When ``allow_unsalted_fallback`` is
    True, rows salted under an earlier ``SECRET_KEY`` are recovered by stripping
    their 16-byte UTF-8 salt prefix. When ``unwrap_fernet`` is True, a valid
    ``enc::`` Fernet token wrapped by an older pod is unwrapped once.
    """
    if not value:
        return False, None
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return False, None
    salt = legacy_salt_bytes()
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
        if len(decoded) <= LEGACY_SALT_BYTES:
            return False, None
        try:
            decoded[:LEGACY_SALT_BYTES].decode("utf-8")
            inner = decoded[LEGACY_SALT_BYTES:].decode("utf-8")
        except UnicodeDecodeError:
            return False, None
    else:
        return False, None

    if unwrap_fernet and inner is not None and has_encrypted_prefix(inner):
        # Defensive unwrap: an old dev pod saving an enc:: row salt-wraps the
        # enc:: string. Recover the true plaintext when the inner token is valid
        # Fernet ciphertext; leave literal user values starting with enc:: intact.
        ok, fernet_plain = decrypt_fernet_envelope(
            inner, model_label=model_label, log=False
        )
        if ok:
            return True, fernet_plain
    return True, inner


# --- one stored string --------------------------------------------------------


def _legacy_encode(clear: str) -> str:
    """The legacy base64 stored form, permitted only in explicit local/test mode."""
    if not allow_plaintext_legacy_fallback():
        raise EncryptionKeyNotConfigured(
            "Refusing to store secrets unencrypted in base64 outside explicit "
            f"local/test mode. {KEY_FIX}"
        )
    return encode_legacy_salted(clear)


def encrypt(clear: str) -> str:
    """``enc::`` plus Fernet ciphertext of ``clear``.

    Fails closed with ``EncryptionKeyNotConfigured`` (``ImproperlyConfigured``)
    when ``INTEGRATION_ENCRYPTION_KEY`` is unset, ephemeral, or malformed
    outside explicit ``ENV_TYPE=local`` or ``ENV_TYPE=test``.
    """
    problem = key_problem()
    if problem is not None:
        if not allow_plaintext_legacy_fallback():
            raise EncryptionKeyNotConfigured(
                f"Refusing to store secrets without encryption: "
                f"INTEGRATION_ENCRYPTION_KEY {problem}. {KEY_FIX}"
            )
        return _legacy_encode(clear)
    return encrypt_fernet_envelope(clear)


_warned_no_stable_key = False


def warn_if_not_encrypted(**where):
    """After a row holding a key is saved: when this deployment has no stable
    key, say the key was stored in the old encoding and how to fix that. On
    every save while the key is malformed (a mistake to fix); once per
    process while it is unset or made up per process (what a local or compose
    install without a key expects). Never logs a key or the variable's
    value."""
    global _warned_no_stable_key  # noqa: PLW0603
    problem = key_problem()
    if problem is None:
        return
    if problem != MALFORMED_KEY:
        if _warned_no_stable_key:
            return
        _warned_no_stable_key = True
    logger.warning(
        "model_hub_keys_not_encrypted",
        reason=(
            f"INTEGRATION_ENCRYPTION_KEY {problem}; model-hub keys are stored "
            "in the old encoding"
        ),
        fix=KEY_FIX,
        **where,
    )


def warn_at_startup():
    """Once per process start (``ModelHubConfig.ready``): log when
    ``INTEGRATION_ENCRYPTION_KEY`` is malformed (any env) or missing/ephemeral
    outside explicit local/test mode."""
    problem = key_problem()
    if problem is None:
        return
    if problem == MALFORMED_KEY:
        logger.warning(
            "model_hub_encryption_key_invalid",
            reason=(
                f"INTEGRATION_ENCRYPTION_KEY {MALFORMED_KEY}; saving model-hub "
                "keys is refused outside local/test mode and keys stored "
                "encrypted under a valid key cannot be read"
            ),
            fix=KEY_FIX,
        )
    elif not allow_plaintext_legacy_fallback():
        logger.error(
            "model_hub_encryption_key_missing",
            reason=(
                f"INTEGRATION_ENCRYPTION_KEY {problem}; saving model-hub keys "
                "will fail closed rather than downgrade to base64"
            ),
            fix=KEY_FIX,
        )


def read(stored: str) -> tuple[str, str | None]:
    """``(kind, clear)`` for a stored string; never raises. ``clear`` is
    ``None`` for ``UNREADABLE``. A stored value is decrypted (or read as the
    old reader did) once, never again: one whose clear value is itself an
    ``enc::`` token (a ciphertext typed as a key, or one an earlier release's
    pod wrapped in the old encoding) is ``UNREADABLE``, so it is neither
    decrypted to another row's key nor sent anywhere as a key."""
    kind, clear = _read_once(stored)
    if kind != UNREADABLE and is_encrypted_token_shape(clear):
        return UNREADABLE, None
    return kind, clear


def _read_once(stored: str) -> tuple[str, str | None]:
    if has_encrypted_prefix(stored):
        ok, clear = decrypt_fernet_envelope(stored, log=False)
        if ok:
            return CIPHERTEXT, clear
        if is_fernet_shaped_token(stored[len(ENCRYPTED_PREFIX) :]):
            return UNREADABLE, None
    return LEGACY, decode_legacy_lenient(stored)


def reveal(stored: str, what: str) -> str:
    """The clear key; ``KeyUnreadable`` when it cannot be decrypted."""
    kind, clear = read(stored)
    if kind == UNREADABLE or clear is None:
        raise KeyUnreadable(what)
    return clear


# --- a key field: a string, or a JSON key's every string ----------------------


def _pair_map(value, loaded, leaf):
    """``value`` with every string passed through ``leaf(string, stored)``;
    ``stored`` says whether it is the string the row loaded (or last saved) at
    the same place, so a stored value is told from one a caller set."""
    if isinstance(value, dict):
        before_dict = loaded if isinstance(loaded, dict) else {}
        return {k: _pair_map(v, before_dict.get(k), leaf) for k, v in value.items()}
    if isinstance(value, list):
        before_list = loaded if isinstance(loaded, list) else []
        return [
            _pair_map(v, before_list[i] if i < len(before_list) else None, leaf)
            for i, v in enumerate(value)
        ]
    if isinstance(value, str):
        return leaf(value, isinstance(loaded, str) and value == loaded)
    return value


def reveal_tree(value, what, loaded=None):
    """The clear form of a key field: a stored string decrypted (``KeyUnreadable``
    when it cannot be), a string set in memory and not yet saved as it is."""
    return _pair_map(
        value, loaded, lambda s, stored: reveal(s, what) if stored and s else s
    )


def encrypt_tree(value, loaded=None):
    """A key field as it is stored. A string unchanged since the row loaded it
    keeps its ciphertext (one in the old encoding is encrypted from what the
    old reader read); every other string is a new value and is encrypted,
    whatever it looks like. An empty string holds nothing and stays empty."""
    return _pair_map(value, loaded, keep_or_encrypt)


def keep_or_encrypt(value, stored):
    if not value:
        return value
    if stored:
        kind, clear = read(value)
        return (
            encrypt(clear)
            if kind == LEGACY and clear is not None and stable_key()
            else value
        )
    return encrypt(value)


# --- display --------------------------------------------------------------------


def mask_text(clear):
    """The mask the key screens have always shown (``mask_key``'s text rule)."""
    if not clear:
        return clear
    if len(clear) <= 8:
        visible = min(4, len(clear))
        return clear[:visible] + "*" * max(len(clear) - visible, 4)
    return clear[:4] + "*" * min(max(len(clear) - 8, 0), 10) + clear[-4:]


def mask_leaf(clear):
    """The mask the key screens have always shown for one JSON value."""
    return clear[0:4] + "*" * 6 + clear[-4:] if clear else clear


def mask(value, loaded=None, hide=None):
    """The masked display of a key field with the rules ``api_key.mask_key``
    has always applied (a dict's strings by the leaf rule, a lone string or a
    list item by the text rule); a placeholder for a stored string that cannot
    be decrypted, and ``HIDDEN_MASK`` for a clear string ``hide`` is true for.
    Never raises, and never returns a key or its ciphertext."""

    def show(s, before, rule):
        if not s:
            return s
        if not (isinstance(before, str) and s == before):
            clear = s  # set in memory, not yet saved: already clear
        else:
            kind, clear = read(s)
            if kind == UNREADABLE:
                return UNREADABLE_MASK
        return HIDDEN_MASK if hide is not None and hide(clear) else rule(clear)

    def node(v, before, rule):
        if isinstance(v, str):
            return show(v, before, rule)
        if isinstance(v, dict):
            b_dict = before if isinstance(before, dict) else {}
            return {
                k: (
                    show(x, b_dict.get(k), mask_leaf)
                    if isinstance(x, str)
                    else node(x, b_dict.get(k), mask_text)
                )
                for k, x in v.items()
            }
        if isinstance(v, list):
            b_list = before if isinstance(before, list) else []
            return [
                node(x, b_list[i] if i < len(b_list) else None, mask_text)
                for i, x in enumerate(v)
            ]
        return v

    return node(value, loaded, mask_text)
