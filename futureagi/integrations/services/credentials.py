import json
import os
import re
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import UserSettingsHolder, settings
from django.core.exceptions import ImproperlyConfigured

# What a connection whose saved credentials cannot be read says, on its reads
# and on each request that needs those credentials.
UNREADABLE_CREDENTIALS = (
    "This connection's saved credentials can't be read. Reconnect it to use it again."
)


class UnreadableCredentials(ValueError):
    """Saved credentials that do not open with any configured key.

    A ValueError, so every caller that handles a failed decrypt keeps doing so.
    """


class EncryptionKeyNotConfigured(ImproperlyConfigured, ValueError):
    """Integration encryption key configuration is missing, ephemeral outside local/test, or invalid."""


def _is_explicit_local_or_test() -> bool:
    env_raw = os.environ.get("ENV_TYPE", "").strip().lower()
    settings_env = str(getattr(settings, "ENV_TYPE", "") or "").strip().lower()
    return env_raw in ("local", "test") and (
        not settings_env or settings_env in ("local", "test")
    )


def _is_explicitly_overridden(name: str) -> bool:
    """Return True iff an active ``override_settings`` / ``UserSettingsHolder`` explicitly set or deleted ``name``."""
    holder = getattr(settings, "_wrapped", None)
    while isinstance(holder, UserSettingsHolder):
        if name in holder.__dict__ or name in getattr(holder, "_deleted", ()):
            return True
        holder = holder.default_settings
    return False


def _read_optional_setting_or_env(name: str):
    """Read an optional rotation setting from Django settings or os.environ.

    When Django settings has an explicit runtime override (via ``override_settings``
    or pytest's ``settings`` fixture, wrapped in ``UserSettingsHolder``), that
    override wins even if empty so tests can clear keys deterministically.
    Otherwise, an empty startup default falls back to ``os.environ`` so runtime
    env configuration (e.g. ``monkeypatch.setenv``) also works.
    """
    sentinel = object()
    val = getattr(settings, name, sentinel)
    if val is not sentinel:
        if _is_explicitly_overridden(name):
            return val
        if val:
            return val
    return os.environ.get(name, "")


def _parse_key_entries(raw) -> list[bytes]:
    """Parse a single key, comma-separated key string/bytes, or sequence into raw key bytes."""
    if raw is None:
        return []
    if isinstance(raw, bytes):
        return [part.strip() for part in raw.split(b",") if part.strip()]
    if isinstance(raw, str):
        return [part.strip().encode("utf-8") for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple)):
        entries: list[bytes] = []
        for elem in raw:
            if elem is None:
                continue
            if isinstance(elem, bytes):
                entries.extend(
                    part.strip() for part in elem.split(b",") if part.strip()
                )
            elif isinstance(elem, str):
                entries.extend(
                    part.strip().encode("utf-8")
                    for part in elem.split(",")
                    if part.strip()
                )
            else:
                raise EncryptionKeyNotConfigured(
                    "INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key "
                    "(32 url-safe base64-encoded bytes)."
                )
        return entries
    raise EncryptionKeyNotConfigured(
        "INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key "
        "(32 url-safe base64-encoded bytes)."
    )


def _build_fernet_list(raw_keys: list[bytes]) -> list[Fernet] | int:
    """Build Fernet instances for ``raw_keys``, or return the 0-based index of the first bad key.

    Returning the bad index instead of raising here keeps key material out of
    any exception frame raised by callers.
    """
    fernets: list[Fernet] = []
    for idx, key_bytes in enumerate(raw_keys):
        try:
            fernets.append(Fernet(key_bytes))
        except Exception:  # noqa: BLE001 - TypeError, ValueError, binascii.Error
            return idx
    return fernets


def _to_token_bytes(encrypted_blob):
    """Normalize memoryview inputs (e.g. from Postgres BinaryField) to bytes."""
    if isinstance(encrypted_blob, memoryview):
        return bytes(encrypted_blob)
    return encrypted_blob


class CredentialManager:
    """Manages multi-key Fernet encryption, decryption, rotation, and masking of integration credentials.

    Key resolution order (newest key first; first key encrypts, all keys decrypt):
    1. ``INTEGRATION_ENCRYPTION_KEYS`` (comma-separated string or sequence) when set.
    2. Otherwise, ``INTEGRATION_ENCRYPTION_KEY`` (single key or comma-separated list).
    3. Any keys in ``INTEGRATION_ENCRYPTION_PREVIOUS_KEYS`` (comma-separated string or
       sequence) are appended as fallback decryption keys, deduplicated while preserving order.
    """

    @classmethod
    def _resolve_raw_keys(cls) -> list[bytes]:
        multi_raw = _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_KEYS")
        multi_keys = _parse_key_entries(multi_raw)

        prev_raw = _read_optional_setting_or_env("INTEGRATION_ENCRYPTION_PREVIOUS_KEYS")
        prev_keys = _parse_key_entries(prev_raw)

        if multi_keys:
            primary_keys = multi_keys
            from_single_setting = False
        else:
            single_raw = getattr(settings, "INTEGRATION_ENCRYPTION_KEY", "")
            primary_keys = _parse_key_entries(single_raw)
            from_single_setting = True

        if not primary_keys:
            raise EncryptionKeyNotConfigured(
                "INTEGRATION_ENCRYPTION_KEY is not set. "
                "Generate one with: python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
            )

        if (
            from_single_setting
            and getattr(settings, "INTEGRATION_ENCRYPTION_KEY_EPHEMERAL", False)
            and not _is_explicit_local_or_test()
        ):
            raise EncryptionKeyNotConfigured(
                "Refusing to encrypt credentials with an ephemeral "
                "INTEGRATION_ENCRYPTION_KEY outside explicit local/test mode."
            )

        seen: set[bytes] = set()
        ordered: list[bytes] = []
        for key_bytes in (*primary_keys, *prev_keys):
            if key_bytes not in seen:
                seen.add(key_bytes)
                ordered.append(key_bytes)
        return ordered

    @staticmethod
    @lru_cache(maxsize=16)
    def _cached_fernet_bundle(
        raw_keys: tuple[bytes, ...],
    ) -> tuple[tuple[Fernet, ...], MultiFernet, MultiFernet | None] | int:
        result = _build_fernet_list(list(raw_keys))
        if isinstance(result, int):
            return result
        fernets = tuple(result)
        multi = MultiFernet(list(fernets))
        fallback = MultiFernet(list(fernets[1:])) if len(fernets) > 1 else None
        return fernets, multi, fallback

    @classmethod
    def _get_fernet_bundle(
        cls,
    ) -> tuple[tuple[Fernet, ...], MultiFernet, MultiFernet | None]:
        raw_keys = tuple(cls._resolve_raw_keys())
        total = len(raw_keys)
        bundle = cls._cached_fernet_bundle(raw_keys)
        del raw_keys
        if isinstance(bundle, int):
            if total == 1:
                raise EncryptionKeyNotConfigured(
                    "INTEGRATION_ENCRYPTION_KEY is not a valid Fernet key "
                    "(32 url-safe base64-encoded bytes)."
                ) from None
            raise EncryptionKeyNotConfigured(
                f"INTEGRATION_ENCRYPTION_KEY entry {bundle} (0-based) is not a valid Fernet key "
                "(32 url-safe base64-encoded bytes)."
            ) from None
        return bundle

    @classmethod
    def _build_fernets(cls) -> list[Fernet]:
        fernets, _, _ = cls._get_fernet_bundle()
        return list(fernets)

    @classmethod
    def _get_fernet(cls) -> MultiFernet:
        """Return a MultiFernet across all configured keys (newest key first)."""
        _, multi, _ = cls._get_fernet_bundle()
        return multi

    @classmethod
    def _get_primary_fernet(cls) -> Fernet:
        """Return the Fernet for the newest (primary) key alone."""
        fernets, _, _ = cls._get_fernet_bundle()
        return fernets[0]

    @classmethod
    def classify_blob(cls, encrypted_blob: bytes) -> str:
        """Classify ``encrypted_blob`` in a single pass as 'newest', 'rotatable', or 'undecryptable'."""
        fernets, _, fallback = cls._get_fernet_bundle()
        token = _to_token_bytes(encrypted_blob)
        if not token:
            return "undecryptable"
        try:
            fernets[0].decrypt(token)
            return "newest"
        except InvalidToken:
            pass
        if fallback is None:
            return "undecryptable"
        try:
            fallback.decrypt(token)
            return "rotatable"
        except InvalidToken:
            return "undecryptable"

    @classmethod
    def encrypt(cls, credentials: dict) -> bytes:
        """Encrypt a credentials dict into a Fernet-encrypted blob using the newest key."""
        fernet = cls._get_fernet()
        plaintext = json.dumps(credentials).encode("utf-8")
        return fernet.encrypt(plaintext)

    @classmethod
    def decrypt(cls, encrypted_blob: bytes) -> dict:
        """Decrypt a Fernet-encrypted blob into a credentials dict using any configured key.

        Raises UnreadableCredentials when the blob does not open with any
        configured key.
        """
        fernet = cls._get_fernet()
        token = _to_token_bytes(encrypted_blob)
        try:
            plaintext = fernet.decrypt(token)
            return json.loads(plaintext.decode("utf-8"))
        except InvalidToken as exc:
            raise UnreadableCredentials(
                "Failed to decrypt credentials. The encryption key may have changed."
            ) from exc

    @classmethod
    def on_newest_key(cls, encrypted_blob: bytes) -> bool:
        """Whether ``encrypted_blob`` decrypts under the newest (primary) key alone."""
        primary = cls._get_primary_fernet()
        token = _to_token_bytes(encrypted_blob)
        if not token:
            return False
        try:
            primary.decrypt(token)
            return True
        except InvalidToken:
            return False

    @classmethod
    def needs_reencryption(cls, encrypted_blob: bytes) -> bool:
        """Whether ``encrypted_blob`` is encrypted under an older configured key and can be rotated.

        Returns ``False`` if the blob is already encrypted with the newest key,
        is empty, or cannot be decrypted by any configured key (use
        ``unreadable()`` to distinguish undecryptable blobs).
        """
        return cls.classify_blob(encrypted_blob) == "rotatable"

    @classmethod
    def rotate_credentials(cls, encrypted_blob: bytes) -> bytes:
        """Re-encrypt ``encrypted_blob`` under the newest configured key.

        Uses ``MultiFernet.rotate`` to decrypt with whichever configured key opens
        the blob and re-encrypt the plaintext under the newest key. Raises
        ``UnreadableCredentials`` when no configured key decrypts the blob.
        """
        fernet = cls._get_fernet()
        token = _to_token_bytes(encrypted_blob)
        try:
            if hasattr(fernet, "rotate"):
                return fernet.rotate(token)
            return fernet.encrypt(fernet.decrypt(token))
        except InvalidToken:
            raise UnreadableCredentials(
                "Failed to decrypt credentials. The encryption key may have changed."
            ) from None

    @classmethod
    def unreadable(cls, encrypted_blob) -> bool:
        """Whether saved credentials do not open with any configured key.

        Only that outcome counts: any other failure (no key configured, or
        contents that are not JSON) reads as False.
        """
        try:
            cls.decrypt(bytes(encrypted_blob))
        except UnreadableCredentials:
            return True
        except (
            EncryptionKeyNotConfigured,
            TypeError,
            UnicodeDecodeError,
            ValueError,
        ):
            return False
        return False

    @staticmethod
    def mask_key(key_str: str) -> str:
        """Mask a key string, showing only the last 4 characters.

        Examples:
            "sk-lf-abcdef1234" -> "sk-lf-****1234"
            "pk-lf-abcdef1234" -> "pk-lf-****1234"
            "short" -> "****ort"
        """
        if not key_str:
            return ""
        # Find prefix pattern like "sk-lf-" or "pk-lf-"
        prefix_match = re.match(r"^([a-z]+-[a-z]+-)", key_str)
        if prefix_match:
            prefix = prefix_match.group(1)
            rest = key_str[len(prefix) :]
            visible = rest[-4:] if len(rest) >= 4 else rest
            return f"{prefix}****{visible}"
        # Fallback: show last 4 chars
        visible = key_str[-4:] if len(key_str) >= 4 else key_str
        return f"****{visible}"


def rotate_credentials(encrypted_blob: bytes) -> bytes:
    """Module-level helper delegating to ``CredentialManager.rotate_credentials``."""
    return CredentialManager.rotate_credentials(encrypted_blob)


def needs_reencryption(encrypted_blob: bytes) -> bool:
    """Module-level helper delegating to ``CredentialManager.needs_reencryption``."""
    return CredentialManager.needs_reencryption(encrypted_blob)


def on_newest_key(encrypted_blob: bytes) -> bool:
    """Module-level helper delegating to ``CredentialManager.on_newest_key``."""
    return CredentialManager.on_newest_key(encrypted_blob)
